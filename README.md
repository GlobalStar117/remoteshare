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
Copy `relay.py`, `viewer.html` and `install-relay-service.sh` to a folder on the
server, then run this in that folder:
```bash
sudo bash install-relay-service.sh --turn turn:<server-ip>:3478 --turn-user USER --turn-pass PASS
```
This installs the relay as a service, so it keeps running after you log out,
starts at boot and restarts itself if it stops. Leave out the `--turn…` flags if
you have no TURN server. Port 8080 must be open in the firewall / security
group.
- **Logs:** `journalctl -u remoteshare-relay -f`
- **Restart:** `sudo systemctl restart remoteshare-relay`, needed after
  replacing `relay.py`. A new `viewer.html` needs no restart.
- **Quick test without the service:** `pip install aiohttp && python3 relay.py`
  (stops when you log out)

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
- **Pointer:** a normal pointer that takes the host's shape (I-beam over text,
  hand over links, resize arrows), with no lag because it's your own pointer.
- **Clipboard: text and images.**
  - **Copy on the host, paste on your computer.** Text and images
    (screenshots, pictures) come over automatically.
  - **Your computer → host:** ⌘V / Ctrl+V first puts your text or image on
    the host's clipboard, then pastes it there. Big images show "Sending
    image…" and keep the mouse responsive while they transfer.
  - **Plain-HTTP pages:** browsers don't let them write images to your
    clipboard, so a small preview appears instead. Right-click it → *Copy
    image*, or **Save**. Over HTTPS it's copied directly.
  - **Spreadsheet cells:** copying them puts both text and a picture on the
    clipboard; the text is used.
  - **Compressed losslessly for the trip:** usually WebP, about 30–40% smaller
    than PNG for screenshots. It's pixel-identical on arrival and becomes a
    normal PNG on the other clipboard. Images with transparency are sent
    unchanged.
  - Images up to 30 MB. Turn sharing off in Settings, or on the host with
    `--no-clipboard`.
- **Quality (Settings):**
  - *Balanced* (default): a full-HD screen is sent 1:1, never shrunk.
  - *Native resolution*: even a 4K screen is sent at full size.
  - *Fast & smooth*: 1280 px, for slow networks.

  When the screen stops changing, the picture is sharpened to full quality
  within a fraction of a second.
- **Record (⏺):** records what you see and hear of the host: MP4 in Chrome,
  Edge and Safari, WebM in Firefox. Sound is included unless you untick it.
  - A red **● REC** timer shows while recording. Click it to stop.
  - **Written to disk as it records**, never piled up in memory, so recordings
    can be hours long.
    - *Save to: Downloads* (default): every couple of seconds the new video goes
      into the browser's own disk storage, and on Stop it's saved to your
      Downloads folder.
    - *Choose folder…* (Chrome / Edge, when the viewer is opened over HTTPS or
      as a local file): written straight into the video file in that folder.
      Plain-HTTP pages don't allow this, so the option is hidden there.
  - If the tab, browser or computer crashes mid-recording, the next visit offers
    **Save it / Discard** for what was recorded (all but the last few seconds).
  - **One recording = one file**, even if the connection drops and comes back
    or the picture size changes. During a reconnect the file keeps the last
    picture, and later size changes are scaled to fit the size it started with.
    In Chrome/Edge it keeps recording properly while the tab is in the
    background.
  - The browser warns you before closing the tab mid-recording.
  - The host's log notes when a viewer starts or stops recording.
  - The same panel has **Save a screenshot** (PNG).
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
- While someone is connected, the host doesn't go to sleep or turn its display
  off. That also stops Windows locking itself for being idle.
- If the picture can't be shown, a yellow banner says why: host locked, display
  asleep, or no video getting through this network.

## Audio

Audio streams with video by default (`--no-audio` turns it off).

**Choosing what you hear:** click the 🔊 button in the viewer to open the Sound
panel. It lists the host's devices:
- **Speakers** (Windows): what each output plays, e.g. the speakers or a USB
  headset.
- **Microphones & inputs**: every mic, webcam mic or line-in.
- **System sound devices** (macOS): loopback inputs such as BlackHole.
- **No sound**: nothing is captured, so the host's mic is off.

Switching is instant and needs no reconnect. Each viewer picks its own source,
and the browser remembers the choice for that host. The panel also has local
mute and volume. While a mic is in use, the host shows its usual mic-in-use
indicator (the orange dot on macOS, the microphone icon in the Windows taskbar).

