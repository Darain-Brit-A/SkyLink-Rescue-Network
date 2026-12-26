"""Base station (rescue control centre). Start this first.

    python base_station.py

Messages arrive on port 5003 and are shown here and on the dashboard at
http://127.0.0.1:8000. They are saved to messages.json.
"""

import argparse
import os
import time

from skylink import protocol, web
from skylink.base import BaseStation


def main():
    parser = argparse.ArgumentParser(description="SkyLink base station")
    parser.add_argument("--port", type=int, default=5003, help="mesh port (default 5003)")
    parser.add_argument("--web-port", type=int, default=8000, help="dashboard port (default 8000)")
    parser.add_argument("--web-host", default="127.0.0.1",
                        help="dashboard address. It has no login: anyone who can reach it "
                             "can change message status")
    parser.add_argument("--messages", default="messages.json", help="message log file")
    parser.add_argument("--key", default=os.environ.get("SKYLINK_KEY"),
                        help="shared secret; must match on every drone and sender")
    args = parser.parse_args()

    try:
        base = BaseStation(port=args.port, key=args.key, messages_file=args.messages,
                           on_message=lambda m: print("\a", end="", flush=True)
                           if m["priority"] == "HIGH" else None).start()
        board = web.dashboard(base, args.web_host, args.web_port).start()
    except OSError as error:
        raise SystemExit(f"Cannot start: {error}. Is another copy already running?")

    print("\nSKYLINK BASE STATION - Rescue Control Center")
    print(f"  Give drone operators this address : {protocol.lan_ip()}:{base.port}")
    print(f"  Dashboard                         : http://127.0.0.1:{board.port}")
    print(f"  Messages saved to                 : {os.path.abspath(args.messages)}")
    print(f"  Signed frames                     : {'on' if args.key else 'off'}")
    if not args.key:
        print(f"  {protocol.UNSIGNED_WARNING}")
    print("\nWaiting for emergency messages. Press Ctrl+C to stop.\n", flush=True)
    try:
        while True:  # an untimed wait ignores Ctrl+C on older Windows
            time.sleep(1)
    except KeyboardInterrupt:
        print(f"\nShutting down. {len(base.inbox())} messages on file.")
    finally:
        board.stop()
        base.stop()


if __name__ == "__main__":
    main()
