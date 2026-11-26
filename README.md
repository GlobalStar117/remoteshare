# RemoteShare

Low-latency remote desktop **with real-time control** over **WebRTC**: UDP
transport, hardware decoding in the browser, and bitrate that adapts to the
link. The computer being shared can run **macOS or Windows**. The viewer is a web
page, so nothing needs to be installed on the viewing side (desktop or phone).

## Pieces

| File | Runs on | Role |
|---|---|---|
| `relay.py` | a reachable box (VPS) | serves the viewer page + ICE config, relays the WebRTC handshake |
| `host.py` | each computer being shared | captures screen + sound, injects mouse/keyboard, dials out to the relay |
| `viewer.html` | served to the browser | picks a host, asks for its password, shows video, sends input |

Only the **relay** needs to be reachable. Hosts and browsers both dial *out* to
it, then audio/video flows **peer-to-peer** between them. One relay can serve
many hosts (Mac and Windows side by side) and many viewers.

## Quick start

### 1. Relay (once, on the VPS)
```bash
pip install aiohttp
python relay.py --port 8080                       # add --turn ... for strict NAT (see below)
```
Port 8080 must be open in the firewall / security group.

### 2. Host on macOS
Double-click **`start-host.command`**. The first run creates `.venv` and installs
everything (needs Python 3.10+, e.g. `brew install python@3.12`). The window
shows the host's **name** and **password**.

To run it in the background (no window, starts at login): double-click
`host-background-start.command`. To stop it, use `host-background-stop.command`.

**Permissions:** in System Settings → Privacy & Security, allow **Screen
Recording**, **Accessibility** and (for sound) **Microphone** for the app that
runs the host. That's Terminal for `start-host.command`, or `python3.12` for
background mode. Then restart that app.

