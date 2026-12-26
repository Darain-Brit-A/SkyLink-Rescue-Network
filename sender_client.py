"""Victim device simulator: sends an SOS into the mesh from a terminal.

    python sender_client.py
    python sender_client.py --node 192.168.1.20 --node 192.168.1.21:5002

Give more than one --node and the next is tried when one is unreachable.
A phone browser can use the drone's SOS page instead of this script.
"""

import argparse
import os
import time

from skylink import protocol
from skylink.protocol import ProtocolError

DESCRIPTIONS = {
    "queued": "a drone is holding it and will pass it on",
    "in_transit": "still travelling through the mesh",
    "delivered": "RECEIVED by the rescue team",
    "received": "RECEIVED by the rescue team",
    "dispatched": "HELP HAS BEEN DISPATCHED",
    "resolved": "marked resolved",
}


def send(message, nodes, key=None, attempts=3, pause=1.0):
    """Hand the message to the first drone that accepts it. Returns (ok, node, detail)."""
    problem = "no drone address"
    for attempt in range(attempts):
        for node in nodes:
            try:
                reply = protocol.request(node, {"type": "msg", "msg": message}, key)
            except (OSError, ProtocolError) as error:
                problem = str(error)
                continue
            if reply.get("ok"):
                return True, node, protocol.clean(reply.get("status"), 40)
            problem = protocol.clean(reply.get("error", "refused"), 200)
        if attempt < attempts - 1:
            time.sleep(pause)
    return False, None, problem


def check(message, node, nodes, key=None):
    """Where is the message? Returns (drone to ask next time, description).

    Sends it again if it has gone missing: the drone that took it may have been
    destroyed. A spare copy is harmless because the base records each ID once.
    """
    try:
        reply = protocol.request(node, {"type": "status", "key": protocol.fingerprint(message)}, key)
    except (OSError, ProtocolError) as error:
        problem = str(error)
    else:
        status = reply.get("status")
        if not reply.get("ok"):
            return node, protocol.clean(reply.get("error", "unknown"), 200)
        if status != "unknown":
            return node, DESCRIPTIONS.get(status) or protocol.clean(status, 40)
        problem = "no drone on the route has it and the base has not received it"
    ok, used, detail = send(message, nodes, key, attempts=1)
    if not ok:
        return node, f"{problem}; could not send it again yet"
    return used, f"{problem}; SENT AGAIN ({DESCRIPTIONS.get(detail, detail)})"


def ask(prompt):
    while True:
        answer = input(prompt).strip()
        if answer:
            return answer
        print("  This cannot be empty.")


def ask_priority():
    print("\nPriority: 1 HIGH (life in danger), 2 MEDIUM (urgent), 3 LOW (information)")
    while True:
        choice = input("Enter 1, 2 or 3: ").strip()
        if choice in ("1", "2", "3"):
            return ("HIGH", "MEDIUM", "LOW")[int(choice) - 1]


def main():
    parser = argparse.ArgumentParser(description="SkyLink victim simulator")
    parser.add_argument("--node", action="append", default=[], metavar="HOST[:PORT]",
                        help="drone to send through (port defaults to 5001)")
    parser.add_argument("--key", default=os.environ.get("SKYLINK_KEY"))
    args = parser.parse_args()

    print("EMERGENCY COMMUNICATION SYSTEM - Victim Device")
    if not args.key:
        print(protocol.UNSIGNED_WARNING)
    try:
        addresses = args.node or ask("Enter NODE 1 machine's IP address: ").replace(",", " ").split()
        nodes = [protocol.parse_address(a, 5001) for a in addresses]
        while True:
            print("\n" + "-" * 60)
            try:
                message = protocol.make_message(
                    ask("Your name: "), ask("Your location: "),
                    ask("Emergency message: "), ask_priority())
            except ProtocolError as error:
                print(f"[ERROR] {error}")
                continue
            ok, node, detail = send(message, nodes, args.key)
            # Never give up on an SOS without the person choosing to.
            while not ok:
                print(f"[NOT SENT] {detail}")
                if input("Keep trying? (Y/n): ").strip().lower() == "n":
                    break
                ok, node, detail = send(message, nodes, args.key)
            if ok:
                print(f"[SENT] {DESCRIPTIONS.get(detail, detail)}")
                while input("Press Enter to check status, or n for a new message: ").strip().lower() != "n":
                    node, text = check(message, node, nodes, args.key)
                    print(f"[STATUS] {text}")
            elif input("Send another message? (y/n): ").strip().lower() != "y":
                break
    except (KeyboardInterrupt, EOFError):
        print("\nExiting. Stay safe.")
    except ValueError:
        raise SystemExit("An address must look like 192.168.1.20 or 192.168.1.20:5001")


if __name__ == "__main__":
    main()
