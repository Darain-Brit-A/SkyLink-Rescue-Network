"""End-to-end tests over real localhost sockets:  python -m unittest discover -s tests"""

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sender_client  # noqa: E402
from demo import Mesh  # noqa: E402
from skylink import protocol, web  # noqa: E402
from skylink.base import BaseStation  # noqa: E402
from skylink.node import Node  # noqa: E402
from skylink.protocol import ProtocolError  # noqa: E402


def message(text="help", priority="HIGH", **extra):
    return protocol.make_message("Asha", "Block A", text, priority, **extra)


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.folder = folder.name

    def path(self, name):
        return os.path.join(self.folder, name)

    def wait(self, condition, what, seconds=10):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if condition():
                return
            time.sleep(0.02)
        self.fail(f"timed out waiting for {what}")

    def base(self, port=0, **options):
        options.setdefault("messages_file", self.path("messages.json"))
        station = BaseStation("127.0.0.1", port, quiet=True, **options).start()
        self.addCleanup(self.quietly_stop, station)
        return station

    def node(self, name, neighbors, port=0, **options):
        drone = Node(name, [("127.0.0.1", p) for p in neighbors], "127.0.0.1", port,
                     heartbeat=0.05, timeout=0.5, quiet=True, **options).start()
        self.addCleanup(self.quietly_stop, drone)
        return drone

    def quietly_stop(self, thing):
        if thing.server.fileno() != -1:
            thing.stop()

    def routed(self, drone):
        self.wait(lambda: drone.route()[1] is not None, f"{drone.name} to find a route")

    def free_port(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]


class ProtocolTests(Case):
    def test_validation_cleans_and_rejects(self):
        cleaned = message("line one\nline \x1b[31mtwo")
        self.assertEqual(cleaned["message_text"], "line one line [31mtwo")
        for bad in ({}, dict(message(), priority="URGENT"), dict(message(), message_id="x"),
                    dict(message(), sender_name=" ")):
            with self.assertRaises(ProtocolError):
                protocol.validate(bad)

    def test_large_message_split_across_packets_arrives_whole(self):
        base = self.base()
        big = message("\u0928" * 1000)  # about 6 KB once JSON-escaped
        data = protocol.encode({"type": "msg", "msg": big})
        with socket.create_connection(("127.0.0.1", base.port)) as sock:
            sock.sendall(data[:100])
            time.sleep(0.05)
            sock.sendall(data[100:])
            reply = protocol.decode(protocol.read_line(sock, 3))
        self.assertTrue(reply["ok"])
        self.assertEqual(base.inbox()[0]["message_text"], big["message_text"])

    def test_signed_network_rejects_unsigned_and_wrong_key(self):
        base = self.base(key="secret")
        address = ("127.0.0.1", base.port)
        for key in (None, "wrong"):
            try:
                reply = protocol.request(address, {"type": "msg", "msg": message()}, key)
                self.assertFalse(reply["ok"])
            except ProtocolError:
                pass  # the refusal is signed with a key this caller does not have
        self.assertEqual(base.inbox(), [])
        self.assertTrue(protocol.request(address, {"type": "msg", "msg": message()}, "secret")["ok"])

    def test_garbage_does_not_stop_the_server(self):
        base = self.base()
        for junk in (b"nonsense\n", b"[1]\n", b"[" * 20000 + b"\n", b"x" * 40000):
            with socket.create_connection(("127.0.0.1", base.port)) as sock:
                try:
                    sock.sendall(junk)
                    sock.settimeout(3)
                    sock.recv(100)
                except OSError:
                    pass
        self.assertEqual(protocol.request(("127.0.0.1", base.port), {"type": "hello"})["cost"], 0)


