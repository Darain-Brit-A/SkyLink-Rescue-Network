# SkyLink Rescue Network

An emergency messaging network for places where mobile coverage is down. Laptops act as
drone relays: a victim sends an SOS from a phone browser, it hops drone to drone to the
rescue base station, and the victim sees when help is dispatched.

Python 3.10 or newer. No packages to install.

**Computer Networks (CSE434P) project**, B.Tech CSE (AIML), 4th semester:
Abel Alexander, Annmarie Vinish, Darain Brit A.

## Try it in one command

```bash
python demo.py
```

This runs five drones and a base station on your computer.

- Rescue dashboard: <http://127.0.0.1:8000>
- Victim SOS page: <http://127.0.0.1:8080>

On the dashboard, send a test SOS, then click a drone to knock it out. The routes redraw
and the next message takes another path. Knock out both D4 and D5 and messages wait on a
drone until you restore one.

```
        D2 ------- D4
      /  |       /    \
    D1   |     /       BASE
      \  |   /        /
        D3 ------- D5
```

## Run it on real laptops

All laptops must be on the same Wi-Fi. Allow Python through the firewall when asked.

**1. Base station**

```bash
python base_station.py
```

It prints its address, for example `192.168.1.10:5003`, and serves the dashboard.

**2. Drone** (asks for the base station's IP)

```bash
python node1.py
```

**3. Victim**: on a phone, open the drone's SOS page (`http://<drone-ip>:8080`), or run:

```bash
python sender_client.py
```

### More drones

Give each drone a unique name and list everything it can "hear" with `--neighbor`.
Links work in the direction you list them, so two drones that should relay for each other
must list each other.

```bash
# laptop A, 192.168.1.20
python node.py --name D1 --neighbor 192.168.1.21:5001 --neighbor 192.168.1.22:5001
# laptop B, 192.168.1.21
python node.py --name D2 --neighbor 192.168.1.10 --neighbor 192.168.1.20:5001
# laptop C, 192.168.1.22
python node.py --name D3 --neighbor 192.168.1.10 --neighbor 192.168.1.20:5001
```

Each drone waits 1 second before forwarding, to simulate transmission time; change it with
`--delay`. Stop D2 and D1 switches to D3 within a few seconds. Each drone prints which neighbours are up,
and why one is not.

To run several drones on **one** computer, also give each its own `--port`, and
`--web-port 0` (or a different number) for all but one.

## How it works

| Concern | Approach |
|---|---|
| Routing | Path vector (distance vector that also carries the path, as BGP does). Each drone asks its neighbours every second for their route to base, listed drone by drone, and uses the shortest. A route that already passes through the asker is ignored, so loops of any size are rejected and losing the base does not count to infinity. 16 hops means unreachable. |
| Reliability | Store and forward. A drone deletes a message only after the next hop confirms it. Undelivered messages are saved to disk and survive a restart. |
| Lost drones | If the drone holding a message is destroyed, the SOS page sends it again once the base can be reached and reports it unknown (after about 20 seconds). `sender_client.py` does the same when you check status. If the destroyed drone is the one the phone is connected to, the page warns that contact is lost and the SOS must be sent again from another drone. |
| Priority | Each drone always sends the most urgent message next: HIGH, then MEDIUM, then LOW; oldest first within a level. |
| Duplicates | A lost confirmation can cause a resend. A repeat is the same ID **and** the same name, place, text and priority; it is recorded once. Reusing someone's ID with other text cannot hide their message. |
| Framing | One JSON object per line over TCP, up to 32 KB. |
| Integrity | Optional HMAC-SHA256 signing with a shared key. Each signed request names the address it was sent to, so it cannot be relayed or bounced back. |
| Receipts | A status query travels toward the base: received, dispatched, resolved. |

```
skylink/protocol.py   framing, validation, signing, safe file writes
skylink/node.py       routing and store-and-forward
skylink/base.py       message log and status
skylink/web.py        dashboard and SOS page servers
skylink/static/       the two web pages
demo.py               five-drone simulation
base_station.py, node.py (node1.py), sender_client.py   command-line programs
tests/                end-to-end tests over localhost sockets
```

## Security

Set the same key everywhere to stop outsiders injecting messages between drones:

```powershell
$env:SKYLINK_KEY = "choose-a-long-random-phrase"
```

On macOS or Linux use `export SKYLINK_KEY=...`. Each program also accepts `--key`.

Limits, which matter before using this for anything real:

- Signing is **not encryption**. Names, locations and messages can be read on the network.
- **Without a key (the default), anyone on the Wi-Fi can send fake messages, and can fake
  "received" and "dispatched" replies** if they can intercept traffic. The programs warn you.
  A key on a victim's `sender_client.py` means handing them the network's secret.
- Signed mode compares IP addresses, so it does not work across NAT or port forwarding.
- The SOS page is open to anyone on the Wi-Fi, by design. It limits each device to
  10 new messages a minute (retries are free) and does not verify who people are. `--key` does not cover it.
- The dashboard has no login, so it listens only on the base station itself unless you
  pass `--web-host`.
- Captured signed requests can be replayed to the same machine; repeats are ignored.
- Flood protection: each phone has a limit, waiting messages from different phones take turns,
  and web connections are capped and timed out. Someone using many addresses can still slow
  things, and the base station's message file has no size limit (refusing there would delay
  real victims).
- The SOS page keeps your messages in the phone's browser for 24 hours, with a button to clear them.
- The "drones" are laptops on shared Wi-Fi. Radio range is simulated by the neighbour list.
- Neighbours are configured by hand; there is no automatic discovery.
- Browser location (GPS) is not used because it requires HTTPS, so people type where they are.

## Tests

```bash
python -m unittest discover -s tests
```

## Packet Tracer and reports

`cn project.pkt` models the network layer (OSPF with backup links and QoS) in Cisco Packet
Tracer. The `Cia 3 Report` files are the written submission.

## Troubleshooting

| Problem | Fix |
|---|---|
| `Cannot start: ...` | The port is in use. Close the other copy, or pick another with `--port` / `--web-port`. |
| Drone says `no route to base station` | Check the base is running, the IP is right, and the firewall allows Python. Messages are held meanwhile. |
| Phone cannot open the SOS page | Use the IP address, not a computer name. Some campus Wi-Fi blocks device-to-device traffic; a phone hotspot works. |
| `cannot use neighbour ...: no answer` | Wrong IP address, different Wi-Fi, or a firewall on the other machine. |
| `cannot use neighbour ...: nothing is listening there` | The other program is not running, or the port is wrong (a drone neighbour needs `:5001`). |
| `frame is signed`, `bad signature` or `not using --key` | The keys differ between machines. |
| `another drone is also called D1` | Restart one of them with a different `--name`. |
| The printed address does not work | A VPN or virtual adapter may be chosen. Turn the VPN off, or use the Wi-Fi address from `ipconfig`. |

## License

See [LICENSE](LICENSE).
