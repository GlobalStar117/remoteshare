"""RemoteShare HOST (the "client" in your terms).

Captures this machine's screen + audio, streams them to the controller,
and injects the mouse/keyboard events the controller sends back.

It DIALS OUT to the controller, so it works from behind NAT:
    python host.py --host <controller-ip> --port 8787

macOS permissions (System Settings -> Privacy & Security):
  * Screen Recording  -> needed to capture the screen
  * Accessibility     -> needed to inject mouse/keyboard
Grant them to your terminal app, then restart it.
"""
import argparse
import asyncio
import platform
import threading
import time

import numpy as np
import av
import mss
import websockets

from pynput.mouse import Controller as Mouse, Button
from pynput.keyboard import Controller as Keyboard, Key, KeyCode

import common

IS_MAC = platform.system() == "Darwin"

BUTTONS = {"left": Button.left, "right": Button.right, "middle": Button.middle}

# pygame key-name -> pynput key. Anything not here and 1 char long becomes a
# literal KeyCode, so shortcuts like Cmd+C work (both keys are injected).
# pygame key-name -> pynput Key attribute name. Some (insert, menu, …) don't
# exist on every OS — pynput's Key enum is platform-dependent — so we resolve
# them with getattr and silently skip any this platform lacks.
_KEY_ATTRS = {
    "return": "enter", "escape": "esc", "backspace": "backspace",
    "tab": "tab", "space": "space", "delete": "delete",
    "up": "up", "down": "down", "left": "left", "right": "right",
    "home": "home", "end": "end", "page up": "page_up", "page down": "page_down",
    "insert": "insert", "caps lock": "caps_lock", "menu": "menu",
    "left shift": "shift_l", "right shift": "shift_r",
    "left ctrl": "ctrl_l", "right ctrl": "ctrl_r",
    "left alt": "alt_l", "right alt": "alt_r",
    "left meta": "cmd", "right meta": "cmd",
    "left super": "cmd", "right super": "cmd",
}
for _i in range(1, 13):
    _KEY_ATTRS["f%d" % _i] = "f%d" % _i

KEYMAP = {}
for _name, _attr in _KEY_ATTRS.items():
    _k = getattr(Key, _attr, None)
    if _k is not None:
        KEYMAP[_name] = _k


def to_key(name: str):
    if name in KEYMAP:
        return KEYMAP[name]
    if len(name) == 1:
        return KeyCode.from_char(name)
    return None  # unknown multi-char key -> skip rather than type a wrong char


def logical_size(mon):
    """Screen size in *points* (what pynput moves the cursor in)."""
    if IS_MAC:
        try:
            import Quartz
            d = Quartz.CGMainDisplayID()
            return int(Quartz.CGDisplayPixelsWide(d)), int(Quartz.CGDisplayPixelsHigh(d))
        except Exception:
            pass
    return mon["width"], mon["height"]


def target_dims(mon, args):
    w, h = mon["width"], mon["height"]
    if args.width:
        tw = args.width
    elif args.scale != 1.0:
        tw = round(w * args.scale)
    elif args.max_width and w > args.max_width:
        tw = args.max_width          # cap huge/Retina screens by default -> big speed win
    else:
        tw = w
    th = round(h * tw / w)
    return (tw - tw % 2, th - th % 2)  # H.264 needs even dimensions


def make_encoder(w, h, fps, bitrate):
    names = ["h264_videotoolbox", "libx264"] if IS_MAC else ["libx264", "h264_videotoolbox"]
    last = None
    for name in names:
        try:
            c = av.CodecContext.create(name, "w")
            c.width, c.height = w, h
            c.pix_fmt = "yuv420p"
            c.framerate = fps
            c.gop_size = fps      # keyframe every ~1s -> viewer paints quickly on connect
            try:
                c.max_b_frames = 0    # B-frames reorder output = latency; kill them
            except Exception:
                pass
            if name == "libx264":
                c.options = {"preset": "ultrafast", "tune": "zerolatency",
                             "crf": "23", "x264-params": "repeat-headers=1"}
            else:  # hardware encoder (VideoToolbox) — realtime, no frame reordering
                c.bit_rate = bitrate
                c.options = {"realtime": "1", "allow_sw": "1", "prio_speed": "1"}
            return c, name
        except Exception as e:  # noqa: BLE001
            last = e
    raise RuntimeError("no usable H.264 encoder: %s" % last)