class MeshTests(Case):
    def test_multi_hop_delivery_and_status_from_the_far_end(self):
        base = self.base()
        d2 = self.node("D2", [base.port])
        d1 = self.node("D1", [d2.port])
        self.wait(lambda: d1.route()[0] == 2, "two-hop route")
        sos = message()
        d1.submit(sos)
        self.wait(lambda: base.inbox(), "delivery")
        self.assertEqual(base.inbox()[0]["path"], ["D1", "D2"])
        self.assertEqual(d1.status(protocol.fingerprint(sos))["status"], "received")
        base.set_status(protocol.fingerprint(sos), "dispatched")
        self.assertEqual(d1.status(protocol.fingerprint(sos))["status"], "dispatched")

    def test_reroutes_when_a_drone_dies(self):
        base = self.base()
        left, right = self.node("L", [base.port]), self.node("R", [base.port])
        entry = self.node("IN", [left.port, right.port])
        self.wait(lambda: entry.route()[2] == "L", "route via L")
        left.stop()
        entry.submit(message())
        self.wait(lambda: base.inbox(), "delivery around the dead drone")
        self.assertEqual(base.inbox()[0]["path"], ["IN", "R"])

    def test_holds_while_cut_off_then_sends_most_urgent_first(self):
        port = self.free_port()
        drone = self.node("D1", [port])
        for priority in ("LOW", "MEDIUM", "HIGH"):
            self.assertEqual(drone.submit(message(priority=priority))["status"], "queued")
        order = []
        base = self.base(port, on_message=lambda m: order.append(m["priority"]))
        self.wait(lambda: len(order) == 3, "all three")
        self.assertEqual(order, ["HIGH", "MEDIUM", "LOW"])
        self.assertEqual(len(base.inbox()), 3)

    def test_undelivered_messages_survive_a_drone_restart(self):
        port = self.free_port()
        queue_file = self.path("queue.json")
        first = self.node("D1", [port], queue_file=queue_file)
        first.submit(message())
        first.stop()
        base = self.base(port)
        self.node("D1", [port], queue_file=queue_file)
        self.wait(lambda: base.inbox(), "restored message")
        self.wait(lambda: protocol.load_json(queue_file, []) == [], "queue file to empty")

    def test_duplicates_are_recorded_once(self):
        base = self.base()
        drone = self.node("D1", [base.port])
        sos = message()
        drone.submit(sos)
        self.wait(lambda: not drone.queue, "forwarding")
        self.assertEqual(drone.submit(sos)["status"], "delivered")
        self.assertEqual(base.submit(sos)["status"], "delivered")
        self.assertEqual(len(base.inbox()), 1)

    def test_two_drones_without_a_base_do_not_claim_a_route(self):
        a_port, b_port = self.free_port(), self.free_port()
        a = self.node("A", [b_port], port=a_port)
        b = self.node("B", [a_port], port=b_port)
        time.sleep(0.6)
        self.assertEqual((a.route()[1], b.route()[1]), (None, None))
        a.submit(message())
        time.sleep(0.2)
        self.assertEqual(len(a.queue), 1, "a message must never be dropped")

    def test_losing_the_base_does_not_count_to_infinity(self):
        base = self.base()
        a_port, b_port, c_port = (self.free_port() for _ in range(3))
        a = self.node("A", [b_port, c_port], port=a_port)
        b = self.node("B", [a_port, c_port], port=b_port)
        c = self.node("C", [base.port, a_port, b_port], port=c_port)
        self.wait(lambda: (a.route()[0], b.route()[0], c.route()[0]) == (2, 2, 1), "routes")
        seen = []
        for drone in (a, b, c):
            original = drone._set_neighbor

            def spy(*args, _drone=drone, _original=original, **kwargs):
                _original(*args, **kwargs)
                seen.append(_drone.route()[0])

            drone._set_neighbor = spy
        base.stop()
        none = protocol.UNREACHABLE
        self.wait(lambda: all(d.route()[0] == none for d in (a, b, c)), "routes to be withdrawn")
        time.sleep(0.5)
        # A loop-free route can visit each of the three drones once at most.
        self.assertLessEqual(max(cost for cost in seen if cost < none), 3)

    def test_drones_with_the_same_name_still_route(self):
        base = self.base()
        last = self.node("D1", [base.port])
        middle = self.node("D2", [last.port])
        first = self.node("D1", [middle.port])
        self.wait(lambda: first.route()[0] == 3, "three hops past a namesake")

    def test_drone_says_why_a_neighbour_is_unusable(self):
        base = self.base(key="right")
        lines = []
        drone = Node("D1", [("127.0.0.1", base.port)], "127.0.0.1", 0, key="wrong",
                     timeout=0.5, quiet=True)
        self.addCleanup(drone.server.server_close)
        drone.log = lines.append
        drone._probe(drone.neighbors[0])
        drone._probe(drone.neighbors[0])
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("cannot use neighbour", lines[0])
        self.assertIn("signature", lines[0])

    def test_two_holders_cannot_both_delete_a_message(self):
        # Never started, so the routing table stays exactly as set here.
        drone = Node("A", [("127.0.0.1", 1)], "127.0.0.1", 0, quiet=True)
        self.addCleanup(drone.server.server_close)
        drone._set_neighbor(drone.neighbors[0], "B", 1)
        sos = message()
        drone.submit(sos)
        self.assertFalse(drone.submit(sos, ["B"])["ok"])
        self.assertTrue(drone.submit(sos, ["C"])["ok"])

    def test_demo_mesh_survives_losing_a_drone(self):
        mesh = Mesh(self.folder, heartbeat=0.05, delay=0, portal_port=0, quiet=True)
        self.addCleanup(mesh.stop)
        entry = mesh.nodes["D1"]
        self.routed(entry)
        mesh.set_power("D4", False)
        mesh.test_sos("HIGH")
        self.wait(lambda: mesh.base.inbox(), "delivery without D4")
        self.assertNotIn("D4", mesh.base.inbox()[0]["path"])
        mesh.set_power("D4", True)
        self.routed(mesh.nodes["D4"])


