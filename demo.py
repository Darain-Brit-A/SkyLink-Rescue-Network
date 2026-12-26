"""One-command demo: a five-drone mesh and the rescue dashboard on this computer.

    python demo.py

Open the dashboard, send a test SOS, then select drones to knock them out and
watch the mesh route around the damage.
"""

import argparse
import itertools
import os
import tempfile
import threading
import time

from skylink import protocol, web
from skylink.base import BaseStation
from skylink.node import Node

POSITIONS = {"D1": (60, 190), "D2": (210, 80), "D3": (210, 300),
             "D4": (400, 80), "D5": (400, 300), "BASE": (570, 190)}
LINKS = [("D1", "D2"), ("D1", "D3"), ("D2", "D3"), ("D2", "D4"),
         ("D3", "D4"), ("D3", "D5"), ("D4", "BASE"), ("D5", "BASE")]
SAMPLES = {
    "HIGH": ("Asha", "Block A, floor 3", "Two people trapped under a collapsed ceiling"),
    "MEDIUM": ("Ravi", "School gymnasium", "Forty people here, drinking water running out"),
    "LOW": ("Meena", "Temple road", "Road is blocked by a fallen tree"),
}


class Mesh:
    def __init__(self, folder, heartbeat=0.5, delay=0.6, portal_port=8080, quiet=False):
        self.folder, self.quiet = folder, quiet
        self.heartbeat, self.delay = heartbeat, delay
        self.lock = threading.Lock()
        self.counter = itertools.count()
        self.base = BaseStation("127.0.0.1", 0, messages_file=os.path.join(folder, "messages.json"),
                                quiet=quiet)
        self.ports = {"BASE": self.base.port}
        self.nodes = {}
        # Bind every drone first so that all neighbour ports are known.
        for name in POSITIONS:
            if name != "BASE":
                self.nodes[name] = self._make(name, [], 0)
                self.ports[name] = self.nodes[name].port
        for name, node in self.nodes.items():
            node.set_neighbors(self._neighbors(name))
        self.base.start()
        for node in self.nodes.values():
            node.start()
        self.portal_port = portal_port
        self.portal = None

    def _neighbors(self, name):
        others = [b if a == name else a for a, b in LINKS if name in (a, b)]
        return [("127.0.0.1", self.ports[other]) for other in others]

    def _make(self, name, neighbors, port):
        return Node(name, neighbors, "127.0.0.1", port,
                    queue_file=os.path.join(self.folder, f"{name}-queue.json"),
                    heartbeat=self.heartbeat, delay=self.delay, timeout=1.0, quiet=self.quiet)

    def start_portal(self):
        """Serve the SOS page from D1, the drone nearest the victim."""
        this = self

        class Gateway:  # follows D1 across knock-outs and restarts
            def submit(self, message, path=(), source=None):
                node = this.nodes["D1"]
                if node.stopped.is_set():
                    return {"ok": False, "error": "drone D1 is offline"}
                return node.submit(message, path, source)

            def status(self, key):
                node = this.nodes["D1"]
                if node.stopped.is_set():
                    return {"ok": False, "error": "drone D1 is offline"}
                return node.status(key)

        self.portal = web.portal(Gateway(), "127.0.0.1", self.portal_port).start()

    def set_power(self, name, on):
        with self.lock:
            node = self.nodes[name]
            if on and node.stopped.is_set():
                self.nodes[name] = self._make(name, self._neighbors(name), self.ports[name]).start()
            elif not on and not node.stopped.is_set():
                node.stop()
        return {"ok": True}

    def test_sos(self, priority):
        sample = SAMPLES[priority]
        if next(self.counter) % 2:
            sample = (sample[0], sample[1] + " (second report)", sample[2])
        node = self.nodes["D1"]
        if node.stopped.is_set():
            raise ValueError("D1 is offline, so a victim cannot reach the mesh")
        return node.submit(protocol.make_message(*sample, priority))

    def state(self):
        nodes = [dict(name="BASE", x=570, y=190, on=True, via=None, cost=0, queued=0)]
        for name, node in list(self.nodes.items()):
            on = not node.stopped.is_set()
            info = node.snapshot() if on else {"via": None, "cost": None, "queued": len(node.queue)}
            x, y = POSITIONS[name]
            nodes.append(dict(info, name=name, x=x, y=y, on=on))
        return {"base": "BASE", "nodes": nodes, "links": LINKS}

    def stop(self):
        if self.portal:
            self.portal.stop()
        for node in self.nodes.values():
            if not node.stopped.is_set():
                node.stop()
        self.base.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8000, help="dashboard port")
    parser.add_argument("--portal-port", type=int, default=8080, help="SOS page port")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="skylink-demo-", ignore_cleanup_errors=True) as folder:
        mesh = Mesh(folder, portal_port=args.portal_port)
        try:
            mesh.start_portal()
            board = web.dashboard(mesh.base, port=args.port, mesh=mesh).start()
        except OSError as error:
            mesh.stop()
            raise SystemExit(f"Cannot open a web port ({error}). Try --port / --portal-port.")
        print(f"\n  Rescue dashboard : http://127.0.0.1:{board.port}"
              f"\n  Victim SOS page  : http://127.0.0.1:{mesh.portal.port}"
              "\n  Press Ctrl+C to stop.\n", flush=True)
        try:
            while True:  # an untimed wait ignores Ctrl+C on older Windows
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            board.stop()
            mesh.stop()


if __name__ == "__main__":
    main()
