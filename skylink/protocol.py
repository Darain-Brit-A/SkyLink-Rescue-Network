"""Wire protocol, message validation and shared helpers.

Every exchange is one TCP connection carrying one request line and one reply
line, each a JSON object terminated by a newline. TCP is a byte stream, so the
newline (not the size of a recv() call) marks the end of a frame.

With a shared key, each line is wrapped as {"body": "<json>", "mac": "<hex>"}
and signed with HMAC-SHA256. This proves who sent a frame and that it was not
altered. It does not hide the contents. Each signed request also carries a
random nonce that the reply must repeat, so an old "got it" cannot be replayed.
It also names the address it was sent to, so it cannot be passed on to another
machine or bounced back to its sender.
"""

import hashlib
import hmac
import json
import os
import socket
import socketserver
import threading
import time
import uuid
from datetime import datetime

MAX_FRAME = 32 * 1024
PRIORITIES = {"HIGH": 1, "MEDIUM": 2, "LOW": 3}
FIELDS = {"sender_name": 80, "location": 200, "message_text": 1000}
UNREACHABLE = 16  # route cost meaning "no path to the base station"
MAX_PATH = 32
UNSIGNED_WARNING = ("WARNING: no --key set. Anyone on this network can send fake messages "
                    "and fake confirmations.")


class ProtocolError(Exception):
    pass


def clean(value, limit):
    """Strip control characters (stops terminal escape injection) and truncate."""
    # The zero-width joiners are invisible but needed by Indic scripts and emoji.
    text = "".join(c if c.isprintable() or c in "\u200c\u200d" else " " for c in str(value))
    return " ".join(text.split())[:limit].strip()


def make_message(sender_name, location, message_text, priority="MEDIUM", message_id=None):
    return validate({
        "message_id": message_id or str(uuid.uuid4()),
        "sender_name": sender_name,
        "location": location,
        "message_text": message_text,
        "priority": priority,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })


def validate(message):
    """Return a sanitised copy of a message, or raise ProtocolError."""
    if not isinstance(message, dict):
        raise ProtocolError("message must be an object")
    try:
        out = {"message_id": str(uuid.UUID(str(message.get("message_id"))))}
    except ValueError:
        raise ProtocolError("message_id must be a UUID") from None
    for field, limit in FIELDS.items():
        out[field] = clean(message.get(field, ""), limit)
        if not out[field]:
            raise ProtocolError(f"{field} is required")
    out["priority"] = str(message.get("priority", "MEDIUM")).upper()
    if out["priority"] not in PRIORITIES:
        raise ProtocolError("priority must be HIGH, MEDIUM or LOW")
    out["timestamp"] = clean(message.get("timestamp", ""), 32)
    return out


def fingerprint(message):
    """What makes two messages the same: the ID and everything the victim typed.

    The ID alone is visible on the network, so anyone could reuse it.
    """
    parts = [message.get(f) for f in ("message_id", *FIELDS, "priority")]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def clean_path(value):
    """The list of drone names a message has passed through, made safe to print."""
    if not isinstance(value, (list, tuple)):
        return []
    return [clean(p, 40) for p in value][-MAX_PATH:]


def _sign(body, key):
    return hmac.new(key.encode(), body.encode(), hashlib.sha256).hexdigest()


def encode(obj, key=None):
    body = json.dumps(obj)
    if key:
        body = json.dumps({"body": body, "mac": _sign(body, key)})
    return body.encode() + b"\n"


def decode(line, key=None):
    try:
        obj = json.loads(line)
        if key:
            if "body" not in obj or "mac" not in obj:
                raise ProtocolError("the other end is not using --key")
            body = obj["body"]
            if not hmac.compare_digest(str(obj["mac"]), _sign(body, key)):
                raise ProtocolError("bad signature")
            obj = json.loads(body)
    except ProtocolError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ProtocolError("malformed frame") from None
    if not isinstance(obj, dict):
        raise ProtocolError("frame must be an object")
    if not key and "mac" in obj:
        raise ProtocolError("frame is signed; start with the same --key")
    return obj


def read_line(sock, timeout):
    """Read one newline-terminated frame, bounded in both size and total time."""
    deadline = time.monotonic() + timeout
    data = bytearray()
    while b"\n" not in data:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout("frame took too long")
        sock.settimeout(remaining)
        chunk = sock.recv(4096)
        if not chunk:
            raise ProtocolError("connection closed before end of frame")
        data += chunk
        if len(data) > MAX_FRAME:
            raise ProtocolError("frame too large")
    return bytes(data).split(b"\n", 1)[0]


