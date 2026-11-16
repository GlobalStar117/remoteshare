# RemoteShare

A tiny, fast remote screen-share **with real-time control**. Two scripts:

| Script | Your term | Role |
|---|---|---|
| `host.py` | **client** | Shares this machine's screen + audio, and runs the mouse/keyboard it receives. Dials **out** to the viewer. |
| `controller.py` | **server** | **Fullscreen remote-control view** — drive the host directly, no buttons. Listens, shows the remote screen, plays its audio, sends your input back. Start this **first**. |

Making the viewer the listener means the host can sit behind NAT and just dial out to it.

The viewer behaves like a real remote tool: a borderless fullscreen view of the
remote machine with no toolbar or buttons. Every mouse move, click, scroll and
keystroke is sent straight to the host.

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
| `--fps` | 30 | frame rate |
| `--scale` | 1.0 | downscale, e.g. `0.5` for half-res (big latency/bandwidth win) |
| `--width` | — | target width in px (overrides `--scale`) |
| `--bitrate` | 8 Mbps | hardware-encoder target bitrate |
| `--monitor` | 1 | 1 = primary display, 0 = all displays |

Laggy link? Start with `--scale 0.5 --fps 20 --bitrate 3000000`.

## Security — read this
There is **no encryption and no authentication**. Anyone who can reach the port
gets full control of the host. Use it only on a trusted LAN, or tunnel it:
```bash
# from the host, forward the controller's port over SSH instead of exposing it
ssh -L 8787:localhost:8787 user@controller   # then host.py --host 127.0.0.1
```

## Known limits (v1)
- Video + audio share one TCP connection; on a very lossy link, audio can hitch.
  Upgrade path: separate connections or a WebRTC/UDP transport.
- One controller at a time.
- Single primary display assumed for coordinate mapping.
