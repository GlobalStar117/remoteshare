"""RemoteShare HOST — the machine being shared.

Streams this machine's screen (+ optional audio) to a browser over WebRTC and
injects the mouse/keyboard the browser sends on a data channel.

It dials OUT to the relay (relay.py, run on a reachable box) and fetches the
ICE/TURN config from it, so NAT settings live in one place (the relay):
    python host.py --signal ws://<relay-host>:8080/ws     # audio on by default

Audio streams with video by default (from the default input device); pass
--no-audio to disable. On macOS, hearing the host's *system* sound needs a
loopback device (e.g. BlackHole) set as the input / output route.

Requires Python 3.10+.  macOS: grant Screen Recording + Accessibility
(+ Microphone for audio) to your terminal, then restart it.
"""
import argparse
import asyncio
import concurrent.futures
import json
import os
import platform
import queue

# Hide the Python "rocket" icon from the macOS Dock: declare this process a
# background accessory (no Dock icon, no menu bar) BEFORE pynput/Quartz
# initialize it as a foreground GUI app. Event injection still works.
if platform.system() == "Darwin":
    try:
        from AppKit import (NSApplication,
                            NSApplicationActivationPolicyProhibited)
        NSApplication.sharedApplication().setActivationPolicy_(
            NSApplicationActivationPolicyProhibited)
    except Exception:
        pass

import numpy as np
import av
import mss
import aiohttp

from aiortc import (RTCPeerConnection, RTCSessionDescription, RTCConfiguration,
                    RTCIceServer, VideoStreamTrack)
from aiortc.mediastreams import AudioStreamTrack
from av import VideoFrame, AudioFrame

from pynput.mouse import Controller as Mouse, Button
from pynput.keyboard import Controller as Keyboard, Key, KeyCode

IS_MAC = platform.system() == "Darwin"
DEFAULT_STUN = "stun:stun.l.google.com:19302"
# Relay the host dials by default, so you can just run `python host.py`.
# Override per-run with --signal, or persistently with env REMOTESHARE_SIGNAL.
DEFAULT_SIGNAL = os.environ.get("REMOTESHARE_SIGNAL", "ws://43.224.182.175:8080/ws")


# ---- control injection ----------------------------------------------------
_mouse = Mouse()
_kbd = Keyboard()
_BTN = {0: Button.left, 1: Button.middle, 2: Button.right}

# JS KeyboardEvent.code -> pynput key (layout-independent physical keys).
_JS_SPECIAL = {
    "Enter": "enter", "Backspace": "backspace", "Tab": "tab", "Space": "space",
    "Escape": "esc", "Delete": "delete", "CapsLock": "caps_lock",
    "ArrowUp": "up", "ArrowDown": "down", "ArrowLeft": "left", "ArrowRight": "right",
    "Home": "home", "End": "end", "PageUp": "page_up", "PageDown": "page_down",
    "ShiftLeft": "shift_l", "ShiftRight": "shift_r",
    "ControlLeft": "ctrl_l", "ControlRight": "ctrl_r",
    "AltLeft": "alt_l", "AltRight": "alt_r",
    "MetaLeft": "cmd", "MetaRight": "cmd",
}
_JS_KEY = {}
for _code, _attr in _JS_SPECIAL.items():
    _k = getattr(Key, _attr, None)
    if _k is not None:
        _JS_KEY[_code] = _k
for _i in range(1, 13):
    _k = getattr(Key, "f%d" % _i, None)
    if _k is not None:
        _JS_KEY["F%d" % _i] = _k
_JS_PUNCT = {
    "Minus": "-", "Equal": "=", "BracketLeft": "[", "BracketRight": "]",
    "Backslash": "\\", "Semicolon": ";", "Quote": "'", "Backquote": "`",
    "Comma": ",", "Period": ".", "Slash": "/",
}


def js_to_key(code):
    if code in _JS_KEY:
        return _JS_KEY[code]
    if code.startswith("Key") and len(code) == 4:
        return KeyCode.from_char(code[3].lower())
    if code.startswith("Digit") and len(code) == 6:
        return KeyCode.from_char(code[5])
    if code.startswith("Numpad") and code[6:].isdigit():
        return KeyCode.from_char(code[6])
    if code in _JS_PUNCT:
        return KeyCode.from_char(_JS_PUNCT[code])
    return None


