"""Console output, saved settings, and the test pattern."""
import asyncio
import functools
import json
import os
import secrets
import socket
import sys
import threading
import time
from pathlib import Path

import numpy as np

CONF_DIR = Path(os.environ.get("REMOTECAM_HOME") or Path.home() / ".remotecam")
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i

_lock = threading.Lock()
_status_len = 0


def _is_tty():
    try:
        return sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def _clear_status():
    global _status_len
    if _status_len:
        sys.stdout.write("\r" + " " * _status_len + "\r")
        _status_len = 0


def log(msg):
    with _lock:
        _clear_status()
        print(time.strftime("%H:%M:%S  ") + msg, flush=True)


def status(msg):
    """A status line that rewrites itself in place. Only shown in a console window, never written to a log file."""
    global _status_len
    if not _is_tty():
        return
    with _lock:
        sys.stdout.write("\r" + msg.ljust(_status_len))
        sys.stdout.flush()
        _status_len = len(msg)


def describe(e):
    """A short, readable reason for a network error."""
    if isinstance(e, asyncio.TimeoutError):
        return "timed out"
    if isinstance(e, asyncio.IncompleteReadError):
        return "the connection was closed"
    if isinstance(e, ConnectionRefusedError):
        return "connection refused (is the receiver running, and is its port open in the firewall?)"
    if isinstance(e, socket.gaierror):
        return "that address could not be found"
    if isinstance(e, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
        return "the connection was reset"
    return str(e) or type(e).__name__


def menu(title, entries, now, ask=None):
    """A numbered menu. entries: [(value, label, note)]. Returns the chosen entry, or None when Enter keeps the
    current choice (described by now)."""
    print(f"\n{title}:")
    for i, (_, label, note) in enumerate(entries, 1):
        print(f"  {i}. {label}" + (f"   ({note})" if note else ""))
    print(f"\nNow using: {now}")
    ask = ask or input
    while True:
        answer = ask("Choose a number (Enter keeps the current one): ").strip()
        if not answer:
            return None
        if answer.isdigit() and 1 <= int(answer) <= len(entries):
            return entries[int(answer) - 1]
        print(f"Type a number from 1 to {len(entries)}.")


def gen_password():
    """Like k7mq-2xpw-r9tn: about 59 bits, easy to read out and type."""
    return "-".join("".join(secrets.choice(_ALPHABET) for _ in range(4)) for _ in range(3))


def load_conf(name):
    path = CONF_DIR / f"{name}.json"
    try:
        return json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log(f"Ignoring unreadable settings file {path}: {e}")
        return {}


def save_conf(name, data):
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    path = CONF_DIR / f"{name}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), "utf-8")
    if os.name != "nt":
        os.chmod(tmp, 0o600)  # holds the password
    os.replace(tmp, path)
    return path


@functools.lru_cache(maxsize=4)
def _bars(width, height):
    colors = np.array([[235, 235, 235], [235, 235, 16], [16, 235, 235], [16, 235, 16],
                       [235, 16, 235], [235, 16, 16], [16, 16, 235], [16, 16, 16]], np.uint8)
    idx = np.minimum(np.arange(width) * len(colors) // width, len(colors) - 1)
    row = colors[idx]
    img = np.repeat(row[np.newaxis], height, axis=0)
    img[height * 3 // 4:] = np.linspace(0, 255, width, dtype=np.uint8)[np.newaxis, :, np.newaxis]
    img.flags.writeable = False
    return img


def test_pattern(width, height, t):
    """RGB colour bars with a white block sweeping across, so a frozen picture is easy to spot."""
    img = _bars(width, height).copy()
    bw = max(8, width // 16)
    x = int((t * 0.25) % 1.0 * (width - bw))
    img[height * 3 // 8:height * 5 // 8, x:x + bw] = 255
    return img


def parse_size(text):
    try:
        w, h = (int(v) for v in text.lower().replace("*", "x").split("x"))
    except ValueError:
        raise SystemExit(f"--size must look like 1280x720, not {text!r}") from None
    if not (160 <= w <= 3840 and 120 <= h <= 2160) or w % 2 or h % 2:
        raise SystemExit("--size must be even numbers between 160x120 and 3840x2160")
    return w, h


def parse_server(text, default_port):
    """'vps.example.com', '203.0.113.5:8790' or '[2001:db8::1]:8790' -> (host, port)."""
    text = text.strip()
    for prefix in ("tcp://", "http://", "https://"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):]
    text = text.rstrip("/")
    if text.startswith("["):
        host, _, rest = text[1:].partition("]")
        port = rest.lstrip(":")
    elif text.count(":") == 1:
        host, port = text.split(":")
    else:
        host, port = text, ""
    if not host:
        raise SystemExit("The server address is empty.")
    try:
        port = int(port) if port else default_port
    except ValueError:
        raise SystemExit(f"Bad port in {text!r}") from None
    return host, port


def local_address():
    """The address this machine uses to reach the internet (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return None
