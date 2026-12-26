"""Drone relay node. Run one per drone; chain or mesh as many as you like.

    python node.py                      asks for the base station address
    python node.py --name D2 --port 5002 --neighbor 192.168.1.10 \\
                   --neighbor 192.168.1.21:5001

A neighbour is another drone or the base station, written host:port (the port
defaults to 5003, the base station). Each drone picks the shortest working path
by itself. For two drones to use each other, list each as the other's neighbour.
Victims can open http://<this machine>:8080 on a phone.
"""

import argparse
import os
import time

from skylink import protocol, web
from skylink.node import Node


def main():
    parser = argparse.ArgumentParser(description="SkyLink drone relay node")
    parser.add_argument("--name", default="D1", help="unique name of this drone")
    parser.add_argument("--port", type=int, default=5001, help="mesh port (default 5001)")
    parser.add_argument("--neighbor", action="append", default=[], metavar="HOST[:PORT]",
                        help="repeat for each drone or base station in range")
    parser.add_argument("--web-port", type=int, default=8080,
                        help="SOS page port; 0 turns the page off")
    parser.add_argument("--delay", type=float, default=1.0,
                        help="simulated transmission delay in seconds")
    parser.add_argument("--key", default=os.environ.get("SKYLINK_KEY"),
                        help="shared secret; must match across the network")
    args = parser.parse_args()

    neighbors = args.neighbor
    while not neighbors:
        answer = input("Enter the BASE STATION (or next drone) IP address: ").strip()
        neighbors = [a for a in answer.replace(",", " ").split() if a]
    try:
        neighbors = [protocol.parse_address(n, 5003) for n in neighbors]
    except ValueError:
        raise SystemExit("A neighbour must look like 192.168.1.10 or 192.168.1.10:5001")

    safe_name = "".join(c for c in args.name if c.isalnum() or c in "-_") or "node"
    try:
        node = Node(args.name, neighbors, port=args.port, key=args.key,
                    queue_file=f"queue-{safe_name}.json", delay=args.delay).start()
        portal = web.portal(node, port=args.web_port).start() if args.web_port else None
    except OSError as error:
        raise SystemExit(f"Cannot start: {error}. Is another copy already running?")

    ip = protocol.lan_ip()
    print(f"\nSKYLINK DRONE {args.name}")
    print(f"  Mesh address    : {ip}:{node.port}")
    if portal:
        print(f"  Victim SOS page : http://{ip}:{portal.port}")
    if not args.key:
        print(f"  {protocol.UNSIGNED_WARNING}")
    print(f"  Neighbours      : {', '.join(f'{h}:{p}' for h, p in neighbors)}")
    if node.queue:
        print(f"  Restored        : {len(node.queue)} undelivered messages")
    print("\nPress Ctrl+C to stop.\n", flush=True)
    try:
        while True:  # an untimed wait ignores Ctrl+C on older Windows
            time.sleep(1)
    except KeyboardInterrupt:
        print(f"\nShutting down. {len(node.queue)} undelivered messages kept on disk.")
    finally:
        if portal:
            portal.stop()
        node.stop()


if __name__ == "__main__":
    main()