def logical_size(monitor):
    if IS_MAC:
        try:
            import Quartz
            d = Quartz.CGMainDisplayID()
            return int(Quartz.CGDisplayPixelsWide(d)), int(Quartz.CGDisplayPixelsHigh(d))
        except Exception:
            pass
    return monitor["width"], monitor["height"]


LOGICAL = (1920, 1080)  # set at startup from the real screen


def handle_control(m):
    try:
        t = m.get("t")
        if t in ("mm", "md", "mu"):
            x, y = m["x"] * LOGICAL[0], m["y"] * LOGICAL[1]
            _mouse.position = (x, y)
            if t == "md":
                _mouse.press(_BTN.get(m.get("b", 0), Button.left))
            elif t == "mu":
                _mouse.release(_BTN.get(m.get("b", 0), Button.left))
        elif t == "scroll":
            _mouse.scroll(m.get("dx", 0), m.get("dy", 0))
        elif t in ("kd", "ku"):
            k = js_to_key(m.get("code", ""))
            if k is not None:
                (_kbd.press if t == "kd" else _kbd.release)(k)
    except Exception as e:  # noqa: BLE001
        print("[host] control error:", e)


# ---- media tracks ---------------------------------------------------------
class ScreenTrack(VideoStreamTrack):
    """Grabs the screen on a dedicated thread; aiortc paces recv() to ~30fps."""

    def __init__(self, monitor, max_width):
        super().__init__()
        self._monitor = monitor
        self._max_width = max_width
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        self._sct = None
        self._mon = None
        self._tw = self._th = None

    def _grab(self):
        if self._sct is None:
            self._sct = mss.mss()
            self._mon = self._sct.monitors[self._monitor]
            w, h = self._mon["width"], self._mon["height"]
            tw = self._max_width if (self._max_width and w > self._max_width) else w
            self._tw = tw - tw % 2
            self._th = (round(h * self._tw / w)) // 2 * 2
        shot = self._sct.grab(self._mon)
        img = np.frombuffer(shot.bgra, np.uint8).reshape(shot.height, shot.width, 4)
        vf = VideoFrame.from_ndarray(img, format="bgra")
        if (self._tw, self._th) != (shot.width, shot.height):
            vf = vf.reformat(width=self._tw, height=self._th, format="yuv420p")
        else:
            vf = vf.reformat(format="yuv420p")
        return vf

    async def recv(self):
        pts, time_base = await self.next_timestamp()
        loop = asyncio.get_event_loop()
        frame = await loop.run_in_executor(self._pool, self._grab)
        frame.pts = pts
        frame.time_base = time_base
        return frame


class MicTrack(AudioStreamTrack):
    """Captures 48kHz stereo s16 audio; emits 20ms (960-sample) frames."""

    def __init__(self, device=None):
        super().__init__()
        import sounddevice as sd
        self._q = queue.Queue(maxsize=50)
        self._buf = np.zeros((0, 2), np.int16)
        self._stream = sd.InputStream(
            samplerate=48000, channels=2, dtype="int16", blocksize=960,
            device=device, callback=self._cb,
        )
        self._stream.start()

    def _cb(self, indata, frames, time_info, status):
        try:
            self._q.put_nowait(indata.copy())
        except queue.Full:
            pass

    async def recv(self):
        pts, time_base = await self.next_timestamp()
        while self._buf.shape[0] < 960:
            try:
                self._buf = np.concatenate([self._buf, self._q.get_nowait()])
            except queue.Empty:
                self._buf = np.concatenate([self._buf, np.zeros((960, 2), np.int16)])
        out = self._buf[:960]
        self._buf = self._buf[960:]
        frame = AudioFrame.from_ndarray(out.reshape(1, -1), format="s16", layout="stereo")
        frame.sample_rate = 48000
        frame.pts = pts
        frame.time_base = time_base
        return frame