### 3. Host on Windows
Install Python 3.10+ from [python.org](https://www.python.org/downloads/) and
tick **"Add python.exe to PATH"**. Then double-click **`start-host.bat`**. The
first run installs everything, and the window shows the host's **name** and
**password**.

To run it in the background (no window, starts at login): double-click
`host-background-start.bat`. To stop it, use `host-background-stop.bat`.
Nothing needs to be granted on Windows. To control **admin windows** (Task
Manager, installers, UAC-elevated apps), run the host as administrator.
Windows doesn't let any app inject input into those otherwise.

### 4. View
Open `http://<relay-host>:8080/` in a browser, pick the computer, and enter its
password. Tick "Remember" to skip the password next time. You can bookmark
`http://<relay-host>:8080/?host=<name>` to go straight to one host.

## Opening the viewer from another address
The viewer page doesn't have to come from the relay. Put `viewer.html` on any
web server or website (rename it to `index.html` if you like), or open the file
straight from disk. It connects and controls the same way. It finds the relay
in this order:
1. `?relay=<host:port>` in the link, e.g.
   `https://my-site.example/remote/?relay=remote.example.com`
2. the address saved with **Change** on the connect card (or Settings →
   Change relay…)
3. this site, if it is a relay
4. `DEFAULT_RELAY` near the top of the script in `viewer.html` (set to the
   baked-in relay; edit it if your relay moves)

After you connect, the address bar holds a bookmarkable link with the host and
relay in it. Each viewer still needs the host's password; it's never part of the link.

**HTTPS pages** (GitHub Pages, Netlify and most hosting) can only talk to an
**HTTPS relay**: browsers block a plain `http://` relay from an `https://` page,
and the viewer tells you when that happens. The easiest fix is a domain name
plus [Caddy](https://caddyserver.com) on the VPS, which fetches the certificate
automatically:
```bash
caddy reverse-proxy --from remote.example.com --to 127.0.0.1:8080
```
Then use `remote.example.com` as the relay in the viewer. Point the hosts at it
with `--signal wss://remote.example.com/ws` or the `REMOTESHARE_SIGNAL` env var.
The relay's own page also becomes `https://remote.example.com/`.

## Security

- **Every host has a password.** A random one (like `k7mq-2xpw-r9tn`) is
  generated on first run and saved in `~/.remoteshare/host.json`.
  - `python host.py --show-password` prints it.
  - `python host.py --new-password` makes a new one.
  - `python host.py --password "..."` sets your own (use 12+ characters).

  Restart the host after changing it.
- **The relay never sees the password.** The browser and the host each sign
  their half of the WebRTC handshake with a key derived from the password
  (PBKDF2 + HMAC-SHA256). The signed handshake pins the encryption keys of the
  peer-to-peer link (DTLS-SRTP), so:
  - someone who opens the page without the password can't connect, even if the
    relay is public;
  - the relay (or anyone on the network) can't sit in the middle or pose as
    your host: the browser refuses an unsigned answer.
- Wrong passwords are slowed down, and after 10 failures in a minute the host
  pauses for a minute.
- The relay page itself is plain HTTP. For HTTPS, run it with
  `--cert fullchain.pem --key privkey.pem` (e.g. Let's Encrypt) and point hosts
  at `wss://…`.
- `--view-only` shares the screen but ignores all mouse/keyboard input.

## Using the viewer

- **Mouse and keyboard** go to the host when the video has focus, including
  shortcuts. Double-click, right-click, drag, and side buttons work, and
  scrolling is smooth with trackpads.
- **⌘ ↔ Ctrl:** when the two computers run different systems, the viewer swaps
  ⌘ and Ctrl by default, so ⌘C on a Mac copies on Windows and Ctrl+C on Windows
  copies on a Mac. Toggle it in Settings.
- **Shortcuts (⚡)** sends host-native combos the local system would otherwise
  catch: ⌘Tab / Alt+Tab, Spotlight, Task Manager, and so on.
- **Type text (T)** types any text at the host's cursor, in any language. This
  is the way to move text to the host.
- **Screens:** a picker appears when the host has more than one display.
- **Phone / tablet:**
  - tap = click, double-tap = double-click
  - long-press = right-click
  - drag = drag, two-finger drag = scroll
  - ⌨ opens an on-screen keyboard
- **Sound:** browsers block sound until you click once. If the speaker icon
  shows muted, click the page or the icon.
- Keys never stay stuck: switching away from the tab releases everything held,
  and so does a dropped connection.

## Audio

Audio streams with video by default (`--no-audio` turns it off).

- **Windows:** sends **what the computer is playing** (system sound, via WASAPI
  loopback). No extra software needed. `--audio-source mic` sends the
  microphone instead.
- **macOS:** macOS can't capture system sound directly. By default it sends the
  **default input** (the mic). To send system sound:
  1. Install [BlackHole](https://existential.audio/blackhole/) (free).
  2. In **Audio MIDI Setup**, create a **Multi-Output Device** with your
     speakers + **BlackHole 2ch**, and select it as the system **Output**.
  3. Start the host with `--audio-source system`. It picks BlackHole
     automatically. `--audio-device "BlackHole 2ch"` also works.

## Strict NAT (TURN)
Media goes peer-to-peer via STUN, which works through most NATs. If the browser
shows "Could not reach the host", both ends are behind strict NAT and need a
**TURN** server. Run [coturn](https://github.com/coturn/coturn) on the VPS and
point the relay at it. Hosts and browsers pick it up automatically from `/config`:
```bash
python relay.py --turn turn:<public-ip>:3478 --turn-user USER --turn-pass PASS
# or, with coturn's use-auth-secret / static-auth-secret (credentials expire):
python relay.py --turn turn:<public-ip>:3478 --turn-secret SECRET
```
`--stun none` advertises no STUN server, which is fine on a LAN.

## Host options

| Flag | Default | Effect |
|---|---|---|
| `--signal` | baked-in relay | relay URL (`ws://` or `wss://…/ws`); env `REMOTESHARE_SIGNAL` also works |
| `--name` | computer name | name shown in the viewer (saved) |
| `--monitor` | primary | screen at start: `1`, `2`, … or `0` = all (switchable from the viewer) |
| `--max-width` | 1600 | cap the streamed width; lower = less CPU. `0` = native |
| `--fps` | 30 | frame rate |
| `--max-bitrate` | 8 | video ceiling in Mbps (adapts down automatically on slow links) |
| `--max-viewers` | 3 | simultaneous viewers |
| `--audio` / `--no-audio` | on | stream sound |
| `--audio-source` | auto | `system` (Windows loopback / macOS BlackHole) or `mic` |
| `--view-only` | off | ignore mouse/keyboard |
| `--log FILE` | — | append output to a file |

The video encoder is software (VP8), so very high resolutions cost host CPU.
Lower `--max-width` or `--fps` if the host struggles.

## Upgrading from the previous version
Viewer, relay and hosts must all be the new version:
1. Copy the new `relay.py` + `viewer.html` to the VPS and restart the relay.
2. Re-run each host's launcher. It updates dependencies by itself and shows the
   new password.

## Troubleshooting
- **Black or frozen picture (macOS):** Screen Recording isn't granted to the
  app running the host. Grant it, then quit and reopen that app.
- **Mouse/keys do nothing (macOS):** Accessibility isn't granted. Same fix.
- **"Another RemoteShare host is already running":** the background host is
  running. Stop it first, or just use it.
- **"The relay already has a different host named …":** two computers share a
  name. Start one with `--name something-else`.
- **Logs:** the window, or `host.log` / `host.err` in background mode.

## Limits
- Software video encoding on the host (no VideoToolbox / NVENC).
- Windows: the lock screen, UAC prompts and Ctrl+Alt+Del can't be captured or
  controlled by a normal app.
- macOS system sound needs a loopback device (see Audio).
