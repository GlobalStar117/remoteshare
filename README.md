# RemoteShare

A tiny, fast remote screen-share **with real-time control**. Two variants:

- **TCP + pygame** (`host.py` + `controller.py`) — simplest, runs on plain
  Python 3.9+, best on a LAN. Described below.
- **Browser + WebRTC** (`relay.py` + `webrtc_host.py` + `viewer.html`) — lower
  latency over the internet (UDP, browser hardware decode, adaptive bitrate).
  Needs Python 3.10+. See [Browser + WebRTC](#browser--webrtc-fastest-over-the-internet).

## TCP + pygame variant

| Script | Your term | Role |
|---|---|---|
| `host.py` | **client** | Shares this machine's screen + audio, and runs the mouse/keyboard it receives. Dials **out** to the viewer. |
| `controller.py` | **server** | A resizable **window** showing the remote machine — drive it directly. Status bar shows connection, resolution, live FPS. Start this **first**. |

Making the viewer the listener means the host can sit behind NAT and just dial out to it.
The viewer is a plain resizable window: move/click/type over the video area to
drive the host; close the window to quit.

## Why it's fast
- **Hardware H.264** — VideoToolbox on macOS (falls back to x264), `tune=zerolatency`.
- **Normalized coordinates** — the controller sends `0.0–1.0`, the host maps to its own screen, so Retina / resolution differences never misplace the cursor.
- **TCP_NODELAY** on both ends; no WebSocket compression.
- **Backpressure frame-drop** — when the link can't keep up, whole frames are dropped *before* encoding, so latency never accumulates and the stream stays decodable (keyframe every ~2s).

## Install
```bash
cd remoteshare
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

## Run
On the **viewer** (the machine you'll drive from) — opens fullscreen:
```bash
python controller.py --port 8787
python controller.py --port 8787 --windowed   # start windowed instead
```
On the **host** (the machine being shared), pointing at the viewer's IP:
```bash
python host.py --host <viewer-ip> --port 8787
```
Same machine, quick test: use `--host 127.0.0.1`.

### Driving the remote
Just use it — move, click, scroll and type; it all goes to the host, including
Cmd/Ctrl shortcuts. Two keys are reserved **locally** and never sent to the
remote (your only way out, since there are no buttons):

| Key | Does |
|---|---|
| **F11** | toggle fullscreen / windowed |
| **F12** | disconnect and quit |

macOS reserves a handful of combos for itself — **Cmd+Tab, Spotlight (Cmd+Space),
Mission Control, force-quit** — and no app can intercept those without special
system entitlements, so they act on your *local* machine. Everything else passes
through. (The local cursor stays visible because screen capture doesn't include
the remote cursor; your pointer position maps 1:1 to the remote.)

## macOS permissions (host side)
System Settings → Privacy & Security, grant your **terminal app**, then restart it:
- **Screen Recording** — to capture the screen.
- **Accessibility** — to inject mouse/keyboard.

## Audio
Audio captures the host's **default input device**. To share what the host is
*playing* (system output), install a loopback device such as
[BlackHole](https://github.com/ExistentialAudio/BlackHole):
```bash
python host.py --list-audio                 # find the BlackHole device index
python host.py --host <ip> --audio-device N # capture from it
```
Create a macOS *Multi-Output Device* (BlackHole + speakers) so you still hear it locally.
Disable audio entirely with `--no-audio`.

## Tuning (host flags)
| Flag | Default | Effect |
|---|---|---|
| `--quality` | `balanced` | `fast` (1280/4Mbps) · `balanced` (1920/9Mbps) · `sharp` (native/18Mbps) |
| `--fps` | 30 | frame rate |
| `--max-width` | (from preset) | cap width in px; `0` = native |
| `--scale` | 1.0 | downscale, e.g. `0.5` (overrides `--max-width`) |
| `--bitrate` | (from preset) | encoder target bitrate; keep below your upload speed |
| `--monitor` | 1 | 1 = primary display, 0 = all displays |

Sharper text: `--quality sharp`. Laggy link: `--quality fast`. The host prints a
live `fps (dropped N, queue M)` line — rising drops mean the uplink is the limit.

## Security — read this
There is **no encryption and no authentication**. Anyone who can reach the port
gets full control of the host. Use it only on a trusted LAN, or tunnel it:
```bash
# from the host, forward the controller's port over SSH instead of exposing it
ssh -L 8787:localhost:8787 user@controller   # then host.py --host 127.0.0.1
```

## Known limits (v1)
- Video + audio share one TCP connection; on a very lossy link, audio can hitch.
  Upgrade path: the WebRTC variant below.
- One controller at a time.
- Single primary display assumed for coordinate mapping.

---

# Browser + WebRTC (fastest over the internet)

Lower latency and smoother than the TCP variant on real internet links, because
it uses **UDP** (no TCP head-of-line stalls), the **browser decodes in hardware**,
and bitrate **adapts** to the connection automatically. The viewer is just a web
page — nothing to install on that side.

Three pieces:

| File | Runs on | Role |
|---|---|---|
| `relay.py` | a reachable/public box | serves the viewer page + relays the WebRTC handshake (rendezvous) |
| `webrtc_host.py` | the machine being shared | captures screen (+audio), injects control, dials out to the relay |
| `viewer.html` | served to the browser | video + input capture; shows live fps / kbps / round-trip |

### Setup (Python 3.10+ — separate from the TCP version)
```bash
python3.12 -m venv .venv-webrtc
source .venv-webrtc/bin/activate
pip install -r requirements-webrtc.txt
```

### Run
```bash
# 1) on the public-IP box — the rendezvous:
python relay.py --port 8080

# 2) on the machine being shared:
python webrtc_host.py --signal ws://<relay-ip>:8080/ws            # add --audio to stream sound

# 3) on the viewer: open a browser at
http://<relay-ip>:8080/
```

### Notes / limits
- **Software encoding.** `aiortc` encodes on the CPU (no VideoToolbox), so cap
  resolution with `--max-width` (default 1600) if the host CPU struggles.
- **Strict NAT.** Media is peer-to-peer via STUN. If *both* ends are behind
  symmetric NAT and can't hole-punch, you'd need a **TURN** relay (not included).
- **No auth/encryption of control.** Anyone who can open the page can drive the
  host. Put the relay behind a VPN / trusted network, or add auth before exposing it.
- Audio in this variant is **experimental** (`--audio`, off by default).

> Verified here: compiles, imports, handshake negotiates (offer→answer, tracks +
> data channel). The live P2P media link must be tested on real machines — this
> dev sandbox blocks the UDP that WebRTC/ICE needs.
