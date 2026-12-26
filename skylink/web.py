"""The two web pages: the rescue dashboard and the victim SOS page."""

import ipaddress
import json
import socket
import threading
import time
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import protocol
from .protocol import ProtocolError

STATIC = Path(__file__).with_name("static")
MAX_BODY = 8 * 1024
DEADLINE = 15         # seconds for a whole request, however slowly it arrives
RETRY_GAP = 15        # seconds before the same SOS is handed to the drone again
STATUS_WINDOW = 10    # status lookups per window, per phone and in total
STATUS_PER_PEER, STATUS_TOTAL = 60, 200


class _Handler(BaseHTTPRequestHandler):
    timeout = 10

    def setup(self):
        super().setup()
        self.cutoff = threading.Timer(DEADLINE, self._cut)
        self.cutoff.daemon = True
        self.cutoff.start()

    def _cut(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def handle(self):
        try:
            super().handle()
        except OSError:  # cut off, or the phone went away
            self.close_connection = True

    def finish(self):
        self.cutoff.cancel()
        try:
            super().finish()
        except OSError:
            pass

    def log_message(self, *args):
        pass

    def _send(self, code, body, content_type="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; connect-src 'self'; img-src data:; "
                         "frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _host_allowed(self):
        """Only IP addresses and localhost: blocks DNS-rebinding web pages."""
        host = self.headers.get("Host", "")
        host = urlparse(f"//{host}").hostname or ""
        if host == "localhost":
            return True
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            return False

    def _handle(self, method):
        if not self._host_allowed():
            return self._send(403, {"error": "open this page by IP address"})
        url = urlparse(self.path)
        if method == "GET" and url.path == "/":
            return self._send(200, (STATIC / self.server.page).read_bytes(), "text/html")
        data = {k: v[0] for k, v in parse_qs(url.query).items()}
        if method == "POST":
            # Requiring JSON forces a preflight for cross-site requests, which we refuse.
            if self.headers.get_content_type() != "application/json":
                return self._send(415, {"error": "send application/json"})
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= MAX_BODY:
                    return self._send(413, {"error": "request too large or empty"})
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError
            except (ValueError, RecursionError):
                return self._send(400, {"error": "invalid JSON"})
        route = self.server.routes.get((method, url.path))
        if route is None:
            return self._send(404, {"error": "not found"})
        try:
            code, body = route(data, self.client_address[0])
        except (KeyError, ValueError, ProtocolError) as error:
            code, body = 400, {"error": str(error)}
        except OSError as error:
            code, body = 500, {"error": str(error)}
        self._send(code, body)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


class WebServer(protocol.Bounded, ThreadingHTTPServer):
    max_total, max_per_peer = 64, 8
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = protocol.Server.allow_reuse_address

    def __init__(self, address, page, routes):
        self.page, self.routes = page, routes
        self._open, self._count_lock = {}, threading.Lock()
        super().__init__(address, _Handler)
        self.port = self.server_address[1]

    def start(self):
        threading.Thread(target=self.serve_forever, args=(0.1,), daemon=True).start()
        return self

    def stop(self):
        self.shutdown()
        self.server_close()


def dashboard(base, host="127.0.0.1", port=8000, mesh=None):
    """Rescue dashboard. `mesh` (demo only) adds the drone map and controls."""

    def state(data, peer):
        version = base.version  # read first: a change during inbox() is sent next time
        reply = {"version": version, "mesh": mesh.state() if mesh else None}
        if data.get("v") != str(version):
            reply["messages"] = base.inbox()
        return 200, reply

    def set_status(data, peer):
        base.set_status(str(data["key"]), str(data["status"]))
        return 200, {"ok": True}

    routes = {("GET", "/api/state"): state, ("POST", "/api/status"): set_status}
    if mesh:
        routes[("POST", "/api/node")] = lambda d, p: (200, mesh.set_power(str(d["name"]), bool(d["on"])))
        routes[("POST", "/api/test-sos")] = lambda d, p: (200, mesh.test_sos(str(d["priority"])))
    return WebServer((host, port), "dashboard.html", routes)


def portal(node, host="0.0.0.0", port=8080, limit=10, window=60):
    """SOS page served by a drone, so a victim only needs a phone browser."""
    recent = defaultdict(dict)  # phone -> {fingerprint: [first accepted, last handed over]}
    lookups = defaultdict(int)  # phone -> status lookups in the current window
    window_start = [time.monotonic()]
    lock = threading.Lock()

    def submit_limited(peer, message):
        """Count only new messages the drone accepted, never retries or refusals."""
        now = time.monotonic()
        with lock:  # held across submit so parallel requests cannot slip past
            accepted = recent[peer]
            key = protocol.fingerprint(message)
            for old in [k for k, (first, _) in accepted.items() if now - first > window]:
                del accepted[old]
            if key not in accepted and len(accepted) >= limit:
                return None
            if key in accepted and now - accepted[key][1] < RETRY_GAP:
                return {"ok": True, "status": "queued"}
            reply = node.submit(message, source=peer)
            if reply["ok"]:
                accepted[key] = [accepted.get(key, [now])[0], now]
            return reply

    def send_sos(data, peer):
        message = protocol.make_message(
            data.get("sender_name", ""), data.get("location", ""),
            data.get("message_text", ""), data.get("priority", "HIGH"),
            data.get("message_id"))
        reply = submit_limited(peer, message)
        if reply is None:
            return 429, {"error": "too many messages; wait a minute"}
        return (200 if reply["ok"] else 503), dict(
            reply, message_id=message["message_id"], key=protocol.fingerprint(message))

    def status(data, peer):
        with lock:
            if time.monotonic() - window_start[0] > STATUS_WINDOW:
                window_start[0] = time.monotonic()
                lookups.clear()
            if lookups[peer] >= STATUS_PER_PEER or sum(lookups.values()) >= STATUS_TOTAL:
                return 429, {"error": "too many lookups; wait a moment"}
            lookups[peer] += 1
        return 200, node.status(str(data["key"])[:64])

    return WebServer((host, port), "sos.html",
                     {("POST", "/api/sos"): send_sos, ("GET", "/api/status"): status})
