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
import base64
import collections
import concurrent.futures
import fractions
import hashlib
import hmac
import importlib.util
import json
import mimetypes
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
        # aiortc 1.18+ removed target_bitrate from H264Encoder;
        # the sender still sets it via hasattr check, so provide a default.
        if not hasattr(self, "target_bitrate"):
            self.target_bitrate = 3_000_000

    def encode(self, frame, force_keyframe=False, **kwargs):
        return ENCODE_POOL.submit(
            H264Encoder.encode, self, frame,
            force_keyframe=force_keyframe, **kwargs).result()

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

    def _encode_frame(self, frame, force_keyframe, **kwargs):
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
REVEAL_PROTECTED = IS_WIN     # on by default on Windows; --no-reveal-protected turns it off

# ---------------------------------------------------------------------------
# Reveal capture-protected windows
# ---------------------------------------------------------------------------
# DXGI/GDI screen capture respects WDA_EXCLUDEFROMCAPTURE — protected windows
# appear black.  Strategy:
#   1. Try injection (CreateRemoteThread → SetWindowDisplayAffinity(hwnd, 0))
#      so DXGI captures the full D3D content.
#   2. If injection fails (AV, protected process, 32-bit), fall back to
#      PrintWindow(PW_RENDERFULLCONTENT) compositing — shows at least the
#      GDI-rendered parts.
# A background thread re-scans every 2 s.

_reveal_stop = None

