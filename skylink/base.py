"""Base station: confirms a message only after it is safely on disk."""

import threading
from datetime import datetime

from . import protocol
from .protocol import PRIORITIES, ProtocolError

STATUSES = ("received", "dispatched", "resolved")


class BaseStation:
    def __init__(self, host="0.0.0.0", port=5003, key=None,
                 messages_file="messages.json", name="BASE", on_message=None, quiet=False):
        self.name, self.messages_file, self.quiet = name, messages_file, quiet
        self.on_message = on_message
        self.lock = threading.Lock()
        self.messages = {}
        for message in protocol.load_json(messages_file, []):
            if isinstance(message, dict) and "message_id" in message:
                message.setdefault("status", "received")
                message.setdefault("path", [])
                self.messages[message["message_id"]] = message
        self.server = protocol.Server((host, port), self.dispatch, key, self.log)
        self.port = self.server.server_address[1]

    def log(self, text):
        if not self.quiet:
            protocol.log(self.name, text)

    def start(self):
        self.server.start()
        return self

    def stop(self):
        self.server.stop()

    def dispatch(self, frame, peer):
        kind = frame.get("type")
        if kind == "hello":
            return {"ok": True, "name": self.name, "cost": 0}
        if kind == "msg":
            path = frame.get("path")
            return self.submit(frame.get("msg"), path if isinstance(path, list) else [])
        if kind == "status":
            return self.status(str(frame.get("id")))
        raise ProtocolError("unknown request type")

    def submit(self, message, path=()):
        message = protocol.validate(message)
        with self.lock:
            message_id = message["message_id"]
            if message_id in self.messages:
                return {"ok": True, "status": "delivered"}
            message.update(status="received", path=[str(p)[:40] for p in path][-32:],
                           received_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            self.messages[message_id] = message
            try:
                self._save()
            except OSError as error:
                del self.messages[message_id]
                return {"ok": False, "error": f"cannot store message: {error}"}
            number = len(self.messages)
        self.log(f"#{number} {message['priority']} from {message['sender_name']} "
                 f"at {message['location']}: {message['message_text']} "
                 f"(route: {' > '.join(message['path'] + [self.name])})")
        if self.on_message:
            self.on_message(message)
        return {"ok": True, "status": "delivered"}

    def status(self, message_id):
        with self.lock:
            message = self.messages.get(message_id)
            return {"ok": True, "status": message["status"] if message else "unknown"}

    def set_status(self, message_id, status):
        if status not in STATUSES:
            raise ValueError("unknown status")
        with self.lock:
            message = self.messages[message_id]
            previous = message["status"]
            message["status"] = status
            try:
                self._save()
            except OSError:
                message["status"] = previous
                raise

    def inbox(self):
        """Copies of all messages: open before resolved, then by urgency and age."""
        with self.lock:
            messages = [dict(m) for m in self.messages.values()]
        return sorted(messages, key=lambda m: (
            m["status"] == "resolved",
            PRIORITIES.get(m.get("priority"), 2),
            m.get("received_at", m.get("timestamp", ""))))

    def _save(self):
        protocol.save_json(self.messages_file, list(self.messages.values()))
