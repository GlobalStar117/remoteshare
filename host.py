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

Ctrl+Alt+B (Cmd+Alt+B on macOS) opens a browser only the person at this
computer can see -- it is left out of the shared screen (needs pywebview).

macOS: grant Screen Recording + Accessibility (+ Microphone for audio) to the
app that runs this (Terminal, or python for the background agent).
Windows: nothing to grant; run as administrator to control admin windows.
Requires Python 3.10+.
"""
import argparse
import asyncio
import base64
import collections
import concurrent.futures
import fractions
import hashlib
import hmac
import importlib.util
import json
import os
import platform
import queue
import re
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

# The private-browser child (--private-window) is a visible GUI app, so it must
# NOT be turned into a background accessory below.
IS_PRIVATE_WINDOW = "--private-window" in sys.argv[1:]
PRIVATE_HOTKEY_DEFAULT = "<cmd>+<alt>+b" if IS_MAC else "<ctrl>+<alt>+b"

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

if IS_MAC and not IS_PRIVATE_WINDOW:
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
from av.video.frame import PictureType
from aiortc import (RTCPeerConnection, RTCSessionDescription, RTCConfiguration,
                    RTCIceServer, MediaStreamTrack, RTCRtpSender)
from aiortc.codecs.h264 import H264Encoder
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


def _patch_aioice_turn():
    """Make old aioice able to RECEIVE relayed data.

    aioice < 0.11 is the newest that still supports Python 3.10, but it cannot
    read data the TURN server hands back as a STUN "Data indication": its STUN
    parser has no 0x0013 DATA attribute (so the payload is stripped while
    parsing) and its TURN handler has no Data-indication branch. ICE's STUN
    connectivity checks still pass -- so the connection looks "connected" -- but
    the relayed DTLS/media is silently dropped and the viewer is stuck forever
    on "Connecting". This backports the two fixes from aioice 0.13 at runtime.
    No-op on aioice >= 0.11 (which already has them)."""
    try:
        import aioice
        parts = tuple(int(x) for x in aioice.__version__.split(".")[:3])
    except Exception:  # noqa: BLE001
        return
    if parts >= (0, 11, 0):
        return
    try:
        import struct as _struct
        from aioice import stun as S
        import aioice.turn as T

        # 1) teach the STUN parser the DATA (0x0013) attribute, else the payload
        #    is discarded before any handler can see it.
        if 0x0013 not in S.ATTRIBUTES_BY_TYPE:
            entry = (0x0013, "DATA", S.pack_bytes, S.unpack_bytes)
            S.ATTRIBUTES_BY_TYPE[0x0013] = entry
            S.ATTRIBUTES_BY_NAME["DATA"] = entry

        # 2) deliver inbound Data indications to the receiver (channel-data and
        #    STUN responses keep their original handling).
        def datagram_received(self, data, addr):
            if len(data) >= 4 and T.is_channel_data(data):
                channel, length = _struct.unpack("!HH", data[0:4])
                if len(data) >= length + 4 and self.receiver is not None:
                    peer = self.channel_to_peer.get(channel)
                    if peer:
                        self.receiver.datagram_received(data[4:4 + length], peer)
                return
            try:
                message = S.parse_message(data)
            except ValueError:
                return
            if (message.message_class in (S.Class.RESPONSE, S.Class.ERROR)
                    and message.transaction_id in self.transactions):
                self.transactions[message.transaction_id].response_received(
                    message, addr)
            elif (message.message_method == S.Method.DATA
                  and message.message_class == S.Class.INDICATION
                  and "DATA" in message.attributes
                  and "XOR-PEER-ADDRESS" in message.attributes
                  and self.receiver is not None):
                peer = message.attributes["XOR-PEER-ADDRESS"]
                if any(p[0] == peer[0] for p in self.peer_to_channel):
                    self.receiver.datagram_received(
                        message.attributes["DATA"], peer)

        T.TurnClientMixin.datagram_received = datagram_received
        log("patched aioice %s: relay Data indications now accepted "
            "(upgrade to Python 3.11+ for aioice 0.13 to drop this)"
            % aioice.__version__)
    except Exception as e:  # noqa: BLE001
        log("WARNING: could not patch aioice %s (%s); connections that need the "
            "TURN relay may stay stuck on 'Connecting'" % (parts, e))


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


# ---- video encoding ----------------------------------------------------------
# H.264 by default: browsers decode it in hardware. It is encoded on the GPU
# when this computer has a GPU encoder that hands every frame straight back
# (NVIDIA NVENC and Intel Quick Sync usually do), otherwise by x264 on the CPU,
# tuned for zero latency (~2 ms per 720p frame). GPU encoders that hold frames
# back (one frame = +33 ms) are skipped: latency matters more than CPU here.
# Chosen once at startup by actually trying each one (`--encoder` overrides).
VP8_VIDEO = {"codec": "vp8", "encoder": "libvpx", "label": "VP8 on CPU", "pix_fmt": "yuv420p", "options": {}}
VIDEO = dict(VP8_VIDEO)
H264_OPTIONS = {
    "h264_nvenc": {"preset": "p1", "tune": "ull", "zerolatency": "1", "delay": "0", "rc": "vbr",
                   "cq": "23", "forced-idr": "1", "rc-lookahead": "0", "profile": "baseline"},
    "h264_qsv": {"preset": "veryfast", "async_depth": "1", "look_ahead": "0", "forced_idr": "1",
                 "profile": "baseline"},
    "h264_amf": {"usage": "ultralowlatency", "quality": "speed", "rc": "cbr",
                 "profile": "constrained_baseline", "forced_idr": "1", "latency": "1",
                 "async_depth": "1"},
    "h264_mf": {"hw_encoding": "1", "scenario": "display_remoting", "rate_control": "cbr"},
    "h264_videotoolbox": {"realtime": "1", "allow_sw": "0", "profile": "baseline"},
    # Quality-based (CRF 20) with the bitrate as a ceiling: sharp text, few bits
    # when little changes, and frames re-sent while the screen is still refine
    # it further. No scene-cut key frames (they'd only cause bursts).
    "libx264": {"preset": "superfast", "tune": "zerolatency", "profile": "baseline", "crf": "20",
                "x264-params": "scenecut=0"},
}
QUALITY_BASED = {"libx264", "h264_nvenc"}    # these use the bitrate only as a ceiling
GPU_ENCODERS = {"windows": ["h264_nvenc", "h264_qsv", "h264_amf", "h264_mf"],
                "mac": ["h264_videotoolbox"], "linux": ["h264_nvenc"]}
ENCODER_NAMES = {"h264_nvenc": "NVIDIA NVENC", "h264_qsv": "Intel Quick Sync", "h264_amf": "AMD AMF",
                 "h264_mf": "Windows Media Foundation", "h264_videotoolbox": "Apple VideoToolbox",
                 "libx264": "x264", "libvpx": "libvpx"}


def _encoder_thread_init():
    if IS_WIN:                        # Media Foundation & co. want COM on their thread
        try:
            import ctypes
            ctypes.windll.ole32.CoInitializeEx(None, 0)
        except Exception:  # noqa: BLE001
            pass


# Every H.264 encode runs on this one thread: GPU encoders like a stable thread.
ENCODE_POOL = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="encode",
                                                    initializer=_encoder_thread_init)


def _probe_encoder(name, pix_fmt, options, w=1280, h=720, frames=10):
    """Encode a few moving test frames. -> (works, no_delay, median ms per frame)"""
    import av
    c = av.CodecContext.create(name, "w")
    c.width, c.height, c.pix_fmt = w, h, pix_fmt
    c.time_base = fractions.Fraction(1, VIDEO_CLOCK_RATE)
    c.framerate = fractions.Fraction(30, 1)
    c.bit_rate, c.max_b_frames, c.gop_size = 3_000_000, 0, 3600
    c.options = dict(options)
    base = np.random.default_rng(7).integers(0, 256, (h, w, 3), dtype=np.uint8)
    times, same_call, got = [], 0, 0
    for i in range(frames):
        a = base.copy()
        a[:, (i * 37) % w:(i * 37) % w + 48] = 255
        f = VideoFrame.from_ndarray(a, format="rgb24").reformat(format=pix_fmt)
        f.pts, f.time_base = i * 3000, fractions.Fraction(1, VIDEO_CLOCK_RATE)
        t = time.perf_counter()
        packets = c.encode(f)
        times.append((time.perf_counter() - t) * 1000)
        for p in packets:
            got += 1
            if p.pts is not None and int(p.pts) == i * 3000:
                same_call += 1
    return got > 0, same_call >= frames - 1, sorted(times)[len(times) // 2]


def _with_timeout(fn, seconds):
    box = {}

    def run():
        _encoder_thread_init()
        try:
            box["r"] = fn()
        except Exception as e:  # noqa: BLE001
            box["e"] = e
    t = threading.Thread(target=run, name="probe", daemon=True)
    t.start()
    t.join(seconds)
    if t.is_alive():
        raise TimeoutError("no answer within %d s" % seconds)
    if "e" in box:
        raise box["e"]
    return box["r"]


def select_video_encoder(mode):
    """Fill VIDEO. mode: auto | hardware | software | vp8. Returns notes to log."""
    global VIDEO
    notes = []
    if mode == "vp8":
        VIDEO = dict(VP8_VIDEO)
        return notes
    import av
    available = av.codecs_available
    delayed, missing = None, []
    for name in (GPU_ENCODERS.get(OS_NAME, []) if mode in ("auto", "hardware") else []):
        if name not in available:
            continue
        label = ENCODER_NAMES[name]
        try:
            works, no_delay, ms = _with_timeout(lambda n=name: _probe_encoder(n, "nv12", H264_OPTIONS[n]), 12)
        except Exception as e:  # noqa: BLE001  (no such GPU, driver too old...)
            # Normal on PCs without that GPU: the reason only matters if a GPU was asked for.
            missing.append(label if mode != "hardware" else "%s: %s" % (
                label, (str(e).splitlines() or [""])[0][:60] or e.__class__.__name__))
            continue
        if not works:
            missing.append(label)
        elif no_delay:
            VIDEO = {"codec": "h264", "encoder": name, "label": "H.264 on GPU (%s)" % label,
                     "pix_fmt": "nv12", "options": H264_OPTIONS[name], "ms": ms}
            return notes
        else:
            notes.append("%s works but holds frames back (+1 frame delay)%s"
                         % (label, "" if mode == "hardware" else ": skipped"))
            delayed = delayed or (name, ms)
    if mode == "hardware" and delayed:
        name, ms = delayed
        VIDEO = {"codec": "h264", "encoder": name, "label": "H.264 on GPU (%s)" % ENCODER_NAMES[name],
                 "pix_fmt": "nv12", "options": H264_OPTIONS[name], "ms": ms}
        return notes
    try:
        works, _, ms = _with_timeout(lambda: _probe_encoder("libx264", "yuv420p", H264_OPTIONS["libx264"]), 12)
    except Exception as e:  # noqa: BLE001
        works, ms = False, 0
        notes.append("x264 not usable (%s)" % e)
    if works:
        VIDEO = {"codec": "h264", "encoder": "libx264", "label": "H.264 on CPU (x264)",
                 "pix_fmt": "yuv420p", "options": H264_OPTIONS["libx264"], "ms": ms}
    else:
        VIDEO = dict(VP8_VIDEO)
    if missing:
        notes.append("no GPU video encoder on this computer (checked %s), so the CPU encodes"
                     " (that's fine: x264 is very fast)" % "; ".join(missing))
    return notes


class FastH264Encoder(H264Encoder):
    """aiortc's H.264 packetizer, fed by the encoder chosen above (GPU or x264,
    tuned for zero latency), always on the one encode thread."""

    def __init__(self):
        super().__init__()
        self.name, self.pix_fmt = VIDEO["encoder"], VIDEO["pix_fmt"]
        self.opts = dict(VIDEO["options"])
        self.ctx, self.made, self.rate = None, 0.0, 0
        self.sps = self.pps = None

    def encode(self, frame, force_keyframe=False):
        return ENCODE_POOL.submit(H264Encoder.encode, self, frame, force_keyframe).result()

    def _open(self, w, h):
        import av
        c = av.CodecContext.create(self.name, "w")
        c.width, c.height, c.pix_fmt = w, h, self.pix_fmt
        c.time_base = fractions.Fraction(1, VIDEO_CLOCK_RATE)
        c.framerate = fractions.Fraction(30, 1)
        rate = self.target_bitrate
        c.bit_rate, c.max_b_frames, c.gop_size = rate, 0, 30 * 120
        opts = dict(self.opts)
        opts.setdefault("maxrate", str(rate))
        opts.setdefault("bufsize", str(rate // 2))       # keeps key frames from spiking latency
        c.options = opts
        self.ctx, self.rate, self.made = c, rate, time.monotonic()

    def _rate_changed(self, rate, now):
        """Worth applying a new bandwidth estimate? Quality-based encoders only
        use it as a ceiling, so they react to big moves only (reopening costs
        a key frame)."""
        if self.name in QUALITY_BASED:
            return max(rate, self.rate) > 2 * min(rate, self.rate) and now - self.made > 10
        return abs(rate - self.rate) > 0.3 * self.rate and now - self.made > 4

    def _encode_frame(self, frame, force_keyframe):
        rate, now, c = self.target_bitrate, time.monotonic(), self.ctx
        if c is not None and (frame.width != c.width or frame.height != c.height):
            c = self.ctx = None
        elif c is not None and self._rate_changed(rate, now):
            if self.name in ("h264_nvenc", "h264_qsv"):       # these follow bitrate live
                try:
                    c.bit_rate, self.rate = rate, rate
                    if self.name == "h264_nvenc":
                        c.max_bit_rate = rate             # vbr+cq: the ceiling is what counts
                except Exception:  # noqa: BLE001
                    c = self.ctx = None
            else:                                             # others: reopen (new key frame)
                c = self.ctx = None
        if c is None:
            self._open(frame.width, frame.height)
            c, force_keyframe = self.ctx, True
        if frame.format.name != self.pix_fmt:
            converted = frame.reformat(format=self.pix_fmt)
            converted.pts, converted.time_base = frame.pts, frame.time_base
            frame = converted
        frame.pict_type = PictureType.I if force_keyframe else PictureType.NONE
        try:
            packets = c.encode(frame)
        except Exception as e:  # noqa: BLE001
            if self.name == "libx264":
                raise
            log("video: %s failed (%s); switching to x264" % (ENCODER_NAMES.get(self.name, self.name), e))
            self.name, self.pix_fmt, self.opts = "libx264", "yuv420p", dict(H264_OPTIONS["libx264"])
            self.ctx = None
            return []
        nals = list(self._split_bitstream(b"".join(bytes(p) for p in packets)))
        return self._with_parameter_sets(nals, c)

    def _with_parameter_sets(self, nals, c):
        """Browsers need SPS+PPS right before every key frame; some GPU
        encoders only put them in the stream header. Also drop padding."""
        out, has_sps, idr = [], False, False
        for n in nals:
            if not n:
                continue
            t = n[0] & 0x1F
            if t == 7:
                self.sps, has_sps = n, True
            elif t == 8:
                self.pps = n
            elif t == 5:
                idr = True
            if t not in (9, 12):              # access-unit delimiter, filler
                out.append(n)
        if idr and not has_sps:
            if self.sps is None or self.pps is None:
                self._sets_from_extradata(c)
            if self.sps is not None and self.pps is not None:
                out = [self.sps, self.pps] + out
        return out

    def _sets_from_extradata(self, c):
        ed = bytes(c.extradata or b"")
        if not ed:
            return
        if ed[0] == 1 and len(ed) > 7:                        # avcC layout
            pos = 6
            for _ in range(ed[5] & 0x1F):                     # SPS count, then 2-byte length + data
                n = int.from_bytes(ed[pos:pos + 2], "big")
                self.sps, pos = ed[pos + 2:pos + 2 + n], pos + 2 + n
            if pos < len(ed):
                count, pos = ed[pos], pos + 1                 # PPS count, then 2-byte length + data
                for _ in range(count):
                    n = int.from_bytes(ed[pos:pos + 2], "big")
                    self.pps, pos = ed[pos + 2:pos + 2 + n], pos + 2 + n
        else:                                                 # Annex B
            for n in self._split_bitstream(ed):
                if n and n[0] & 0x1F == 7:
                    self.sps = n
                elif n and n[0] & 0x1F == 8:
                    self.pps = n


def install_video_encoder():
    """Make aiortc use FastH264Encoder whenever H.264 is negotiated."""
    import aiortc.rtcrtpsender as sender_mod
    original = sender_mod.get_encoder

    def get_encoder(codec):
        if VIDEO["codec"] == "h264" and codec.mimeType.lower() == "video/h264":
            return FastH264Encoder()
        return original(codec)
    sender_mod.get_encoder = get_encoder


def prefer_h264(pc):
    """Ask for H.264 first in the answer (VP8 stays as the fallback)."""
    caps = RTCRtpSender.getCapabilities("video").codecs
    h264 = [c for c in caps if c.mimeType.lower() == "video/h264"]
    if h264:
        t = pc.addTransceiver("video", direction="sendonly")
        t.setCodecPreferences(h264 + [c for c in caps if c not in h264])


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


QUALITY = {               # viewer-selectable: (max width, fps); None = host flags
    "balanced": None,         # --max-width (default 2560: a full-HD screen is sent 1:1)
    "sharp": (0, 30),         # always native resolution, even 4K
    "fast": (1280, 30),       # smaller picture for slow networks
}
IDLE_FPS = 6              # capture rate while nothing on screen changes


DXGI_WANTED = IS_WIN          # --capture gdi turns it off


class DxgiScreen:
    """Windows Desktop Duplication (DXGI, through dxcam): the graphics card
    hands over the screen image in ~1-3 ms instead of ~15-30 ms with GDI, and
    reports when nothing changed, so a still screen costs almost nothing.
    One per DXGI output, shared by every viewer of that screen."""

    _lock = threading.Lock()        # guards _open and refs
    _gpu = threading.Lock()         # one D3D11 context per graphics card: one grab at a time
    _open = {}                      # (device, output) -> instance

    @staticmethod
    def _dxcam():
        if "comtypes" not in sys.modules:
            sys.coinit_flags = 0                # multithreaded COM, like the rest of the host
        import dxcam
        return dxcam

    @classmethod
    def acquire(cls, geom):
        dxcam = cls._dxcam()
        want = (geom["left"], geom["top"], geom["width"], geom["height"])
        hit = None
        for d, outputs in enumerate(getattr(vars(dxcam).get("__factory"), "outputs", [])):
            for o, out in enumerate(outputs):
                out.update_desc()
                r = out.desc.DesktopCoordinates
                if (r.left, r.top, r.right - r.left, r.bottom - r.top) == want:
                    hit = (d, o)
        if hit is None:
            raise RuntimeError("this screen isn't a DXGI output (another graphics adapter?)")
        with cls._lock:
            inst = cls._open.get(hit)
            if inst is None:
                inst = cls._open[hit] = cls(dxcam, hit)
            inst.refs += 1
            return inst

    def __init__(self, dxcam, hit):
        self.cam = dxcam.create(device_idx=hit[0], output_idx=hit[1], output_color="BGRA",
                                processor_backend="numpy", max_buffer_len=2)
        # dxcam's own recovery waits in a loop (up to forever) while Windows
        # shows the lock screen / a UAC prompt, or after a GPU reset or a
        # display change, which would freeze our capture thread. Fail fast
        # instead: the caller switches to GDI and retries DXGI later.
        def no_recovery(*_a, **_k):
            raise RuntimeError("display changed (lock screen, UAC prompt, GPU reset or resolution change)")
        self.cam._recover_output = no_recovery
        self.key, self.refs, self.seq, self.frame = hit, 0, 0, None

    def poll(self):
        """-> (sequence number, newest BGRA image or None). The number only
        changes when the picture did (pointer-only updates don't count)."""
        with DxgiScreen._gpu:
            img = self.cam.grab(new_frame_only=True)
            if img is not None:
                dup = getattr(self.cam, "_duplicator", None)
                if self.frame is None or getattr(dup, "accumulated_frames", 1) > 0:
                    self.frame, self.seq = img, self.seq + 1
            return self.seq, self.frame

    def release(self):
        with DxgiScreen._lock:
            self.refs -= 1
            if self.refs > 0:
                return
            DxgiScreen._open.pop(self.key, None)
            try:
                self.cam.release()
            except Exception:  # noqa: BLE001
                pass


# --- Private-window masking -------------------------------------------------
# The private browser (Ctrl+Alt+B) renders as an ordinary window so the host
# user sees it and WebView2 draws it correctly. To keep it off the shared
# screen we black out its rectangle in each captured frame here, in software.
# Unlike the OS "exclude from capture" / "monitor" display-affinity flags, this
# never touches the window, so it can't break the window's rendering (those
# flags leave a blank/black window on some machines, notably Windows-on-ARM).
_MASK_LOCK = threading.Lock()
_MASK_PROCS = {}            # token -> Popen of a private child whose window to hide


def _mask_file(token):
    return CONF_DIR / ("private-mask-%s.json" % token)


def mask_add_proc(token, proc):
    """Start blacking this child's windows out of the capture. The child
    reports the handles of its own windows under `token` (a small file in
    CONF_DIR); matching on that, not on the PID, sidesteps any difference
    between the PID we launched and the PID that ends up owning the window
    (venv/launcher shims, GUI backends, Windows-on-ARM)."""
    if proc is None or not token:
        return
    with _MASK_LOCK:
        _MASK_PROCS[token] = proc


def mask_remove(token):
    if not token:
        return
    with _MASK_LOCK:
        _MASK_PROCS.pop(token, None)
    try:
        _mask_file(token).unlink()
    except OSError:
        pass


def _mask_live_tokens():
    """Tokens whose child is still running; drop any whose process exited."""
    with _MASK_LOCK:
        for tok in [t for t, pr in _MASK_PROCS.items() if pr.poll() is not None]:
            _MASK_PROCS.pop(tok, None)
        return tuple(_MASK_PROCS)


def _private_window_rects(tokens=None):
    """Screen rectangles (left, top, right, bottom, physical px) of the private
    windows to black out. Each private child writes the handles of its own
    visible windows to its token file; here we read those and ask Windows where
    each one is right now -- GetWindowRect every frame tracks the window as it
    moves. Windows only; [] elsewhere or when none are open. The host is
    per-monitor DPI aware (see top of file), so GetWindowRect lines up with the
    captured pixels, and it includes the invisible resize border, so the mask
    slightly over-covers the window (the safe direction: never leaks an edge)."""
    if tokens is None:
        tokens = _mask_live_tokens()
    if not tokens or not IS_WIN:
        return []
    import ctypes
    from ctypes import wintypes
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    # Set argtypes/restypes: without them ctypes assumes 32-bit int args and can
    # mishandle 64-bit HWND handles.
    u32.IsWindowVisible.argtypes = [wintypes.HWND]
    u32.IsWindowVisible.restype = wintypes.BOOL
    u32.IsIconic.argtypes = [wintypes.HWND]
    u32.IsIconic.restype = wintypes.BOOL
    u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    u32.GetWindowRect.restype = wintypes.BOOL
    rects, now = [], time.time()
    for tok in tokens:
        try:
            data = json.loads(_mask_file(tok).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if now - data.get("ts", 0) > 5:      # child stopped refreshing: stale
            continue
        for hwnd in data.get("hwnds", []):
            try:
                hwnd = int(hwnd)
            except (TypeError, ValueError):
                continue
            if not (u32.IsWindowVisible(hwnd) and not u32.IsIconic(hwnd)):
                continue
            r = wintypes.RECT()
            if u32.GetWindowRect(hwnd, ctypes.byref(r)) and r.right > r.left and r.bottom > r.top:
                rects.append((r.left, r.top, r.right, r.bottom))
    return rects


_MASK_DIAG = {"state": None}


def _apply_mask(img, geom):
    """Black out any private-window rectangles that fall inside this frame.
    `img` is an (h, w, 4) BGRA array of the region `geom` (whose left/top are
    the frame's top-left in screen pixels). Returns `img` unchanged when there
    is nothing to hide, otherwise a masked copy (the captured buffer is often
    read-only, and the original must stay intact for change detection)."""
    tokens = _mask_live_tokens()
    rects = _private_window_rects(tokens) if tokens else []
    h, w = img.shape[:2]
    left, top = geom["left"], geom["top"]
    out, applied = None, 0
    for rl, rt, rr, rb in rects:
        x0, y0 = max(0, rl - left), max(0, rt - top)
        x1, y1 = min(w, rr - left), min(h, rb - top)
        if x1 > x0 and y1 > y0:
            if out is None:
                out = np.array(img, copy=True)
            out[y0:y1, x0:x1] = 0
            applied += 1
    # One log line whenever the picture changes -- enough to explain the host
    # log without spamming (this runs on every captured frame).
    state = (bool(tokens), len(rects), applied)
    if state != _MASK_DIAG["state"]:
        _MASK_DIAG["state"] = state
        if applied:
            log("private mask: hiding %d private window(s) from the shared screen" % applied)
        elif tokens and rects:
            log("private mask: a private window is open but on a screen that "
                "isn't shared (this capture is %dx%d at %d,%d); nothing to hide here"
                % (w, h, left, top))
        elif tokens:
            log("private mask: private browser is running but hasn't reported a "
                "visible window yet")
    return out if out is not None else img


class ScreenTrack(MediaStreamTrack):
    """Captures one monitor on its own thread and always hands the encoder the
    NEWEST frame (no queue, so no added latency). Unchanged frames are skipped
    and capture slows to IDLE_FPS while the screen is still; any change or
    viewer input brings it straight back to full speed.

    `geom` is the captured area in the host's input coordinate space (points
    on macOS, physical pixels on Windows), used to map the viewer's mouse.
    `status` is "ok", "black" (frames are all black) or "error" (capture
    fails: screen locked, secure desktop, display asleep or unplugged)."""

    kind = "video"

    def __init__(self, monitor, max_width, fps):
        super().__init__()
        self.default_q = (max_width, max(1, min(int(fps), 60)))
        self.max_width, self.fps = self.default_q
        self.monitors = list_monitors()
        self.index = resolve_monitor(monitor, self.monitors)
        self.geom = self.monitors[self.index]
        self.status, self.detail = "ok", ""
        self.capture = "gdi" if IS_WIN else "screen"
        self._want = self.index
        self._evloop = asyncio.get_running_loop()
        self._new = asyncio.Event()
        self._frame = None
        self._t0 = None
        self._halt = threading.Event()
        self._thread = None
        self._busy_until = 0.0

    def select(self, index):
        self._want = int(index)
        self.kick()

    def set_quality(self, preset):
        q = QUALITY.get(preset)
        self.max_width, self.fps = q if q else self.default_q
        self.kick()

    def kick(self):
        """Viewer input usually changes the screen: capture at full rate now."""
        self._busy_until = time.monotonic() + 2.0

    def _publish(self, frame):
        self._frame = frame
        self._new.set()

    def _convert(self, img):
        h, w = img.shape[:2]
        black = int(img[::29, ::29, :3].max()) < 8
        vf = VideoFrame.from_ndarray(img, format="bgra")
        tw = w
        if self.max_width and tw > self.max_width:
            tw = self.max_width
        tw -= tw % 2
        th = max(2, round(h * tw / w) // 2 * 2)
        fmt = VIDEO["pix_fmt"]                  # what the video encoder wants
        if (tw, th) != (w, h):
            vf = vf.reformat(width=tw, height=th, format=fmt, interpolation="AREA")
        else:
            vf = vf.reformat(format=fmt)
        return vf, black

    def _post(self, fn, *args):
        try:
            self._evloop.call_soon_threadsafe(fn, *args)
            return True
        except RuntimeError:                        # event loop closed: we're done
            return False

    def _run(self):
        sct, refreshed, prev, area = None, 0.0, None, None
        dx, dx_seq, dx_retry, dx_note = None, -1, 0.0, 0.0
        last_pub = last_change = err_at = 0.0
        black_since, size, refine = None, None, []
        nxt = time.monotonic()
        try:
            while not self._halt.is_set():
                now = time.monotonic()
                try:
                    if sct is None or self._want != self.index or now - refreshed > 3:
                        if sct is not None:
                            sct.close()
                        sct = MSS()                 # fresh instance = fresh monitor layout
                        self.monitors = [dict(m) for m in sct.monitors]
                        if not 0 <= self._want < len(self.monitors):
                            self._want = resolve_monitor(None, self.monitors)
                        self.index = self._want
                        self.geom = self.monitors[self.index]
                        refreshed = now
                        g = self.geom
                        if (self.index, g["left"], g["top"], g["width"], g["height"]) != area:
                            area, prev, dx_seq = (self.index, g["left"], g["top"], g["width"], g["height"]), None, -1
                            if dx is not None:
                                dx.release()
                                dx = None
                    # Fast GPU capture on Windows (one screen at a time; "all screens" uses GDI).
                    if dx is None and DXGI_WANTED and self.index != 0 and now >= dx_retry:
                        try:
                            dx, dx_seq = DxgiScreen.acquire(self.geom), -1
                        except Exception as e:  # noqa: BLE001
                            dx_retry = now + 15
                            if now - dx_note > 300:
                                log("fast capture (DXGI) unavailable here (%s); using GDI" % e)
                                dx_note = now
                    img, changed = None, False
                    if dx is not None:
                        try:
                            seq, frame = dx.poll()
                        except Exception as e:  # noqa: BLE001  (desktop switch, driver reset...)
                            log("fast capture (DXGI) interrupted (%s); using GDI for now" % e)
                            dx.release()
                            dx, dx_retry = None, now + 5
                        else:
                            if frame is not None:   # None = no picture yet: use GDI once
                                img, changed, dx_seq = frame, seq != dx_seq, seq
                    self.capture = "dxgi" if img is not None else ("gdi" if IS_WIN else "screen")
                    if img is None:
                        shot = sct.grab(self.geom)
                        raw = shot.raw
                        img = np.frombuffer(raw, np.uint8).reshape(shot.height, shot.width, 4)
                        changed, prev = prev is None or raw != prev, raw
                    if changed or (self.max_width, self.fps) != size:
                        size, last_change = (self.max_width, self.fps), now
                        img = _apply_mask(img, self.geom)   # hide private windows
                        frame, black = self._convert(img)
                        if not self._post(self._publish, frame):
                            break
                        last_pub = now
                        # "Sharpen when still": once the screen stops changing, re-send
                        # the picture a few times so the encoder refines it to full
                        # quality within a fraction of a second (motion frames are
                        # coarser), like Chrome Remote Desktop's quality top-off.
                        refine = [now + 0.1, now + 0.3, now + 0.7]
                        if black:
                            black_since = black_since or now
                        else:
                            black_since = None
                    elif refine and now >= refine[0]:
                        refine.pop(0)
                        if not self._post(self._new.set):
                            break
                        last_pub = now
                    elif now - last_pub > 1.0:      # keep-alive while nothing changes
                        if not self._post(self._new.set):
                            break
                        last_pub = now
                    if black_since and now - black_since > 3:
                        self.status, self.detail = "black", ""
                    else:
                        self.status, self.detail = "ok", ""
                except Exception as e:  # noqa: BLE001  (screen locked, display asleep...)
                    self.status, self.detail = "error", "%s: %s" % (e.__class__.__name__, e)
                    if now - err_at > 10:
                        log("capture error (%s); retrying" % self.detail)
                        err_at = now
                    try:
                        if sct is not None:
                            sct.close()
                    except Exception:  # noqa: BLE001
                        pass
                    sct, prev, area = None, None, None
                    if self._frame is None:         # something to show meanwhile
                        blank = VideoFrame.from_ndarray(np.zeros((360, 640, 3), np.uint8), format="rgb24")
                        if not self._post(self._publish, blank):
                            break
                    elif now - last_pub > 1.0:
                        if not self._post(self._new.set):
                            break
                        last_pub = now
                    self._halt.wait(0.5)
                    continue
                fast = now < self._busy_until or now - last_change < 1.0
                nxt += 1.0 / (self.fps if fast else IDLE_FPS)
                delay = nxt - time.monotonic()
                if delay < -0.1:
                    nxt = time.monotonic()           # fell behind: don't burst
                elif delay > 0:
                    self._halt.wait(delay)
        finally:
            if dx is not None:
                dx.release()
            if sct is not None:
                sct.close()

    async def recv(self):
        if self.readyState != "live":
            raise MediaStreamError
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="capture", daemon=True)
            self._thread.start()
        await self._new.wait()
        self._new.clear()
        if self.readyState != "live":
            raise MediaStreamError
        frame = self._frame
        if self._t0 is None:
            self._t0 = time.monotonic()
        frame.pts = int((time.monotonic() - self._t0) * VIDEO_CLOCK_RATE)
        frame.time_base = VIDEO_TIME_BASE
        frame.pict_type = PictureType.NONE   # a forced keyframe must not stick to a re-sent frame
        return frame

    def stop(self):
        super().stop()
        self._halt.set()
        self._new.set()


# ---- audio -----------------------------------------------------------------
RATE, BLOCK = 48000, 960            # 20 ms stereo s16 frames for Opus
SILENCE = np.zeros((BLOCK, 2), np.int16)
# Input devices that actually carry the computer's own sound output.
LOOPBACK_WORDS = ("blackhole", "loopback", "soundflower", "vb-cable", "cable output",
                  "stereo mix", "what u hear", "monitor of")


def _use_wasapi():
    """Windows: `soundcard` (WASAPI), which can also record what each speaker
    plays. Elsewhere: sounddevice (PortAudio) input devices."""
    if not IS_WIN:
        return False
    try:
        import importlib.util
        return importlib.util.find_spec("soundcard") is not None
    except Exception:  # noqa: BLE001
        return False


class AudioSources:
    """The host's sound sources, for the viewer to choose from:
      out:<id>    what a speaker / headphone output is playing (Windows)
      in:<id>     a microphone or other input (Windows)
      in:name:<n> an input device by name (macOS: mics, BlackHole...)
      in:default / out:default follow the system default; "off" = no sound.
    Each source in use has one AudioHub shared by everyone listening to it."""

    def __init__(self, args):
        self.args = args
        self.hubs = {}
        self.items = []
        self.listed_at = 0.0
        # one long-lived thread for listing devices (also soundcard's COM home)
        self._pool = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="audio-devices")

    def _list_sync(self):
        items = []
        if _use_wasapi():
            import soundcard as sc
            warnings.filterwarnings("ignore", message=".*discontinuity.*")
            items.append({"id": "out:default", "name": "Default speakers", "kind": "output", "default": True})
            for s in sc.all_speakers():
                items.append({"id": "out:" + s.id, "name": s.name, "kind": "output"})
            items.append({"id": "in:default", "name": "Default microphone", "kind": "input", "default": True})
            for m in sc.all_microphones():
                items.append({"id": "in:" + m.id, "name": m.name, "kind": "input"})
        else:
            import sounddevice as sd
            items.append({"id": "in:default", "name": "Default input", "kind": "input", "default": True})
            for d in sd.query_devices():
                if d["max_input_channels"] > 0:
                    name = str(d["name"])
                    loop = any(w in name.lower() for w in LOOPBACK_WORDS)
                    items.append({"id": "in:name:" + name, "name": name,
                                  "kind": "loopback" if loop else "input"})
        return items

    async def refresh(self, max_age=5.0):
        if self.items and time.monotonic() - self.listed_at < max_age:
            return self.items
        try:
            self.items = await asyncio.get_running_loop().run_in_executor(self._pool, self._list_sync)
            self.listed_at = time.monotonic()
        except Exception as e:  # noqa: BLE001
            log("couldn't list sound devices:", e)
        return self.items

    def known(self, sid):
        return sid == "off" or any(it["id"] == sid for it in self.items)

    def name(self, sid):
        for it in self.items:
            if it["id"] == sid:
                return it["name"]
        return sid

    def default_id(self):
        """The source a new viewer hears first (from --audio-source / --audio-device)."""
        a = self.args
        if a.audio_device is not None:
            dev = a.audio_device
            if isinstance(dev, int):
                try:
                    import sounddevice as sd
                    dev = sd.query_devices(dev)["name"]
                except Exception:  # noqa: BLE001
                    pass
            return "in:name:%s" % dev
        src = a.audio_source
        if src == "auto":
            src = "system" if IS_WIN else "mic"
        if src == "system":
            if _use_wasapi():
                return "out:default"
            for it in self.items:
                if it["kind"] == "loopback":
                    return it["id"]
            log("no system-sound device (macOS: install BlackHole, see README); using the default input")
        return "in:default"

    def hub(self, sid):
        h = self.hubs.get(sid)
        if h is None:
            h = self.hubs[sid] = AudioHub(sid)
        return h


class AudioHub:
    """One capture of one source, feeding every viewer listening to it. Starts
    with the first listener, stops (mic light off) when the last one leaves."""

    def __init__(self, sid):
        self.sid = sid
        self.subs = set()
        self.lock = threading.Lock()
        self._stream = None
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
            if q not in self.subs:
                return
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
        sid = self.sid
        if _use_wasapi():
            self._start_wasapi()
        elif sid.startswith("out:"):
            raise RuntimeError("capturing a speaker needs Windows (macOS: use BlackHole)")
        else:
            self._start_sd(sid[len("in:name:"):] if sid.startswith("in:name:") else None)

    def _start_sd(self, device):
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
        log("sound: capturing \"%s\"" % info["name"])

    def _start_wasapi(self):
        sid = self.sid
        stop, ready, err = threading.Event(), threading.Event(), []

        def resolve(sc):
            """-> (device to record, its id, label)"""
            if sid == "out:default":
                spk = sc.default_speaker()
                # exact id: a same-named microphone (headsets) must not win
                return sc.get_microphone(id=spk.id, include_loopback=True), spk.id, spk.name
            if sid.startswith("out:"):
                spk_id = sid[4:]
                label = next((s.name for s in sc.all_speakers() if s.id == spk_id), spk_id)
                return sc.get_microphone(id=spk_id, include_loopback=True), spk_id, label
            if sid == "in:default":
                m = sc.default_microphone()
            elif sid.startswith("in:name:"):
                m = sc.get_microphone(id=sid[8:])
            else:
                m = sc.get_microphone(id=sid[3:])
            return m, m.id, m.name

        def default_now(sc):
            if sid == "out:default":
                return sc.default_speaker().id
            if sid == "in:default":
                return sc.default_microphone().id
            return None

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
            follow = sid in ("out:default", "in:default")
            try:
                while not stop.is_set():
                    try:
                        dev, ident, label = resolve(sc)
                        ch = 2
                        if sid.startswith("in:"):
                            try:
                                ch = max(1, min(2, int(dev.channels)))
                            except Exception:  # noqa: BLE001
                                ch = 2
                        with dev.recorder(samplerate=RATE, channels=ch) as rec:
                            log("sound: capturing \"%s\"" % label)
                            ready.set()
                            checked = time.monotonic()
                            while not stop.is_set():
                                data = rec.record(numframes=BLOCK)
                                pcm = (np.clip(data, -1.0, 1.0) * 32767).astype(np.int16)
                                if pcm.ndim == 1:
                                    pcm = pcm.reshape(-1, 1)
                                if pcm.shape[1] == 1:
                                    pcm = np.repeat(pcm, 2, axis=1)
                                self._emit(pcm[:, :2])
                                if follow and time.monotonic() - checked > 2:   # default changed?
                                    checked = time.monotonic()
                                    if default_now(sc) != ident:
                                        break
                    except Exception as e:  # noqa: BLE001  (device unplugged...)
                        if not ready.is_set():
                            err.append(e)
                            ready.set()
                            return
                        log("sound capture interrupted (%s); retrying" % e)
                        stop.wait(1.0)
            finally:
                if com:
                    ctypes.windll.ole32.CoUninitialize()

        self._stop = stop
        threading.Thread(target=run, name="sound", daemon=True).start()
        ready.wait(8)
        if err or not ready.is_set():
            stop.set()
            self._stop = None
            raise err[0] if err else RuntimeError("sound device didn't start")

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


class AudioTrack(MediaStreamTrack):
    """One viewer's sound. The viewer can switch the source at any time; the
    WebRTC track stays the same, so no reconnect is needed."""

    kind = "audio"

    def __init__(self, sources):
        super().__init__()
        self.sources = sources
        self.sid = None
        self.hub = None
        self.q = queue.Queue()
        self.error = None
        self._switching = asyncio.Lock()     # NB: pyee already uses self._lock
        self._t0 = None
        self._ts = 0
        self._primed = False

    async def switch(self, sid):
        """Listen to another source ("off" = silence). Returns an error text or None."""
        loop = asyncio.get_running_loop()
        async with self._switching:
            if sid == self.sid and (self.hub is not None or sid == "off"):
                return None
            hub, q = None, queue.Queue()
            if sid != "off":
                hub = self.sources.hub(sid)
                try:
                    q = await loop.run_in_executor(None, hub.subscribe)
                except Exception as e:  # noqa: BLE001
                    self.error = str(e) or e.__class__.__name__
                    log("sound source \"%s\" failed: %s" % (self.sources.name(sid), self.error))
                    return self.error
            old_hub, old_q = self.hub, self.q
            self.hub, self.q, self.sid, self.error, self._primed = hub, q, sid, None, False
            if old_hub is not None:
                await loop.run_in_executor(None, old_hub.unsubscribe, old_q)
            if self.readyState != "live" and hub is not None:     # stopped meanwhile
                self.hub = None
                await loop.run_in_executor(None, hub.unsubscribe, q)
            return None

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
        q = self.q
        # small jitter buffer: start once 2 blocks are queued, cap at ~100 ms
        if not self._primed and q.qsize() >= 2:
            self._primed = True
        while q.qsize() > 5:
            try:
                q.get_nowait()
            except queue.Empty:
                break
        block = SILENCE
        if self._primed:
            try:
                block = q.get_nowait()
            except queue.Empty:
                self._primed = False
        frame = AudioFrame.from_ndarray(block.reshape(1, -1), format="s16", layout="stereo")
        frame.sample_rate = RATE
        frame.pts = self._ts
        frame.time_base = fractions.Fraction(1, RATE)
        return frame

    def stop(self):
        super().stop()
        hub, q, self.hub = self.hub, self.q, None
        if hub is not None:
            hub.unsubscribe(q)


# ---- pointer shape, clipboard, lock state, keep-awake ----------------------
def _b64(data):
    return base64.b64encode(bytes(data)).decode("ascii")


class CursorWatcher:
    """Reports the host's pointer shape (arrow, I-beam, hand, resize...) so the
    viewer's own lag-free mouse pointer can take the same shape."""

    WIN_CSS = {32512: "default", 32513: "text", 32514: "wait", 32515: "crosshair",
               32516: "default", 32642: "nwse-resize", 32643: "nesw-resize",
               32644: "ew-resize", 32645: "ns-resize", 32646: "move",
               32648: "not-allowed", 32649: "pointer", 32650: "progress", 32651: "help"}

    def __init__(self):
        self.msg = {"t": "cursor", "css": "default"}
        self._sig = None
        self._impl = None
        try:
            if IS_MAC:
                import AppKit
                self._ak = AppKit
                self._impl = self._mac
            elif IS_WIN:
                self._win_setup()
                self._impl = self._win
        except Exception as e:  # noqa: BLE001
            log("pointer shape sync unavailable:", e)

    def poll(self):
        """New message when the shape changed, else None."""
        if self._impl is None:
            return None
        try:
            msg = self._impl()
        except Exception:  # noqa: BLE001
            return None
        if msg is not None:
            self.msg = msg
        return msg

    # macOS: the real cursor image, so custom app cursors work too
    def _render(self, img, w, h):
        ak = self._ak
        rep = ak.NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
            None, w, h, 8, 4, True, False, ak.NSDeviceRGBColorSpace, 0, 0)
        ctx = ak.NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep)
        ak.NSGraphicsContext.saveGraphicsState()
        try:
            ak.NSGraphicsContext.setCurrentContext_(ctx)
            img.drawInRect_fromRect_operation_fraction_(
                ak.NSMakeRect(0, 0, w, h), ak.NSZeroRect, ak.NSCompositingOperationCopy, 1.0)
            ctx.flushGraphics()
        finally:
            ak.NSGraphicsContext.restoreGraphicsState()
        return rep

    def _mac(self):
        ak = self._ak
        cur = ak.NSCursor.currentSystemCursor()
        if cur is None:
            return None
        img, hs = cur.image(), cur.hotSpot()
        sz = img.size()
        w, h = max(1, int(round(sz.width))), max(1, int(round(sz.height)))
        small = self._render(img, w, h)
        sig = (hs.x, hs.y, w, h, hashlib.sha1(bytes(small.TIFFRepresentation())).digest())
        if sig == self._sig:
            return None
        self._sig = sig
        png = ak.NSBitmapImageFileTypePNG
        big = self._render(img, w * 2, h * 2)
        return {"t": "cursor", "hx": int(round(hs.x)), "hy": int(round(hs.y)),
                "png": _b64(small.representationUsingType_properties_(png, {})),
                "png2": _b64(big.representationUsingType_properties_(png, {}))}

    # Windows: map the standard system cursors to CSS cursor names
    def _win_setup(self):
        import ctypes
        from ctypes import wintypes

        class CURSORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("hCursor", wintypes.HANDLE), ("ptScreenPos", wintypes.POINT)]

        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
        u32.GetCursorInfo.restype = wintypes.BOOL
        u32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        u32.LoadCursorW.restype = wintypes.HANDLE
        self._ct, self._CI, self._u32 = ctypes, CURSORINFO, u32
        self._handles = {}
        for idc, css in self.WIN_CSS.items():
            h = u32.LoadCursorW(None, ctypes.c_void_p(idc))   # shared system cursors
            if h:
                self._handles[h] = css

    def _win(self):
        ci = self._CI()
        ci.cbSize = self._ct.sizeof(ci)
        if not self._u32.GetCursorInfo(self._ct.byref(ci)):
            return None
        css = self._handles.get(ci.hCursor, "default") if ci.hCursor else "default"
        if css == self._sig:
            return None
        self._sig = css
        return {"t": "cursor", "css": css}