if IS_WIN:
    import ctypes as _ct
    from ctypes import wintypes as _wt
    import struct as _struct

    _u32 = _ct.WinDLL("user32", use_last_error=True)
    _k32 = _ct.WinDLL("kernel32", use_last_error=True)
    _dwm = _ct.WinDLL("dwmapi", use_last_error=True)
    _dwm.DwmFlush.restype = _ct.c_long
    _u32.EnumWindows.argtypes = [
        _ct.WINFUNCTYPE(_wt.BOOL, _wt.HWND, _wt.LPARAM), _wt.LPARAM]
    _u32.EnumWindows.restype = _wt.BOOL
    _u32.GetWindowDisplayAffinity.argtypes = [_wt.HWND, _ct.POINTER(_wt.DWORD)]
    _u32.GetWindowDisplayAffinity.restype = _wt.BOOL
    _u32.IsWindowVisible.argtypes = [_wt.HWND]
    _u32.IsWindowVisible.restype = _wt.BOOL
    _u32.IsIconic.argtypes = [_wt.HWND]
    _u32.IsIconic.restype = _wt.BOOL
    _u32.GetWindowThreadProcessId.argtypes = [_wt.HWND, _ct.POINTER(_wt.DWORD)]
    _u32.GetWindowThreadProcessId.restype = _wt.DWORD
    _WDA_EXCLUDE = 0x11

    _PROCESS_ALL_ACCESS = 0x001F0FFF
    _MEM_COMMIT = 0x1000
    _MEM_RESERVE = 0x2000
    _MEM_RELEASE = 0x8000
    _PAGE_EXECUTE_READWRITE = 0x40

    _k32.OpenProcess.argtypes = [_wt.DWORD, _wt.BOOL, _wt.DWORD]
    _k32.OpenProcess.restype = _wt.HANDLE
    _k32.IsWow64Process.argtypes = [_wt.HANDLE, _ct.POINTER(_wt.BOOL)]
    _k32.IsWow64Process.restype = _wt.BOOL
    _k32.VirtualAllocEx.argtypes = [
        _wt.HANDLE, _ct.c_void_p, _ct.c_size_t, _wt.DWORD, _wt.DWORD]
    _k32.VirtualAllocEx.restype = _ct.c_void_p
    _k32.WriteProcessMemory.argtypes = [
        _wt.HANDLE, _ct.c_void_p, _ct.c_void_p, _ct.c_size_t,
        _ct.POINTER(_ct.c_size_t)]
    _k32.WriteProcessMemory.restype = _wt.BOOL
    _k32.CreateRemoteThread.argtypes = [
        _wt.HANDLE, _ct.c_void_p, _ct.c_size_t, _ct.c_void_p,
        _ct.c_void_p, _wt.DWORD, _ct.POINTER(_wt.DWORD)]
    _k32.CreateRemoteThread.restype = _wt.HANDLE
    _k32.WaitForSingleObject.argtypes = [_wt.HANDLE, _wt.DWORD]
    _k32.WaitForSingleObject.restype = _wt.DWORD
    _k32.VirtualFreeEx.argtypes = [
        _wt.HANDLE, _ct.c_void_p, _ct.c_size_t, _wt.DWORD]
    _k32.VirtualFreeEx.restype = _wt.BOOL
    _k32.CloseHandle.argtypes = [_wt.HANDLE]
    _k32.CloseHandle.restype = _wt.BOOL
    _k32.GetModuleHandleW.argtypes = [_wt.LPCWSTR]
    _k32.GetModuleHandleW.restype = _wt.HMODULE
    _k32.GetProcAddress.argtypes = [_wt.HMODULE, _ct.c_char_p]
    _k32.GetProcAddress.restype = _ct.c_void_p
    _k32.OpenThread.argtypes = [_wt.DWORD, _wt.BOOL, _wt.DWORD]
    _k32.OpenThread.restype = _wt.HANDLE
    _k32.QueueUserAPC.argtypes = [_ct.c_void_p, _wt.HANDLE, _ct.c_void_p]
    _k32.QueueUserAPC.restype = _wt.BOOL

    _ntdll = _ct.WinDLL("ntdll", use_last_error=True)
    _NtCreateThreadEx = getattr(_ntdll, "NtCreateThreadEx", None)
    if _NtCreateThreadEx:
        _NtCreateThreadEx.argtypes = [
            _ct.POINTER(_wt.HANDLE), _wt.DWORD, _ct.c_void_p,
            _wt.HANDLE, _ct.c_void_p, _ct.c_void_p, _wt.DWORD,
            _ct.c_size_t, _ct.c_size_t, _ct.c_size_t, _ct.c_void_p]
        _NtCreateThreadEx.restype = _ct.c_long  # NTSTATUS

    _THREAD_ALL_ACCESS = 0x001FFFFF
    _THREAD_SET_CONTEXT = 0x0010
    _swa_addr = _k32.GetProcAddress(
        _k32.GetModuleHandleW("user32.dll"), b"SetWindowDisplayAffinity")
    _my_pid = os.getpid()

    _gdi32 = _ct.WinDLL("gdi32", use_last_error=True)
    _gdi32.CreateCompatibleDC.argtypes = [_wt.HDC]
    _gdi32.CreateCompatibleDC.restype = _wt.HDC
    _gdi32.CreateCompatibleBitmap.argtypes = [_wt.HDC, _ct.c_int, _ct.c_int]
    _gdi32.CreateCompatibleBitmap.restype = _wt.HBITMAP
    _gdi32.SelectObject.argtypes = [_wt.HDC, _wt.HGDIOBJ]
    _gdi32.SelectObject.restype = _wt.HGDIOBJ
    _gdi32.BitBlt.argtypes = [_wt.HDC, _ct.c_int, _ct.c_int, _ct.c_int,
                               _ct.c_int, _wt.HDC, _ct.c_int, _ct.c_int, _wt.DWORD]
    _gdi32.BitBlt.restype = _wt.BOOL
    _gdi32.GetDIBits.argtypes = [_wt.HDC, _wt.HBITMAP, _ct.c_uint, _ct.c_uint,
                                  _ct.c_void_p, _ct.c_void_p, _ct.c_uint]
    _gdi32.GetDIBits.restype = _ct.c_int
    _gdi32.DeleteObject.argtypes = [_wt.HGDIOBJ]
    _gdi32.DeleteObject.restype = _wt.BOOL
    _gdi32.DeleteDC.argtypes = [_wt.HDC]
    _gdi32.DeleteDC.restype = _wt.BOOL
    _u32.GetDC.argtypes = [_wt.HWND]
    _u32.GetDC.restype = _wt.HDC
    _u32.ReleaseDC.argtypes = [_wt.HWND, _wt.HDC]
    _u32.ReleaseDC.restype = _ct.c_int
    _u32.GetWindowRect.argtypes = [_wt.HWND, _ct.POINTER(_wt.RECT)]
    _u32.GetWindowRect.restype = _wt.BOOL
    _SRCCOPY = 0x00CC0020
    _CAPTUREBLT = 0x40000000

    class _BITMAPINFOHEADER(_ct.Structure):
        _fields_ = [("biSize", _wt.DWORD), ("biWidth", _ct.c_long),
                     ("biHeight", _ct.c_long), ("biPlanes", _wt.WORD),
                     ("biBitCount", _wt.WORD), ("biCompression", _wt.DWORD),
                     ("biSizeImage", _wt.DWORD), ("biXPelsPerMeter", _ct.c_long),
                     ("biYPelsPerMeter", _ct.c_long), ("biClrUsed", _wt.DWORD),
                     ("biClrImportant", _wt.DWORD)]

    _reveal_skip_pids = set()
    _reveal_cache = {}          # hwnd -> (screen_x, screen_y, w, h, bgra_ndarray)
    _reveal_cache_lock = threading.Lock()

    def _reveal_is_child(pid):
        """Check if pid is a child of our process (e.g. the chat window)."""
        try:
            import subprocess
            out = subprocess.check_output(
                ["wmic", "process", "where", "ProcessId=%d" % pid,
                 "get", "ParentProcessId", "/value"],
                stderr=subprocess.DEVNULL, text=True, timeout=3)
            for line in out.splitlines():
                if line.startswith("ParentProcessId="):
                    return int(line.split("=")[1]) == _my_pid
        except Exception:
            pass
        return False

    def _reveal_thread_ids(pid):
        """Return thread IDs of a process (for APC injection)."""
        import ctypes as _c2
        TH32CS_SNAPTHREAD = 0x00000004
        class THREADENTRY32(_c2.Structure):
            _fields_ = [("dwSize", _wt.DWORD), ("cntUsage", _wt.DWORD),
                         ("th32ThreadID", _wt.DWORD), ("th32OwnerProcessID", _wt.DWORD),
                         ("tpBasePri", _c2.c_long), ("tpDeltaPri", _c2.c_long),
                         ("dwFlags", _wt.DWORD)]
        snap = _k32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
        if snap == _wt.HANDLE(-1).value or snap == -1:
            return []
        tids = []
        try:
            te = THREADENTRY32()
            te.dwSize = _c2.sizeof(te)
            if _k32.Thread32First(snap, _c2.byref(te)):
                while True:
                    if te.th32OwnerProcessID == pid:
                        tids.append(te.th32ThreadID)
                    if not _k32.Thread32Next(snap, _c2.byref(te)):
                        break
        finally:
            _k32.CloseHandle(snap)
        return tids

    _k32.CreateToolhelp32Snapshot = _k32["CreateToolhelp32Snapshot"]
    _k32.CreateToolhelp32Snapshot.argtypes = [_wt.DWORD, _wt.DWORD]
    _k32.CreateToolhelp32Snapshot.restype = _wt.HANDLE
    _k32.Thread32First = _k32["Thread32First"]
    _k32.Thread32First.argtypes = [_wt.HANDLE, _ct.c_void_p]
    _k32.Thread32First.restype = _wt.BOOL
    _k32.Thread32Next = _k32["Thread32Next"]
    _k32.Thread32Next.argtypes = [_wt.HANDLE, _ct.c_void_p]
    _k32.Thread32Next.restype = _wt.BOOL

    def _reveal_inject(hwnd, pid, wda=0):
        """Inject SetWindowDisplayAffinity(hwnd, wda) into the target.
        Tries: NtCreateThreadEx → CreateRemoteThread → QueueUserAPC."""
        if not _swa_addr or pid == _my_pid or pid <= 4:
            return False
        if pid in _reveal_skip_pids:
            return False
        if _reveal_is_child(pid):
            _reveal_skip_pids.add(pid)
            return False
        hp = _k32.OpenProcess(_PROCESS_ALL_ACCESS, False, pid)
        if not hp:
            _reveal_skip_pids.add(pid)
            log("reveal: can't open pid %d (err %d), skipping" % (pid, _ct.get_last_error()))
            return False
        try:
            is32 = _wt.BOOL()
            _k32.IsWow64Process(hp, _ct.byref(is32))
            if is32.value:
                _reveal_skip_pids.add(pid)
                log("reveal: pid %d is 32-bit, skipping" % pid)
                return False
            code = bytearray()
            code += b"\x48\x83\xEC\x28"                        # sub rsp, 0x28
            code += b"\x48\xB9" + _struct.pack("<Q", hwnd)     # mov rcx, <hwnd>
            if wda == 0:
                code += b"\x31\xD2"                             # xor edx, edx
            else:
                code += b"\xBA" + _struct.pack("<I", wda)       # mov edx, <wda>
            code += b"\x48\xB8" + _struct.pack("<Q", _swa_addr)  # mov rax, <addr>
            code += b"\xFF\xD0"                                 # call rax
            code += b"\x48\x83\xC4\x28"                        # add rsp, 0x28
            code += b"\x31\xC0"                                 # xor eax, eax
            code += b"\xC3"                                     # ret
            sz = len(code)
            mem = _k32.VirtualAllocEx(
                hp, None, sz, _MEM_COMMIT | _MEM_RESERVE, _PAGE_EXECUTE_READWRITE)
            if not mem:
                _reveal_skip_pids.add(pid)
                log("reveal: can't alloc in pid %d (err %d), skipping" % (pid, _ct.get_last_error()))
                return False
            try:
                written = _ct.c_size_t()
                if not _k32.WriteProcessMemory(hp, mem, bytes(code), sz,
                                               _ct.byref(written)):
                    _reveal_skip_pids.add(pid)
                    log("reveal: can't write to pid %d (err %d), skipping" % (pid, _ct.get_last_error()))
                    return False
                # --- Method 1: NtCreateThreadEx (ntdll native API) ---
                ht = None
                if _NtCreateThreadEx:
                    th = _wt.HANDLE()
                    status = _NtCreateThreadEx(
                        _ct.byref(th), _THREAD_ALL_ACCESS, None, hp,
                        mem, None, 0, 0, 0, 0, None)
                    if status == 0 and th.value:
                        ht = th.value
                        log("reveal: NtCreateThreadEx succeeded for pid %d" % pid)
                    else:
                        log("reveal: NtCreateThreadEx failed for pid %d (NTSTATUS 0x%08X)" % (pid, status & 0xFFFFFFFF))
                # --- Method 2: CreateRemoteThread (Win32) ---
                if not ht:
                    tid = _wt.DWORD()
                    ht = _k32.CreateRemoteThread(hp, None, 0, mem, None, 0,
                                                 _ct.byref(tid))
                    if ht:
                        log("reveal: CreateRemoteThread succeeded for pid %d" % pid)
                    else:
                        log("reveal: CreateRemoteThread failed for pid %d (err %d)" % (pid, _ct.get_last_error()))
                # --- Method 3: QueueUserAPC on target threads ---
                if not ht:
                    apc_code = bytearray()
                    apc_code += b"\x48\x83\xEC\x28"                          # sub rsp, 0x28
                    if wda == 0:
                        apc_code += b"\x31\xD2"                               # xor edx, edx
                    else:
                        apc_code += b"\xBA" + _struct.pack("<I", wda)         # mov edx, <wda>
                    apc_code += b"\x48\xB8" + _struct.pack("<Q", _swa_addr)   # mov rax, <addr>
                    apc_code += b"\xFF\xD0"                                   # call rax
                    apc_code += b"\x48\x83\xC4\x28"                          # add rsp, 0x28
                    apc_code += b"\xC3"                                       # ret
                    apc_sz = len(apc_code)
                    apc_mem = _k32.VirtualAllocEx(
                        hp, None, apc_sz, _MEM_COMMIT | _MEM_RESERVE,
                        _PAGE_EXECUTE_READWRITE)
                    if apc_mem:
                        _k32.WriteProcessMemory(hp, apc_mem, bytes(apc_code),
                                                apc_sz, _ct.byref(written))
                        queued = False
                        for t_id in _reveal_thread_ids(pid):
                            ht2 = _k32.OpenThread(_THREAD_SET_CONTEXT, False, t_id)
                            if ht2:
                                ok = _k32.QueueUserAPC(apc_mem, ht2,
                                                       _ct.c_void_p(hwnd))
                                _k32.CloseHandle(ht2)
                                if ok:
                                    log("reveal: APC queued on tid %d (pid %d)" % (t_id, pid))
                                    queued = True
                                    break
                        if queued:
                            import time as _t2
                            _t2.sleep(0.3)
                            _k32.VirtualFreeEx(hp, apc_mem, 0, _MEM_RELEASE)
                            return True
                        else:
                            log("reveal: APC failed for pid %d, skipping" % pid)
                            _k32.VirtualFreeEx(hp, apc_mem, 0, _MEM_RELEASE)
                if not ht:
                    _reveal_skip_pids.add(pid)
                    return False
                _k32.WaitForSingleObject(ht, 5000)
                _k32.CloseHandle(ht)
                return True
            finally:
                _k32.VirtualFreeEx(hp, mem, 0, _MEM_RELEASE)
        finally:
            _k32.CloseHandle(hp)

    def _reveal_capture_region(x, y, w, h):
        """Capture a screen region via GDI BitBlt -> BGRA numpy array."""
        hdc = _u32.GetDC(None)
        if not hdc:
            return None
        try:
            hdc_mem = _gdi32.CreateCompatibleDC(hdc)
            bmp = _gdi32.CreateCompatibleBitmap(hdc, w, h)
            old = _gdi32.SelectObject(hdc_mem, bmp)
            _gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc, x, y, _SRCCOPY | _CAPTUREBLT)
            bmi = _BITMAPINFOHEADER()
            bmi.biSize = _ct.sizeof(bmi)
            bmi.biWidth = w
            bmi.biHeight = -h   # top-down
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            buf = (_ct.c_ubyte * (w * h * 4))()
            _gdi32.GetDIBits(hdc_mem, bmp, 0, h, buf, _ct.byref(bmi), 0)
            _gdi32.SelectObject(hdc_mem, old)
            _gdi32.DeleteObject(bmp)
            _gdi32.DeleteDC(hdc_mem)
            import numpy as _np
            return _np.frombuffer(buf, _np.uint8).reshape(h, w, 4).copy()
        finally:
            _u32.ReleaseDC(None, hdc)

    def _reveal_find_wda():
        """Return list of (hwnd, pid, RECT) for WDA-protected windows."""
        found = []
        @_ct.WINFUNCTYPE(_wt.BOOL, _wt.HWND, _wt.LPARAM)
        def cb(hwnd, _lp):
            if not _u32.IsWindowVisible(hwnd) or _u32.IsIconic(hwnd):
                return True
            val = _wt.DWORD()
            if not _u32.GetWindowDisplayAffinity(hwnd, _ct.byref(val)):
                return True
            if val.value not in (_WDA_EXCLUDE, 0x01):
                return True
            pid = _wt.DWORD()
            _u32.GetWindowThreadProcessId(hwnd, _ct.byref(pid))
            if pid.value and pid.value not in _reveal_skip_pids:
                r = _wt.RECT()
                if _u32.GetWindowRect(hwnd, _ct.byref(r)):
                    found.append((int(hwnd), pid.value,
                                  (r.left, r.top, r.right - r.left, r.bottom - r.top)))
            return True
        _u32.EnumWindows(cb, 0)
        return found

    def _reveal_cycle():
        """Toggle WDA off → capture → restore, synchronized with DwmFlush.
        DwmFlush waits for the current frame to present, then we have ~16ms
        before the next frame.  Other capture tools (Zoom etc.) are unlikely
        to see the unprotected content in that narrow window."""
        windows = _reveal_find_wda()
        if not windows:
            return
        # Wait for current DWM frame to finish — other tools got their capture
        try:
            _dwm.DwmFlush()
        except Exception:
            pass
        cleared = []
        for hwnd, pid, rect in windows:
            try:
                if _reveal_inject(hwnd, pid, wda=0):
                    cleared.append((hwnd, pid, rect))
            except Exception:
                pass
        if not cleared:
            return
        # Minimal sleep: just enough for DWM to pick up the WDA change
        time.sleep(0.002)
        cache = {}
        for hwnd, pid, (sx, sy, sw, sh) in cleared:
            if sw > 0 and sh > 0:
                pixels = _reveal_capture_region(sx, sy, sw, sh)
                if pixels is not None:
                    nz = int(pixels[:, :, :3].any(axis=2).sum())
                    if nz > (sw * sh) // 20:
                        cache[hwnd] = (sx, sy, sw, sh, pixels)
        # Restore WDA immediately
        for hwnd, pid, _ in cleared:
            try:
                _reveal_inject(hwnd, pid, wda=_WDA_EXCLUDE)
            except Exception:
                pass
        if cache:
            with _reveal_cache_lock:
                _reveal_cache.clear()
                _reveal_cache.update(cache)
            if len(cache) != len(getattr(_reveal_cycle, '_prev', {})):
                log("reveal: captured %d protected window(s)" % len(cache))
            _reveal_cycle._prev = cache

    def _reveal_composite(img, geom):
        """Overlay cached protected-window content onto a captured frame."""
        with _reveal_cache_lock:
            items = list(_reveal_cache.values())
        if not items:
            return img
        ox, oy = geom["left"], geom["top"]
        fh, fw = img.shape[:2]
        out = None
        for sx, sy, sw, sh, pixels in items:
            cx, cy = sx - ox, sy - oy
            # clip to frame bounds
            x0 = max(0, cx)
            y0 = max(0, cy)
            x1 = min(fw, cx + sw)
            y1 = min(fh, cy + sh)
            if x1 <= x0 or y1 <= y0:
                continue
            px0, py0 = x0 - cx, y0 - cy
            if out is None:
                out = img.copy()
            out[y0:y1, x0:x1] = pixels[py0:py0 + (y1 - y0), px0:px0 + (x1 - x0)]
        return out if out is not None else img

    def _reveal_loop(stop):
        while not stop.wait(2.0):
            try:
                _reveal_cycle()
            except Exception:
                pass

    def _start_reveal():
        global _reveal_stop
        _reveal_cycle()
        _reveal_stop = threading.Event()
        t = threading.Thread(target=_reveal_loop, args=(_reveal_stop,),
                             name="reveal-wda", daemon=True)
        t.start()

    def _stop_reveal():
        if _reveal_stop is not None:
            _reveal_stop.set()