def request(address, obj, key=None, timeout=3.0):
    """Send one request and return the reply. Raises OSError or ProtocolError."""
    with socket.create_connection(address, timeout=timeout) as sock:
        if key:
            obj = dict(obj, nonce=uuid.uuid4().hex, to=list(sock.getpeername()[:2]))
        sock.sendall(encode(obj, key))
        reply = decode(read_line(sock, timeout), key)
    # A reply never has a "type", so a request bounced back is not mistaken for one.
    if "type" in reply or (key and reply.get("nonce") != obj["nonce"]):
        raise ProtocolError("reply does not belong to this request")
    return reply


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        server = self.server
        frame = {}
        try:
            frame = decode(read_line(self.request, 5.0), server.key)
            if server.key and frame.get("to") != list(self.request.getsockname()[:2]):
                raise ProtocolError("signed for a different address")
            reply = server.dispatch(frame, self.client_address[0])
        except ProtocolError as error:
            server.reject(self.client_address[0], str(error))
            reply = {"ok": False, "error": str(error)}
        except OSError:
            return
        if "nonce" in frame:
            reply = dict(reply, nonce=frame["nonce"])
        try:
            self.request.sendall(encode(reply, server.key))
        except OSError:
            pass


class Bounded:
    """Mix-in for threaded servers: caps open connections, in total and per peer."""

    max_total, max_per_peer = 128, 32

    def process_request(self, request, client_address):
        peer = client_address[0]
        with self._count_lock:
            full = (sum(self._open.values()) >= self.max_total
                    or self._open.get(peer, 0) >= self.max_per_peer)
            if not full:
                self._open[peer] = self._open.get(peer, 0) + 1
        if full:
            self.shutdown_request(request)
        else:
            super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._count_lock:
                self._open[client_address[0]] -= 1
                if not self._open[client_address[0]]:
                    del self._open[client_address[0]]


class Server(Bounded, socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    block_on_close = False
    # On Windows SO_REUSEADDR lets two processes share a port, so leave it off.
    allow_reuse_address = os.name != "nt"
    request_queue_size = 64

    def __init__(self, address, dispatch, key=None, log=print):
        self.dispatch, self.key, self.log = dispatch, key, log
        self.rejected = {}  # (peer, reason) -> when it was last logged
        self._open, self._count_lock = {}, threading.Lock()
        super().__init__(address, _Handler)

    def reject(self, peer, reason):
        """Log a bad frame, but not on every heartbeat of a misconfigured drone."""
        now = time.monotonic()
        if now - self.rejected.get((peer, reason), -60) >= 30:
            self.rejected[peer, reason] = now
            self.log(f"rejected frame from {peer}: {reason}")

    def start(self):
        threading.Thread(target=self.serve_forever, args=(0.1,), daemon=True).start()
        return self

    def stop(self):
        self.shutdown()
        self.server_close()


def load_json(path, default):
    """Load JSON. A damaged file is set aside, never silently overwritten."""
    if not path or not os.path.exists(path) or os.path.getsize(path) == 0:
        return default
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, type(default)):
            raise ValueError("unexpected JSON type")
        return data
    except ValueError:
        backup = f"{path}.corrupt-{int(time.time())}"
        os.replace(path, backup)
        print(f"[WARNING] {path} was damaged; moved to {backup}")
        return default


def save_json(path, data):
    """Atomic write: a crash leaves either the old file or the new one."""
    if not path:
        return
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    temp = f"{path}.tmp"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    for attempt in range(10):
        try:
            os.replace(temp, path)
            return
        except PermissionError:  # Windows: antivirus or indexer holding the file
            if attempt == 9:
                raise
            time.sleep(0.05)


def lan_ip():
    """This machine's LAN address. No packet is actually sent."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:  # a network with no gateway, likely in a disaster
        try:
            addresses = socket.gethostbyname_ex(socket.gethostname())[2]
        except OSError:
            addresses = []
        return next((a for a in addresses if not a.startswith("127.")), "127.0.0.1")


def parse_address(text, default_port):
    """'host' or 'host:port' -> (host, port)."""
    host, _, port = text.strip().rpartition(":")
    if not host:
        host, port = port, ""
    if not host:
        raise ValueError("empty address")
    return host, int(port) if port else default_port


def log(tag, text):
    # Text from other machines ends up here, so strip terminal escapes and newlines.
    line = f"[{datetime.now():%H:%M:%S}] [{clean(tag, 40)}] {clean(text, 2000)}"
    try:
        print(line + "\n", end="", flush=True)  # one write, so threads cannot interleave
    except UnicodeEncodeError:  # legacy Windows console code page
        print(line.encode("ascii", "replace").decode(), flush=True)