What a new viewer hears first:
- **Windows:** **what the computer is playing** (system sound, via WASAPI
  loopback). No extra software needed. `--audio-source mic` starts with the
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
When you set `--turn`, the relay hands clients **three** things, so a connection
has more than one way to succeed:
- a **STUN** server on the TURN host itself (reachable, so it never stalls ICE),
  which lets the two sides connect **directly** and skip the relay entirely —
  this covers most NATs, even when TURN relaying is misconfigured;
- the **TURN** server over **UDP** (fast, preferred);
- the same **TURN over TCP** (`?transport=tcp`), for browsers on networks that
  drop UDP.

Turn these off with `--no-turn-stun` / `--no-turn-tcp`; add your public `--stun`
on top with `--with-stun`. `--stun none` advertises no STUN at all (fine on LAN).

**Stuck on "Connecting" across the internet?** The host needs a working path to
the TURN/STUN server. On host start-up it now prints what it got, e.g.
`ICE from relay: 2 server(s); TURN=…; STUN=…`. If that line says `TURN=none`, the
host can't reach the relay's `/config`. If it has TURN but viewers still hang,
the host's own network may be dropping **UDP** to the TURN server — start the
host with **`--turn-tcp`** to reach TURN over TCP instead. (The browser does
this by itself; the host, via aiortc, uses one transport, so it needs the flag.)

**TCP fallback (black picture).** Some networks let the connection set up but
drop or throttle the UDP video — "Connected" with a black picture. The viewer
notices and reconnects **over TCP through the same TURN server** (its TCP port
3478 must be open, which coturn does by default). You can force it per browser
in Settings → Network route → *Always TCP*.

## Host options