else:
    def _start_reveal(): pass
    def _stop_reveal(): pass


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
                    if REVEAL_PROTECTED and _reveal_cache:
                        try:
                            img = _reveal_composite(img, self.geom)
                            changed = True
                        except Exception:
                            pass
                    if changed or (self.max_width, self.fps) != size:
                        size, last_change = (self.max_width, self.fps), now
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
FILE_CHUNK = 64 * 1024              # raw bytes per binary message on the "file" channel
MAX_UPLOAD = 20 << 30               # 20 GiB: a sanity ceiling on a declared upload size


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
        self.file_ch = None                   # data channel for file transfer
        self._up = None                       # an upload being received, or None
        self._dl_busy = False                 # one download streamed at a time
        self._dl_cancel = False               # viewer asked to stop the current download

        @self.pc.on("datachannel")
        def on_datachannel(channel):
            if channel.label == "bulk":       # images (big): own channel, so input never waits
                self.bulk = channel

                @channel.on("message")
                def on_bulk_message(message):
                    self.last_seen = time.monotonic()
                    self.on_bulk(message)
                return
            if channel.label == "file":       # file transfer: own channel, binary chunks
                self.file_ch = channel

                @channel.on("message")
                def on_file_message(message):
                    self.last_seen = time.monotonic()
                    self.on_file(message)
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

    # ---- file transfer (both ways), over the dedicated "file" channel ----
    def _file_send(self, obj):
        ch = self.file_ch
        if ch is not None and ch.readyState == "open":
            try:
                ch.send(json.dumps(obj))
            except Exception:  # noqa: BLE001
                pass

    def on_file(self, msg):
        """Messages on the file channel: raw bytes = upload data for the upload
        in progress; a JSON string = a control message."""
        if isinstance(msg, (bytes, bytearray)):
            self._up_data(bytes(msg))
            return
        try:
            m = json.loads(msg)
        except (ValueError, TypeError):
            return
        t = m.get("t")
        if t == "ls":
            if self.host.files_browse:
                self.send_browse(m.get("path", ""))
            else:
                self.send_file_list()
        elif t == "up":
            self._up_begin(m)
        elif t == "up-cancel":
            self._up_abort("canceled")
        elif t == "dl":
            self.host.spawn(self._send_file(m.get("name", ""), m.get("path", "")))
        elif t == "dl-cancel":
            self._dl_cancel = True

    def send_file_list(self):
        d = self.host.files_dir
        if not self.host.files_download or d is None:
            self._file_send({"t": "ls", "ok": False, "files": []})
            return
        files = []
        try:
            for p in sorted(d.iterdir(), key=lambda x: x.name.lower()):
                try:
                    if p.is_file() and not p.name.startswith("."):
                        st = p.stat()
                        files.append({"name": p.name, "size": st.st_size,
                                      "mtime": int(st.st_mtime)})
                except OSError:
                    continue
                if len(files) >= 1000:
                    break
        except OSError:
            pass
        self._file_send({"t": "ls", "ok": True, "dir": str(d), "files": files})

    def send_browse(self, path):
        """Full-machine browse (--files-browse): list the directory at `path`.
        Empty path = the starting point (drive list on Windows, home elsewhere).
        Sends folders + files and a `parent` so the viewer can walk up."""
        import string
        if IS_WIN and not path:                         # top level = the drives
            drives = [{"name": "%s:\\" % c, "path": "%s:\\" % c}
                      for c in string.ascii_uppercase if os.path.exists("%s:\\" % c)]
            self._file_send({"t": "ls", "ok": True, "browse": True, "path": "",
                             "parent": None, "dirs": drives, "files": []})
            return
        try:
            d = Path(path).expanduser() if path else Path.home()
            d = d.resolve()
        except Exception:  # noqa: BLE001
            d = Path(path or str(Path.home()))
        dirs, files = [], []
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir():
                            dirs.append({"name": e.name, "path": os.path.join(str(d), e.name)})
                        elif e.is_file():
                            st = e.stat()
                            files.append({"name": e.name, "path": os.path.join(str(d), e.name),
                                          "size": st.st_size, "mtime": int(st.st_mtime)})
                    except OSError:
                        continue
                    if len(dirs) + len(files) >= 5000:
                        break
        except OSError as ex:
            self._file_send({"t": "ls", "ok": False, "browse": True, "path": str(d),
                             "error": "can't open (%s)" % (ex.strerror or ex)})
            return
        dirs.sort(key=lambda x: x["name"].lower())
        files.sort(key=lambda x: x["name"].lower())
        if IS_WIN:
            parent = "" if d.parent == d else str(d.parent)   # drive root -> drive list
        else:
            parent = None if str(d) == "/" else str(d.parent)
        self._file_send({"t": "ls", "ok": True, "browse": True, "path": str(d),
                         "parent": parent, "dirs": dirs, "files": files})

    def _up_begin(self, m):
        self._up_abort(None)                        # drop any half-finished upload
        iid = str(m.get("id", ""))[:32]
        d = self.host.files_dir
        if d is None:
            self._file_send({"t": "up-err", "id": iid, "error": "file transfer is off on the host"})
            return
        try:
            size = int(m.get("size", -1))
        except (TypeError, ValueError):
            size = -1
        if not 0 <= size <= MAX_UPLOAD:
            self._file_send({"t": "up-err", "id": iid, "error": "bad or too-large size"})
            return
        name = safe_filename(m.get("name"))
        dest = d
        if self.host.files_browse and m.get("dir"):     # upload into the browsed folder
            try:
                cand = Path(m.get("dir")).expanduser()
                if cand.is_dir():
                    dest = cand
            except OSError:
                pass
        try:
            dest.mkdir(parents=True, exist_ok=True)
            final = unique_path(dest, name)
            tmp = final.with_name(final.name + ".part-" + secrets.token_hex(3))
            fh = open(tmp, "wb")
        except OSError as e:
            self._file_send({"t": "up-err", "id": iid,
                             "error": "can't write on the host (%s)" % (e.strerror or e)})
            return
        self._up = {"id": iid, "fh": fh, "tmp": tmp, "final": final, "size": size, "recv": 0}
        self._file_send({"t": "up-ok", "id": iid, "name": final.name})

    def _up_data(self, data):
        up = self._up
        if up is None:
            return
        want = up["size"] - up["recv"]
        if want <= 0:
            return
        if len(data) > want:
            data = data[:want]                      # ignore anything past the declared size
        try:
            up["fh"].write(data)
        except OSError as e:
            self._file_send({"t": "up-err", "id": up["id"],
                             "error": "write failed (%s)" % (e.strerror or e)})
            self._up_abort(None)
            return
        up["recv"] += len(data)
        if up["recv"] >= up["size"]:
            self._up_finish()

    def _up_finish(self):
        up, self._up = self._up, None
        if up is None:
            return
        try:
            up["fh"].close()
            os.replace(up["tmp"], up["final"])
        except OSError as e:
            try:
                up["tmp"].unlink()
            except OSError:
                pass
            self._file_send({"t": "up-err", "id": up["id"],
                             "error": "couldn't save (%s)" % (e.strerror or e)})
            return
        log("file received: %s (%d bytes) from viewer %s"
            % (up["final"].name, up["size"], self.vid[:6]))
        self._file_send({"t": "up-done", "id": up["id"], "name": up["final"].name, "size": up["size"]})

    def _up_abort(self, reason):
        up, self._up = self._up, None
        if up is None:
            return
        try:
            up["fh"].close()
        except OSError:
            pass
        try:
            up["tmp"].unlink()
        except OSError:
            pass
        if reason:
            self._file_send({"t": "up-err", "id": up["id"], "error": reason})

    async def _send_file(self, name, path=""):
        """Stream a file down to the viewer, with back-pressure so a slow link
        never balloons the send buffer. In browse mode `path` can be anywhere on
        the machine; otherwise the file must sit in the shared folder."""
        ch = self.file_ch
        d = self.host.files_dir
        if ch is None or ch.readyState != "open":
            return
        if not self.host.files_download or d is None:
            self._file_send({"t": "dl-err", "error": "downloads are off on the host"})
            return
        if self._dl_busy:
            self._file_send({"t": "dl-err", "error": "another download is in progress"})
            return
        if self.host.files_browse and path:
            try:
                fp = Path(path).expanduser()
                ok = fp.is_file()
            except OSError:
                ok = False
            if not ok:
                self._file_send({"t": "dl-err", "name": Path(str(path)).name, "error": "no such file"})
                return
        else:
            safe = safe_filename(name, "")
            fp = (d / safe) if safe else None
            try:
                ok = bool(fp) and fp.is_file() and fp.resolve().parent == d.resolve()
            except OSError:
                ok = False
            if not ok:
                self._file_send({"t": "dl-err", "name": safe, "error": "no such file"})
                return
        self._dl_busy = True
        self._dl_cancel = False
        iid = secrets.token_hex(4)
        loop = asyncio.get_running_loop()
        try:
            size = fp.stat().st_size
            self._file_send({"t": "dl-begin", "id": iid, "name": fp.name, "size": size,
                             "mime": mimetypes.guess_type(fp.name)[0] or ""})
            fh = await loop.run_in_executor(None, open, str(fp), "rb")
            try:
                while not self._dl_cancel:
                    chunk = await loop.run_in_executor(None, fh.read, FILE_CHUNK)
                    if not chunk:
                        break
                    while ch.readyState == "open" and ch.bufferedAmount > (8 << 20) and not self._dl_cancel:
                        await asyncio.sleep(0.01)
                    if ch.readyState != "open" or self._dl_cancel:
                        return
                    ch.send(chunk)
            finally:
                await loop.run_in_executor(None, fh.close)
            if ch.readyState == "open" and not self._dl_cancel:
                self._file_send({"t": "dl-done", "id": iid})
                log("file sent: %s (%d bytes) to viewer %s" % (fp.name, size, self.vid[:6]))
        except OSError as e:
            self._file_send({"t": "dl-err", "id": iid,
                             "error": "read failed (%s)" % (e.strerror or e)})
        finally:
            self._dl_busy = False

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
                   "encoder": VIDEO["label"],
                   "files": self.host.files_dir is not None,
                   "filesDownload": self.host.files_download,
                   "filesBrowse": self.host.files_browse,
                   "chat": True})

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
            if t == "chat":                       # session chat: viewer <-> host <-> viewers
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
        self._up_abort(None)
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