def capture_loop(loop, send_q, stop, mon_idx, tw, th, fps, bitrate, drop_level):
    """Runs in its own thread: grab -> encode -> hand packets to the async sender."""
    with mss.mss() as sct:
        mon = sct.monitors[mon_idx]
        enc, name = make_encoder(tw, th, fps, bitrate)
        print("[host] encoder: %s  %dx%d @ %dfps" % (name, tw, th, fps))
        interval = 1.0 / fps
        pts = 0
        sent = dropped = 0
        t_stat = time.time()
        while not stop.is_set():
            t0 = time.time()
            # Backpressure: if the send queue is backing up, skip this grab
            # entirely (drop BEFORE encoding) so the H.264 stream stays intact
            # and latency never accumulates.
            if send_q.qsize() > drop_level:
                dropped += 1
                time.sleep(interval)
                continue
            shot = sct.grab(mon)
            # Feed BGRA straight from mss; one swscale pass does convert+scale.
            img = np.frombuffer(shot.bgra, np.uint8).reshape(shot.height, shot.width, 4)
            frame = av.VideoFrame.from_ndarray(img, format="bgra")
            frame = frame.reformat(width=tw, height=th, format="yuv420p")
            frame.pts = pts
            pts += 1
            try:
                for pkt in enc.encode(frame):
                    data = common.pack(common.VIDEO, bytes(pkt))
                    loop.call_soon_threadsafe(queue_put, send_q, data)
                sent += 1
            except Exception as e:  # noqa: BLE001
                print("[host] encode error:", e)
            now = time.time()
            if now - t_stat >= 3.0:
                print("[host] %.1f fps  (dropped %d, queue %d)"
                      % (sent / (now - t_stat), dropped, send_q.qsize()))
                sent = dropped = 0
                t_stat = now
            dt = time.time() - t0
            if dt < interval:
                time.sleep(interval - dt)


def queue_put(q, item):
    """Called on the loop thread. Drop the oldest if full (keeps latency bounded)."""
    try:
        q.put_nowait(item)
    except asyncio.QueueFull:
        try:
            q.get_nowait()
            q.put_nowait(item)
        except Exception:
            pass


def make_audio_cb(loop, send_q):
    def cb(indata, frames, time_info, status):  # runs on PortAudio's thread
        data = common.pack(common.AUDIO, bytes(indata))
        loop.call_soon_threadsafe(queue_put, send_q, data)
    return cb


async def sender(ws, send_q):
    while True:
        item = await send_q.get()
        await ws.send(item)


async def receiver(ws, logical):
    mouse, kbd = Mouse(), Keyboard()
    lw, lh = logical
    async for msg in ws:
        if not msg or msg[0] != common.CONTROL:
            continue
        try:
            m = common.unpack_json(msg[1:])
            t = m["t"]
            if "x" in m:
                x, y = m["x"] * lw, m["y"] * lh
            if t == "mm":
                mouse.position = (x, y)
            elif t == "md":
                mouse.position = (x, y)
                mouse.press(BUTTONS[m["b"]])
            elif t == "mu":
                mouse.position = (x, y)
                mouse.release(BUTTONS[m["b"]])
            elif t == "scroll":
                mouse.scroll(m["dx"], m["dy"])
            elif t == "kd":
                k = to_key(m["key"])
                if k is not None:
                    kbd.press(k)
            elif t == "ku":
                k = to_key(m["key"])
                if k is not None:
                    kbd.release(k)
        except Exception as e:  # noqa: BLE001
            print("[host] control error:", e)