class StorageTests(Case):
    def test_messages_and_status_survive_a_restart(self):
        base = self.base()
        sos = message()
        base.submit(sos)
        base.set_status(protocol.fingerprint(sos), "dispatched")
        base.stop()
        self.assertEqual(self.base().inbox()[0]["status"], "dispatched")

    def test_damaged_log_is_kept_aside(self):
        with open(self.path("messages.json"), "w") as f:
            f.write("{broken")
        self.assertEqual(self.base().inbox(), [])
        self.assertTrue(any("corrupt" in name for name in os.listdir(self.folder)))

    def test_message_is_not_confirmed_if_it_cannot_be_saved(self):
        base = self.base()
        os.mkdir(self.path("blocker"))  # saving over a folder fails on every system
        base.messages_file = self.path("blocker")
        self.assertFalse(base.submit(message())["ok"])
        self.assertEqual(base.inbox(), [])


class RegressionTests(Case):
    def test_a_replayed_reply_cannot_make_a_drone_drop_a_message(self):
        stale = protocol.encode({"ok": True, "status": "delivered"}, "k")
        fake = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(fake.close)

        def replay():
            connection, _ = fake.accept()
            with connection:
                protocol.read_line(connection, 3)
                connection.sendall(stale)

        threading.Thread(target=replay, daemon=True).start()
        with self.assertRaises(ProtocolError):
            protocol.request(fake.getsockname(), {"type": "msg", "msg": message()}, "k")

    def test_invisible_joiners_survive_cleaning(self):
        text = "\u0d05\u0d35\u0d28\u0d4d\u200d \U0001F468\u200d\U0001F469"
        self.assertEqual(message(text)["message_text"], text)

    def test_address_without_an_internet_route(self):
        offline = mock.patch("socket.socket.connect", side_effect=OSError)
        names = mock.patch("socket.gethostbyname_ex",
                           return_value=("pc", [], ["127.0.0.1", "192.168.4.2"]))
        with offline, names:
            self.assertEqual(protocol.lan_ip(), "192.168.4.2")

    def test_refused_message_is_kept(self):
        full = protocol.Server(("127.0.0.1", 0), lambda frame, peer:
                               {"ok": True, "name": "X", "cost": 1} if frame["type"] == "hello"
                               else {"ok": False, "error": "node queue is full"},
                               log=lambda text: None).start()
        self.addCleanup(full.stop)
        drone = self.node("D1", [full.server_address[1]])
        self.routed(drone)
        drone.submit(message())
        time.sleep(0.3)
        self.assertEqual(len(drone.queue), 1)

    def test_resending_does_not_undo_a_dispatch(self):
        base = self.base()
        sos = message()
        base.submit(sos)
        base.set_status(protocol.fingerprint(sos), "dispatched")
        base.submit(sos)
        self.assertEqual(base.status(protocol.fingerprint(sos))["status"], "dispatched")

    def test_oversized_frame_is_refused(self):
        left, right = socket.socketpair()
        with left, right:
            threading.Thread(target=left.sendall, args=(b"x" * 40000,), daemon=True).start()
            with self.assertRaisesRegex(ProtocolError, "too large"):
                protocol.read_line(right, 3)

    def test_full_queue_still_takes_high_but_not_without_limit(self):
        drone = self.node("D1", [self.free_port()])
        with mock.patch("skylink.node.MAX_QUEUE", 2):
            results = [drone.submit(message(priority=p))["ok"]
                       for p in ("LOW", "LOW", "LOW", "HIGH", "HIGH", "HIGH")]
        self.assertEqual(results, [True, True, False, True, True, False])

    def test_status_query_stops_after_too_many_hops(self):
        base = self.base()
        drone = self.node("D1", [base.port])
        self.routed(drone)
        sos = message()
        self.assertTrue(drone.status(protocol.fingerprint(sos))["ok"])
        self.assertFalse(drone.status(protocol.fingerprint(sos), protocol.UNREACHABLE)["ok"])


