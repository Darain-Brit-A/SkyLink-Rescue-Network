"""One test for each finding of the security audit."""

import json
import socket
import threading
import time
import unittest
from unittest import mock

from test_skylink import Case, message

from skylink import protocol, web
from skylink.node import Node
from skylink.protocol import ProtocolError


def relay(target=None):
    """A man in the middle: passes one line to `target`, or echoes it back."""
    server = socket.create_server(("127.0.0.1", 0))

    def serve():
        connection, _ = server.accept()
        with connection:
            line = protocol.read_line(connection, 3) + b"\n"
            if target:
                with socket.create_connection(target) as onward:
                    onward.sendall(line)
                    line = protocol.read_line(onward, 3) + b"\n"
            connection.sendall(line)

    threading.Thread(target=serve, daemon=True).start()
    return server


class ForgedConfirmations(Case):
    def test_own_signed_request_echoed_back_is_not_a_reply(self):
        echo = relay()
        self.addCleanup(echo.close)
        with self.assertRaises(ProtocolError):
            protocol.request(echo.getsockname(), {"type": "status", "key": "x"}, "k")

    def test_signed_request_relayed_to_another_machine_is_refused(self):
        base = self.base(key="k")
        middle = relay(("127.0.0.1", base.port))
        self.addCleanup(middle.close)
        reply = protocol.request(middle.getsockname(), {"type": "msg", "msg": message()}, "k")
        self.assertFalse(reply["ok"])
        self.assertEqual(base.inbox(), [])


class CopiedIds(Case):
    def pair(self):
        real = message("trapped on floor 3")
        fake = dict(real, message_text="all fine here")
        return real, fake

    def test_base_keeps_both_and_reports_each_separately(self):
        base = self.base()
        real, fake = self.pair()
        base.submit(fake)
        self.assertEqual(base.status(protocol.fingerprint(real))["status"], "unknown")
        base.submit(real)
        self.assertEqual({m["message_text"] for m in base.inbox()},
                         {"trapped on floor 3", "all fine here"})

    def test_drone_queue_keeps_both(self):
        drone = self.node("D1", [self.free_port()])
        for sos in self.pair():
            drone.submit(sos)
        self.assertEqual(len(drone.queue), 2)

    def test_delivered_copy_does_not_swallow_the_real_one(self):
        base = self.base()
        drone = self.node("D1", [base.port])
        real, fake = self.pair()
        drone.submit(fake)
        self.wait(lambda: not drone.queue, "forwarding")
        drone.submit(real)
        self.wait(lambda: len(base.inbox()) == 2, "the real message")

    def test_fingerprint_is_stable_when_cleaned_twice(self):
        sos = message("a" * 999 + " tail")
        self.assertEqual(protocol.fingerprint(protocol.validate(sos)), protocol.fingerprint(sos))


class Flooding(Case):
    def serve(self, server):
        server.start()
        self.addCleanup(server.stop)
        return server

    def test_one_source_cannot_fill_the_queue_or_jump_it(self):
        drone = self.node("D1", [self.free_port()])
        results = [drone.submit(message(f"spam {i}"), source="10.0.0.9")["ok"] for i in range(30)]
        self.assertEqual(results.count(True), 20)
        drone.submit(message("real"), source="10.0.0.2")
        order = [i["msg"]["message_text"] for i in drone.ordered()]
        self.assertLessEqual(order.index("real"), 1)

    def test_web_server_caps_connections_per_device(self):
        portal = self.serve(web.portal(self.node("D1", [self.free_port()]), "127.0.0.1", 0))
        held = [socket.create_connection(("127.0.0.1", portal.port)) for _ in range(12)]
        try:
            time.sleep(0.5)
            closed = 0
            for sock in held:
                sock.settimeout(0.05)
                try:
                    closed += sock.recv(1) == b""
                except socket.timeout:
                    pass
                except OSError:
                    closed += 1
            self.assertEqual(closed, 4)
        finally:
            for sock in held:
                sock.close()

    def test_slow_request_is_cut_off(self):
        with mock.patch.object(web, "DEADLINE", 0.3):
            portal = self.serve(web.portal(self.node("D1", [self.free_port()]), "127.0.0.1", 0))
            with socket.create_connection(("127.0.0.1", portal.port)) as sock:
                sock.sendall(b"GET / HTT")
                sock.settimeout(3)
                self.assertEqual(sock.recv(1), b"")

    def test_status_lookups_are_limited(self):
        portal = web.portal(self.node("D1", [self.free_port()]), "127.0.0.1", 0)
        self.addCleanup(portal.server_close)
        codes = [portal.routes["GET", "/api/status"]({"key": "x"}, "p")[0] for _ in range(70)]
        self.assertEqual((codes[0], codes[-1]), (200, 429))

    def test_immediate_retry_is_not_queued_again(self):
        drone = mock.Mock()
        drone.submit.return_value = {"ok": True, "status": "queued"}
        portal = web.portal(drone, "127.0.0.1", 0)
        self.addCleanup(portal.server_close)
        sos = message()
        for _ in range(5):
            portal.routes["POST", "/api/sos"](dict(sos), "p")
        self.assertEqual(drone.submit.call_count, 1)

    def test_dashboard_does_not_resend_an_unchanged_inbox(self):
        base = self.base()
        board = web.dashboard(base, port=0)
        self.addCleanup(board.server_close)
        state = board.routes["GET", "/api/state"]
        base.submit(message())
        first = state({}, "p")[1]
        self.assertNotIn("messages", state({"v": str(first["version"])}, "p")[1])
        base.submit(message())
        self.assertIn("messages", state({"v": str(first["version"])}, "p")[1])


class BadPeers(Case):
    def test_absurd_costs_do_not_kill_the_heartbeat(self):
        costs = iter([float("inf"), -5, 1])
        peer = protocol.Server(("127.0.0.1", 0), lambda f, p:
                               {"ok": True, "name": "X", "cost": next(costs, 1)},
                               log=lambda t: None).start()
        self.addCleanup(peer.stop)
        drone = self.node("D1", [peer.server_address[1]])
        self.wait(lambda: drone.route()[0] == 2, "recovery to a sane route")

    def test_negative_hops_are_refused(self):
        base = self.base()
        drone = self.node("D1", [base.port])
        self.routed(drone)
        self.assertFalse(drone.dispatch({"type": "status", "key": "x", "hops": -10**9}, "p")["ok"])

    def test_terminal_escapes_never_reach_the_console(self):
        with mock.patch("builtins.print") as printed:
            protocol.log("BASE", "route: D1\x1b[2J\r\nfaked line")
        out = printed.call_args[0][0]
        self.assertNotIn("\x1b", out)
        self.assertEqual(out.count("\n"), 1)

    def test_delivered_memory_is_bounded(self):
        base = self.base()
        with mock.patch("skylink.node.MAX_DELIVERED", 3):
            drone = self.node("D1", [base.port])
            for i in range(6):
                drone.submit(message(f"m{i}"))
            self.wait(lambda: not drone.queue, "delivery")
            self.assertEqual(len(drone.delivered), 3)


if __name__ == "__main__":
    unittest.main()