async def session(args):
    uri = "ws://%s:%d" % (args.host, args.port)
    with mss.mss() as sct:
        mon = sct.monitors[args.monitor]
    tw, th = target_dims(mon, args)
    logical = logical_size(mon)

    async with websockets.connect(uri, max_size=None, ping_interval=20,
                                  compression=None) as ws:
        common.enable_nodelay(ws)
        print("[host] connected to %s" % uri)
        await ws.send(common.pack_json(common.HELLO, {
            "w": tw, "h": th, "logical": logical,
            "audio": not args.no_audio, "rate": args.rate, "channels": args.channels,
        }))

        loop = asyncio.get_running_loop()
        send_q = asyncio.Queue(maxsize=args.fps * 4)
        stop = threading.Event()

        # Keep at most a few frames queued (~0.1s) so latency stays tight.
        drop_level = max(2, args.fps // 10)
        cap = threading.Thread(
            target=capture_loop,
            args=(loop, send_q, stop, args.monitor, tw, th, args.fps,
                  args.bitrate, drop_level),
            daemon=True,
        )
        cap.start()

        astream = None
        if not args.no_audio:
            import sounddevice as sd
            astream = sd.InputStream(
                samplerate=args.rate, channels=args.channels, dtype="int16",
                blocksize=args.rate // 50, device=args.audio_device,
                callback=make_audio_cb(loop, send_q),
            )
            astream.start()
            print("[host] audio streaming (int16 %dHz x%d)" % (args.rate, args.channels))

        tx = asyncio.create_task(sender(ws, send_q))
        rx = asyncio.create_task(receiver(ws, logical))
        try:
            await asyncio.wait({tx, rx}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.set()
            for t in (tx, rx):
                t.cancel()
            if astream:
                astream.stop()
                astream.close()


async def main(args):
    if args.list_audio:
        import sounddevice as sd
        print(sd.query_devices())
        return
    while True:
        try:
            await session(args)
        except (ConnectionRefusedError, OSError, websockets.ConnectionClosed) as e:
            print("[host] not connected (%s) — retrying in 2s" % e.__class__.__name__)
            await asyncio.sleep(2)
        except KeyboardInterrupt:
            break


# Quality presets: (max_width px [0=native], bitrate bits/s, fps).
# Higher resolution AND higher bitrate both matter for sharp text.
QUALITY = {
    "fast":     (1280,  4_000_000, 30),   # lowest latency / bandwidth
    "balanced": (1920,  9_000_000, 30),   # sharp, reasonable bandwidth
    "sharp":    (0,    18_000_000, 30),   # native resolution, crisp text
}


def parse():
    p = argparse.ArgumentParser(description="RemoteShare host (shares screen+audio, accepts control)")
    p.add_argument("--host", default="127.0.0.1", help="controller IP to connect to")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--quality", choices=list(QUALITY), default="balanced",
                   help="fast | balanced | sharp (sets resolution + bitrate)")
    p.add_argument("--fps", type=int, default=None)
    p.add_argument("--max-width", type=int, default=None,
                   help="cap width (px); 0 = native. Overrides the preset.")
    p.add_argument("--scale", type=float, default=1.0, help="downscale factor, e.g. 0.5 (overrides --max-width)")
    p.add_argument("--width", type=int, default=0, help="exact target width in px (overrides --scale)")
    p.add_argument("--bitrate", type=int, default=None,
                   help="bits/sec; keep below your upload speed or frames pile up. Overrides the preset.")
    p.add_argument("--monitor", type=int, default=1, help="1=primary; 0=all monitors")
    p.add_argument("--no-audio", action="store_true")
    p.add_argument("--rate", type=int, default=48000)
    p.add_argument("--channels", type=int, default=2)
    p.add_argument("--audio-device", default=None, help="input device index/name (see --list-audio)")
    p.add_argument("--list-audio", action="store_true")
    args = p.parse_args()
    # Fill resolution/bitrate/fps from the preset wherever not set explicitly.
    pw, pb, pf = QUALITY[args.quality]
    if args.max_width is None:
        args.max_width = pw
    if args.bitrate is None:
        args.bitrate = pb
    if args.fps is None:
        args.fps = pf
    return args


if __name__ == "__main__":
    try:
        asyncio.run(main(parse()))
    except KeyboardInterrupt:
        pass