def default_files_dir():
    """Where uploads land by default: a RemoteShare folder in the user's
    Downloads (or the home folder if there is no Downloads)."""
    home = Path.home()
    dl = home / "Downloads"
    return (dl if dl.is_dir() else home) / "RemoteShare"


_SAFE_NAME = re.compile(r"[^A-Za-z0-9 ._()\[\]{}+#@&,'-]")


def safe_filename(name, fallback="file.bin"):
    """A viewer-supplied name reduced to one safe file name: basename only, no
    path separators, no '..', control characters stripped. Never empty or all
    dots, so it can never point outside the shared folder."""
    name = str(name or "").replace("\\", "/").split("/")[-1]
    name = _SAFE_NAME.sub("_", name).strip().strip(".")
    return name[:180] or fallback


def unique_path(folder, name):
    """A path in `folder` for `name` that won't clobber an existing file:
    'report.pdf' -> 'report (1).pdf' -> 'report (2).pdf' ..."""
    p = folder / name
    if not p.exists():
        return p
    stem, ext = p.stem, p.suffix
    for i in range(1, 10000):
        q = folder / ("%s (%d)%s" % (stem, i, ext))
        if not q.exists():
            return q
    return folder / ("%s-%s%s" % (stem, secrets.token_hex(4), ext))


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
        # File transfer. Uploads land in files_dir (default <Downloads>/RemoteShare);
        # listing/downloading the folder is opt-in -- only when --files-dir is named.
        self.files_dir = None if args.no_files else (
            Path(args.files_dir).expanduser() if args.files_dir else default_files_dir())
        # --files-browse: let the viewer navigate the WHOLE machine (read any file).
        # Off by default; the password is then the only gate on the whole disk.
        self.files_browse = bool(getattr(args, "files_browse", False)) and self.files_dir is not None
        self.files_download = self.files_browse or (bool(self.files_dir) and not args.no_download)
        if self.files_dir is not None:                 # ready for drop-ins, even in background
            try:
                self.files_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
        self.chat_ui = None                            # the host's browser chat window (--chat-ui)

    def broadcast_chat(self, name, text, from_vid, cid="", host=False):
        """Fan a chat line out to every connected viewer (the host is the hub)
        and echo it in the host's own terminal. `host` marks a line the operator
        typed here. It rides the control data channel, never the shared video."""
        msg = {"t": "chat", "name": name, "s": text, "id": from_vid[:6],
               "cid": cid, "host": bool(host), "ts": int(time.time() * 1000)}
        for s in list(self.sessions.values()):
            if s.connected and not s.closed:
                s.send(msg)
        log("chat %s: %s" % ("HOST" if host else name, text))
        if self.chat_ui is not None:
            self.chat_ui.push(msg)

    def start_console_chat(self, loop):
        """When the host runs in a real terminal, let the operator join the chat:
        every line typed here goes to everyone watching, tagged as the host.
        Skipped with no TTY (e.g. the background service) -- incoming messages
        still show in the log there."""
        try:
            if not (sys.stdin and sys.stdin.isatty()):
                return
        except (ValueError, OSError):
            return

        def reader():
            try:
                for line in sys.stdin:
                    line = "".join(c for c in line if c.isprintable()).strip()[:2000]
                    if line:
                        loop.call_soon_threadsafe(self.broadcast_chat, "Host", line, "host", "", True)
            except (ValueError, OSError):
                pass
        threading.Thread(target=reader, name="console-chat", daemon=True).start()
        log("chat: type here + Enter to message everyone watching")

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
    p.add_argument("--reveal-protected", action=argparse.BooleanOptionalAction, default=True,
                   help="show capture-protected windows (WDA_EXCLUDEFROMCAPTURE) in the "
                        "stream via PrintWindow compositing (on by default; "
                        "--no-reveal-protected to disable, Windows only)")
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
    p.add_argument("--files-dir", default=None,
                   help="folder shared for file transfer -- viewers upload into it and "
                        "download from it. Default: <Downloads>/RemoteShare")
    p.add_argument("--no-download", action="store_true",
                   help="viewers may upload files to the host but not download from it")
    p.add_argument("--files-browse", action="store_true",
                   help="EXPOSES THE WHOLE MACHINE: let viewers browse every folder and "
                        "download any file (and upload into any folder). Anyone with the "
                        "password then has read access to the whole disk -- never use it "
                        "in a session shared with people you don't fully trust.")
    p.add_argument("--no-files", action="store_true",
                   help="turn file transfer off entirely (no upload, no download)")
    p.add_argument("--chat-ui", action=argparse.BooleanOptionalAction, default=True,
                   help="open a chat app window on THIS computer at startup (a chromeless, "
                        "app-style window, local only) to read and type session chat "
                        "(on by default; --no-chat-ui to disable)")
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


