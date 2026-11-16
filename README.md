# RemoteShare

Low-latency remote screen-share **with real-time control**, over **WebRTC** — the
same approach Chrome Remote Desktop and Discord screen-share use: UDP transport,
the browser decodes in hardware, and bitrate adapts to the link. The viewer is
just a web page, so there's nothing to install on that side.

## Pieces

| File | Runs on | Role |
|---|---|---|
| `relay.py` | a reachable box (VPS) | serves the viewer page + ICE config, and relays the WebRTC handshake |
| `host.py` | the machine being shared | captures screen (+audio), injects mouse/keyboard, dials out to the relay |
| `viewer.html` | served to the browser | video + input capture, with live fps / kbps / round-trip |

Only the **relay** needs to be reachable. The host and the browser both dial
*out* to it, then the audio/video flows **peer-to-peer** between them.

## Install (Python 3.10+)
On every machine that runs Python (the host, and the relay box):
```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Run

**Host (the machine being shared) — the easy way.** The relay address is baked
into `host.py`, and a launcher sets everything up on first run:
```bash
./start-host.command          # double-click it in Finder, or run it in a terminal
```
First run creates the venv and installs dependencies; every run after just
launches. Add flags when run from a terminal, e.g. `./start-host.command --no-audio`.

**All three pieces, explicitly:**
```bash
# 1) on the relay box (with TURN, for hosts behind strict NAT):
python relay.py --port 8080 \
    --turn turn:<relay-host>:3478 --turn-user USER --turn-pass PASS

# 2) on the machine being shared (the host):
python host.py                                          # baked-in relay; audio ON
#   python host.py --signal ws://<relay-host>:8080/ws   # or point elsewhere
#   python host.py --no-audio                           # disable audio

# 3) on the viewer: open a browser at
http://<relay-host>:8080/
```
The baked default is set in `host.py` (`DEFAULT_SIGNAL`); override it per-run with
`--signal`, or persistently with the `REMOTESHARE_SIGNAL` env var — no code edit
needed. `<relay-host>` is wherever `relay.py` runs. Over the internet it must be a
**reachable** address with **port 8080 open** (cloud security group / firewall /
port-forward). On a LAN, use the relay's LAN IP. Same machine: `127.0.0.1`.

Driving the remote: move/click/scroll/type over the video — it all goes to the
host, including Cmd/Ctrl shortcuts (a few OS-reserved combos like Cmd+Tab stay
local, same as any remote tool).

## macOS permissions (host side)
System Settings → Privacy & Security, grant your **terminal**, then restart it:
- **Screen Recording** — to capture the screen.
- **Accessibility** — to inject mouse/keyboard.
- **Microphone** — to capture audio (on by default; grant it to the input device).

## Audio
Audio streams **with video by default** (`--no-audio` turns it off). The host
captures its **default input device**, so what the viewer hears depends on what
that input is:
- **Microphone** → the viewer hears the host's mic (default input out of the box).
- **The host's *system* sound** (music, videos, app audio) → macOS can't capture
  speaker output directly, so route it through a **loopback** device:
  1. Install [BlackHole](https://existential.audio/blackhole/) (free).
  2. In **Audio MIDI Setup**, create a **Multi-Output Device** with both your
     speakers and **BlackHole 2ch**, and set it as the system **Output**.
  3. Set **BlackHole 2ch** as the system **Input** (or pass `--audio-device "BlackHole 2ch"`).

  Now you hear it locally *and* the viewer receives it. In the browser, click the
  page once — browsers block audio autoplay until you interact.

## Going through strict NAT (TURN)
Media is peer-to-peer via STUN, which hole-punches through most NATs. If **both**
ends are behind symmetric NAT and can't connect (browser shows "Connection
failed"), you need a **TURN** relay. Run [coturn](https://github.com/coturn/coturn)
on your public box, then point `relay.py` at it — the host and browser pick it up
automatically from `/config`:
```bash
python relay.py --port 8080 \
    --turn turn:<public-ip>:3478 --turn-user USER --turn-pass PASS
```

## Tuning
| Flag (host) | Default | Effect |
|---|---|---|
| `--max-width` | 1600 | cap capture width (px); the encoder is software, so keep modest. `0` = native |
| `--monitor` | 1 | 1 = primary display, 0 = all displays |
| `--audio` / `--no-audio` | on | stream audio with video; `--no-audio` to turn it off |

The encoder is `aiortc`'s **software** codec (no hardware encode), so very high
resolution can bottleneck the host CPU — lower `--max-width` if it struggles.

## Security
There is **no authentication** on the control channel — anyone who can open the
page can drive the host. Run the relay on a trusted network / VPN, or put auth in
front of it, before exposing it to the internet.

## Limits
- One browser paired with one host at a time.
- Software encoding on the host (no VideoToolbox/NVENC).
- Audio is on by default (`--no-audio` to disable); system-sound capture needs a loopback device (see Audio).
