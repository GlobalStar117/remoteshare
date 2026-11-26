"""RemoteShare HOST: the computer being shared (macOS or Windows).

Streams this computer's screen (+ audio) to a browser over WebRTC and injects
the mouse/keyboard the browser sends back on a data channel.

It dials OUT to the relay (relay.py, on a reachable box), so the host needs no
open ports. Every viewer must know this host's password: the browser and the
host sign their WebRTC offer/answer with a key derived from it, so the relay
(or anyone on the network) can neither control the host nor impersonate it.

    python host.py                      # baked-in relay, audio on
    python host.py --signal ws://<relay-host>:8080/ws
    python host.py --new-password       # rotate the password
    python host.py --view-only          # screen only, ignore mouse/keyboard

macOS: grant Screen Recording + Accessibility (+ Microphone for audio) to the
app that runs this (Terminal, or python for the background agent).
Windows: nothing to grant; run as administrator to control admin windows.
Requires Python 3.10+.
"""
import argparse
import asyncio
import collections
import concurrent.futures
import fractions
import hashlib
import hmac
import json
import os
import platform
import queue
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import warnings
from pathlib import Path

VERSION = "2.0"
SYSTEM = platform.system()
IS_MAC = SYSTEM == "Darwin"
IS_WIN = SYSTEM == "Windows"
OS_NAME = "mac" if IS_MAC else "windows" if IS_WIN else "linux"
HERE = Path(__file__).resolve().parent

if IS_WIN:
    # Physical pixels everywhere: without this, scaled displays (125%, 150%...)
    # make capture and mouse coordinates disagree.
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor aware
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

if IS_MAC:
    # No Dock icon: declare this process a background accessory BEFORE
    # pynput/Quartz turn it into a foreground GUI app. Injection still works.
    try:
        from AppKit import NSApplication, NSApplicationActivationPolicyProhibited
        NSApplication.sharedApplication().setActivationPolicy_(
            NSApplicationActivationPolicyProhibited)
    except Exception:
        pass

warnings.filterwarnings("ignore", category=DeprecationWarning, module="mss")

import numpy as np
import mss
import aiohttp
from av import VideoFrame, AudioFrame
from aiortc import (RTCPeerConnection, RTCSessionDescription, RTCConfiguration,
                    RTCIceServer, MediaStreamTrack)
from aiortc.mediastreams import MediaStreamError, VIDEO_TIME_BASE, VIDEO_CLOCK_RATE
from pynput.mouse import Controller as MouseController, Button
from pynput.keyboard import Controller as KeyboardController, Key, KeyCode

# Relay the host dials by default, so you can just run `python host.py`.
# Override per-run with --signal, or persistently with env REMOTESHARE_SIGNAL.
DEFAULT_SIGNAL = os.environ.get("REMOTESHARE_SIGNAL", "ws://43.224.182.175:8080/ws")
DEFAULT_STUN = "stun:stun.l.google.com:19302"
CONF_DIR = Path(os.environ.get("REMOTESHARE_HOME") or (Path.home() / ".remoteshare"))
CONF_FILE = CONF_DIR / "host.json"
PBKDF2_ITERATIONS = 150000         # must match viewer.html
PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"   # no 0/o, 1/l/i
MSS = getattr(mss, "MSS", None) or mss.mss


def log(*a):
    print("[host]", *a, flush=True)


# ---- password / auth -------------------------------------------------------
def gen_password():
    s = "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(12))
    return "-".join(s[i:i + 4] for i in range(0, 12, 4))