class SenderTests(Case):
    def test_falls_back_to_the_next_drone(self):
        base = self.base()
        drone = self.node("D2", [base.port])
        nodes = [("127.0.0.1", self.free_port()), ("127.0.0.1", drone.port)]
        sos = message()
        ok, used, _ = sender_client.send(sos, nodes, pause=0)
        self.assertTrue(ok)
        self.assertEqual(used, nodes[1])
        self.wait(lambda: base.inbox(), "delivery")
        self.assertEqual(sender_client.check(sos, used, nodes)[1], "RECEIVED by the rescue team")

    def test_resends_when_the_drone_holding_the_message_is_destroyed(self):
        base = self.base()
        slow = self.node("SLOW", [base.port], delay=60)  # keeps whatever it accepts
        spare = self.node("SPARE", [base.port])
        entry = self.node("IN", [slow.port, spare.port])
        self.wait(lambda: entry.route()[2] == "SLOW", "route via SLOW")
        nodes = [("127.0.0.1", entry.port)]
        sos = message()
        self.assertTrue(sender_client.send(sos, nodes)[0])
        self.wait(lambda: slow.queue, "the doomed drone to take the message")
        slow.stop()
        self.wait(lambda: entry.route()[2] == "SPARE", "route via SPARE")
        self.assertEqual(base.inbox(), [])
        self.assertIn("SENT AGAIN", sender_client.check(sos, nodes[0], nodes)[1])
        self.wait(lambda: base.inbox(), "the resent copy")


class WebTests(Case):
    def serve(self, server):
        server.start()
        self.addCleanup(server.stop)
        return f"http://127.0.0.1:{server.port}"

    def call(self, url, body=None, headers=None):
        request = urllib.request.Request(
            url, data=json.dumps(body).encode() if body else None,
            headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=5) as reply:
                raw = reply.read()
                return reply.status, json.loads(raw) if raw.startswith(b"{") else raw
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def test_sos_page_to_dashboard_and_back(self):
        base = self.base()
        drone = self.node("D1", [base.port])
        portal = self.serve(web.portal(drone, "127.0.0.1", 0))
        board = self.serve(web.dashboard(base, port=0))
        self.assertIn(b"Send SOS", self.call(portal + "/")[1])
        self.assertIn(b"Rescue Control", self.call(board + "/")[1])
        code, sent = self.call(portal + "/api/sos", {
            "sender_name": "Ravi", "location": "Gym", "message_text": "water", "priority": "LOW"})
        self.assertEqual(code, 200)
        self.wait(lambda: self.call(board + "/api/state")[1]["messages"], "message on dashboard")
        self.call(board + "/api/status", {"key": sent["key"], "status": "dispatched"})
        reply = self.call(f"{portal}/api/status?key={sent['key']}")[1]
        self.assertEqual(reply["status"], "dispatched")

    def test_rejects_hostile_requests(self):
        base = self.base()
        board = self.serve(web.dashboard(base, port=0))
        self.assertEqual(self.call(board + "/api/state", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.call(board + "/api/status", {"id": "x"},
                                   {"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.call(board + "/api/status", {"id": "x", "status": "resolved"})[0], 400)
        self.assertEqual(self.call(board + "/api/nothing")[0], 404)
        self.assertEqual(self.call(board + "/api/node", {"name": "D1", "on": False})[0], 404)

    def test_sos_page_limits_floods_but_not_typos(self):
        drone = self.node("D1", [self.free_port()])
        portal = self.serve(web.portal(drone, "127.0.0.1", 0, limit=2))
        good = {"sender_name": "A", "location": "B", "message_text": "C"}
        self.assertEqual(self.call(portal + "/api/sos", {"sender_name": "A"})[0], 400)
        codes = [self.call(portal + "/api/sos", good)[0] for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])

    def test_retries_do_not_use_up_the_limit(self):
        drone = self.node("D1", [self.free_port()])
        portal = self.serve(web.portal(drone, "127.0.0.1", 0, limit=2))
        sos = {"sender_name": "A", "location": "B", "message_text": "C",
               "priority": "LOW", "message_id": message()["message_id"]}
        codes = [self.call(portal + "/api/sos", sos)[0] for _ in range(5)]
        with mock.patch("skylink.node.MAX_QUEUE", 1):
            refused = dict(sos, message_id=message()["message_id"])
            codes += [self.call(portal + "/api/sos", refused)[0] for _ in range(5)]
        codes.append(self.call(portal + "/api/sos", dict(refused, priority="HIGH"))[0])
        self.assertEqual(codes, [200] * 5 + [503] * 5 + [200])


if __name__ == "__main__":
    unittest.main()
