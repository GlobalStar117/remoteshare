# RemoteCam

Use the webcam and microphone on your Windows PC as a webcam and microphone on your Windows VPS. Zoom, Teams, Google
Meet and other apps on the VPS see an ordinary camera and an ordinary microphone, so you can join meetings from the
VPS with your own face and voice.

```
your PC                                                   Windows VPS
webcam ─► H.264 ─┐                                  ┌───► decode ─► "OBS Virtual Camera" ─────┐
                 ├─► encrypted TCP, port 8790 ──────┤                                          ├─► Zoom / Teams / Meet
mic ────► Opus ──┘   ◄─ "frame shown" acks ◄────────└───► decode ─► "CABLE Output" (VB-CABLE) ┘
```

- 720p at 30 fps needs about 2.5 Mbit/s of upload on your PC. The picture reaches the meeting app about half a
  network round trip after RemoteCam gets it from the webcam, plus roughly 20 to 50 ms (see [Speed options](#speed-options)).
- Three speed modes (`fastest`, `balanced`, `quality`), and it uses the graphics card's video encoder (NVIDIA,
  Intel or AMD) when there is one.
- On a slow or busy connection it drops frames, then lowers the quality, rather than letting the delay build up.
- Sound goes over the same connection, in 10 ms Opus packets. It reaches the VPS about as quickly as the picture,
  roughly 10 to 25 ms after it (see [Measured](#measured)).
- When `send.bat` starts, it asks which video source and which sound source to send.
- The stream is password-protected and encrypted.

## 1. Set up the VPS (once)

1. Install **Python 3.12** from [python.org](https://www.python.org/downloads/) and tick
   **"Add python.exe to PATH"**.
2. Install **OBS Studio** from [obsproject.com](https://obsproject.com). Its installer adds the
   **"OBS Virtual Camera"** device, which RemoteCam feeds. You never need to open OBS itself. On a VPS without a
   graphics card it may not even start, and that's fine.
3. For sound, install **VB-CABLE** (free) from [vb-audio.com/Cable](https://vb-audio.com/Cable/): unzip it,
   right-click **VBCABLE_Setup_x64.exe** > **Run as administrator** > **Install Driver**, then restart the VPS. It
   adds **"CABLE Input"**, which RemoteCam plays your sound into, and **"CABLE Output"**, a microphone that meeting
   apps can choose. Without it the camera still works, without sound.
   **If the receiver then says *No virtual microphone*, double-click `fix-audio.bat`.** Many VPS images switch
   Windows' sound services off, and then Windows has no sound device at all, VB-CABLE included. `fix-audio.bat`
   asks for administrator rights and turns them on. It then tells you which of the usual reasons is left: the
   driver didn't install, Device Manager shows an error for it, or Remote Desktop hides it (see below).
4. Copy this `remotecam` folder to the VPS.
5. Double-click **`open-firewall.bat`** and allow the administrator prompt. It opens TCP port 8790 in Windows
   Firewall. If your VPS provider has its own firewall or security group, open **TCP 8790** there too.
6. Double-click **`receive.bat`**. The first run installs everything (a few minutes). The window then shows the
   **password**:

   ```
   RemoteCam receiver 1.2.0 is running.
     Virtual camera:      OBS Virtual Camera, 1280x720 at 30 fps
     Virtual microphone:  CABLE Output (VB-Audio Virtual Cable)
     Port:                8790 (TCP)
     Password:            k7mq-2xpw-r9tn
   ```

Run `receive.bat` in the desktop session where you join meetings, meaning the Remote Desktop or RemoteShare
session you are logged into. Don't run it as a service: services run in a separate session, and meeting apps
can't see a camera fed from there.

**Remote Desktop and sound.** With its default setting, "Play on this computer", Remote Desktop plays the VPS's
sound on your PC. While it does, Windows hides the VPS's other sound devices from that session, VB-CABLE included,
and the receiver says *No virtual microphone*. You have two ways round it:

- In **Remote Desktop Connection**: **Show Options > Local Resources > Remote audio > Settings**, choose **Play on
  remote computer**, and reconnect. VB-CABLE then appears, but you no longer hear the meeting through Remote
  Desktop.
- Or keep **Play on this computer**, set **Record from this computer**, and choose **Remote Audio** as the
  microphone in the meeting. Remote Desktop then carries your PC's default microphone itself, and RemoteCam sends
  only the picture (`send.bat --audio off`).

Remote-control tools that work on the VPS's own screen (the console session), such as AnyDesk or Parsec, don't
hide them.

### Run the receiver without a window

Double-click **`receive-background-start.bat`** instead of `receive.bat`. The receiver then runs hidden, with no
command window, and starts by itself every time you sign in to Windows on the VPS:

```
The RemoteCam receiver is running in the background (no window).
  Virtual camera:      OBS Virtual Camera, 1280x720 at 30 fps
  Virtual microphone:  CABLE Output (VB-Audio Virtual Cable)
  Password:            k7mq-2xpw-r9tn
  Starts by itself when you sign in to Windows: yes
```

| File | What it does |
|---|---|
| `receive-background-start.bat` | Start it hidden, and at every sign-in. Receiver options pass through, e.g. `--size 1920x1080`. Add `--no-autostart` to run it now without starting at sign-in. |
| `receive-background-status.bat` | Shows whether it runs, the password and the last log lines. |
| `receive-background-stop.bat` | Stops it and removes it from sign-in. |

If it can't start, for example because OBS's own virtual camera is on, it tries again every 10 seconds and
starts as soon as the problem is gone. The log is `%USERPROFILE%\.remotecam\receiver.log`.

It runs only while you are signed in to the VPS, because meetings need a signed-in desktop anyway. Disconnecting
from Remote Desktop is fine; signing out stops it. This is deliberately not a Windows service: services run in a
separate hidden session, and OBS Virtual Camera only shares its picture within one session, so the meeting would
show nothing.

**To check the VPS side on its own:** run `receive.bat --test`, open the meeting app's video settings (or the
Windows Camera app) and choose **OBS Virtual Camera**. You should see colour bars with a white block moving across.

## 2. Start the sender on your PC

1. Install **Python 3.12** the same way, and copy this `remotecam` folder to your PC.
2. Open a command prompt in the folder and run:

   ```bat
   send.bat 203.0.113.5 --password k7mq-2xpw-r9tn
   ```

   Use your VPS's public IP address (or its domain name) and the password from the receiver window. You can
   also just double-click `send.bat`, and it asks for both.
3. It then asks what to send: first the video source, then the sound source (see
   [Choosing what to send](#choosing-what-to-send)). Press Enter to keep the one shown as *Now using*.
4. After the first successful connection the address and password are saved, so from then on a
   **double-click on `send.bat`** is enough. It asks for the sources at every start; Enter twice keeps them.

The sender window shows the live state:

```
Live 1280x720 29.9 fps 2.31 Mbit/s  delay  48 ms  2500 kbit/s  skipped 0  sound -18 dB
```

**delay** is the round trip: from sending a frame until the VPS reports it on the virtual camera.
**skipped** counts frames left out because the network couldn't take them in time.
**sound** is the loudest moment of the last second. It should move when you speak; *silent* means the source
gives nothing.

If the connection drops, the sender reconnects by itself. While it is disconnected the VPS camera shows black and
the VPS microphone is silent. Close the sender window (or press Ctrl+C) to stop. The webcam light goes off.

## 3. In the meeting

On the VPS, choose **OBS Virtual Camera** as the camera and **CABLE Output (VB-Audio Virtual Cable)** as the
microphone in Zoom, Teams, or the browser for Meet. For the speaker choose anything **except CABLE Input**,
otherwise the meeting's own sound goes back into the microphone.

**Google Meet** (Chrome or Edge on the VPS):

1. Open Meet in the browser **on the VPS**, inside your remote desktop, not on your own PC.
2. If the browser was already open when you installed OBS, restart it completely: type `chrome://restart`
   (or `edge://restart`) in the address bar. Until then it keeps its old camera list.
3. In Meet, open the three-dot menu, then **Settings → Video → Camera**, and choose **OBS Virtual Camera**.
   Until you allow camera access, the browser shows a site only one camera, so allow it when Meet asks. If it
   says the camera is blocked, click the icon left of the address, set **Camera** to **Allow**, and reload.
4. Under **Audio**, choose **CABLE Output (VB-Audio Virtual Cable)** as the microphone, and allow microphone
   access the same way.

**Don't click "Start Virtual Camera" in OBS.** It fails with *"Starting the output failed"* while RemoteCam runs,
which is normal: only one program can feed the camera, and RemoteCam already does. You can close OBS.

**If the camera or the sound doesn't come through**, run **`check-camera.bat`** on the VPS while the receiver is
running. It checks the OBS driver, the receiver, the picture apps actually get, Windows' camera privacy switches and
Media Foundation on Windows Server. For the sound it checks the Windows Audio service, VB-CABLE (also whether Remote
Desktop hides it), the microphone privacy switches, and whether sound actually arrives on *CABLE Output*. Last, it
checks whether Chrome and Edge list the camera and the microphone. It says what to fix:

```
[ OK ] OBS Virtual Camera driver is installed (64-bit)
[ OK ] The RemoteCam receiver is running (port 8790)
[ OK ] Windows lists "OBS Virtual Camera"
[ OK ] "OBS Virtual Camera" shows your picture (640x480)
[ OK ] Windows camera privacy allows apps to use cameras
[ OK ] Media Foundation is installed

Sound:
[ OK ] The Windows Audio service is running
[ OK ] Windows lists the virtual microphone "CABLE Output (VB-Audio Virtual Cable)"
[ OK ] Windows microphone privacy allows apps to use microphones
[ OK ] Sound arrives on "CABLE Output (VB-Audio Virtual Cable)" (loudest: -21 dB)

[ OK ] Chrome lists "OBS Virtual Camera"
[ OK ] Chrome lists the microphone "CABLE Output (VB-Audio Virtual Cable)"
```

Your own preview may look mirrored. That's the meeting app's self-view; the other people see you the right way
round.

## Choosing what to send

Every time `send.bat` starts, it asks for the video source, then the sound source. The choice is saved, and Enter
keeps the one shown as *Now using*:

```
Video sources on this computer:
  1. USB Camera
  2. Unity Video Capture   (virtual camera)
  3. OBS Virtual Camera   (virtual: open OBS on this computer and click Start Virtual Camera first)
  4. Test pattern (colour bars, no camera needed)

Now using: USB Camera
Choose a number (Enter keeps the current one): 3
Video source: OBS Virtual Camera

Sound sources on this computer:
  1. Windows default microphone (now: Microphone (2- USB Audio Device))
  2. Microphone (2- USB Audio Device)
  3. Microphone (USB Camera)
  4. CABLE Output (VB-Audio Virtual Cable)   (virtual: the sound programs on this computer play into "CABLE Input")
  5. Test tone (a short beep every second)
  6. No sound (picture only)

Now using: Windows default microphone (Microphone (2- USB Audio Device))
Choose a number (Enter keeps the current one):
```

By default it sends your webcam (the first camera that isn't a virtual one) and Windows' default microphone.
`choose-source.bat` shows the same two menus. The menus are skipped when you give `--camera` / `--audio`, or
`--no-choose`.

If Windows' **Microphone access** switch is off on your PC, the menu says so and the sender only sends the
picture until you turn it on (**Settings > Privacy & security > Microphone**).

**Sending OBS from your PC.** Pick **OBS Virtual Camera** to send whatever OBS shows on your PC: scenes, overlays,
a background, effects. Open OBS **on your PC** and click **Start Virtual Camera** there. If you forget, the
sender waits and tells you. This is OBS on your own PC; on the VPS you still don't touch OBS.

**Sending your PC's sound.** To send what a program plays (music, a video, a voice changer) instead of a
microphone, install VB-CABLE on your PC too, set that program's output to **CABLE Input**, and choose
**CABLE Output** as the sound source.

From a command prompt, the same choice is:

```bat
send.bat --list                          :: show the cameras and microphones
send.bat --camera "OBS Virtual Camera"   :: by name (or part of it)
send.bat --camera 1                      :: by number, as --list shows it
send.bat --camera test                   :: the test pattern
send.bat --audio "USB Camera"            :: a microphone by name (or part of it), or by number
send.bat --audio default                 :: Windows' default microphone
send.bat --audio test                    :: a beep every second, to test the VPS side
send.bat --audio off                     :: picture only
```

## Speed options

```bat
send.bat --mode fastest         :: lowest delay
send.bat --mode balanced        :: the default
send.bat --mode quality         :: sharper picture, a little more delay on a slow link
send.bat --encoder nvidia       :: or intel, amd, cpu (default: auto)
send.bat --scale 0.75           :: send a smaller picture over a slow upload; the VPS scales it back up
```

Options you give are saved, so the next double-click on `send.bat` uses them again.

| Mode | What it changes | Use it when |
|---|---|---|
| `fastest` | Quickest encoder settings. No big keyframes: the picture is refreshed in a moving stripe instead, so no single frame blocks the line. 80% of the normal bitrate, and frames are skipped once they would wait more than 60 ms. Sound at 48 kbit/s, with a 15 ms safety margin on the VPS. | You want the lowest and steadiest delay, for example a live conversation over a home connection. |
| `balanced` | Fast encoder settings, normal bitrate, skips frames after 150 ms of waiting. Sound at 64 kbit/s, 25 ms margin. | Most meetings. |
| `quality` | Slower, better encoder settings, 1.6× the bitrate, tolerates 350 ms of waiting (150 ms while sound is on). Sound at 96 kbit/s, 40 ms margin. | A fast, steady connection, and you care more about sharpness than about delay. |

**Sound.** The sound is never skipped: at 48 to 96 kbit/s it is small next to the picture, and the picture makes
room for it. On the VPS a small buffer evens out the network. It keeps a safety margin above running dry, grows by
10 ms when sound arrives too late, and shrinks again after 20 calm seconds. It never lets delay pile up: when it
holds more than it needs, it plays a few percent faster for a moment, so the two computers' sound clocks never
drift apart. `--audio-bitrate` sets the sound's bitrate (16 to 256 kbit/s).

**Encoder.** `auto` tries the graphics card first (NVIDIA NVENC, then Intel Quick Sync, then AMD AMF) and uses the
CPU (x264) if none works. The window says which one it picked. Each encoder is tested when the sender starts. If
one fails later, the sender switches to the CPU on its own. All of them are set up to hand out every frame
immediately, with no buffering.

**Scale.** `--scale 0.75` sends 960x540 to a 1280x720 virtual camera, and `--scale 0.5` sends 640x360. Each step
roughly halves the data, which helps more than lowering `--bitrate` when the upload is very slow.

### Measured

These were measured on a PC with an RTX 4060, through the real OBS Virtual Camera into a DirectShow app (standing
in for Zoom or Teams). The test sends a time-stamped test pattern, so the webcam's own delay isn't included.

| From frame sent to the app having it | Median | 90% of frames within |
|---|---|---|
| Same machine, version 1.0 (before the speed work) | 56 ms | 66 ms |
| Same machine, now (any mode) | 17–37 ms | 24–44 ms |
| 4 Mbit/s upload, 60 ms round trip: `fastest` | 79 ms | **87 ms** |
| 4 Mbit/s upload, 60 ms round trip: `balanced` | 80 ms | 105 ms |
| 4 Mbit/s upload, 60 ms round trip: `quality` | 81 ms | 146 ms |

On the same machine, the spread between runs comes from the OBS camera driver: it hands frames to apps on its own
30 fps clock, so a frame waits 0 to 33 ms for the next tick. On the slow link, half the 60 ms round trip is the
network itself. `fastest` keeps the delay the steadiest there because its largest frame was 26 KB, against 58 KB
(`balanced`) and 132 KB (`quality`).

**Picture and sound together** (version 1.2). Measured up to the virtual devices, in one process with an emulated
link: a stamped test pattern for the picture, and a beep every 250 ms for the sound. OBS and VB-CABLE add a few ms
of their own after that, and the webcam's and microphone's own delays aren't included.

| Link (upload, round trip) | Mode | Picture: median / 90% | Sound: median / 90% | Sound dropouts in 30 s |
|---|---|---|---|---|
| 8 Mbit/s, 40 ms | `fastest` | 38 / 40 ms | 49 / 109 ms | 0 |
| 8 Mbit/s, 40 ms | `balanced` | 39 / 41 ms | 58 / 128 ms | 0 |
| 8 Mbit/s, 40 ms | `quality` | 47 / 49 ms | 83 / 123 ms | 0 |
| 4 Mbit/s, 60 ms | `fastest` | 56 / 57 ms | 70 / 110 ms | 0 |
| 4 Mbit/s, 60 ms | `balanced` | 58 / 62 ms | 82 / 102 ms | 0 |
| 4 Mbit/s, 60 ms | `quality` | 63 / 159 ms | 125 / 155 ms | 3 |

The sound comes 11 to 24 ms after the picture in `fastest` and `balanced`. `quality` asks for about as much as a
4 Mbit/s upload can carry, so there the sound waits behind the picture; use it on faster connections.

What made it faster than version 1.0:

- **No fixed frame clock on the VPS.** A decoded picture goes to the virtual camera at once. Version 1.0 waited
  for the next 30 fps tick, which cost about 17 ms on average.
- **No colour conversion on the VPS.** The decoder's YUV picture goes to OBS in its own format (NV12). The RGB
  round trip cost about 4 ms per frame, and now it's about 1 ms.
- **A precise clock.** Windows' standard timer moves in 15.6 ms steps, which made frame pacing and the delay
  measurement that drives frame skipping coarse. Now everything is timed to the microsecond.
- **Graphics-card encoding.** NVENC takes 1.4 ms per 720p frame, against 2.3 ms for x264. It mostly saves CPU on
  your PC; at 1080p or on a slower laptop the time saved grows.

## Options

**Receiver** (`receive.bat ...` on the VPS)

| Option | What it does |
|---|---|
| `--size 1920x1080` | The virtual camera's picture size. Default `1280x720`. The sender crops and scales to it. |
| `--fps 24` | The virtual camera's frame rate. Default 30. |
| `--port 9000` | Listen on another TCP port (then run `open-firewall.bat 9000` and use `send.bat <vps>:9000`). |
| `--test` | Show the test pattern while no sender is connected. |
| `--show-password` | Print the password and exit. |
| `--new-password` | Make a new random password. Senders need the new one. |
| `--password "..."` | Set your own (12 characters or more). |
| `--backend unitycapture` | Feed the Unity Capture driver instead of OBS Virtual Camera. |
| `--audio-device "..."` | The playback device to play the sound into. Default: VB-CABLE's *CABLE Input*. |
| `--no-audio` | Picture only: don't open a virtual microphone. |

**Sender** (`send.bat ...` on your PC)

| Option | What it does |
|---|---|
| `<address>` or `<address>:<port>` | The VPS. Saved after the first connection. |
| `--password "..."` | The receiver's password. Saved after the first connection. |
| `--camera ...` | Which webcam (see above). |
| `--audio ...` | Which microphone: a name or number, `default`, `test` or `off` (see above). |
| `--choose` / `--no-choose` | Always ask for the sources, or never. By default it asks unless `--camera` / `--audio` is given. |
| `--mode fastest` | `fastest`, `balanced` (default) or `quality` (see [Speed options](#speed-options)). |
| `--encoder nvidia` | `auto` (default), `nvidia`, `intel`, `amd` or `cpu`. |
| `--scale 0.75` | Send a smaller picture (0.25 to 1). |
| `--bitrate 1500` | The most kbit/s to send. In `balanced` the default is about 2500 for 720p30 and 4600 for 1080p30 (`fastest` uses 80% of that, `quality` 160%). The sender goes lower by itself when the network needs it. |
| `--audio-bitrate 64` | kbit/s for the sound. Default 48, 64 or 96, by mode. |
| `--mirror` / `--no-mirror` | Flip the picture left to right, or stop flipping it. |
| `--forget` | Forget the saved address, password and options. |

Settings live in `%USERPROFILE%\.remotecam\`: `receiver.json` on the VPS and `sender.json` on your PC. The
password is stored there in plain text, like RemoteShare's own host password.

## Security

- **The password never crosses the network.** Both sides derive a key from it (PBKDF2-HMAC-SHA256, 200,000
  rounds) and prove to each other that they know it. A stranger can't stream into your VPS camera, and a fake
  server can't pose as your VPS to receive your camera.
- **Everything after sign-in is encrypted**, picture and sound alike, with AES-256-GCM, using fresh keys for every
  connection. A tampered, replayed or reordered message ends the connection.
- **Guessing is slowed down.** Each wrong password costs one second, and after 5 wrong passwords in a minute from
  one address, the receiver ignores that address for a minute.
- **One sender at a time.** If a second sender signs in, it takes over and the first one stops by itself, so the
  two don't keep reconnecting over each other.
- Use the generated password, or a long one of your own: someone who records a sign-in can try passwords against
  it offline, and a long random password makes that hopeless.

## Troubleshooting

| Problem | What to do |
|---|---|
| Google Meet doesn't list *OBS Virtual Camera* | See [In the meeting](#3-in-the-meeting): restart the browser, allow camera access, then run `check-camera.bat`. |
| OBS says *Failed to start virtual camera* | Normal while the receiver runs; RemoteCam is already feeding the camera. Close OBS. |
| Receiver says *OBS Virtual Camera is already in use* | OBS itself has its virtual camera running (click *Stop Virtual Camera* in OBS), or another receiver is already running. |
| Receiver says *Could not open a virtual camera* | OBS Studio isn't installed, or its virtual camera wasn't registered. Run the OBS installer again. Or install [Unity Capture](https://github.com/schellingb/UnityCapture) and use `--backend unitycapture`. |
| The meeting app doesn't list *OBS Virtual Camera* | Restart the app. On **Windows Server**, camera support in many apps needs Media Foundation: in an admin PowerShell run `Install-WindowsFeature Server-Media-Foundation`, then restart the VPS. |
| The camera is black in the meeting | No sender is connected. Look at the sender window. Also make sure `receive.bat` runs in the same session as the meeting app (`check-camera.bat` tells you). |
| Sender says *Can't connect ... timed out* | A firewall is blocking TCP 8790: run `open-firewall.bat` on the VPS and check the provider's firewall. |
| Sender says *connection refused* | The receiver isn't running, or listens on another port. |
| Sender says *Sign-in failed: wrong password* | Copy the password from the receiver window again (`receive.bat --show-password`). |
| *Can't open camera ... Is another app using it?* | On Windows, usually only one app can use a webcam at a time. Close Zoom, Teams or the Camera app **on your PC**. |
| Picture is choppy, *skipped* keeps climbing | Your upload is too slow for the quality. Try `send.bat --mode fastest`, then `--scale 0.75` or `--scale 0.5`, or a smaller camera on the VPS: `receive.bat --size 960x540 --fps 24`. |
| The sender's CPU use is high | Use the graphics card: `send.bat --encoder nvidia` (or `intel` / `amd`), or `--mode fastest`. |
| Receiver says *No virtual microphone* | Run `fix-audio.bat` on the VPS. It turns Windows' sound services on, and says whether VB-CABLE didn't install, has a driver error, or is hidden by Remote Desktop (see [Remote Desktop and sound](#1-set-up-the-vps-once)). The camera works anyway. |
| VB-CABLE's installer finished, but no CABLE devices appear | Restart the VPS: the devices only appear after a restart. Unzip the whole driver pack first and run `VBCABLE_Setup_x64.exe` as administrator; it fails when started from inside the zip. |
| Sender says *The VPS has no virtual microphone* | The same, seen from your PC: the receiver has no VB-CABLE, or runs with `--no-audio`. |
| Sender says *Windows doesn't let programs use microphones* | Turn on **Settings > Privacy & security > Microphone > Microphone access** and **Let desktop apps access your microphone** on your PC. The sender picks the microphone up by itself. |
| The meeting hears nothing | The sender's status line should show `sound -NN dB` that moves when you speak. In the meeting choose **CABLE Output** as the microphone. Run `check-camera.bat` on the VPS: it listens to *CABLE Output* and says whether sound arrives. |
| Others hear themselves (an echo) | The meeting's speaker on the VPS is *CABLE Input*, so their voices go back into the microphone. Choose another speaker in the meeting's settings. |
| Sound cuts out now and then | The network is uneven. `--mode fastest` keeps the picture's bursts smaller, which keeps the sound smoother. Each cut also makes the VPS keep a bigger margin for a while. |
| Picture is dark or low-resolution | Some webcams only give their full resolution in MJPG mode, which RemoteCam asks for. Check the first *Camera on: ...* line in the sender window to see what the camera actually delivers. |

## Other systems

The same code runs on Linux and macOS, but Windows is the main target and the one these steps describe. Start it
with `bash remotecam.sh receive` or `bash remotecam.sh send <vps>`. On a Linux VPS the virtual camera is
v4l2loopback (`sudo modprobe v4l2loopback devices=1 exclusive_caps=1 card_label="RemoteCam"`). On a Mac it is
OBS's virtual camera.

## Files

```
receive.bat         VPS: run the receiver (installs on first run)
send.bat            PC: run the sender (installs on first run); asks for the video and sound source
choose-source.bat   PC: pick what to send (webcam, OBS Virtual Camera, test pattern; microphone, VB-CABLE, test tone)
open-firewall.bat   VPS: allow the receiver's port through Windows Firewall
check-camera.bat    VPS: find out why a meeting app doesn't show the camera or hear the sound
fix-audio.bat       VPS: turn Windows' sound services on and find out why VB-CABLE doesn't show up
receive-background-start.bat / -status.bat / -stop.bat
                    VPS: run the receiver with no window and at every sign-in
setup.bat           creates .venv and installs requirements.txt (the launchers run it again when that file changes)
remotecam.sh        Linux / macOS launcher
remotecam/
  __main__.py       command line (send / receive)
  sender.py         webcam capture, speed modes, encoders (NVENC / Quick Sync / AMF / x264),
                    pacing and congestion control, reconnecting
  receiver.py       virtual camera output (NV12, pushed as soon as decoded), H.264 decoding,
                    sign-in limits, one-sender-at-a-time
  audio.py          sound: microphones, test tone, Opus, the jitter buffer, playing into VB-CABLE
  protocol.py       sign-in handshake and the encrypted message channel
  check.py          the camera and sound check behind check-camera.bat
  background.py     hidden receiver: sign-in shortcut, PID file, log, retry
  util.py           console output, saved settings, test pattern
tests/
  test_remotecam.py protocol, sign-in, the jitter buffer, the start menus, and full localhost streams with
                    sound (no webcam, microphone, OBS or VB-CABLE needed)
```

Run the tests with:

```bat
.venv\Scripts\python.exe -m unittest discover -s tests -v
```