MAX_CLIP_IMAGE = 30 << 20            # bytes; bigger clipboard images aren't shared
CLIP_CHUNK = 32 * 1024              # raw bytes per data-channel message (base64 stays < 64 KiB)


def image_to_bgra(data):
    """Decode PNG / JPEG / GIF / TIFF / BMP / WebP bytes -> (H, W, 4) BGRA array."""
    import io
    import av
    with av.open(io.BytesIO(data)) as c:
        frame = next(c.decode(video=0))
        return frame.to_ndarray(format="bgra")


def bgra_to_png(img):
    import av
    fr = VideoFrame.from_ndarray(np.ascontiguousarray(img), format="bgra").reformat(format="rgba")
    c = av.CodecContext.create("png", "w")
    c.width, c.height, c.pix_fmt = fr.width, fr.height, "rgba"
    return b"".join(bytes(p) for p in c.encode(fr)) + b"".join(bytes(p) for p in c.encode(None))


def dib_to_bgra(dib):
    """Windows CF_DIB (BITMAPINFOHEADER + pixels), 24/32-bit -> BGRA array."""
    import struct
    size, w, h, _planes, bpp, comp = struct.unpack_from("<IiiHHI", dib, 0)
    if bpp not in (24, 32) or comp not in (0, 3) or w <= 0 or h == 0:
        raise ValueError("unsupported bitmap (%d bpp, compression %d)" % (bpp, comp))
    clr_used = struct.unpack_from("<I", dib, 32)[0] if size >= 36 else 0
    off = size + (12 if comp == 3 and size == 40 else 0) + clr_used * 4
    top_down, h = h < 0, abs(h)
    stride = ((w * bpp + 31) // 32) * 4
    rows = np.frombuffer(dib, np.uint8, count=stride * h, offset=off).reshape(h, stride)
    px = rows[:, :w * (bpp // 8)].reshape(h, w, bpp // 8)
    if not top_down:
        px = px[::-1]
    out = np.empty((h, w, 4), np.uint8)
    out[..., :3] = px[..., :3]
    if bpp == 32 and px[..., 3].any():
        out[..., 3] = px[..., 3]
    else:
        out[..., 3] = 255                      # 24-bit, or 32-bit with an unused alpha byte
    return out


def bgra_to_webp(img):
    """Lossless WebP: pixel-exact, ~40% smaller than PNG for screenshots,
    ~25% for photos. The fastest effort level compresses about as well."""
    import av
    fr = VideoFrame.from_ndarray(np.ascontiguousarray(img), format="bgra")
    c = av.CodecContext.create("libwebp", "w")
    c.width, c.height, c.pix_fmt = fr.width, fr.height, "bgra"
    c.options = {"lossless": "1", "compression_level": "1"}
    return b"".join(bytes(p) for p in c.encode(fr)) + b"".join(bytes(p) for p in c.encode(None))


def smallest_lossless(img, png):
    """-> (bytes, mime): lossless WebP when clearly smaller, else the PNG."""
    try:
        webp = bgra_to_webp(img)
    except Exception:  # noqa: BLE001  (no libwebp in this build)
        webp = None
    if webp and len(webp) < 0.9 * len(png):
        return webp, "image/webp"
    return png, "image/png"


def bgra_to_dib(img):
    """BGRA array -> CF_DIB (32-bit, bottom-up). Transparent parts become white,
    as apps reading CF_DIB ignore alpha (they'd show black otherwise)."""
    import struct
    h, w = img.shape[:2]
    a = img[..., 3:4].astype(np.uint16)
    rgb = (img[..., :3].astype(np.uint16) * a + 255 * (255 - a)) // 255
    px = np.empty((h, w, 4), np.uint8)
    px[..., :3], px[..., 3] = rgb, 255
    header = struct.pack("<IiiHHIIiiII", 40, w, h, 1, 32, 0, w * h * 4, 2835, 2835, 0, 0)
    return header + px[::-1].tobytes()


class Clipboard:
    """The host's clipboard, text and images: polled for changes, set from
    the viewer. When both are present (e.g. copied spreadsheet cells, which
    also carry a picture of the cells) the text wins."""

    def __init__(self):
        self.available = False
        self.last_seq = None
        self.ignore_seq = None               # the change we made ourselves
        self.from_viewer = None
        try:
            if IS_MAC:
                import AppKit
                self._ak = AppKit
                self._pb = AppKit.NSPasteboard.generalPasteboard()
                self._type = AppKit.NSPasteboardTypeString
                self.available = True
            elif IS_WIN:
                self._win_setup()
                self.available = True
        except Exception as e:  # noqa: BLE001
            log("clipboard sync unavailable:", e)

    def _win_setup(self):
        import ctypes
        from ctypes import wintypes
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u32.GetClipboardSequenceNumber.restype = wintypes.DWORD
        u32.OpenClipboard.argtypes = [wintypes.HWND]
        u32.OpenClipboard.restype = wintypes.BOOL
        u32.CloseClipboard.restype = wintypes.BOOL
        u32.EmptyClipboard.restype = wintypes.BOOL
        u32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
        u32.IsClipboardFormatAvailable.restype = wintypes.BOOL
        u32.GetClipboardData.argtypes = [wintypes.UINT]
        u32.GetClipboardData.restype = wintypes.HANDLE
        u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        u32.SetClipboardData.restype = wintypes.HANDLE
        u32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
        u32.RegisterClipboardFormatW.restype = wintypes.UINT
        k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        k32.GlobalAlloc.restype = wintypes.HGLOBAL
        k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        k32.GlobalLock.restype = ctypes.c_void_p
        k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        k32.GlobalUnlock.restype = wintypes.BOOL
        k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
        k32.GlobalFree.restype = wintypes.HGLOBAL
        k32.GlobalSize.argtypes = [wintypes.HGLOBAL]
        k32.GlobalSize.restype = ctypes.c_size_t
        u32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
        u32.CreateWindowExW.restype = wintypes.HWND
        u32.DestroyWindow.argtypes = [wintypes.HWND]
        u32.DestroyWindow.restype = wintypes.BOOL
        self._ct, self._u32, self._k32 = ctypes, u32, k32
        self._cf_png = u32.RegisterClipboardFormatW("PNG")     # what browsers/Office/Snipping Tool use

    def _win_open(self, hwnd=None):
        for _ in range(10):                   # another app may hold it briefly
            if self._u32.OpenClipboard(hwnd):
                return True
            time.sleep(0.01)
        return False

    def _win_read(self, fmt):
        """Raw bytes of one clipboard format (clipboard must be open)."""
        h = self._u32.GetClipboardData(fmt)
        if not h:
            return None
        p = self._k32.GlobalLock(h)
        if not p:
            return None
        try:
            return self._ct.string_at(p, self._k32.GlobalSize(h))
        finally:
            self._k32.GlobalUnlock(h)

    def _win_write(self, items):
        """Replace the clipboard with {format: bytes}."""
        handles = []
        for fmt, data in items.items():
            h = self._k32.GlobalAlloc(0x0002, len(data))      # GMEM_MOVEABLE
            p = self._k32.GlobalLock(h) if h else None
            if not p:
                if h:
                    self._k32.GlobalFree(h)
                continue
            self._ct.memmove(p, data, len(data))
            self._k32.GlobalUnlock(h)
            handles.append((fmt, h))
        # Writing needs a window as clipboard owner (with NULL, EmptyClipboard
        # leaves no owner and SetClipboardData may fail): a throwaway one.
        hwnd = self._u32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, None, None, None, None)
        try:
            if not self._win_open(hwnd):
                for _, h in handles:
                    self._k32.GlobalFree(h)
                return
            try:
                self._u32.EmptyClipboard()
                for fmt, h in handles:
                    if not self._u32.SetClipboardData(fmt, h):  # on success Windows owns h
                        self._k32.GlobalFree(h)
            finally:
                self._u32.CloseClipboard()
        finally:
            if hwnd:
                self._u32.DestroyWindow(hwnd)

    def seq(self):
        return self._pb.changeCount() if IS_MAC else self._u32.GetClipboardSequenceNumber()

    def get(self):
        if IS_MAC:
            s = self._pb.stringForType_(self._type)
            return str(s) if s is not None else None
        CF_UNICODETEXT = 13
        if not self._u32.IsClipboardFormatAvailable(CF_UNICODETEXT) or not self._win_open():
            return None
        try:
            raw = self._win_read(CF_UNICODETEXT)
        finally:
            self._u32.CloseClipboard()
        if not raw:
            return None
        return raw.decode("utf-16-le", "replace").split("\x00", 1)[0].replace("\r\n", "\n")

    def get_image(self):
        """-> (kind, bytes) with kind "png" / "tiff" / "dib", or None."""
        if IS_MAC:
            for kind, t in (("png", self._ak.NSPasteboardTypePNG), ("tiff", self._ak.NSPasteboardTypeTIFF)):
                d = self._pb.dataForType_(t)
                if d is not None and len(d):
                    return kind, bytes(d)
            return None
        CF_DIB = 8
        fmt = (self._cf_png if self._u32.IsClipboardFormatAvailable(self._cf_png)
               else CF_DIB if self._u32.IsClipboardFormatAvailable(CF_DIB) else None)
        if fmt is None or not self._win_open():
            return None
        try:
            raw = self._win_read(fmt)
        finally:
            self._u32.CloseClipboard()
        return (("png" if fmt == self._cf_png else "dib"), raw) if raw else None

    def set(self, text):
        self.from_viewer = text
        if IS_MAC:
            self._pb.clearContents()
            self._pb.setString_forType_(text, self._type)
        else:
            data = text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-16-le") + b"\x00\x00"
            self._win_write({13: data})
        self.ignore_seq = self.seq()

    def set_image(self, png, dib=None):
        """Put an image on the clipboard (PNG; on Windows also as a bitmap for
        apps like Paint that only read CF_DIB)."""
        self.from_viewer = None
        if IS_MAC:
            ak = self._ak
            rep = ak.NSBitmapImageRep.imageRepWithData_(png)
            self._pb.clearContents()
            self._pb.setData_forType_(png, ak.NSPasteboardTypePNG)
            if rep is not None:
                self._pb.setData_forType_(rep.TIFFRepresentation(), ak.NSPasteboardTypeTIFF)
        else:
            items = {self._cf_png: png}
            if dib is not None:
                items[8] = dib
            self._win_write(items)
        self.ignore_seq = self.seq()

    def poll(self):
        """What was newly copied on the host (not our own echoes):
        ("text", str) / ("image", kind, bytes) / None."""
        if not self.available:
            return None
        try:
            s = self.seq()
            if s == self.last_seq:
                return None
            first, self.last_seq = self.last_seq is None, s
            if first or s == self.ignore_seq:
                return None        # only changes made on the host during the session
            text = self.get()
            if text and text.strip():
                return None if text == self.from_viewer else ("text", text[:200000])
            img = self.get_image()
        except Exception:  # noqa: BLE001
            return None
        if img and len(img[1]) <= MAX_CLIP_IMAGE:
            return ("image",) + img
        return None


def screen_locked():
    """True / False, or None when unknown."""
    try:
        if IS_MAC:
            import Quartz
            d = Quartz.CGSessionCopyCurrentDictionary()
            return bool(d and d.get("CGSSessionScreenIsLocked"))
        if IS_WIN:
            import ctypes
            from ctypes import wintypes
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            u32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            u32.OpenInputDesktop.restype = wintypes.HANDLE
            u32.GetUserObjectInformationW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                      wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
            u32.CloseDesktop.argtypes = [wintypes.HANDLE]
            h = u32.OpenInputDesktop(0, False, 0x0001)          # DESKTOP_READOBJECTS
            if not h:
                return None                 # usually the secure desktop; caller decides
            try:
                buf = ctypes.create_unicode_buffer(256)
                need = wintypes.DWORD(0)
                if not u32.GetUserObjectInformationW(h, 2, buf, ctypes.sizeof(buf), ctypes.byref(need)):
                    return None
                return buf.value.lower() != "default"           # "Winlogon" = lock/UAC
            finally:
                u32.CloseDesktop(h)
    except Exception:  # noqa: BLE001
        return None
    return None


class KeepAwake:
    """While someone is connected: no system sleep, no display sleep (so no
    idle lock either); wake the display when a viewer arrives."""

    def __init__(self):
        self.on = False
        self._proc = None

    def set(self, on):
        if on == self.on:
            return
        self.on = on
        try:
            if IS_WIN:
                import ctypes
                ES_CONTINUOUS, ES_SYSTEM, ES_DISPLAY = 0x80000000, 0x1, 0x2
                ctypes.windll.kernel32.SetThreadExecutionState(
                    ES_CONTINUOUS | ES_SYSTEM | ES_DISPLAY if on else ES_CONTINUOUS)
            elif IS_MAC:
                if on:
                    self._proc = subprocess.Popen(["caffeinate", "-d", "-i", "-w", str(os.getpid())],
                                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                elif self._proc is not None:
                    self._proc.terminate()
                    self._proc = None
        except Exception as e:  # noqa: BLE001
            log("keep-awake unavailable:", e)

    @staticmethod
    def wake_display():
        try:
            if IS_MAC:
                subprocess.Popen(["caffeinate", "-u", "-t", "2"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            elif IS_WIN:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x2)   # ES_DISPLAY_REQUIRED
        except Exception:  # noqa: BLE001
            pass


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
        self.status_sent = None
        self.clip_on = True
        self.bulk = None                      # data channel for images
        self._incoming = {}                   # image uploads in progress

        @self.pc.on("datachannel")
        def on_datachannel(channel):
            if channel.label == "bulk":       # images (big): own channel, so input never waits
                self.bulk = channel

                @channel.on("message")
                def on_bulk_message(message):
                    self.last_seen = time.monotonic()
                    self.on_bulk(message)
                return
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
            self.send(self.host.cursor.msg)
            self.send_audio()
            asyncio.ensure_future(self.watchdog())

        @self.pc.on("connectionstatechange")
        async def on_state():
            st = self.pc.connectionState
            if st == "connected" and not self.connected:
                self.connected = True
                log("viewer %s connected (%d active)" % (self.vid[:6], len(self.host.sessions)))
                self.host.on_viewer_arrived(self)
            elif st in ("failed", "closed"):
                await self.close()

    def _become_dtls_server(self):
        """Advertise setup:passive so the host is the DTLS *server* and the
        browser is the DTLS client that sends the ClientHello.

        aiortc, as the answerer, defaults to the DTLS client role. On some hosts
        the ClientHello aiortc emits is silently dropped by the browser's DTLS
        server, so ICE connects but the handshake never completes and the viewer
        is stuck on "Connecting". A browser's ClientHello is always well-formed
        and aiortc's server accepts it, so flipping the role fixes those hosts.
        Must run after setRemoteDescription + addTrack and before createAnswer:
        createAnswer copies each transport's _role into the SDP, and
        setLocalDescription then applies it."""
        transports = set()
        for coll in (self.pc.getSenders(), self.pc.getReceivers()):
            for item in coll:
                t = getattr(item, "transport", None)
                if t is not None:
                    transports.add(t)
        sctp = getattr(self.pc, "sctp", None)
        if sctp is not None and getattr(sctp, "transport", None) is not None:
            transports.add(sctp.transport)
        n = 0
        for t in transports:
            # only flip while still negotiating; never touch an open transport
            if getattr(t, "_role", None) in ("auto", "client"):
                t._role = "server"
                n += 1
        if n:
            log("DTLS: host will be the server (browser sends the ClientHello)")

    async def negotiate(self, offer_sdp):
        if VIDEO["codec"] == "h264":
            prefer_h264(self.pc)            # VP8 remains the fallback (e.g. Firefox without H.264)
        await self.pc.setRemoteDescription(RTCSessionDescription(offer_sdp, "offer"))
        self.video = ScreenTrack(self.args.monitor, self.args.max_width, self.args.fps)
        self.pc.addTrack(self.video)
        if self.host.sources is not None and "m=audio" in offer_sdp:
            # Always add the track (silent until a source starts), so the
            # viewer can switch to a working device if the default one fails.
            self.audio = AudioTrack(self.host.sources)
            self.pc.addTrack(self.audio)
            self.host.spawn(self.start_audio())
        if not self.args.dtls_client:
            self._become_dtls_server()
        answer = await self.pc.createAnswer()
        await self.pc.setLocalDescription(answer)     # waits for ICE gathering
        return self.pc.localDescription.sdp

    async def start_audio(self):
        src = self.host.sources
        await src.refresh()
        if self.audio is not None and self.audio.sid is None and not self.closed:
            await self.audio.switch(src.default_id())
            self.send_audio()

    # ---- images on the clipboard (both ways), over the "bulk" channel ----
    def send_image(self, data, mime="image/png"):
        ch = self.bulk
        if ch is None or ch.readyState != "open":
            return
        iid, n = secrets.token_hex(4), max(1, -(-len(data) // CLIP_CHUNK))
        for i in range(n):
            part = data[i * CLIP_CHUNK:(i + 1) * CLIP_CHUNK]
            ch.send(json.dumps({"t": "img", "id": iid, "i": i, "n": n, "mime": mime,
                                "d": base64.b64encode(part).decode("ascii")}))

    def on_bulk(self, raw):
        try:
            m = json.loads(raw)
            if m.get("t") != "img":
                return
            iid, i, n = str(m.get("id", ""))[:32], int(m.get("i", -1)), int(m.get("n", 0))
            part = base64.b64decode(str(m.get("d", "")))
        except (ValueError, TypeError):
            return
        now = time.monotonic()
        for k in [k for k, v in self._incoming.items() if now - v["at"] > 120]:
            self._incoming.pop(k, None)               # abandoned uploads
        if not iid or not 0 <= i < n or n > MAX_CLIP_IMAGE // CLIP_CHUNK + 2:
            return
        e = self._incoming.setdefault(iid, {"n": n, "parts": {}, "size": 0, "at": now})
        if i not in e["parts"]:
            e["parts"][i] = part
            e["size"] += len(part)
        if e["size"] > MAX_CLIP_IMAGE:
            self._incoming.pop(iid, None)
            self.send({"t": "cliperr", "id": iid, "error": "image too large"})
        elif len(e["parts"]) == e["n"]:
            self._incoming.pop(iid, None)
            self.host.spawn(self.receive_image(iid, b"".join(e["parts"][k] for k in range(e["n"]))))

    async def receive_image(self, iid, data):
        """Viewer pasted an image: put it on the host clipboard, then tell the
        viewer (it presses Ctrl/⌘+V only after this)."""
        cb = self.host.clipboard
        if cb is None or not cb.available or not self.clip_on or self.input is None:
            self.send({"t": "cliperr", "id": iid, "error": "clipboard sharing is off on the host"})
            return

        def convert():
            img = image_to_bgra(data)
            png = data if data[:8] == b"\x89PNG\r\n\x1a\n" else bgra_to_png(img)
            return png, (bgra_to_dib(img) if IS_WIN else None)
        try:
            png, dib = await asyncio.get_running_loop().run_in_executor(None, convert)
            cb.set_image(png, dib)
            self.send({"t": "clipok", "id": iid})
        except Exception as e:  # noqa: BLE001
            self.send({"t": "cliperr", "id": iid, "error": str(e) or e.__class__.__name__})

    def send_audio(self):
        """Which sound sources the host has, and which one this viewer hears."""
        src, a = self.host.sources, self.audio
        if src is None or a is None:
            self.send({"t": "audio", "disabled": True, "sources": [], "current": None})
            return
        self.send({"t": "audio", "sources": src.items, "current": a.sid, "error": a.error})

    async def audio_request(self, sid=None):
        src, a = self.host.sources, self.audio
        if src is not None and a is not None:
            await src.refresh(max_age=0)                  # devices may have changed
            if sid is not None:
                if src.known(sid):
                    await a.switch(sid)
                else:
                    a.error = "that device is no longer available"
        self.send_audio()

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
                   "audio": self.host.sources is not None,
                   "clipboard": bool(self.host.clipboard and self.host.clipboard.available),
                   "encoder": VIDEO["label"]})

    def send_status(self, locked):
        """Tell the viewer why the picture may be black or frozen."""
        v = self.video
        state = v.status if v else "ok"
        if locked or (locked is None and IS_WIN and state != "ok"):
            state = "locked"
        msg = {"t": "status", "state": state, "detail": v.detail if v else "", "os": OS_NAME,
               "capture": v.capture if v else None}
        if msg != self.status_sent:
            self.status_sent = msg
            self.send(msg)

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
            if t == "quality" and self.video is not None:
                self.video.set_quality(str(m.get("p", "balanced")))
                return
            if t == "audiosrc":                   # viewer picks what to listen to
                self.host.spawn(self.audio_request(str(m.get("id", ""))))
                return
            if t == "audiolist":
                self.host.spawn(self.audio_request())
                return
            if t == "rec":                        # transparency: note it in the host's log
                log("viewer %s %s recording" % (self.vid[:6], "started" if m.get("on") else "stopped"))
                return
            if t == "clipsync":                   # viewer turned clipboard sharing on/off
                self.clip_on = bool(m.get("on", True))
                return
            if t == "chat":                       # open comms channel between viewers
                text = " ".join(str(m.get("s", "")).split("\n"))
                text = "".join(c for c in text if c.isprintable()).strip()[:2000]
                name = "".join(c for c in str(m.get("name", "")) if c.isprintable()).strip()[:40]
                cid = "".join(c for c in str(m.get("cid", "")) if c.isalnum())[:16]
                if text:
                    self.host.broadcast_chat(name or ("Viewer " + self.vid[:4]), text, self.vid, cid)
                return
            inp = self.input
            if inp is None or self.video is None:
                return
            if t == "clip":                       # viewer's clipboard -> host clipboard
                cb = self.host.clipboard
                if cb is not None and cb.available and self.clip_on:
                    cb.set(str(m.get("s", ""))[:200000])
                return
            self.video.kick()                     # input -> screen will change: full fps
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

    async def bye_close(self):
        """The viewer's signalling socket dropped before this session finished
        connecting. Don't tear a handshake down for a brief relay blip or a
        viewer that reconnects with a new id -- the DTLS handshake happens while
        we're still 'connecting', and killing it there is what leaves the viewer
        stuck. Give it time to reach 'connected'; close only if it never does."""
        await asyncio.sleep(12)
        if not self.connected and not self.closed:
            log("viewer %s left before connecting" % self.vid[:6])
            await self.close()


# ---- relay connection ------------------------------------------------------
def config_url(signal_ws_url):
    u = signal_ws_url.replace("wss://", "https://", 1).replace("ws://", "http://", 1)
    u = u.split("?")[0]
    if u.endswith("/ws"):
        u = u[:-3]
    return u.rstrip("/") + "/config"


def viewer_url(signal_ws_url):
    return config_url(signal_ws_url)[:-len("config")]


def _ice_urls(server):
    u = server.urls
    return [str(x) for x in (u if isinstance(u, (list, tuple)) else [u])]


def describe_ice(servers):
    urls = [u for s in servers for u in _ice_urls(s)]
    turn = [u for u in urls if u.lower().startswith(("turn:", "turns:"))]
    stun = [u for u in urls if u.lower().startswith(("stun:", "stuns:"))]
    return "%d server(s); TURN=%s; STUN=%s" % (
        len(servers),
        ", ".join(turn) if turn else "none (viewers on other networks will fail)",
        ", ".join(stun) if stun else "none")


def prefer_tcp_turn(servers):
    """aiortc uses only the FIRST TURN url it sees, so to make it pick a TCP/TLS
    transport (for a host whose network drops UDP to the TURN server) we move
    the TCP/TLS turn urls ahead of the UDP ones."""
    out = []
    for s in servers:
        urls = _ice_urls(s)
        if any(u.lower().startswith(("turn:", "turns:")) for u in urls):
            tcp = [u for u in urls if u.lower().startswith("turns:") or "transport=tcp" in u.lower()]
            if tcp:
                rest = [u for u in urls if u not in tcp]
                s = RTCIceServer(urls=tcp + rest, username=s.username, credential=s.credential)
        out.append(s)
    return out


class Host:
    def __init__(self, args, name, key, host_id):
        self.args, self.name, self.key, self.host_id = args, name, key, host_id
        self.sessions = {}
        self.ice = [RTCIceServer(urls=[DEFAULT_STUN])]
        self.ice_at = 0.0
        self._ice_logged = False
        self.seen = collections.deque(maxlen=512)
        self.failures = collections.deque()
        self.tasks = set()
        self.sources = AudioSources(args) if args.audio else None
        self.cursor = CursorWatcher()
        self.clipboard = Clipboard() if args.clipboard and not args.view_only else None
        self._clip_busy = False
        self.awake = KeepAwake()

    def broadcast_chat(self, name, text, from_vid, cid=""):
        """Relay a viewer's chat line to every connected viewer (the host is the
        hub). The chat is an open side-channel in the viewer UI, carried on the
        control data channel -- it is not part of the shared video. `cid` is the
        sender's per-page id, echoed so its own viewer can mark the line 'mine'."""
        msg = {"t": "chat", "name": name, "s": text,
               "id": from_vid[:6], "cid": cid, "ts": int(time.time() * 1000)}
        for s in list(self.sessions.values()):
            if s.connected and not s.closed:
                s.send(msg)
        log("chat %s: %s" % (name, text))

    def on_viewer_arrived(self, session):
        self.awake.set(True)
        self.awake.wake_display()
        if IS_WIN and session.input is not None:
            # Windows only lights a sleeping display / lock curtain on input.
            try:
                x, y = session.input.mouse.position
                session.input.mouse.position = (x + 1, y)
                session.input.mouse.position = (x, y)
            except Exception:  # noqa: BLE001
                pass

    async def share_image(self, kind, data):
        """An image was copied on the host: compress it (losslessly, off the
        event loop) and send it to every viewer that shares the clipboard."""
        def prepare():
            if kind == "png":
                end = data.rfind(b"IEND")             # Windows pads clipboard memory
                png = data[:end + 8] if end > 0 else data
                img = image_to_bgra(png)
            else:
                img = dib_to_bgra(data) if kind == "dib" else image_to_bgra(data)
                png = bgra_to_png(img)
            return smallest_lossless(img, png)
        try:
            blob, mime = await asyncio.get_running_loop().run_in_executor(None, prepare)
            for s in list(self.sessions.values()):
                if s.connected and not s.closed and s.clip_on:
                    s.send_image(blob, mime)
        except Exception as e:  # noqa: BLE001
            log("couldn't share the copied image:", e)
        finally:
            self._clip_busy = False

    async def services(self):
        """Pointer shape, clipboard, lock/black-screen status, keep-awake."""
        tick = 0
        while True:
            await asyncio.sleep(0.08)
            tick += 1
            live = [s for s in self.sessions.values() if s.connected and not s.closed]
            self.awake.set(bool(live))
            if not live:
                continue
            msg = self.cursor.poll()
            if msg is not None:
                for s in live:
                    s.send(msg)
            if self.clipboard is not None and tick % 6 == 0 and not self._clip_busy:
                got = self.clipboard.poll()
                if got and got[0] == "text":
                    for s in live:
                        if s.clip_on:
                            s.send({"t": "clip", "s": got[1]})
                elif got:
                    self._clip_busy = True
                    self.spawn(self.share_image(got[1], got[2]))
            if tick % 12 == 0:
                locked = screen_locked()
                for s in live:
                    s.send_status(locked)

    async def refresh_ice(self, http, force=False):
        if not force and time.monotonic() - self.ice_at < 600:
            return
        last = None
        for attempt in range(3 if force else 1):
            try:
                async with http.get(config_url(self.args.signal),
                                    timeout=aiohttp.ClientTimeout(total=5)) as r:
                    data = await r.json(content_type=None)
            except Exception as e:  # noqa: BLE001
                last = e
                if force and attempt < 2:
                    await asyncio.sleep(0.5 * (attempt + 1))
                continue
            if not isinstance(data.get("iceServers"), list):     # unexpected body
                break
            servers = [RTCIceServer(urls=s["urls"], username=s.get("username"),
                                    credential=s.get("credential"))
                       for s in data["iceServers"] if s.get("urls")]       # [] = LAN only, fine
            if getattr(self.args, "turn_tcp", False):
                servers = prefer_tcp_turn(servers)
            self.ice = servers
            self.ice_at = time.monotonic()
            if force or not self._ice_logged:
                self._ice_logged = True
                log("ICE from relay: " + describe_ice(servers))
            return
        if force or not self._ice_logged:
            self._ice_logged = True
            log("couldn't fetch ICE config from %s (%s); using STUN only — viewers on "
                "other networks may not connect. Is the relay reachable from this host?"
                % (config_url(self.args.signal), last.__class__.__name__ if last else "bad reply"))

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
                                    self.spawn(s.bye_close())
                            elif t == "error" and data.get("reason") == "name-taken":
                                log("the relay already has a different host named \"%s\"; "
                                    "start this one with --name <other-name>" % self.name)
                                backoff = 15
                    log("relay connection closed; reconnecting")
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    log("can't reach the relay at %s (%s): is relay.py running on the server? "
                        "Retrying in %ds…" % (self.args.signal, e.__class__.__name__, backoff))
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

    async def shutdown(self):
        for s in list(self.sessions.values()):
            await s.close()
        self.awake.set(False)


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
    p.add_argument("--clipboard", action=argparse.BooleanOptionalAction, default=True,
                   help="share copied text both ways (--no-clipboard to disable)")
    p.add_argument("--monitor", type=int, default=None,
                   help="screen to share at start: 1, 2, ... or 0 = all (default: primary)")
    p.add_argument("--max-width", type=int, default=2560,
                   help="cap the streamed width in px (0 = native). Lower = less CPU")
    p.add_argument("--fps", type=int, default=30, help="frame rate (default: 30)")
    p.add_argument("--max-bitrate", type=float, default=12.0,
                   help="video bitrate ceiling in Mbps; adapts down on slow links (default: 8)")
    p.add_argument("--max-viewers", type=int, default=3)
    p.add_argument("--audio", action=argparse.BooleanOptionalAction, default=True,
                   help="stream audio (on by default; --no-audio to disable)")
    p.add_argument("--audio-source", choices=("auto", "system", "mic"), default="auto",
                   help="auto = system sound on Windows, default input on macOS")
    p.add_argument("--audio-device", default=None, help="input device index or name (mic source)")
    p.add_argument("--encoder", choices=("auto", "hardware", "software", "vp8"), default="auto",
                   help="auto = H.264 on a zero-delay GPU encoder, else x264; hardware = any GPU "
                        "encoder; software = x264; vp8 = the old VP8 encoder")
    p.add_argument("--capture", choices=("auto", "dxgi", "gdi"), default="auto",
                   help="Windows screen capture: DXGI (fast, GPU) with GDI fallback, or GDI only")
    p.add_argument("--turn-tcp", action="store_true",
                   help="reach the TURN server over TCP (try this if this host's network "
                        "blocks or throttles UDP, so viewers get stuck on 'Connecting')")
    p.add_argument("--debug-webrtc", action="store_true",
                   help="print aiortc/aioice's own ICE + DTLS handshake logs, to diagnose "
                        "viewers that get stuck on 'Connecting'")
    p.add_argument("--dtls-client", action="store_true",
                   help="let the host be the DTLS client (old behaviour). By default the "
                        "host is the DTLS server so the browser drives the handshake; some "
                        "hosts' DTLS ClientHello is silently rejected by the browser, which "
                        "leaves viewers stuck on 'Connecting' with ICE already connected")
    p.add_argument("--log", default=None, help="append output to this file")
    p.add_argument("--private-browser", action=argparse.BooleanOptionalAction, default=True,
                   help="a hotkey opens a browser only the host sees, hidden from viewers "
                        "(--no-private-browser to disable)")
    p.add_argument("--private-hotkey", default=PRIVATE_HOTKEY_DEFAULT,
                   help="hotkey that shows/hides the private browser (default: %(default)s)")
    p.add_argument("--private-window", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--private-mask-token", default="", help=argparse.SUPPRESS)
    p.add_argument("--private-hide-mode", choices=("mask", "exclude", "monitor", "off"),
                   default=("mask" if IS_WIN else "exclude"),
                   help="how the private browser is hidden from viewers: 'mask' "
                        "(Windows default; the host blacks out the window's area in "
                        "the shared screen, so you see the window normally and viewers "
                        "see a black box -- most reliable), 'exclude' (OS hides it from "
                        "the capture, but leaves a blank/black window on some machines, "
                        "e.g. Windows-on-ARM), 'monitor' (OS draws a black box; same "
                        "rendering risk as exclude), or 'off' (not hidden).")
    p.add_argument("--private-no-hide", action="store_true",
                   help="shortcut for --private-hide-mode off (TEST ONLY: viewers CAN "
                        "see the window)")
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
    """aiortc caps VP8 at 1.5 Mbps and H.264 at 3 Mbps (blurry text) and lets
    the browser's bandwidth estimate (REMB) push it down to 0.25-0.5 Mbps.
    That estimate starts low and only rises while the stream already uses
    most of it, so a screen that is mostly still keeps it low, and then every
    scroll or window switch is starved (~0.7 Mbps measured: blocky, blurry).
    Start high, keep a floor, raise the ceiling. H.264 here is quality-based,
    so the ceiling is only reached during big changes."""
    from aiortc.codecs import vpx, h264
    top = int(max(1.0, max_mbps) * 1e6)
    floors = {vpx: 1_500_000, h264: 2_500_000}
    for mod in (vpx, h264):
        if hasattr(mod, "MAX_BITRATE"):
            mod.MAX_BITRATE = top
        if hasattr(mod, "MIN_BITRATE"):
            mod.MIN_BITRATE = min(floors[mod], top)
        if hasattr(mod, "DEFAULT_BITRATE"):
            mod.DEFAULT_BITRATE = min(6_000_000, top)
        # Smaller RTP packets (aiortc default 1300 B payload, ~1360 B on the
        # wire through TURN). Links with a lower MTU (VPNs, hotspots, PPPoE,
        # some routers) silently drop the big ones: "connected" but a black
        # picture, because key frames never arrive whole.
        if hasattr(mod, "PACKET_MAX"):
            mod.PACKET_MAX = 1100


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


# ---- private browser (a window only the host sees) -------------------------
#
# A web browser the host operator can use while sharing the screen, that the
# shared stream never captures. The trick: a window can ask the OS to be left
# out of screen capture while still being drawn locally --
#   Windows: SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
#   macOS:   NSWindow.sharingType = NSWindowSharingNone
# Both are enforced by the compositor against *other* processes' captures
# (DXGI/GDI on Windows, CGWindowListCreateImage -- what mss uses -- on macOS),
# so the host's own capture excludes it. You can only set this on a window your
# process owns, so the browser runs here, in a separate child process started
# by the hotkey, which owns -- and hides -- its own windows.

HOME_HTML = r"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>RemoteShare - Private browser</title>
<style>
 :root{color-scheme:dark} *{box-sizing:border-box}
 body{margin:0;font:15px/1.5 -apple-system,"Segoe UI",system-ui,sans-serif;background:#0b0d12;
   color:#e8ecf5;min-height:100vh;display:flex;flex-direction:column;align-items:center;
   justify-content:center;padding:24px}
 .card{width:100%;max-width:640px}
 h1{font-size:26px;margin:0 0 6px} .sub{color:#9aa4b8;margin:0 0 22px}
 form{display:flex;gap:8px;margin:0 0 14px}
 input{flex:1;height:46px;border-radius:10px;border:1px solid #2a2f3a;background:#11131a;color:#e8ecf5;
   padding:0 14px;font-size:15px;outline:none} input:focus{border-color:#4c7dff}
 input:disabled{opacity:.5}
 button{height:46px;padding:0 18px;border:0;border-radius:10px;background:#4c7dff;color:#fff;
   font-size:15px;font-weight:600;cursor:pointer} button:disabled{opacity:.5;cursor:default}
 .pill{display:inline-flex;align-items:center;gap:8px;padding:7px 13px;border-radius:999px;
   font-size:13px;font-weight:600;margin-bottom:20px}
 .ok{background:#0e2a1b;color:#7CFFB2;border:1px solid #1c5438}
 .warn{background:#2c0f12;color:#ff9ba3;border:1px solid #5e2026}
 .dot{width:9px;height:9px;border-radius:50%;background:currentColor}
 .links a{color:#9fb4ff;text-decoration:none;margin-right:16px;font-size:14px}
 .note{color:#6b7488;font-size:13px;margin-top:18px}
 kbd{background:#1b1f29;border:1px solid #2a2f3a;border-radius:6px;padding:2px 7px;font-size:12px}
</style></head>
<body><div id="__rs_home"></div>
<div class="card">
 <div id="status" class="pill warn"><span class="dot"></span><span id="statustext">Checking.</span></div>
 <h1>Private browser</h1>
 <p class="sub">Only this computer can see this window. It is never part of the shared screen.</p>
 <form id="go"><input id="url" placeholder="Search or type a web address" autofocus spellcheck="false"><button id="goBtn">Open</button></form>
 <div class="links">
   <a href="#" data-u="https://mail.google.com">Gmail</a>
   <a href="#" data-u="https://drive.google.com">Drive</a>
   <a href="#" data-u="https://github.com">GitHub</a>
   <a href="#" data-u="https://duckduckgo.com">Search</a>
 </div>
 <p class="note" id="hint">Logins are kept for next time. This window is hidden from everyone watching.</p>
</div>
<script>
 function api(){ return (window.pywebview && window.pywebview.api) || null; }
 function nav(u){ var a=api(); if(a) a.nav(u); }
 function setStatus(){
   var a=api(); if(!a){ setTimeout(setStatus,200); return; }
   a.status().then(function(s){
     var el=document.getElementById('status'), t=document.getElementById('statustext'),
         u=document.getElementById('url'), b=document.getElementById('goBtn');
     if(s.mode==='exclude'){el.className='pill ok';t.textContent='Hidden from the shared screen';}
     else if(s.mode==='mask'){el.className='pill ok';t.textContent='Hidden (viewers see a blank box here)';}
     else if(s.mode==='monitor'){el.className='pill ok';t.textContent='Hidden (shows as a blank area to viewers)';}
     else if(s.mode==='unknown'){setTimeout(setStatus,250);return;}
     else{el.className='pill warn';t.textContent='WARNING: could not hide this window - do not type secrets';
          u.disabled=true;b.disabled=true;
          document.getElementById('hint').textContent='This window may be visible to viewers.';}
   });
 }
 window.addEventListener('pywebviewready', setStatus); setTimeout(setStatus,400);
 document.getElementById('go').addEventListener('submit', function(e){
   e.preventDefault(); nav(document.getElementById('url').value); });
 Array.prototype.forEach.call(document.querySelectorAll('.links a'), function(a){
   a.addEventListener('click', function(e){ e.preventDefault(); nav(a.dataset.u); }); });
</script></body></html>"""

# Injected into every site after it loads: a slim bar (back/forward/reload/home
# + address) and a nudge to keep pop-ups (logins) inside this one hidden window.
TOOLBAR_JS = r"""(function(){
  if(document.getElementById('__rs_home')) return;           // the home page has its own UI
  try{ window.open=function(u){ if(u) location.href=u; return window; }; }catch(e){}
  document.addEventListener('click',function(e){
    var a=e.target&&e.target.closest&&e.target.closest('a[target]'); if(a) a.removeAttribute('target');
  },true);
  if(document.getElementById('__rs_bar')) return;
  function el(t){return document.createElement(t);}
  var bar=el('div'); bar.id='__rs_bar'; var s=bar.style;
  s.position='fixed';s.top='0';s.left='0';s.right='0';s.height='38px';s.zIndex='2147483647';
  s.display='flex';s.alignItems='center';s.gap='6px';s.padding='0 8px';s.background='#11131a';
  s.borderBottom='1px solid #2a2f3a';s.boxShadow='0 1px 8px rgba(0,0,0,.45)';
  s.font='13px -apple-system,Segoe UI,system-ui,sans-serif';
  function btn(txt,fn){var b=el('button');b.textContent=txt;var x=b.style;x.cursor='pointer';x.border='0';
    x.background='#222733';x.color='#e8ecf5';x.height='26px';x.minWidth='32px';x.borderRadius='6px';
    x.fontSize='15px';b.onmousedown=function(e){e.preventDefault();};b.onclick=fn;return b;}
  bar.appendChild(btn('☰', function(){ var a=window.pywebview&&window.pywebview.api; if(a) a.home(); }));
  bar.appendChild(btn('◀', function(){ history.back(); }));
  bar.appendChild(btn('▶', function(){ history.forward(); }));
  bar.appendChild(btn('↻', function(){ location.reload(); }));
  var inp=el('input'); var i=inp.style; i.flex='1';i.height='26px';i.borderRadius='6px';
  i.border='1px solid #2a2f3a';i.background='#0b0d12';i.color='#e8ecf5';i.padding='0 10px';
  i.fontSize='13px';i.outline='none'; inp.value=location.href; inp.spellcheck=false;
  inp.addEventListener('keydown',function(e){ if(e.key==='Enter'){ var a=window.pywebview&&window.pywebview.api;
    if(a) a.nav(inp.value); } });
  inp.addEventListener('focus',function(){ inp.select(); });
  bar.appendChild(inp);
  var tag=el('span'); tag.textContent='PRIVATE'; var g=tag.style; g.color='#7CFFB2';g.fontWeight='700';
  g.fontSize='11px';g.letterSpacing='.5px';g.padding='0 4px'; bar.appendChild(tag);
  document.documentElement.appendChild(bar);
  if(document.body){ document.body.style.marginTop='38px'; }
})();"""


def _private_profile_dir():
    d = CONF_DIR / "private-browser"
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def _write_mask_hwnds(token):
    """Run in a private child (mask mode): keep writing the handles of this
    process's own visible, non-minimized top-level windows to its token file so
    the host can black them out of the shared screen. Refreshes a few times a
    second so a login pop-up is covered the moment it appears. The host (and the
    staleness guard on the file) handle cleanup; this daemon thread dies with
    the process."""
    import ctypes
    from ctypes import wintypes
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    u32.IsWindowVisible.argtypes = [wintypes.HWND]
    u32.IsWindowVisible.restype = wintypes.BOOL
    u32.IsIconic.argtypes = [wintypes.HWND]
    u32.IsIconic.restype = wintypes.BOOL
    u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u32.GetWindowThreadProcessId.restype = wintypes.DWORD
    mypid = k32.GetCurrentProcessId()
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    path = _mask_file(token)
    try:
        CONF_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    while True:
        found = []

        def cb(hwnd, _lp):
            if u32.IsWindowVisible(hwnd) and not u32.IsIconic(hwnd):
                wpid = wintypes.DWORD()
                u32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
                if wpid.value == mypid:
                    found.append(int(hwnd))
            return True
        try:
            u32.EnumWindows(proto(cb), 0)
        except Exception:  # noqa: BLE001
            pass
        try:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"ts": time.time(), "hwnds": found}),
                           encoding="utf-8")
            os.replace(str(tmp), str(path))
        except OSError:
            pass
        time.sleep(0.3)


def _hotkey_label(hk):
    names = {"ctrl": "Ctrl", "alt": "Alt", "cmd": "Cmd", "shift": "Shift", "super": "Win"}
    out = []
    for p in hk.split("+"):
        p = p.strip().strip("<>")
        out.append(names.get(p.lower(), p.upper() if len(p) == 1 else p.capitalize()))
    return "+".join(out)


def _parse_win_hotkey(hk):
    """Turn '<ctrl>+<alt>+b' into (modifiers, virtual-key) for RegisterHotKey."""
    mods_by_name = {"ctrl": 0x0002, "control": 0x0002, "alt": 0x0001,
                    "shift": 0x0004, "cmd": 0x0008, "super": 0x0008, "win": 0x0008}
    fkeys = {"f%d" % i: 0x70 + (i - 1) for i in range(1, 25)}
    special = {"space": 0x20, "enter": 0x0D, "return": 0x0D, "tab": 0x09,
               "esc": 0x1B, "escape": 0x1B, "ins": 0x2D, "insert": 0x2D,
               "del": 0x2E, "delete": 0x2E, "home": 0x24, "end": 0x23}
    mods = 0
    vk = None
    for part in hk.split("+"):
        p = part.strip().strip("<>").lower()
        if not p:
            continue
        if p in mods_by_name:
            mods |= mods_by_name[p]
        elif p in fkeys:
            vk = fkeys[p]
        elif p in special:
            vk = special[p]
        elif len(p) == 1:
            vk = ord(p.upper())          # VK code == ASCII of the uppercase letter/digit
        else:
            raise ValueError("unsupported key %r" % p)
    if vk is None:
        raise ValueError("no main key in hotkey %r" % hk)
    return mods, vk


def run_private_window(args):
    """Child process (--private-window): a real browser window the host can use
    that viewers never see. By default ('mask' mode) it renders as an ordinary
    window and the host process blacks out its rectangle in the shared screen;
    the other modes ask the OS to hide the window itself. Runs the GUI loop on
    this process's main thread. Needs pywebview (optional)."""
    try:
        import webview
    except Exception as e:  # noqa: BLE001
        log("private browser needs pywebview:  pip install pywebview"
            + ("  (and the Microsoft Edge WebView2 runtime)" if IS_WIN else ""))
        log("  import error: %r" % e)
        return
    try:
        import importlib.metadata as _md
        _pyver = _md.version("pywebview")
    except Exception:  # noqa: BLE001
        _pyver = getattr(webview, "__version__", "?")
    log("private window: starting (pywebview %s, python %s, %s)"
        % (_pyver, sys.version.split()[0], sys.platform))

    if IS_WIN:
        # WebView2's GPU path renders a blank/black window on some machines
        # (notably Snapdragon/Windows-on-ARM, and when the window is excluded
        # from capture). Software rendering is reliable and this browser is
        # light. Must be set before WebView2 starts.
        os.environ.setdefault("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
                              "--disable-gpu --disable-gpu-compositing")

    state = {"mode": "unknown"}          # exclude | monitor | none | unknown
    win = {"w": None}                    # holds the Window WITHOUT putting it on
    #                                      the js_api: pywebview serialises the api
    #                                      object, and a Window attribute makes it
    #                                      recurse into the native WebView2 control
    #                                      ("maximum recursion depth exceeded" /
    #                                      "CoreWebView2 ... UI thread"), which
    #                                      crashes the bridge so no window appears.

    def normalize(u):
        u = (u or "").strip()
        if not u:
            return None
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", u) or u.startswith(("about:", "data:")):
            return u
        if re.match(r"^localhost(:\d+)?(/|$)", u) or re.match(r"^127\.0\.0\.1", u):
            return "http://" + u
        if " " not in u and "." in u and not u.startswith("."):
            return "https://" + u
        return "https://duckduckgo.com/?q=" + urllib.parse.quote(u)

    class Api:
        def status(self):
            return state

        def home(self):
            if win["w"] is not None:
                win["w"].load_html(HOME_HTML)
            return True

        def nav(self, u):
            if state["mode"] in ("none", "unknown"):
                return {"ok": False, "error": "not-hidden"}
            t = normalize(u)
            if t and win["w"] is not None:
                win["w"].load_url(t)
            return {"ok": bool(t), "url": t}

    api = Api()
    try:
        window = webview.create_window(
            "RemoteShare - PRIVATE (hidden from viewers)", html=HOME_HTML,
            js_api=api, width=1180, height=820, min_size=(640, 420))
    except Exception:  # noqa: BLE001
        import traceback
        log("private browser: could not create the window:\n"
            + traceback.format_exc())
        return
    win["w"] = window

    try:
        window.events.shown += lambda: log("private browser: window shown")
        window.events.closed += lambda: log("private browser: window was closed")
    except Exception:  # noqa: BLE001
        pass

    def inject(_=None):
        try:
            window.evaluate_js(TOOLBAR_JS)
        except Exception:  # noqa: BLE001
            pass
    window.events.loaded += inject

    hide_mode = "off" if getattr(args, "private_no_hide", False) \
        else getattr(args, "private_hide_mode", "mask" if IS_WIN else "exclude")

    if hide_mode == "off":
        state["mode"] = "none"
        log("private browser: NOT hiding from capture (hide-mode off; "
            "viewers CAN see this window)")
    elif hide_mode == "mask" and IS_WIN:
        # The window renders normally (no display-affinity flag, which is what
        # breaks WebView2 on some machines). The host process blacks out this
        # window's rectangle in the shared screen instead -- so viewers see a
        # black box while the host user sees the real window. We just publish
        # our own window handles for the host to find (keyed by the token it
        # gave us, so it works regardless of any PID difference).
        state["mode"] = "mask"
        log("private browser: hidden by host-side masking (the shared screen "
            "blacks out this window; you see it normally)")
        token = getattr(args, "private_mask_token", "") or ""
        if token:
            threading.Thread(target=_write_mask_hwnds, args=(token,),
                             name="private-mask-report", daemon=True).start()
    elif IS_WIN:
        WDA_NONE = 0x00
        affinity = 0x11 if hide_mode == "exclude" else 0x01   # EXCLUDE vs MONITOR

        def tagger():
            import ctypes
            from ctypes import wintypes
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            u32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
            u32.SetWindowDisplayAffinity.restype = wintypes.BOOL
            u32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            u32.GetWindowDisplayAffinity.restype = wintypes.BOOL
            pid = k32.GetCurrentProcessId()
            proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            logged = {"done": False}
            reset_done = set()        # hwnds we've run the NONE->affinity reset on

            def affinity_of(hwnd):
                v = wintypes.DWORD(0xFFFFFFFF)
                if u32.GetWindowDisplayAffinity(hwnd, ctypes.byref(v)):
                    return v.value
                return None

            while True:
                seen = {"any": False, "ok": False, "val": None}

                def cb(hwnd, _lp):
                    wpid = wintypes.DWORD()
                    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
                    if wpid.value == pid and u32.IsWindowVisible(hwnd):
                        seen["any"] = True
                        # EXCLUDEFROMCAPTURE can get stuck "reported excluded but
                        # captured as a black box" (see reference). Clearing to
                        # NONE and re-applying, once per window, forces true
                        # exclusion (desktop shows through). The window shows only
                        # the non-sensitive home page at this point.
                        if hwnd not in reset_done:
                            u32.SetWindowDisplayAffinity(hwnd, WDA_NONE)
                            reset_done.add(hwnd)
                        u32.SetWindowDisplayAffinity(hwnd, affinity)
                        val = affinity_of(hwnd)
                        seen["val"] = val
                        if val == affinity:
                            seen["ok"] = True
                    return True
                try:
                    u32.EnumWindows(proto(cb), 0)
                except Exception:  # noqa: BLE001
                    pass
                # Only decide once we've actually found our own visible window,
                # so the page keeps showing "checking" until then (never a false
                # "not hidden" during the moment before the window exists).
                if seen["any"]:
                    mode = hide_mode if seen["ok"] else "none"
                    if mode != "none" or state["mode"] == "unknown":
                        state["mode"] = mode
                    if not logged["done"]:
                        logged["done"] = True
                        names = {0x00: "NONE", 0x01: "MONITOR", 0x11: "EXCLUDEFROMCAPTURE"}
                        log("private browser: capture-hide = %s (GetWindowDisplayAffinity "
                            "reports %s)" % (mode, names.get(seen["val"], seen["val"])))
                time.sleep(0.2)
        threading.Thread(target=tagger, name="private-affinity", daemon=True).start()
    elif IS_MAC:
        def on_shown():
            try:
                from AppKit import NSApplication
                from Foundation import NSTimer
            except Exception as e:  # noqa: BLE001
                state["mode"] = "none"
                log("private browser: can't hide the window (%s)" % e)
                return
            app = NSApplication.sharedApplication()

            def apply(_timer=None):
                mode = "none"
                for w in app.windows():
                    try:
                        w.setSharingType_(0)               # NSWindowSharingNone
                        if w.sharingType() == 0:
                            mode = "exclude"
                    except Exception:  # noqa: BLE001
                        pass
                if mode != "none" or state["mode"] == "unknown":
                    state["mode"] = mode
            apply()
            # Re-apply so any login pop-up window is hidden the moment it opens.
            NSTimer.scheduledTimerWithTimeInterval_repeats_block_(0.3, True, apply)
        window.events.shown += on_shown
    else:
        state["mode"] = "none"

    try:
        try:
            webview.start(private_mode=False, storage_path=_private_profile_dir())
        except TypeError:
            webview.start()
    except Exception:  # noqa: BLE001
        import traceback
        log("private browser failed to open (GUI backend error -- on Windows "
            "this is usually a missing Microsoft Edge WebView2 runtime):\n"
            + traceback.format_exc())
        return
    log("private browser: window closed")


class PrivateBrowser:
    """Host side: a global hotkey toggles the private browser child process."""

    def __init__(self, hotkey, log_path, hide_mode="mask"):
        self.hotkey = hotkey
        self.log_path = log_path
        self.hide_mode = hide_mode
        self.proc = None
        self.listener = None
        self._win_tid = None
        self._mask_token = None
        self.lock = threading.Lock()

    def _alive(self):
        return self.proc is not None and self.proc.poll() is None

    def toggle(self):
        with self.lock:
            if self._alive():
                try:
                    self.proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
                mask_remove(self._mask_token)
                self._mask_token = None
                self.proc = None
                log("private browser: closed")
                return
            if importlib.util.find_spec("webview") is None:
                log("private browser needs pywebview:  pip install pywebview"
                    + ("  (and the Microsoft Edge WebView2 runtime)" if IS_WIN else ""))
                return
            exe = sys.executable
            if IS_WIN:
                pyw = Path(sys.executable).with_name("pythonw.exe")
                if pyw.exists():
                    exe = str(pyw)
            token = ("%d-%d" % (os.getpid(), int(time.time() * 1000))
                     if self.hide_mode == "mask" and IS_WIN else "")
            argv = [exe, str(HERE / "host.py"), "--private-window",
                    "--private-hide-mode", self.hide_mode]
            if token:
                argv += ["--private-mask-token", token]
            kw = {}
            if IS_WIN:
                kw["creationflags"] = 0x08000000           # CREATE_NO_WINDOW
            # The child has no console of its own, so capture its output to a
            # file: otherwise a missing WebView2 runtime or a pywebview crash
            # (the window silently never appears) leaves no trace to debug.
            errlog = CONF_DIR / "private-browser.log"
            try:
                logf = open(errlog, "w", encoding="utf-8")
            except Exception:  # noqa: BLE001
                logf = None
            try:
                self.proc = subprocess.Popen(
                    argv, stdout=(logf or subprocess.DEVNULL),
                    stderr=subprocess.STDOUT, **kw)
                if token:
                    self._mask_token = token
                    mask_add_proc(token, self.proc)   # host blacks out its window
                log("private browser: opening… if no window appears, see %s"
                    % errlog)
            except Exception as e:  # noqa: BLE001
                log("couldn't open the private browser:", e)
            finally:
                if logf is not None:
                    logf.close()

    def start(self):
        # On Windows the OS RegisterHotKey API is far more reliable than
        # pynput's keyboard hook (which can silently fail to match a
        # modifier+letter combo); fall back to pynput if it can't be used.
        if IS_WIN and self._start_win_hotkey():
            return
        self._start_pynput_hotkey()

    def _start_win_hotkey(self):
        import queue
        import ctypes
        from ctypes import wintypes
        try:
            mods, vk = _parse_win_hotkey(self.hotkey)
        except Exception as e:  # noqa: BLE001
            log("can't use hotkey %r on Windows (%s); trying key listener"
                % (self.hotkey, e))
            return False
        ready = queue.Queue()

        def runner():
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self._win_tid = k32.GetCurrentThreadId()
            MOD_NOREPEAT = 0x4000
            if not user32.RegisterHotKey(None, 1, mods | MOD_NOREPEAT, vk):
                ready.put(ctypes.get_last_error())
                return
            ready.put(0)
            WM_HOTKEY = 0x0312
            msg = wintypes.MSG()
            try:
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    if msg.message == WM_HOTKEY:
                        try:
                            self.toggle()
                        except Exception as e:  # noqa: BLE001
                            log("private browser hotkey error: %r" % e)
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
            finally:
                user32.UnregisterHotKey(None, 1)

        t = threading.Thread(target=runner, name="private-hotkey", daemon=True)
        t.start()
        self.listener = t
        try:
            err = ready.get(timeout=3)
        except queue.Empty:
            err = -1
        if err == 0:
            log("private browser: press %s for a browser only you can see"
                % _hotkey_label(self.hotkey))
            return True
        if err == 1409:            # ERROR_HOTKEY_ALREADY_REGISTERED
            log("the hotkey %s is already in use by another app; choose another "
                "with --private-hotkey" % _hotkey_label(self.hotkey))
        else:
            log("native hotkey registration failed (error %s); trying key listener"
                % err)
        self._win_tid = None
        return False

    def _start_pynput_hotkey(self):
        try:
            from pynput import keyboard
            self.listener = keyboard.GlobalHotKeys({self.hotkey: self.toggle})
            self.listener.daemon = True
            self.listener.start()
            log("private browser: press %s for a browser only you can see" % _hotkey_label(self.hotkey))
        except Exception as e:  # noqa: BLE001
            log("couldn't set the private-browser hotkey \"%s\" (%s)" % (self.hotkey, e))

    def stop(self):
        if self._win_tid:
            try:
                import ctypes
                ctypes.WinDLL("user32").PostThreadMessageW(
                    self._win_tid, 0x0012, 0, 0)        # WM_QUIT
            except Exception:  # noqa: BLE001
                pass
            self._win_tid = None
        elif self.listener is not None and hasattr(self.listener, "stop"):
            try:
                self.listener.stop()
            except Exception:  # noqa: BLE001
                pass
        with self.lock:
            if self._alive():
                try:
                    self.proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
            mask_remove(self._mask_token)
            self._mask_token = None
            self.proc = None


async def main_async(args, name, key, host_id):
    host = Host(args, name, key, host_id)
    stop_evt = asyncio.Event()
    if not IS_WIN:       # launchctl unload / kill: shut down cleanly, keys released
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop_evt.set)
    runner = asyncio.ensure_future(host.run())
    stopper = asyncio.ensure_future(watch_stop(stop_evt))
    services = asyncio.ensure_future(host.services())
    try:
        await asyncio.wait({runner, stopper}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in (runner, stopper, services):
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
    if args.private_window:                    # child process: just the browser window
        run_private_window(args)
        return
    if IS_WIN and getattr(args, "background", None):
        windows_background(args.background, passthrough_args())
        return
    if args.debug_webrtc:
        import logging
        h = logging.StreamHandler(sys.stdout)
        h.setFormatter(logging.Formatter("[wrtc] %(name)s: %(message)s"))
        for nm in ("aiortc", "aioice"):
            lg = logging.getLogger(nm)
            lg.setLevel(logging.DEBUG)
            lg.addHandler(h)
        log("WebRTC debug logging ON (aiortc + aioice)")

    _patch_aioice_turn()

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
    global DXGI_WANTED
    DXGI_WANTED = IS_WIN and args.capture != "gdi"
    print("[host] choosing the video encoder…", flush=True)
    for note in select_video_encoder(args.encoder):
        log("video: " + note)
    install_video_encoder()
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
    print("   video    : %s%s" % (VIDEO["label"], ", %.1f ms/frame (720p test)" % VIDEO["ms"] if "ms" in VIDEO else ""))
    print("   capture  : %s" % ("DXGI (GPU) when available, else GDI" if DXGI_WANTED
                               else "GDI" if IS_WIN else "macOS screen capture"))
    print("   audio    : %s" % (args.audio_source if args.audio else "off"))
    print("   control  : %s" % ("VIEW ONLY" if args.view_only else "mouse + keyboard"))
    print("   private  : %s" % ("%s opens a browser only you see (hide: %s)"
                                % (_hotkey_label(args.private_hotkey), args.private_hide_mode)
                                if args.private_browser else "off"))
    print("=" * 60, flush=True)

    pb = None
    if args.private_browser:
        pb = PrivateBrowser(args.private_hotkey, args.log, args.private_hide_mode)
        pb.start()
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
        if pb is not None:
            pb.stop()
        lock.release()


if __name__ == "__main__":
    main()