def load_conf():
    try:
        return json.loads(CONF_FILE.read_text("utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as e:  # noqa: BLE001
        log("warning: couldn't read %s (%s); starting fresh" % (CONF_FILE, e))
        return {}


def save_conf(conf):
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONF_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(conf, indent=2), "utf-8")
    if not IS_WIN:
        os.chmod(tmp, 0o600)
    os.replace(tmp, CONF_FILE)


def derive_key(password, name):
    """PBKDF2 so a sniffed handshake can't be brute-forced cheaply."""
    return hashlib.pbkdf2_hmac("sha256", password.strip().encode("utf-8"),
                               ("remoteshare:v1:" + name).encode("utf-8"),
                               PBKDF2_ITERATIONS, 32)


def sign(key, *parts):
    return hmac.new(key, "\n".join(parts).encode("utf-8"), hashlib.sha256).hexdigest()


def default_name():
    n = socket.gethostname().split(".")[0].strip() or "host"
    return n[:40]


# ---- keyboard maps (JS KeyboardEvent.code -> platform key) -----------------
# Named keys understood by pynput on Windows / Linux.
NAMED = {
    "Enter": "enter", "NumpadEnter": "enter", "Backspace": "backspace", "Tab": "tab",
    "Space": "space", "Escape": "esc", "Delete": "delete", "Insert": "insert",
    "Home": "home", "End": "end", "PageUp": "page_up", "PageDown": "page_down",
    "ArrowUp": "up", "ArrowDown": "down", "ArrowLeft": "left", "ArrowRight": "right",
    "CapsLock": "caps_lock", "NumLock": "num_lock", "ScrollLock": "scroll_lock",
    "Pause": "pause", "PrintScreen": "print_screen", "ContextMenu": "menu",
    "ShiftLeft": "shift_l", "ShiftRight": "shift_r",
    "ControlLeft": "ctrl_l", "ControlRight": "ctrl_r",
    "AltLeft": "alt_l", "AltRight": "alt_r", "MetaLeft": "cmd_l", "MetaRight": "cmd_r",
    "AudioVolumeMute": "media_volume_mute", "AudioVolumeDown": "media_volume_down",
    "AudioVolumeUp": "media_volume_up", "MediaPlayPause": "media_play_pause",
    "MediaTrackNext": "media_next", "MediaTrackPrevious": "media_previous",
}
NAMED.update({"F%d" % i: "f%d" % i for i in range(1, 25)})

PUNCT = {
    "Minus": "-", "Equal": "=", "BracketLeft": "[", "BracketRight": "]",
    "Backslash": "\\", "Semicolon": ";", "Quote": "'", "Backquote": "`",
    "Comma": ",", "Period": ".", "Slash": "/", "IntlBackslash": "\\",
    "NumpadMultiply": "*", "NumpadAdd": "+", "NumpadSubtract": "-",
    "NumpadDecimal": ".", "NumpadDivide": "/", "NumpadEqual": "=", "NumpadComma": ",",
}

# Windows virtual-key codes (US-layout meaning) for character keys.
WIN_VK = {"Key" + chr(c): c for c in range(0x41, 0x5B)}
WIN_VK.update({"Digit%d" % d: 0x30 + d for d in range(10)})
WIN_VK.update({"Numpad%d" % d: 0x60 + d for d in range(10)})
WIN_VK.update({
    "NumpadMultiply": 0x6A, "NumpadAdd": 0x6B, "NumpadComma": 0x6C,
    "NumpadSubtract": 0x6D, "NumpadDecimal": 0x6E,
    "Semicolon": 0xBA, "Equal": 0xBB, "Comma": 0xBC, "Minus": 0xBD, "Period": 0xBE,
    "Slash": 0xBF, "Backquote": 0xC0, "BracketLeft": 0xDB, "Backslash": 0xDC,
    "BracketRight": 0xDD, "Quote": 0xDE, "IntlBackslash": 0xE2,
})
WIN_VK_EXTENDED = {"NumpadDivide": 0x6F, "NumpadEnter": 0x0D}

# macOS virtual key codes (physical ANSI positions, Carbon kVK_*).
MAC_VK = {
    "KeyA": 0x00, "KeyS": 0x01, "KeyD": 0x02, "KeyF": 0x03, "KeyH": 0x04, "KeyG": 0x05,
    "KeyZ": 0x06, "KeyX": 0x07, "KeyC": 0x08, "KeyV": 0x09, "IntlBackslash": 0x0A,
    "KeyB": 0x0B, "KeyQ": 0x0C, "KeyW": 0x0D, "KeyE": 0x0E, "KeyR": 0x0F, "KeyY": 0x10,
    "KeyT": 0x11, "Digit1": 0x12, "Digit2": 0x13, "Digit3": 0x14, "Digit4": 0x15,
    "Digit6": 0x16, "Digit5": 0x17, "Equal": 0x18, "Digit9": 0x19, "Digit7": 0x1A,
    "Minus": 0x1B, "Digit8": 0x1C, "Digit0": 0x1D, "BracketRight": 0x1E, "KeyO": 0x1F,
    "KeyU": 0x20, "BracketLeft": 0x21, "KeyI": 0x22, "KeyP": 0x23, "Enter": 0x24,
    "KeyL": 0x25, "KeyJ": 0x26, "Quote": 0x27, "KeyK": 0x28, "Semicolon": 0x29,
    "Backslash": 0x2A, "Comma": 0x2B, "Slash": 0x2C, "KeyN": 0x2D, "KeyM": 0x2E,
    "Period": 0x2F, "Tab": 0x30, "Space": 0x31, "Backquote": 0x32, "Backspace": 0x33,
    "Escape": 0x35, "CapsLock": 0x39, "F17": 0x40, "NumpadDecimal": 0x41,
    "NumpadMultiply": 0x43, "NumpadAdd": 0x45, "NumLock": 0x47, "NumpadDivide": 0x4B,
    "NumpadEnter": 0x4C, "NumpadSubtract": 0x4E, "F18": 0x4F, "F19": 0x50,
    "NumpadEqual": 0x51, "Numpad0": 0x52, "Numpad1": 0x53, "Numpad2": 0x54,
    "Numpad3": 0x55, "Numpad4": 0x56, "Numpad5": 0x57, "Numpad6": 0x58, "Numpad7": 0x59,
    "F20": 0x5A, "Numpad8": 0x5B, "Numpad9": 0x5C, "IntlYen": 0x5D, "IntlRo": 0x5E,
    "NumpadComma": 0x5F, "F5": 0x60, "F6": 0x61, "F7": 0x62, "F3": 0x63, "F8": 0x64,
    "F9": 0x65, "Lang2": 0x66, "F11": 0x67, "Lang1": 0x68, "F13": 0x69,
    "PrintScreen": 0x69, "F16": 0x6A, "F14": 0x6B, "ScrollLock": 0x6B, "F10": 0x6D,
    "ContextMenu": 0x6E, "F12": 0x6F, "F15": 0x71, "Pause": 0x71, "Insert": 0x72,
    "Home": 0x73, "PageUp": 0x74, "Delete": 0x75, "F4": 0x76, "End": 0x77, "F2": 0x78,
    "PageDown": 0x79, "F1": 0x7A, "ArrowLeft": 0x7B, "ArrowRight": 0x7C,
    "ArrowDown": 0x7D, "ArrowUp": 0x7E,
}
MAC_MODS = {"ShiftLeft": "shift", "ShiftRight": "shift_r", "ControlLeft": "ctrl",
            "ControlRight": "ctrl_r", "AltLeft": "alt", "AltRight": "alt_r",
            "MetaLeft": "cmd", "MetaRight": "cmd_r"}
MAC_MEDIA = {k: v for k, v in NAMED.items() if v.startswith("media_")}


def _pkey(attr):
    return getattr(Key, attr, None) if attr else None


# ---- input injection -------------------------------------------------------
class BaseInput:
    """Injects one viewer's mouse/keyboard (pynput), remembering what is held
    so that a dropped viewer never leaves a key or button stuck down."""

    BUTTONS = {0: Button.left, 1: Button.middle, 2: Button.right,
               3: getattr(Button, "x1", None), 4: getattr(Button, "x2", None)}

    def __init__(self):
        self.kbd = KeyboardController()
        self.mouse = MouseController()
        self.keys_down = {}          # JS code -> pynput key
        self.buttons_down = set()    # browser button numbers
        self.scroll_rem = [0.0, 0.0]

    def key_for(self, code):
        k = _pkey(NAMED.get(code))
        if k is not None:
            return k
        if code.startswith("Key") and len(code) == 4:
            return KeyCode.from_char(code[3].lower())
        if code.startswith("Digit") and len(code) == 6:
            return KeyCode.from_char(code[5])
        if code.startswith("Numpad") and code[6:].isdigit():
            return KeyCode.from_char(code[6:])
        if code in PUNCT:
            return KeyCode.from_char(PUNCT[code])
        return None

    def key(self, code, down):
        if down:
            k = self.keys_down.get(code) or self.key_for(code)
            if k is None:
                return
            self.kbd.press(k)          # repeats while held = OS autorepeat
            self.keys_down[code] = k
        else:
            k = self.keys_down.pop(code, None)
            if k is not None:
                self.kbd.release(k)

    def type_text(self, text):
        """Types arbitrary Unicode text (any host keyboard layout)."""
        for ch in text:
            if ch == "\r":
                continue
            try:
                self.kbd.type(ch)
            except Exception:  # noqa: BLE001  (unsupported character)
                pass
            time.sleep(0.004)

    def move(self, x, y):
        self.mouse.position = (x, y)

    def button(self, b, down, clicks=1):
        btn = self.BUTTONS.get(b)
        if btn is None:
            return
        if down:
            self.buttons_down.add(b)
            self.mouse.press(btn)
        else:
            self.buttons_down.discard(b)
            self.mouse.release(btn)

    def scroll(self, dx, dy):
        # Browser pixels -> notches (~100 px per notch); keep the remainder so
        # slow trackpad scrolls still add up.
        self.scroll_rem[0] += dx / 100.0
        self.scroll_rem[1] += -dy / 100.0
        nx, ny = int(self.scroll_rem[0]), int(self.scroll_rem[1])
        self.scroll_rem[0] -= nx
        self.scroll_rem[1] -= ny
        if nx or ny:
            self.mouse.scroll(nx, ny)

    def release_all(self):
        for code in list(self.keys_down):
            try:
                self.key(code, False)
            except Exception:  # noqa: BLE001
                pass
        self.keys_down.clear()
        for b in list(self.buttons_down):
            try:
                self.button(b, False)
            except Exception:  # noqa: BLE001
                pass
        self.buttons_down.clear()


class WinInput(BaseInput):
    """Windows: virtual-key codes (so Ctrl+C etc. work on any layout) and
    smooth, high-resolution wheel events via SendInput."""

    def __init__(self):
        super().__init__()
        import ctypes
        from ctypes import wintypes

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                        ("mouseData", wintypes.LONG), ("dwFlags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

        class INPUT(ctypes.Structure):     # MOUSEINPUT is the union's largest member
            _fields_ = [("type", wintypes.DWORD), ("mi", MOUSEINPUT)]

        user32 = ctypes.WinDLL("user32", use_last_error=True)  # private handle
        self._send_input = user32.SendInput
        self._send_input.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
        self._send_input.restype = wintypes.UINT
        self._INPUT, self._MOUSEINPUT, self._ctypes = INPUT, MOUSEINPUT, ctypes

    def key_for(self, code):
        if code in WIN_VK_EXTENDED:
            ext = getattr(KeyCode, "_from_ext", None)
            vk = WIN_VK_EXTENDED[code]
            return ext(vk) if ext else KeyCode.from_vk(vk)
        k = _pkey(NAMED.get(code))
        if k is not None:
            return k
        vk = WIN_VK.get(code)
        return KeyCode.from_vk(vk) if vk else None

    def _wheel(self, flag, amount):
        inp = self._INPUT(type=0, mi=self._MOUSEINPUT(0, 0, amount, flag, 0, 0))
        self._send_input(1, self._ctypes.byref(inp), self._ctypes.sizeof(inp))

    def scroll(self, dx, dy):
        # 120 units = one notch = ~100 browser px; apps accept fractions of it.
        self.scroll_rem[0] += dx * 1.2
        self.scroll_rem[1] += -dy * 1.2
        nx, ny = int(self.scroll_rem[0]), int(self.scroll_rem[1])
        self.scroll_rem[0] -= nx
        self.scroll_rem[1] -= ny
        if ny:
            self._wheel(0x0800, ny)    # MOUSEEVENTF_WHEEL (positive = up)
        if nx:
            self._wheel(0x01000, nx)   # MOUSEEVENTF_HWHEEL (positive = right)


class MacInput(BaseInput):
    """macOS: Quartz mouse events with click count (double-click works) and
    the held modifiers (Shift/Cmd-click work); pixel-precise scrolling;
    physical key codes for the keyboard."""

    def __init__(self):
        super().__init__()
        import Quartz as Q
        self.Q = Q
        self.btn = {
            0: (Q.kCGEventLeftMouseDown, Q.kCGEventLeftMouseUp, Q.kCGEventLeftMouseDragged, Q.kCGMouseButtonLeft),
            2: (Q.kCGEventRightMouseDown, Q.kCGEventRightMouseUp, Q.kCGEventRightMouseDragged, Q.kCGMouseButtonRight),
            1: (Q.kCGEventOtherMouseDown, Q.kCGEventOtherMouseUp, Q.kCGEventOtherMouseDragged, Q.kCGMouseButtonCenter),
            3: (Q.kCGEventOtherMouseDown, Q.kCGEventOtherMouseUp, Q.kCGEventOtherMouseDragged, 3),
            4: (Q.kCGEventOtherMouseDown, Q.kCGEventOtherMouseUp, Q.kCGEventOtherMouseDragged, 4),
        }
        self.modmask = (Q.kCGEventFlagMaskShift | Q.kCGEventFlagMaskControl |
                        Q.kCGEventFlagMaskAlternate | Q.kCGEventFlagMaskCommand)
        self.clicks = 1
        loc = Q.CGEventGetLocation(Q.CGEventCreate(None))
        self.pos = (loc.x, loc.y)

    def key_for(self, code):
        if code in MAC_MODS:
            return _pkey(MAC_MODS[code])
        if code in MAC_MEDIA:
            return _pkey(MAC_MEDIA[code])
        vk = MAC_VK.get(code)
        return KeyCode.from_vk(vk) if vk is not None else None

    def _post(self, ev):
        Q = self.Q
        with self.kbd.modifiers as mods:
            f = 0
            if Key.shift in mods:
                f |= Q.kCGEventFlagMaskShift
            if Key.ctrl in mods:
                f |= Q.kCGEventFlagMaskControl
            if Key.alt in mods:
                f |= Q.kCGEventFlagMaskAlternate
            if Key.cmd in mods:
                f |= Q.kCGEventFlagMaskCommand
        Q.CGEventSetFlags(ev, (Q.CGEventGetFlags(ev) & ~self.modmask) | f)
        Q.CGEventPost(Q.kCGHIDEventTap, ev)

    def move(self, x, y):
        Q = self.Q
        self.pos = (x, y)
        held = next((b for b in (0, 2, 1, 3, 4) if b in self.buttons_down), None)
        if held is None:
            ev = Q.CGEventCreateMouseEvent(None, Q.kCGEventMouseMoved, self.pos, 0)
        else:
            d = self.btn[held]
            ev = Q.CGEventCreateMouseEvent(None, d[2], self.pos, d[3])
            Q.CGEventSetIntegerValueField(ev, Q.kCGMouseEventClickState, self.clicks)
        self._post(ev)

    def button(self, b, down, clicks=1):
        Q = self.Q
        d = self.btn.get(b)
        if d is None:
            return
        if down:
            self.buttons_down.add(b)
            self.clicks = max(1, min(int(clicks or 1), 5))
        else:
            self.buttons_down.discard(b)
        ev = Q.CGEventCreateMouseEvent(None, d[0] if down else d[1], self.pos, d[3])
        Q.CGEventSetIntegerValueField(ev, Q.kCGMouseEventClickState, self.clicks)
        self._post(ev)

    def scroll(self, dx, dy):
        Q = self.Q
        self.scroll_rem[0] += -dx
        self.scroll_rem[1] += -dy
        nx, ny = int(self.scroll_rem[0]), int(self.scroll_rem[1])
        self.scroll_rem[0] -= nx
        self.scroll_rem[1] -= ny
        if nx or ny:
            ev = Q.CGEventCreateScrollWheelEvent(None, Q.kCGScrollEventUnitPixel, 2, ny, nx)
            self._post(ev)


def make_input():
    return MacInput() if IS_MAC else WinInput() if IS_WIN else BaseInput()


# ---- screen ----------------------------------------------------------------
def list_monitors():
    with MSS() as sct:
        return [dict(m) for m in sct.monitors]


def resolve_monitor(index, monitors):
    """index None/-1 -> primary; 0 -> all screens; n -> screen n."""
    if index is not None and 0 <= index < len(monitors):
        return index
    for i, m in enumerate(monitors[1:], 1):
        if m.get("is_primary"):
            return i
    if IS_WIN:      # the primary display always sits at (0, 0) on Windows
        for i, m in enumerate(monitors[1:], 1):
            if m["left"] == 0 and m["top"] == 0:
                return i
    return 1 if len(monitors) > 1 else 0


class ScreenTrack(MediaStreamTrack):
    """Captures one monitor on a dedicated thread at a steady frame rate.

    `geom` is the captured area in the host's input coordinate space (points
    on macOS, physical pixels on Windows), used to map the viewer's mouse."""

    kind = "video"

    def __init__(self, monitor, max_width, fps):
        super().__init__()
        self.max_width = max_width
        self.fps = max(1, min(int(fps), 60))
        self.monitors = list_monitors()
        self.index = resolve_monitor(monitor, self.monitors)
        self.geom = self.monitors[self.index]
        self._want = self.index
        self._pool = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="capture")
        self._sct = None
        self._refreshed = 0.0
        self._last = None
        self._err_at = 0.0
        self._t0 = None
        self._next = 0.0

    def select(self, index):
        self._want = index

    def _refresh(self):
        if self._sct is not None:
            self._sct.close()
        self._sct = MSS()               # fresh instance = fresh monitor layout
        self.monitors = [dict(m) for m in self._sct.monitors]
        if not 0 <= self._want < len(self.monitors):
            self._want = resolve_monitor(None, self.monitors)
        self.index = self._want
        self.geom = self.monitors[self.index]
        self._refreshed = time.monotonic()

    def _grab(self):
        try:
            if (self._sct is None or self._want != self.index
                    or time.monotonic() - self._refreshed > 3):
                self._refresh()
            shot = self._sct.grab(self.geom)
            img = np.frombuffer(shot.raw, np.uint8).reshape(shot.height, shot.width, 4)
            vf = VideoFrame.from_ndarray(img, format="bgra")
            tw = shot.width
            if self.max_width and tw > self.max_width:
                tw = self.max_width
            tw -= tw % 2
            th = max(2, round(shot.height * tw / shot.width) // 2 * 2)
            if (tw, th) != (shot.width, shot.height):
                vf = vf.reformat(width=tw, height=th, format="yuv420p", interpolation="AREA")
            else:
                vf = vf.reformat(format="yuv420p")
            self._last = vf
            return vf
        except Exception as e:  # noqa: BLE001  (screen locked, display unplugged...)
            if time.monotonic() - self._err_at > 10:
                log("capture error (%s: %s); retrying" % (e.__class__.__name__, e))
                self._err_at = time.monotonic()
            try:
                if self._sct is not None:
                    self._sct.close()
            except Exception:  # noqa: BLE001
                pass
            self._sct = None
            if self._last is not None:
                return self._last
            return VideoFrame.from_ndarray(np.zeros((360, 640, 3), np.uint8), format="rgb24")

    async def recv(self):
        if self.readyState != "live":
            raise MediaStreamError
        now = time.monotonic()
        if self._t0 is None:
            self._t0 = self._next = now
        else:
            self._next += 1.0 / self.fps
            delay = self._next - now
            if delay > 0:
                await asyncio.sleep(delay)
            elif delay < -0.25:          # fell behind: don't burst to catch up
                self._next = now
        frame = await asyncio.get_running_loop().run_in_executor(self._pool, self._grab)
        frame.pts = int((time.monotonic() - self._t0) * VIDEO_CLOCK_RATE)
        frame.time_base = VIDEO_TIME_BASE
        return frame

    def stop(self):
        super().stop()

        def close():
            if self._sct is not None:
                self._sct.close()
                self._sct = None
        try:
            self._pool.submit(close)
            self._pool.shutdown(wait=False)
        except RuntimeError:
            pass


# ---- audio -----------------------------------------------------------------
RATE, BLOCK = 48000, 960            # 20 ms stereo s16 frames for Opus
SILENCE = np.zeros((BLOCK, 2), np.int16)


class AudioHub:
    """One shared capture feeding every connected viewer. Starts with the
    first viewer, stops (mic light off) when the last one leaves.

    source: 'system' = what the host is playing (Windows loopback),
            'mic'    = default/selected input device (macOS: pick BlackHole
                       here to send system sound), 'auto' = system on Windows,
                       mic elsewhere."""

    def __init__(self, source, device):
        self.source, self.device = source, device
        self.subs = set()
        self.lock = threading.Lock()
        self.active = None
        self._stream = None
        self._thread = None
        self._stop = None
        self._buf = np.zeros((0, 2), np.int16)

    def subscribe(self):
        q = queue.Queue(maxsize=12)
        with self.lock:
            if not self.subs:
                self._start()
            self.subs.add(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.subs.discard(q)
            if not self.subs:
                self._halt()

    def _emit(self, stereo_i16):
        self._buf = np.concatenate([self._buf, stereo_i16]) if len(self._buf) else stereo_i16
        while len(self._buf) >= BLOCK:
            block, self._buf = self._buf[:BLOCK], self._buf[BLOCK:]
            for q in list(self.subs):
                try:
                    q.put_nowait(block)
                except queue.Full:                 # viewer lagging: drop oldest
                    try:
                        q.get_nowait()
                        q.put_nowait(block)
                    except (queue.Empty, queue.Full):
                        pass

    def _start(self):
        self._buf = np.zeros((0, 2), np.int16)
        src = self.source
        if src == "auto":
            src = "system" if IS_WIN else "mic"
        if src == "system" and IS_WIN:
            try:
                self._start_loopback()
                self.active = "system sound"
                return
            except Exception as e:  # noqa: BLE001
                log("system sound unavailable (%s); using the microphone" % e)
        device = self.device
        if src == "system" and IS_MAC and device is None:
            device = self._find_input("BlackHole")
            if device is None:
                log("no BlackHole device found (see README > Audio); using the default input")
        self._start_mic(device)

    @staticmethod
    def _find_input(word):
        import sounddevice as sd
        for i, d in enumerate(sd.query_devices()):
            if d["max_input_channels"] > 0 and word.lower() in d["name"].lower():
                return i
        return None

    def _start_mic(self, device):
        import sounddevice as sd
        import av
        info = sd.query_devices(device, "input")
        ch = max(1, min(2, int(info["max_input_channels"])))
        rate = int(info["default_samplerate"]) or RATE
        layout = "stereo" if ch == 2 else "mono"
        resampler = av.AudioResampler(format="s16", layout="stereo", rate=RATE)

        def callback(indata, frames, time_info, status):
            try:
                f = AudioFrame.from_ndarray(indata.reshape(1, -1).copy(), format="s16", layout=layout)
                f.sample_rate = rate
                for out in resampler.resample(f):
                    self._emit(out.to_ndarray().reshape(-1, 2))
            except Exception:  # noqa: BLE001
                pass

        self._stream = sd.InputStream(samplerate=rate, channels=ch, dtype="int16",
                                      blocksize=max(1, rate // 100), device=device,
                                      callback=callback)
        self._stream.start()
        self.active = "input: %s" % info["name"]

    def _start_loopback(self):
        stop, ready, err = threading.Event(), threading.Event(), []

        def run():
            import ctypes
            try:
                # Import FIRST: soundcard initialises COM itself on import and
                # raises if this thread already did.
                import soundcard as sc
            except Exception as e:  # noqa: BLE001
                err.append(e)
                ready.set()
                return
            # Its import re-enables its warnings, so filter them afterwards.
            warnings.filterwarnings("ignore", message=".*discontinuity.*")
            # Later capture threads need COM too (S_OK or S_FALSE both count).
            com = ctypes.windll.ole32.CoInitializeEx(None, 0) in (0, 1)
            try:
                while not stop.is_set():
                    try:
                        spk = sc.default_speaker()
                        # exact id: a same-named mic (headsets) must not win
                        mic = sc.get_microphone(id=spk.id, include_loopback=True)
                        with mic.recorder(samplerate=RATE, channels=2) as rec:
                            if not ready.is_set():
                                ready.set()
                            else:
                                log("system sound: now capturing \"%s\"" % spk.name)
                            checked = time.monotonic()
                            while not stop.is_set():
                                data = rec.record(numframes=BLOCK)
                                pcm = (np.clip(data, -1.0, 1.0) * 32767).astype(np.int16)
                                if pcm.ndim == 1:
                                    pcm = pcm.reshape(-1, 1)
                                if pcm.shape[1] == 1:
                                    pcm = np.repeat(pcm, 2, axis=1)
                                self._emit(pcm[:, :2])
                                if time.monotonic() - checked > 2:   # follow output changes
                                    checked = time.monotonic()
                                    if sc.default_speaker().id != spk.id:
                                        break
                    except Exception as e:  # noqa: BLE001  (device unplugged...)
                        if not ready.is_set():
                            err.append(e)
                            ready.set()
                            return
                        log("system sound capture interrupted (%s); retrying" % e)
                        stop.wait(1.0)
            finally:
                if com:
                    ctypes.windll.ole32.CoUninitialize()

        self._stop = stop
        self._thread = threading.Thread(target=run, name="loopback", daemon=True)
        self._thread.start()
        ready.wait(8)
        if err or not ready.is_set():
            stop.set()
            raise err[0] if err else RuntimeError("loopback start timed out")

    def _halt(self):
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:  # noqa: BLE001
                pass
            self._stream = None
        if self._stop is not None:
            self._stop.set()
            self._stop = None
        self._thread = None


class AudioTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(self, hub):
        super().__init__()
        self.hub = hub
        self.q = hub.subscribe()
        self._t0 = None
        self._ts = 0
        self._primed = False

    async def recv(self):
        if self.readyState != "live":
            raise MediaStreamError
        now = time.monotonic()
        if self._t0 is None:
            self._t0 = now
        else:
            self._ts += BLOCK
            wait = self._t0 + self._ts / RATE - now
            if wait > 0:
                await asyncio.sleep(wait)
            elif wait < -0.2:
                self._t0 = now - self._ts / RATE
        # small jitter buffer: start once 2 blocks are queued, cap at ~100 ms
        if not self._primed and self.q.qsize() >= 2:
            self._primed = True
        while self.q.qsize() > 5:
            try:
                self.q.get_nowait()
            except queue.Empty:
                break
        block = SILENCE
        if self._primed:
            try:
                block = self.q.get_nowait()
            except queue.Empty:
                self._primed = False
        frame = AudioFrame.from_ndarray(block.reshape(1, -1), format="s16", layout="stereo")
        frame.sample_rate = RATE
        frame.pts = self._ts
        frame.time_base = fractions.Fraction(1, RATE)
        return frame

    def stop(self):
        if self.readyState == "live":
            self.hub.unsubscribe(self.q)
        super().stop()


# ---- one viewer ------------------------------------------------------------
class Session:
    def __init__(self, host, vid):
        self.host, self.vid = host, vid
        self.args = host.args
        self.pc = RTCPeerConnection(RTCConfiguration(host.ice))
        self.video = None
        self.audio = None
        self.channel = None
        self.input = None if self.args.view_only else make_input()
        self.typer = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="type")
        self.connected = False
        self.closed = False
        self.last_seen = time.monotonic()

        @self.pc.on("datachannel")
        def on_datachannel(channel):
            self.channel = channel
            self.last_seen = time.monotonic()

            @channel.on("message")
            def on_message(message):
                self.last_seen = time.monotonic()
                self.on_message(message)

            @channel.on("close")
            def on_close():
                asyncio.ensure_future(self.close())
            self.send_hello()
            asyncio.ensure_future(self.watchdog())

        @self.pc.on("connectionstatechange")
        async def on_state():
            st = self.pc.connectionState
            if st == "connected" and not self.connected:
                self.connected = True
                log("viewer %s connected (%d active)" % (self.vid[:6], len(self.host.sessions)))
            elif st in ("failed", "closed"):
                await self.close()

    async def negotiate(self, offer_sdp):
        await self.pc.setRemoteDescription(RTCSessionDescription(offer_sdp, "offer"))
        self.video = ScreenTrack(self.args.monitor, self.args.max_width, self.args.fps)
        self.pc.addTrack(self.video)
        if self.host.audio_hub and "m=audio" in offer_sdp:
            try:
                self.audio = AudioTrack(self.host.audio_hub)
                self.pc.addTrack(self.audio)
            except Exception as e:  # noqa: BLE001
                log("audio unavailable, streaming video only:", e)
        answer = await self.pc.createAnswer()
        await self.pc.setLocalDescription(answer)     # waits for ICE gathering
        return self.pc.localDescription.sdp

    async def watchdog(self):
        """The viewer pings every 2 s. A closed tab, crashed browser or dead
        network then frees its slot in ~15 s instead of aiortc's ~30 s+."""
        while not self.closed:
            await asyncio.sleep(2)
            if not self.closed and time.monotonic() - self.last_seen > 15:
                log("viewer %s stopped responding" % self.vid[:6])
                await self.close()

    def send(self, obj):
        ch = self.channel
        if ch is not None and ch.readyState == "open":
            try:
                ch.send(json.dumps(obj))
            except Exception:  # noqa: BLE001
                pass

    def send_hello(self):
        v = self.video
        mons = [{"i": i, "w": m["width"], "h": m["height"],
                 "primary": i == resolve_monitor(None, v.monitors)}
                for i, m in enumerate(v.monitors)] if v else []
        self.send({"t": "hello", "name": self.host.name, "os": OS_NAME,
                   "version": VERSION, "viewOnly": self.input is None,
                   "monitors": mons, "monitor": v.index if v else 1,
                   "audio": self.host.audio_hub.active if self.host.audio_hub else None})

    def _point(self, m):
        g = self.video.geom
        nx = min(max(float(m.get("x", 0)), 0.0), 1.0)
        ny = min(max(float(m.get("y", 0)), 0.0), 1.0)
        return (g["left"] + min(nx * g["width"], g["width"] - 1),
                g["top"] + min(ny * g["height"], g["height"] - 1))

    def on_message(self, raw):
        try:
            m = json.loads(raw)
            t = m.get("t")
            if t == "monitor":
                self.video.select(int(m.get("i", 1)))
                asyncio.get_running_loop().call_later(0.5, self.send_hello)
                return
            if t == "ping":
                return
            if t == "bye":                        # viewer tab closing
                asyncio.ensure_future(self.close())
                return
            inp = self.input
            if inp is None or self.video is None:
                return
            if t in ("mm", "md", "mu"):
                if "x" in m and "y" in m:
                    inp.move(*self._point(m))
                if t != "mm":
                    inp.button(int(m.get("b", 0)), t == "md", int(m.get("n", 1)))
            elif t == "scroll":
                inp.scroll(float(m.get("dx", 0)), float(m.get("dy", 0)))
            elif t in ("kd", "ku"):
                inp.key(str(m.get("code", "")), t == "kd")
            elif t == "text":
                self.typer.submit(inp.type_text, str(m.get("s", ""))[:20000])
            elif t == "release":
                inp.release_all()
        except Exception as e:  # noqa: BLE001
            log("control error:", e)

    def release(self):
        if self.input is not None:
            try:
                self.input.release_all()
            except Exception:  # noqa: BLE001
                pass

    async def close(self):
        if self.closed:
            return
        self.closed = True
        self.release()
        for track in (self.video, self.audio):
            if track is not None:
                track.stop()
        self.typer.shutdown(wait=False)
        try:
            await self.pc.close()
        except Exception:  # noqa: BLE001
            pass
        if self.host.sessions.get(self.vid) is self:
            del self.host.sessions[self.vid]
        if self.connected:
            log("viewer %s disconnected" % self.vid[:6])


# ---- relay connection ------------------------------------------------------
def config_url(signal_ws_url):
    u = signal_ws_url.replace("wss://", "https://", 1).replace("ws://", "http://", 1)
    u = u.split("?")[0]
    if u.endswith("/ws"):
        u = u[:-3]
    return u.rstrip("/") + "/config"


def viewer_url(signal_ws_url):
    return config_url(signal_ws_url)[:-len("config")]


class Host:
    def __init__(self, args, name, key, host_id):
        self.args, self.name, self.key, self.host_id = args, name, key, host_id
        self.sessions = {}
        self.ice = [RTCIceServer(urls=[DEFAULT_STUN])]
        self.ice_at = 0.0
        self.seen = collections.deque(maxlen=512)
        self.failures = collections.deque()
        self.tasks = set()
        self.audio_hub = AudioHub(args.audio_source, args.audio_device) if args.audio else None

    async def refresh_ice(self, http, force=False):
        if not force and time.monotonic() - self.ice_at < 600:
            return
        try:
            async with http.get(config_url(self.args.signal),
                                timeout=aiohttp.ClientTimeout(total=5)) as r:
                data = await r.json(content_type=None)
            servers = [RTCIceServer(urls=s["urls"], username=s.get("username"),
                                    credential=s.get("credential"))
                       for s in data.get("iceServers", []) if s.get("urls")]
            if isinstance(data.get("iceServers"), list):     # [] = LAN only, fine
                self.ice = servers
                self.ice_at = time.monotonic()
        except Exception as e:  # noqa: BLE001
            if not self.ice_at:
                log("couldn't fetch ICE config (%s); using STUN only" % e.__class__.__name__)

    def locked_out(self):
        now = time.monotonic()
        while self.failures and now - self.failures[0] > 60:
            self.failures.popleft()
        return len(self.failures) >= 10

    async def handle_offer(self, ws, http, data):
        vid = str(data.get("from", ""))
        sdp, auth = data.get("sdp"), str(data.get("auth", "")).lower()

        async def reply(obj):
            obj["to"] = vid
            try:
                await ws.send_json(obj)
            except Exception:  # noqa: BLE001
                pass

        if not vid or not isinstance(sdp, str):
            return
        if self.locked_out():
            await reply({"type": "error", "reason": "locked"})
            return
        if not hmac.compare_digest(sign(self.key, "offer", sdp), auth):
            self.failures.append(time.monotonic())
            log("rejected a viewer: wrong password")
            await asyncio.sleep(1.0)                  # slow down guessing
            await reply({"type": "error", "reason": "auth"})
            return
        if auth in self.seen:
            await reply({"type": "error", "reason": "replay"})
            return
        self.seen.append(auth)

        old = self.sessions.pop(vid, None)
        if old is not None:
            await old.close()
        if len(self.sessions) >= self.args.max_viewers:
            await reply({"type": "error", "reason": "busy"})
            return
        await self.refresh_ice(http)
        session = Session(self, vid)
        self.sessions[vid] = session
        try:
            answer = await session.negotiate(sdp)
        except Exception as e:  # noqa: BLE001
            log("negotiation failed:", e)
            await session.close()
            await reply({"type": "error", "reason": "internal"})
            return
        await reply({"type": "answer", "sdp": answer,
                     "auth": sign(self.key, "answer", auth, answer)})

    def spawn(self, coro):
        t = asyncio.ensure_future(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    async def run(self):
        q = urllib.parse.urlencode({"role": "host", "name": self.name, "id": self.host_id,
                                    "os": OS_NAME, "v": VERSION})
        url = self.args.signal + ("&" if "?" in self.args.signal else "?") + q
        backoff = 1
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            while True:
                try:
                    await self.refresh_ice(http, force=True)
                    async with http.ws_connect(url, heartbeat=20, max_msg_size=4 << 20) as ws:
                        log("online at the relay as \"%s\"" % self.name)
                        backoff = 1
                        async for msg in ws:
                            if msg.type != aiohttp.WSMsgType.TEXT:
                                continue
                            try:
                                data = json.loads(msg.data)
                            except ValueError:
                                continue
                            t = data.get("type")
                            if t == "offer":
                                self.spawn(self.handle_offer(ws, http, data))
                            elif t == "bye":
                                s = self.sessions.get(str(data.get("from")))
                                if s is not None and not s.connected:
                                    self.spawn(s.close())
                            elif t == "error" and data.get("reason") == "name-taken":
                                log("the relay already has a different host named \"%s\"; "
                                    "start this one with --name <other-name>" % self.name)
                                backoff = 15
                    log("relay connection closed; reconnecting")
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    log("relay unreachable (%s); retry in %ds" % (e.__class__.__name__, backoff))
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

    async def shutdown(self):
        for s in list(self.sessions.values()):
            await s.close()


# ---- process management ----------------------------------------------------
class SingleInstance:
    """A lock file so two hosts on one machine don't fight over the relay."""

    def __init__(self):
        CONF_DIR.mkdir(parents=True, exist_ok=True)
        self.path = CONF_DIR / "host.lock"
        self.f = None

    def acquire(self, write_pid=True):
        f = open(self.path, "a+")
        try:
            if IS_WIN:
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            return False
        self.f = f
        if write_pid:
            (CONF_DIR / "host.pid").write_text(str(os.getpid()))
        return True

    def release(self):
        if self.f is not None:
            if IS_WIN:                  # unlock explicitly: close-time unlock can lag
                import msvcrt
                try:
                    self.f.seek(0)
                    msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            self.f.close()
            self.f = None


def running_pid():
    """PID of the running host, or None (lock is free)."""
    lock = SingleInstance()
    if lock.acquire(write_pid=False):
        lock.release()
        return None
    try:
        return int((CONF_DIR / "host.pid").read_text().strip())
    except Exception:  # noqa: BLE001
        return -1


STOP_FILE = CONF_DIR / "host.stop"


def stop_running(timeout=8):
    pid = running_pid()
    if pid is None:
        return False
    STOP_FILE.write_text("stop")                        # graceful first
    t = time.time()
    while time.time() - t < timeout and running_pid() is not None:
        time.sleep(0.3)
    if running_pid() is not None and pid > 0:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    return True


def windows_background(action, passthrough):
    """Windows: run the host hidden (pythonw) and at every login."""
    startup = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup"
    lnk = startup / "RemoteShare Host.lnk"
    cmd_file = startup / "RemoteShare Host.cmd"
    pyw = Path(sys.executable).with_name("pythonw.exe")
    if not pyw.exists():
        pyw = Path(sys.executable)
    logf = HERE / "host.log"
    argv = [str(HERE / "host.py"), "--log", str(logf)] + passthrough

    if action == "stop":
        stopped = stop_running()
        for p in (lnk, cmd_file):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
        print("Background host stopped and removed from startup." if stopped
              else "No background host was running (startup entry removed).")
        return

    if action == "status":
        pid = running_pid()
        print("Running (pid %s)." % pid if pid else "Not running.")
        print("Starts at login: %s" % ("yes" if lnk.exists() or cmd_file.exists() else "no"))
        return

    # start
    if running_pid() is not None:
        stop_running()
    startup.mkdir(parents=True, exist_ok=True)

    def q(s):
        return "'" + str(s).replace("'", "''") + "'"
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut(%s);"
          "$s.TargetPath=%s;$s.Arguments=%s;$s.WorkingDirectory=%s;$s.WindowStyle=7;$s.Save()"
          % (q(lnk), q(pyw), q(subprocess.list2cmdline(argv)), q(HERE)))
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
                        "Bypass", "-Command", ps], check=True, capture_output=True, timeout=30)
    except Exception:  # noqa: BLE001  (no PowerShell: plain startup script instead)
        line = subprocess.list2cmdline([str(pyw)] + argv).replace("%", "%%")
        cmd_file.write_text('@start "" %s\r\n' % line, encoding="oem", errors="replace")
    try:
        STOP_FILE.unlink()
    except FileNotFoundError:
        pass
    flags = 0x00000008 | 0x00000200          # DETACHED_PROCESS | NEW_PROCESS_GROUP
    subprocess.Popen([str(pyw)] + argv, cwd=str(HERE), creationflags=flags, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
    for _ in range(180):               # first start can be slow (antivirus scans new DLLs)
        time.sleep(0.25)
        if running_pid() is not None:
            break
    if running_pid() is None:
        print("The host did not start. See %s" % logf)
        return
    print("Host is running in the background (no window) and starts at every login.")
    print("Log: %s" % logf)


# ---- main ------------------------------------------------------------------
def parse():
    p = argparse.ArgumentParser(description="RemoteShare host (macOS / Windows)")
    p.add_argument("--signal", default=DEFAULT_SIGNAL, help="relay ws URL (default: %(default)s)")
    p.add_argument("--name", default=None, help="name shown to viewers (default: computer name)")
    p.add_argument("--password", default=None, help="set (and save) the viewer password")
    p.add_argument("--new-password", action="store_true", help="generate a new password and save it")
    p.add_argument("--show-password", action="store_true", help="print name + password and exit")
    p.add_argument("--view-only", action="store_true", help="share the screen but ignore mouse/keyboard")
    p.add_argument("--monitor", type=int, default=None,
                   help="screen to share at start: 1, 2, ... or 0 = all (default: primary)")
    p.add_argument("--max-width", type=int, default=1600,
                   help="cap the streamed width in px (0 = native). Lower = less CPU")
    p.add_argument("--fps", type=int, default=30, help="frame rate (default: 30)")
    p.add_argument("--max-bitrate", type=float, default=8.0,
                   help="video bitrate ceiling in Mbps; adapts down on slow links (default: 8)")
    p.add_argument("--max-viewers", type=int, default=3)
    p.add_argument("--audio", action=argparse.BooleanOptionalAction, default=True,
                   help="stream audio (on by default; --no-audio to disable)")
    p.add_argument("--audio-source", choices=("auto", "system", "mic"), default="auto",
                   help="auto = system sound on Windows, default input on macOS")
    p.add_argument("--audio-device", default=None, help="input device index or name (mic source)")
    p.add_argument("--log", default=None, help="append output to this file")
    if IS_WIN:
        p.add_argument("--background", choices=("start", "stop", "status"),
                       help="run hidden + at login (start), or stop it")
    a = p.parse_args()
    if isinstance(a.audio_device, str) and a.audio_device.isdigit():
        a.audio_device = int(a.audio_device)
    return a


def passthrough_args():
    out, skip = [], False
    for x in sys.argv[1:]:
        if skip:
            skip = False
            continue
        if x == "--background":
            skip = True
            continue
        if x.startswith("--background="):
            continue
        out.append(x)
    return out


def tune_encoders(max_mbps):
    """aiortc caps VP8 at 1.5 Mbps (blurry text). Raise the ceiling; the
    browser's bandwidth estimate (REMB) still pulls it down on slow links."""
    from aiortc.codecs import vpx, h264
    top = int(max(0.5, max_mbps) * 1e6)
    for mod in (vpx, h264):
        if hasattr(mod, "MAX_BITRATE"):
            mod.MAX_BITRATE = top
        if hasattr(mod, "DEFAULT_BITRATE"):
            mod.DEFAULT_BITRATE = min(2_500_000, top)


def redirect_log(path):
    p = Path(path)
    try:
        if p.exists() and p.stat().st_size > 5 << 20:
            p.replace(p.with_suffix(p.suffix + ".old"))
    except OSError:
        pass
    f = open(p, "a", buffering=1, encoding="utf-8", errors="replace")
    sys.stdout = sys.stderr = f


async def watch_stop(stop_evt):
    while not stop_evt.is_set():
        try:
            await asyncio.wait_for(stop_evt.wait(), 1)
        except asyncio.TimeoutError:
            pass
        if STOP_FILE.exists():
            try:
                STOP_FILE.unlink()
            except OSError:
                pass
            stop_evt.set()
    log("stopping")


async def main_async(args, name, key, host_id):
    host = Host(args, name, key, host_id)
    stop_evt = asyncio.Event()
    if not IS_WIN:       # launchctl unload / kill: shut down cleanly, keys released
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop_evt.set)
    runner = asyncio.ensure_future(host.run())
    stopper = asyncio.ensure_future(watch_stop(stop_evt))
    try:
        await asyncio.wait({runner, stopper}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in (runner, stopper):
            t.cancel()
        await host.shutdown()
    if runner.done() and not runner.cancelled() and runner.exception():
        raise runner.exception()


def run_loop(coro_factory):
    if IS_WIN:
        # aiortc's UDP sockets are more reliable on the selector loop: the
        # default Proactor loop can choke on ICMP "port unreachable" errors.
        if sys.version_info >= (3, 12):
            return asyncio.run(coro_factory(), loop_factory=asyncio.SelectorEventLoop)
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    return asyncio.run(coro_factory())


def main():
    args = parse()
    if args.log:
        redirect_log(args.log)
    if IS_WIN and getattr(args, "background", None):
        windows_background(args.background, passthrough_args())
        return

    conf = load_conf()
    changed = False
    if args.password is not None:
        if len(args.password.strip()) < 6:
            sys.exit("Password too short (use at least 6 characters; 12+ is better).")
        conf["password"] = args.password.strip()
        changed = True
    if args.new_password or not conf.get("password"):
        conf["password"] = gen_password()
        changed = True
    if not conf.get("host_id"):
        conf["host_id"] = secrets.token_hex(16)
        changed = True
    if args.name:
        conf["name"] = args.name.strip()[:40]
        changed = True
    name = conf.get("name") or default_name()
    if changed:
        save_conf(conf)
    password = conf["password"]

    if args.show_password or args.new_password:
        print("Host name : %s" % name)
        print("Password  : %s" % password)
        if args.show_password:
            return

    lock = SingleInstance()
    got = lock.acquire()
    for _ in range(6):                 # a status check may hold the lock for a moment
        if got:
            break
        time.sleep(0.4)
        got = lock.acquire()
    if not got:
        if changed:
            print("Saved. Restart the running host for the change to take effect.")
            return
        print("Another RemoteShare host is already running on this computer.")
        if IS_MAC:
            print("Stop it with host-background-stop.command (or Ctrl-C in its window).")
        elif IS_WIN:
            print("Stop it with host-background-stop.bat (or close its window).")
        sys.exit(1)
    try:
        STOP_FILE.unlink()
    except FileNotFoundError:
        pass

    tune_encoders(args.max_bitrate)
    key = derive_key(password, name)
    mons = list_monitors()
    mi = resolve_monitor(args.monitor, mons)
    m = mons[mi]
    print("=" * 60)
    print(" RemoteShare host %s  (%s)" % (VERSION, OS_NAME))
    print("   name     : %s" % name)
    print("   password : %s" % password)
    print("   open     : %s" % viewer_url(args.signal))
    print("   screen   : %s %dx%d  (%d screen%s), max width %s, %d fps"
          % ("all" if mi == 0 else "#%d" % mi, m["width"], m["height"], len(mons) - 1,
             "" if len(mons) == 2 else "s", args.max_width or "native", args.fps))
    print("   audio    : %s" % (args.audio_source if args.audio else "off"))
    print("   control  : %s" % ("VIEW ONLY" if args.view_only else "mouse + keyboard"))
    print("=" * 60, flush=True)

    try:
        while True:
            try:
                run_loop(lambda: main_async(args, name, key, conf["host_id"]))
                break                                     # stop file
            except KeyboardInterrupt:
                break
            except Exception as e:  # noqa: BLE001  (never die: restart cleanly)
                log("crashed (%s: %s); restarting in 5s" % (e.__class__.__name__, e))
                time.sleep(5)
    finally:
        lock.release()


if __name__ == "__main__":
    main()