# ---- ICE config (fetched from the relay) ----------------------------------
def config_url(signal_ws_url):
    u = signal_ws_url.replace("wss://", "https://").replace("ws://", "http://")
    if u.endswith("/ws"):
        u = u[:-3]
    return u.rstrip("/") + "/config"


async def fetch_ice(session, signal_ws_url):
    try:
        async with session.get(config_url(signal_ws_url), timeout=5) as r:
            data = await r.json()
        servers = []
        for s in data.get("iceServers", []):
            servers.append(RTCIceServer(
                urls=s["urls"], username=s.get("username"), credential=s.get("credential")))
        if servers:
            print("[host] ICE servers from relay:", [s.urls for s in servers])
            return servers
    except Exception as e:  # noqa: BLE001
        print("[host] couldn't fetch ICE config (%s); using STUN only" % e.__class__.__name__)
    return [RTCIceServer(urls=[DEFAULT_STUN])]


# ---- peer connection per browser ------------------------------------------
def build_pc(ice_servers):
    # NB: aiortc 1.16 supports only iceTransportPolicy="all" ("relay" raises
    # KeyError). Fast connect instead comes from the relay serving TURN-only:
    # with no (often unreachable) STUN server to wait on, gathering drops from
    # ~5s to ~0.4s. TURN already supplies the reflexive address.
    pc = RTCPeerConnection(RTCConfiguration(ice_servers))

    @pc.on("datachannel")
    def on_datachannel(channel):
        @channel.on("message")
        def on_message(message):
            try:
                handle_control(json.loads(message))
            except Exception as e:  # noqa: BLE001
                print("[host] bad control msg:", e)

    @pc.on("connectionstatechange")
    async def on_state():
        print("[host] connection:", pc.connectionState)

    return pc


async def run(args):
    global LOGICAL
    with mss.mss() as sct:
        LOGICAL = logical_size(sct.monitors[args.monitor])
    print("[host] logical screen:", LOGICAL)

    async with aiohttp.ClientSession() as session:
        while True:
            try:
                ice = await fetch_ice(session, args.signal)
                async with session.ws_connect(args.signal + "?role=host") as ws:
                    print("[host] connected to relay:", args.signal)
                    pc = None
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            continue
                        data = json.loads(msg.data)
                        if data.get("type") == "offer":
                            if pc is not None:
                                await pc.close()
                            pc = build_pc(ice)
                            await pc.setRemoteDescription(
                                RTCSessionDescription(data["sdp"], "offer"))
                            pc.addTrack(ScreenTrack(args.monitor, args.max_width))
                            if args.audio:
                                try:
                                    pc.addTrack(MicTrack(args.audio_device))
                                    print("[host] audio track added")
                                except Exception as e:  # noqa: BLE001
                                    print("[host] mic unavailable, no audio:", e)
                            answer = await pc.createAnswer()
                            await pc.setLocalDescription(answer)  # waits for ICE gather
                            await ws.send_json({"type": "answer",
                                                "sdp": pc.localDescription.sdp})
                            print("[host] sent answer; streaming")
            except (aiohttp.ClientError, OSError) as e:
                print("[host] relay connection failed (%s) — retry in 2s" % e.__class__.__name__)
                await asyncio.sleep(2)


def parse():
    p = argparse.ArgumentParser(description="RemoteShare WebRTC host")
    p.add_argument("--signal", default=DEFAULT_SIGNAL,
                   help="relay ws URL (default: %(default)s)")
    p.add_argument("--monitor", type=int, default=1, help="1=primary; 0=all monitors")
    p.add_argument("--max-width", type=int, default=1600,
                   help="cap capture width (px); software encoder, keep modest. 0=native")
    p.add_argument("--audio", action=argparse.BooleanOptionalAction, default=True,
                   help="stream audio from the default input device (ON by default; "
                        "--no-audio to disable). Falls back to video-only if capture fails.")
    p.add_argument("--audio-device", default=None, help="input device index/name")
    return p.parse_args()


if __name__ == "__main__":
    try:
        asyncio.run(run(parse()))
    except KeyboardInterrupt:
        pass
