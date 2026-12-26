"""Drone relay node: store-and-forward with distance-vector routing.

Routing: path vector, a form of distance vector. Every heartbeat each node asks
its neighbours for their route to the base station, listed node by node, and
uses the shortest. A route that already passes through us is ignored. Plain hop
counts cannot see loops of three or more drones and "count to infinity" when the
base is lost; the list of nodes can.

Delivery: a message is removed from this node only after the next hop confirms
it has taken custody. Until then it is kept (and saved to disk) and retried.
Duplicates can happen when a confirmation is lost; the base station drops them.

If a drone is destroyed while holding a message, the victim's phone or
sender_client still has it and sends it again (end-to-end retransmission).
"""

import socket
import threading
import time
import uuid

from . import protocol
from .protocol import MAX_PATH, PRIORITIES, UNREACHABLE, ProtocolError

MAX_QUEUE = 500
MAX_PER_SOURCE = 20     # waiting messages from one phone on this drone's SOS page
MAX_DELIVERED = 10_000


def _unknown(name=None, error=None):
    return {"name": name, "cost": UNREACHABLE, "ids": [], "error": error}


class Node:
    def __init__(self, name, neighbors, host="0.0.0.0", port=5001, key=None,
                 queue_file=None, heartbeat=1.0, delay=0.0, timeout=3.0, quiet=False):
        self.name = name
        self.id = uuid.uuid4().hex  # tells apart two drones given the same name
        self.key, self.queue_file, self.quiet = key, queue_file, quiet
        self.heartbeat, self.delay, self.timeout = heartbeat, delay, timeout
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.stopped = threading.Event()
        self.set_neighbors(neighbors)
        self.warned = set()
        self.queue = {}      # fingerprint -> {"msg", "path", "since", "source"}
        self.delivered = {}  # fingerprints the base station has confirmed, oldest first
        for item in protocol.load_json(queue_file, []):
            self.queue[protocol.fingerprint(item["msg"])] = item
        self.server = protocol.Server((host, port), self.dispatch, key, self.log)
        self.port = self.server.server_address[1]

    def set_neighbors(self, neighbors):
        """Replace the neighbour list. Only valid before start()."""
        self.neighbors = [tuple(n) for n in neighbors]
        self.table = {n: _unknown() for n in self.neighbors}

    def log(self, text):
        if not self.quiet:
            protocol.log(self.name, text)

    def start(self):
        self.server.start()
        for neighbor in self.neighbors:
            threading.Thread(target=self._heartbeat_loop, args=(neighbor,), daemon=True).start()
        threading.Thread(target=self._forward_loop, daemon=True).start()
        return self

    def stop(self):
        self.stopped.set()
        self.wake.set()
        self.server.stop()

    # -- routing -----------------------------------------------------------

    def route(self):
        """(cost, neighbour address, neighbour name) of the best path to base."""
        best = (UNREACHABLE, None, None)
        with self.lock:
            for address in self.neighbors:
                entry = self.table[address]
                if self.id in entry["ids"]:  # that route comes back through us
                    continue
                cost = min(entry["cost"] + 1, UNREACHABLE)
                if cost < best[0]:
                    best = (cost, address, entry["name"])
        return best

    def _route_ids(self):
        """Ids of every node on our route, ourselves included. Empty if none."""
        with self.lock:
            _, address, _ = self.route()
            return [] if address is None else [self.id] + self.table[address]["ids"]

    def _set_neighbor(self, address, name=None, cost=UNREACHABLE, ids=(), error=None):
        with self.lock:
            before = self.route()
            previous = self.table[address]
            name = name or previous["name"]
            self.table[address] = {"name": name, "cost": cost, "ids": list(ids),
                                   "error": error}
            after = self.route()
        # Say why a neighbour cannot be used, once each time the reason changes.
        where = "%s:%s" % address
        if error and error != previous["error"]:
            self.log(f"cannot use neighbour {where}: {error}")
        elif not error and (previous["error"] or previous["name"] is None) and name:
            self.log(f"neighbour {where} is up ({name})")
        if (before[0], before[1]) != (after[0], after[1]):
            if after[1] is None:
                self.log("no route to base station; holding messages")
            else:
                self.log(f"route: via {after[2]} ({after[0]} hop{'s' if after[0] > 1 else ''})")
            self.wake.set()

    def _probe(self, address):
        try:
            reply = protocol.request(address, {"type": "hello"}, self.key, self.timeout)
            if not reply.get("ok"):
                raise ProtocolError(reply.get("error", "refused"))
            name = protocol.clean(reply["name"], 40)
            cost = max(0, min(int(reply["cost"]), UNREACHABLE))
            ids = [str(i) for i in reply.get("ids", [])][:UNREACHABLE]
            if reply.get("id") == self.id:
                self._set_neighbor(address, name, error="that address is this drone itself")
                return
            if name == self.name and address not in self.warned:
                self.warned.add(address)
                self.log(f"WARNING: another drone is also called {name}; "
                         "give each drone its own --name")
            self._set_neighbor(address, name, cost, ids)
        except ConnectionRefusedError:
            self._set_neighbor(address, error="nothing is listening there "
                                              "(is it running, and is the port right?)")
        except socket.timeout:
            self._set_neighbor(address, error="no answer (check the IP address, "
                                              "Wi-Fi and firewall)")
        except (OSError, ProtocolError) as error:
            self._set_neighbor(address, error=str(error))
        except (KeyError, ValueError, TypeError, OverflowError):
            self._set_neighbor(address, error="it sent a reply that makes no sense")

    def _heartbeat_loop(self, address):
        while not self.stopped.is_set():
            self._probe(address)
            self.stopped.wait(self.heartbeat)

    # -- receiving ---------------------------------------------------------

    def submit(self, message, path=(), source=None):
        """Take custody of a message. Returns the reply to give the sender."""
        message = protocol.validate(message)
        message_id, key = message["message_id"], protocol.fingerprint(message)
        path = protocol.clean_path(path)
        with self.lock:
            if key in self.delivered:
                return {"ok": True, "status": "delivered"}
            if key in self.queue:
                # If we both hold it and route through each other, saying "got it"
                # both ways would make both of us delete it. Refuse instead.
                if path and path[-1] == self.route()[2]:
                    return {"ok": False, "error": "already holding it, routing via you"}
                return {"ok": True, "status": "queued"}
            # HIGH gets twice the room. A refused sender keeps its copy and retries.
            if len(self.queue) >= MAX_QUEUE * (2 if message["priority"] == "HIGH" else 1):
                return {"ok": False, "error": "node queue is full"}
            if source and self._waiting(source) >= MAX_PER_SOURCE:
                return {"ok": False, "error": "too many of your messages are still waiting"}
            self.queue[key] = {"msg": message, "path": path, "since": time.time(),
                               "source": source}
            try:
                self._save()
            except OSError as error:
                del self.queue[key]
                return {"ok": False, "error": f"cannot store message: {error}"}
        self.log(f"queued {message['priority']} {message_id[:8]} from {message['sender_name']}")
        self.wake.set()
        return {"ok": True, "status": "queued"}

    def _waiting(self, source):
        return sum(item.get("source") == source for item in self.queue.values())

    def status(self, key, hops=0):
        """Ask toward the base station what happened to a message."""
        with self.lock:
            if key in self.queue:
                return {"ok": True, "status": "in_transit", "held_by": self.name}
        _, address, _ = self.route()
        # The hop limit stops a query circling while routes are settling.
        if address is None or hops >= UNREACHABLE:
            return {"ok": False, "error": "no route to base station"}
        try:
            return protocol.request(address, {"type": "status", "key": key, "hops": hops + 1},
                                    self.key, self.timeout)
        except (OSError, ProtocolError):
            return {"ok": False, "error": "base station not reachable right now"}

    def dispatch(self, frame, peer):
        kind = frame.get("type")
        if kind == "hello":
            with self.lock:
                cost = self.route()[0]
                return {"ok": True, "name": self.name, "id": self.id, "cost": cost,
                        "ids": self._route_ids()}
        if kind == "msg":
            return self.submit(frame.get("msg"), frame.get("path"))
        if kind == "status":
            hops = frame.get("hops", 0)
            valid = isinstance(hops, int) and 0 <= hops < UNREACHABLE
            return self.status(str(frame.get("key"))[:64], hops if valid else UNREACHABLE)
        raise ProtocolError("unknown request type")

    # -- forwarding --------------------------------------------------------

    def _save(self):
        protocol.save_json(self.queue_file, list(self.queue.values()))

    def ordered(self):
        """Queue in sending order: urgency, then sources take turns, then age."""
        with self.lock:
            turns, ranked = {}, []
            for item in sorted(self.queue.values(), key=lambda i: i["since"]):
                priority = PRIORITIES[item["msg"]["priority"]]
                source = item.get("source")
                turn = turns[priority, source] = turns.get((priority, source), -1) + 1
                ranked.append(((priority, turn if source else 0, item["since"]), item))
            return [item for _, item in sorted(ranked, key=lambda pair: pair[0])]

    def _next_item(self):
        return next(iter(self.ordered()), None)

    def _forward_one(self):
        """Try to hand the most urgent message to the next hop."""
        item = self._next_item()
        _, address, name = self.route()
        if item is None or address is None:
            return False
        if self.delay and self.stopped.wait(self.delay):
            return False
        # A HIGH message may have arrived during the delay, or the route moved.
        item = self._next_item()
        _, address, name = self.route()
        if address is None:
            return False
        frame = {"type": "msg", "msg": item["msg"], "path": item["path"] + [self.name]}
        try:
            reply = protocol.request(address, frame, self.key, self.timeout)
        except (OSError, ProtocolError) as error:
            self.log(f"{name} unreachable ({error}); re-routing")
            self._set_neighbor(address)
            return True
        if not reply.get("ok"):
            self.log(f"{name} refused: {reply.get('error')}; will retry")
            return False
        if self.stopped.is_set():  # a restarted drone may own the queue file now
            return False
        message_id, key = item["msg"]["message_id"], protocol.fingerprint(item["msg"])
        with self.lock:
            self.queue.pop(key, None)
            if reply.get("status") == "delivered":
                self.delivered[key] = True
                while len(self.delivered) > MAX_DELIVERED:
                    del self.delivered[next(iter(self.delivered))]
            try:
                self._save()
            except OSError as error:
                self.log(f"could not update queue file: {error}")
        self.log(f"forwarded {message_id[:8]} to {name}")
        return True

    def _forward_loop(self):
        while not self.stopped.is_set():
            try:
                progressed = self._forward_one()
            except Exception as error:  # the relay must keep running
                self.log(f"forwarding error: {error!r}")
                progressed = False
            if not progressed:
                self.wake.wait(self.heartbeat)
                self.wake.clear()

    def snapshot(self):
        cost, _, via = self.route()
        with self.lock:
            return {"name": self.name, "cost": cost, "via": via, "queued": len(self.queue)}