| Flag | Default | Effect |
|---|---|---|
| `--signal` | baked-in relay | relay URL (`ws://` or `wss://…/ws`); env `REMOTESHARE_SIGNAL` also works |
| `--name` | computer name | name shown in the viewer (saved) |
| `--monitor` | primary | screen at start: `1`, `2`, … or `0` = all (switchable from the viewer) |
| `--max-width` | 2560 | cap the streamed width (full-HD screens are sent 1:1). `0` = native |
| `--fps` | 30 | frame rate |
| `--max-bitrate` | 12 | video ceiling in Mbps. H.264 is quality-based, so this is only reached during big changes |
| `--max-viewers` | 3 | simultaneous viewers |
| `--audio` / `--no-audio` | on | stream sound |
| `--audio-source` | auto | `system` (Windows loopback / macOS BlackHole) or `mic` |
| `--view-only` | off | ignore mouse/keyboard |
| `--clipboard` / `--no-clipboard` | on | share copied text both ways |
| `--encoder` | auto | `auto`, `hardware` (any GPU encoder), `software` (x264) or `vp8` (the old encoder) |
| `--capture` | auto | Windows: `auto` = DXGI with GDI fallback, or `gdi` |
| `--turn-tcp` | off | reach the TURN server over TCP (if this host's network blocks UDP) |
| `--log FILE` | — | append output to a file |
| `--files-dir DIR` | `<Downloads>/RemoteShare` | folder shared for file transfer (upload **and** download) |
| `--no-download` | off | viewers may upload to the host but not download from it |
| `--files-browse` | off | **exposes the whole machine** — viewers browse every folder and download any file (password-gated) |
| `--no-files` | off | turn file transfer off entirely |
| `--chat-ui` / `--no-chat-ui` | on | open a chat **app window** on the host at startup (chromeless, `127.0.0.1`, local only) |

## File transfer
Both directions are **on by default** (foreground or background) over a
dedicated, back-pressured binary data channel — peer-to-peer and end-to-end
encrypted like the rest of the session, not through the relay's application
layer, so it runs at the link's full speed. By default everything is confined to
one folder, `<Downloads>/RemoteShare` (change it with `--files-dir`), which the
host creates on start so you have somewhere to drop files to share.

- **Upload (viewer → host):** drag files onto the viewer, or use the **⇅ Files**
  button → *choose files*. Names are sanitised to that one folder — no path
  escapes — and a clash is renamed (`report (1).pdf`), never overwritten.
- **Download (host → viewer):** the **⇅ Files** panel lists what's in the shared
  folder; *Download* a file, or *Download all*. The list loads on connect.
- **Browse the whole machine** (`--files-browse`): the panel becomes a file
  browser — navigate every folder (drives on Windows), download any file, and
  upload into the folder you're in, like AnyDesk/TeamViewer. **This exposes the
  entire disk to anyone with the password**, so it's **off by default** and
  prints a warning when on. Never use it in a session you share with others.
- **Limit it:** `--no-download` lets viewers send files up but not pull any down
  (handy when sharing with customers); `--no-files` turns it off entirely.
- Transfers show per-file progress and speed and can be cancelled mid-flight;
  input, video and clipboard are never held up (own channel). Large uploads
  stream straight to disk on the host.

## Session chat
An open text channel between the host and everyone watching, carried on the
control data channel — never in the shared video.

- **Viewers**: the 💬 button docks a chat panel **beside the screen** (the video
  shrinks to make room, it is not a floating modal) — open or close it anytime.
  Messages show sender avatars; the host's messages are tagged **HOST**.
- **Host, in a terminal**: every message prints in the host's console, and the
  operator can type a line + Enter to reply to everyone (tagged Host).
- **Host, an app window** (on by default): a standalone, chromeless chat window
  opens on the host at startup (no tabs, no address bar — its own app window),
  served locally on `127.0.0.1` and token-gated. It opens for foreground **and
  background** starts, uses a stable port + token so a window reconnects after a
  host restart (and won't spam duplicates), and falls back to logging the URL if
  no Chromium browser (Edge/Chrome/Brave/Chromium) is present. Turn it off with
  `--no-chat-ui`; the terminal chat and `host.log` still work either way.

## Video pipeline (speed)
- **Capture (Windows):** DXGI Desktop Duplication, the same method Chrome
  Remote Desktop uses. The graphics card hands over the screen in a few
  milliseconds and says when nothing changed, so a still screen costs almost
  nothing. It falls back to GDI automatically: for "All screens", for a screen
  on another graphics adapter, or while DXGI is unavailable. macOS uses the
  system screen capture.
- **Encoding:** **H.264**, which viewers' browsers decode in hardware. When the
  host starts, it tests each GPU encoder on that computer: NVIDIA NVENC, Intel
  Quick Sync, AMD AMF, or Windows Media Foundation (Apple VideoToolbox on a
  Mac). It uses one only if it returns every frame **immediately**. GPU
  encoders that hold frames back would add a frame (about 33 ms) of delay, so
  in that case it uses **x264** on the CPU, tuned for zero latency (about 1–2
  ms per frame). The window shows the choice, e.g.
  `video : H.264 on GPU (NVIDIA NVENC)`. Browsers without H.264 automatically
  get VP8.
- Settings → **Show connection stats** shows the codec, the encoder and the
  capture method in use (e.g. `H264 on GPU (NVIDIA NVENC) · DXGI`).

## Upgrading from the previous version
Viewer, relay and hosts must all be the new version:
1. Copy the new `relay.py` + `viewer.html` to the VPS and restart the relay.
2. Re-run each host's launcher. It updates dependencies by itself and shows the
   new password.

## Troubleshooting
- **Black picture on one viewing computer but not another:** that computer's
  network is dropping the video. The viewer retries over TCP by itself (see
  *TCP fallback*). You can also choose Settings → Network route → *Always TCP*
  there.
- **Black picture everywhere (Windows host):** the banner tells you which case
  it is.
  - The PC is locked or at the sign-in screen: unlock it.
  - Its display is asleep: connecting wakes it.
  - You set the PC up over **Remote Desktop** and closed that window: Windows
    stops drawing the desktop when an RDP session disconnects. Sign in at the PC
    once. Or, instead of closing RDP, run this in an **administrator** Command
    Prompt inside the RDP session, which hands the session back to the PC's
    screen:
    `for /f "skip=1 tokens=3" %s in ('query user %USERNAME%') do tscon %s /dest:console`
- **Black or frozen picture (macOS host):** Screen Recording isn't granted to
  the app running the host. Grant it, then quit and reopen that app.
- **Mouse/keys do nothing (macOS):** Accessibility isn't granted. Same fix.
- **"Another RemoteShare host is already running":** the background host is
  running. Stop it first, or just use it.
- **"The relay already has a different host named …":** two computers share a
  name. Start one with `--name something-else`.
- **Logs:** the window, or `host.log` / `host.err` in background mode.

## Limits
- Windows: the lock screen, UAC prompts and Ctrl+Alt+Del can't be captured or
  controlled by a normal app.
- macOS system sound needs a loopback device (see Audio).