HOST_CHAT_HTML = r"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>RemoteShare - Chat</title>
<style>
:root{--bg:#0e1117;--panel:#161a22;--panel2:#1b212c;--line:#2a313f;--txt:#e6e9ef;--muted:#8b93a7;--accent:#4f8cff;--red:#ef4444}
*{box-sizing:border-box} html,body{height:100%;margin:0}
body{background:var(--bg);color:var(--txt);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;display:flex;flex-direction:column}
header{display:flex;align-items:center;gap:11px;padding:14px 18px;border-bottom:1px solid var(--line);background:var(--panel)}
header .ic{width:20px;height:20px;color:var(--accent);flex:none}
header h1{font-size:15px;margin:0} header .sub{font-size:11px;color:var(--muted)}
.dot{width:9px;height:9px;border-radius:50%;background:var(--red);flex:none;transition:background .2s}
.dot.on{background:#35c56a}
#log{flex:1;overflow-y:auto;padding:18px;display:flex;flex-direction:column;gap:13px}
#log::-webkit-scrollbar{width:9px}#log::-webkit-scrollbar-thumb{background:var(--line);border-radius:5px}
#empty{margin:auto;text-align:center;color:var(--muted)}#empty .big{font-size:36px;margin-bottom:8px;opacity:.9}
.m{display:flex;gap:10px;max-width:74%;align-items:flex-end}
.m.me{align-self:flex-end;flex-direction:row-reverse}
.av{width:30px;height:30px;border-radius:50%;flex:none;display:flex;align-items:center;justify-content:center;font-weight:700;font-size:12px;color:#fff;user-select:none}
.m.me .av{display:none}
.col{display:flex;flex-direction:column;gap:3px;min-width:0}.m.me .col{align-items:flex-end}
.meta{font-size:11px;color:var(--muted);display:flex;gap:7px;align-items:center}
.meta .nm{font-weight:600;color:var(--txt);opacity:.85;max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tag{font-size:9px;font-weight:800;letter-spacing:.06em;color:var(--accent);border:1px solid var(--accent);border-radius:5px;padding:1px 5px;text-transform:uppercase}
.bub{background:var(--panel2);border:1px solid var(--line);border-radius:14px;border-bottom-left-radius:5px;padding:9px 13px;white-space:pre-wrap;word-break:break-word}
.m.me .bub{background:var(--accent);border-color:var(--accent);color:#fff;border-radius:14px;border-bottom-right-radius:5px}
footer{border-top:1px solid var(--line);padding:13px 16px;background:var(--panel)}
form{display:flex;gap:10px;align-items:center;max-width:900px;margin:0 auto}
#msg{flex:1;min-width:0;background:var(--bg);color:var(--txt);border:1px solid var(--line);border-radius:13px;height:46px;padding:0 16px;font:inherit}
#msg:focus{outline:none;border-color:var(--accent)}
.send{flex:none;width:46px;height:46px;border:0;border-radius:13px;background:var(--accent);color:#fff;cursor:pointer;display:flex;align-items:center;justify-content:center;transition:filter .1s,transform .06s}
.send:hover{filter:brightness(1.1)}.send:active{transform:scale(.94)}.send svg{width:20px;height:20px}
</style></head><body>
<header>
  <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a8 8 0 0 1-11.5 7.2L4 20l.9-5A8 8 0 1 1 21 12z"/></svg>
  <div style="flex:1"><h1>Session chat</h1><div class="sub">You're the host - everyone watching sees these messages</div></div>
  <span class="dot" id="dot" title="link to host"></span>
</header>
<div id="log"><div id="empty"><div class="big">&#128172;</div><div>No messages yet</div></div></div>
<footer><form id="f">
  <input id="msg" maxlength="2000" placeholder="Message everyone watching..." autocomplete="off">
  <button class="send" type="submit" aria-label="Send"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M22 2 11 13M22 2l-7 20-4-9-9-4z"/></svg></button>
</form></footer>
<script>
const TOKEN=%TOKEN%, myCid=Math.random().toString(36).slice(2,10);
const log=document.getElementById('log'),dot=document.getElementById('dot');let ws=null,empty=document.getElementById('empty');
function color(n){let h=0;for(let i=0;i<n.length;i++)h=(h*31+n.charCodeAt(i))>>>0;return 'hsl('+(h%360)+' 55% 45%)';}
function time(ts){return (ts?new Date(ts):new Date()).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});}
function add(m){
  if(empty){empty.remove();empty=null;}
  const mine=!!m.host&&m.cid===myCid, name=mine?'You':(m.host?'Host':(m.name||'Viewer'));
  const row=document.createElement('div');row.className='m'+(mine?' me':'');
  const av=document.createElement('div');av.className='av';av.textContent=m.host?'H':((name.trim()[0]||'?').toUpperCase());av.style.background=m.host?'var(--accent)':color(name);
  const col=document.createElement('div');col.className='col';
  const meta=document.createElement('div');meta.className='meta';
  const nm=document.createElement('span');nm.className='nm';nm.textContent=name;meta.appendChild(nm);
  if(m.host&&!mine){const t=document.createElement('span');t.className='tag';t.textContent='host';meta.appendChild(t);}
  const tm=document.createElement('span');tm.textContent=time(m.ts);meta.appendChild(tm);
  const b=document.createElement('div');b.className='bub';b.textContent=String(m.s||'');
  col.appendChild(meta);col.appendChild(b);row.appendChild(av);row.appendChild(col);
  const near=log.scrollHeight-log.scrollTop-log.clientHeight<90;log.appendChild(row);if(near||mine)log.scrollTop=log.scrollHeight;
}
function connect(){
  ws=new WebSocket((location.protocol==='https:'?'wss':'ws')+'://'+location.host+'/ws?t='+encodeURIComponent(TOKEN));
  ws.onopen=()=>dot.classList.add('on');
  ws.onclose=()=>{dot.classList.remove('on');setTimeout(connect,1500);};
  ws.onmessage=(e)=>{try{add(JSON.parse(e.data));}catch(_){} };
}
connect();
document.getElementById('f').addEventListener('submit',(e)=>{
  e.preventDefault();const i=document.getElementById('msg'),t=i.value.trim();
  if(!t||!ws||ws.readyState!==1)return;
  ws.send(JSON.stringify({s:t,cid:myCid}));i.value='';i.focus();
});
</script></body></html>"""


def _chat_token():
    """A token that stays the same across host restarts, so a chat window from a
    previous run can reconnect instead of being orphaned."""
    f = CONF_DIR / "chat-token"
    try:
        t = f.read_text(encoding="utf-8").strip()
        if t:
            return t
    except OSError:
        pass
    t = secrets.token_urlsafe(9)
    try:
        CONF_DIR.mkdir(parents=True, exist_ok=True)
        f.write_text(t, encoding="utf-8")
    except OSError:
        pass
    return t


class ChatUI:
    """A small chat page served on 127.0.0.1 (this machine only, token-gated) so
    the host operator has a real window to read and type session chat -- no GUI
    toolkit, and it runs inside the host's own asyncio loop."""
    def __init__(self, host):
        self.host = host
        self.token = _chat_token()
        self.runner = None
        self.url = None
        self.port = None
        self.wss = set()
        self.history = collections.deque(maxlen=200)

    async def start(self):
        from aiohttp import web
        app = web.Application()
        app.router.add_get("/", self._page)
        app.router.add_get("/ws", self._ws)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        # A stable preferred port so an old window reconnects after a restart;
        # fall back through a few, then to any free port.
        port = None
        for p in list(range(47011, 47021)) + [0]:
            try:
                site = web.TCPSite(self.runner, "127.0.0.1", p)
                await site.start()
                port = p or next(iter(site._server.sockets)).getsockname()[1]
                break
            except OSError:
                continue
        self.port = port
        self.url = "http://127.0.0.1:%d/?t=%s" % (port, self.token)
        return self.url

    async def maybe_open(self):
        """Open an app window -- unless one from a previous run just reconnected,
        or we opened one moments ago (so a crash-restart loop can't spam windows)."""
        await asyncio.sleep(2.0)
        if self.wss:
            log("chat window: already open (reconnected), %s" % self.url)
            return
        marker = CONF_DIR / "chat-window.at"
        try:
            if time.time() - marker.stat().st_mtime < 30:
                log("chat window ready: %s" % self.url)
                return
        except OSError:
            pass
        if open_app_window(self.url):
            log("chat window opened on this computer")
        else:
            log("chat window ready - open it on this computer: %s" % self.url)
        try:
            marker.write_text(str(time.time()), encoding="utf-8")
        except OSError:
            pass

    async def stop(self):
        if self.runner is not None:
            try:
                await self.runner.cleanup()
            except Exception:  # noqa: BLE001
                pass

    def _ok(self, request):
        return request.query.get("t") == self.token

    async def _page(self, request):
        from aiohttp import web
        if not self._ok(request):
            return web.Response(status=403, text="forbidden")
        html = HOST_CHAT_HTML.replace("%TOKEN%", json.dumps(self.token))
        return web.Response(text=html, content_type="text/html")

    async def _ws(self, request):
        from aiohttp import web
        if not self._ok(request):
            return web.Response(status=403, text="forbidden")
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        self.wss.add(ws)
        try:
            for m in list(self.history):
                await ws.send_json(m)
            async for msg in ws:
                if msg.type != web.WSMsgType.TEXT:
                    continue
                try:
                    d = json.loads(msg.data)
                except ValueError:
                    continue
                text = " ".join("".join(c for c in str(d.get("s", "")) if c.isprintable()).split("\n")).strip()[:2000]
                cid = "".join(c for c in str(d.get("cid", "")) if c.isalnum())[:16]
                if text:
                    self.host.broadcast_chat("Host", text, "host", cid, True)
        finally:
            self.wss.discard(ws)
        return ws

    def push(self, msg):
        self.history.append(msg)
        for ws in list(self.wss):
            self.host.spawn(self._safe_send(ws, msg))

    async def _safe_send(self, ws, msg):
        try:
            if not ws.closed:
                await ws.send_json(msg)
        except Exception:  # noqa: BLE001
            self.wss.discard(ws)


def _find_app_browser():
    """A Chromium-family browser we can run in --app mode (a chromeless, app-
    style window). Returns a path, or None."""
    import shutil
    cands = []
    if IS_WIN:
        bases = [os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                 os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                 os.environ.get("LOCALAPPDATA", "")]
        rels = [r"Microsoft\Edge\Application\msedge.exe",
                r"Google\Chrome\Application\chrome.exe",
                r"BraveSoftware\Brave-Browser\Application\brave.exe"]
        for b in bases:
            for r in rels:
                if b and os.path.exists(os.path.join(b, r)):
                    cands.append(os.path.join(b, r))
        for n in ("msedge", "chrome", "brave"):
            w = shutil.which(n)
            if w:
                cands.append(w)
    elif IS_MAC:
        cands += [p for p in (
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "/Applications/Chromium.app/Contents/MacOS/Chromium") if os.path.exists(p)]
    else:
        for n in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge", "brave-browser"):
            w = shutil.which(n)
            if w:
                cands.append(w)
    return cands[0] if cands else None


def _ensure_pyside6():
    """Install PySide6 if it isn't available yet."""
    try:
        import PySide6.QtWebEngineWidgets  # noqa: F401
        return True
    except ImportError:
        pass
    log("PySide6 not found — installing (first run, may take a moment)...")
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install",
                               "--quiet", "PySide6"])
        log("PySide6 installed")
        return True
    except Exception as e:  # noqa: BLE001
        log("PySide6 install failed: %s" % e)
        return False


def open_app_window(url):
    """Open the chat URL in a capture-excluded Qt window
    (WDA_EXCLUDEFROMCAPTURE, no taskbar icon, global hotkeys).
    Auto-installs PySide6 on first run. Returns True if launched."""
    script = HERE / "chat_window.py"
    if not script.exists():
        log("chat window: %s not found" % script)
        return False
    if not _ensure_pyside6():
        return False
    try:
        subprocess.Popen([sys.executable, str(script), url])
        log("chat window: Qt (capture-excluded, Ctrl+Shift+Alt+S show/hide, Ctrl+Shift+Alt+F capture)")
        return True
    except Exception as e:  # noqa: BLE001
        log("chat window failed: %s" % e)
        return False


def _quiet_exception_handler(loop, context):
    exc = context.get("exception")
    if isinstance(exc, AttributeError) and "sendto" in str(exc):
        return
    cb = str(context.get("callback", ""))
    if "Transaction.__retry" in cb:
        return
    loop.default_exception_handler(context)


async def main_async(args, name, key, host_id):
    host = Host(args, name, key, host_id)
    stop_evt = asyncio.Event()
    asyncio.get_running_loop().set_exception_handler(_quiet_exception_handler)
    if not IS_WIN:       # launchctl unload / kill: shut down cleanly, keys released
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop_evt.set)
    host.start_console_chat(asyncio.get_running_loop())
    chat_ui = None
    if getattr(args, "chat_ui", True):
        chat_ui = ChatUI(host)
        host.chat_ui = chat_ui
        try:
            await chat_ui.start()
            host.spawn(chat_ui.maybe_open())      # open a window unless one reconnects
        except Exception as e:  # noqa: BLE001
            log("chat window failed to start: %r" % e)
            chat_ui, host.chat_ui = None, None
    runner = asyncio.ensure_future(host.run())
    stopper = asyncio.ensure_future(watch_stop(stop_evt))
    services = asyncio.ensure_future(host.services())
    try:
        await asyncio.wait({runner, stopper}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in (runner, stopper, services):
            t.cancel()
        if chat_ui is not None:
            await chat_ui.stop()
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
    if args.debug_webrtc:
        import logging
        h = logging.StreamHandler(sys.stdout)
        h.setFormatter(logging.Formatter("[wrtc] %(name)s: %(message)s"))
        for nm in ("aiortc", "aioice"):
            lg = logging.getLogger(nm)
            lg.setLevel(logging.DEBUG)
            lg.addHandler(h)
        log("WebRTC debug logging ON (aiortc + aioice)")

    # Show aiortc warnings (the sender logs exceptions there)
    import logging as _logging
    _wh = _logging.StreamHandler(sys.stdout)
    _wh.setFormatter(_logging.Formatter("[wrtc-WARN] %(name)s: %(message)s"))
    _wh.setLevel(_logging.WARNING)
    _logging.getLogger("aiortc").addHandler(_wh)

    _patch_aioice_turn()

    # Diagnostic: log package versions to help debug connection issues
    try:
        import aiortc as _ao, aioice as _ai
        log("versions: Python %s, aiortc %s, aioice %s" % (
            sys.version.split()[0], _ao.__version__, _ai.__version__))
    except Exception:  # noqa: BLE001
        pass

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
    global DXGI_WANTED, REVEAL_PROTECTED
    DXGI_WANTED = IS_WIN and args.capture != "gdi"
    REVEAL_PROTECTED = IS_WIN and args.reveal_protected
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
    if IS_WIN:
        print("   reveal   : %s" % ("capture-protected windows visible (--no-reveal-protected to disable)"
                                    if REVEAL_PROTECTED else "off (--reveal-protected to enable)"))
    print("   audio    : %s" % (args.audio_source if args.audio else "off"))
    print("   control  : %s" % ("VIEW ONLY" if args.view_only else "mouse + keyboard"))
    if args.no_files:
        files_banner = "off"
    elif args.files_browse:
        files_banner = "WHOLE MACHINE browsable + download + upload  (--files-browse)"
    else:
        _fd = Path(args.files_dir).expanduser() if args.files_dir else default_files_dir()
        files_banner = "%s  (%s)" % (_fd, "upload only" if args.no_download else "upload + download")
    print("   files    : %s" % files_banner)
    print("   chat     : %s" % ("app window on this computer (--no-chat-ui to disable)"
                                if args.chat_ui else "terminal only"))
    if args.files_browse and not args.no_files:
        print("   WARNING  : --files-browse lets anyone with the password read ANY file on")
        print("              this machine. Don't use it in a session you share with others.")
    print("=" * 60, flush=True)

    if REVEAL_PROTECTED:
        _start_reveal()
        log("reveal: scanning for capture-protected windows every 2 s")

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
        _stop_reveal()
        lock.release()


if __name__ == "__main__":
    main()
