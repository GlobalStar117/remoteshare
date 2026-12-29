"""Sound: a microphone on the sender, a virtual microphone on the VPS.

Sound goes over the same encrypted connection as the picture, as Opus in 10 ms packets (48 kHz, mono). On the VPS it
is played into a virtual audio cable: with VB-CABLE the receiver plays into "CABLE Input" and meeting apps choose
"CABLE Output" as their microphone.

A small jitter buffer on the receiver evens out the network. It grows a little when sound arrives late and shrinks
again once the link is calm. When it holds more (or less) than it needs, it plays a few percent faster (or slower)
for a moment instead of letting delay pile up or dropping sound: the two computers' sound clocks never run at exactly
the same speed, so this happens now and then even on a perfect network.
"""
import os
import queue
import re
import sys
import threading
import time
from collections import deque
from fractions import Fraction

import numpy as np

from .util import log

RATE = 48000
FRAME = 480  # 10 ms
# Per speed mode: Opus bitrate, and the smallest safety margin the receiver's jitter buffer keeps (see Playout).
MODES = {"fastest": {"kbps": 48, "buffer_ms": 15},
         "balanced": {"kbps": 64, "buffer_ms": 25},
         "quality": {"kbps": 96, "buffer_ms": 40}}
# Virtual audio cables the receiver plays into, best first (matched against playback device names).
CABLE_HINTS = ("(vb-audio virtual cable)", "cable input", "(vb-audio cable", "(virtual audio cable)")
VBCABLE_URL = "https://vb-audio.com/Cable/"


class AudioError(Exception):
    """A sound device can't be found or opened."""


# ---------------------------------------------------------------- devices

def _sd():
    try:
        import sounddevice
    except ImportError:
        raise AudioError("the sound library isn't installed (run setup.bat again)") from None
    except OSError as e:  # Linux without libportaudio2
        raise AudioError(f"the sound library can't load ({e}); install PortAudio, e.g. sudo apt install "
                         "libportaudio2") from None
    return sounddevice


def _api_order(sd):
    """Host APIs to use, best first. On Windows WASAPI: full device names and the lowest delay."""
    apis = [a["name"] for a in sd.query_hostapis()]
    if sys.platform == "win32":
        first = [apis.index(n) for n in ("Windows WASAPI", "Windows DirectSound", "MME") if n in apis]
    else:
        first = [sd.default.hostapi] if sd.default.hostapi >= 0 else []
    return first + [i for i in range(len(apis)) if i not in first]


def _channels_key(kind):
    return "max_input_channels" if kind == "in" else "max_output_channels"


def devices(kind):
    """[(name, is_windows_default)] of the recording ('in') or playback ('out') devices, as one host API lists
    them (each device appears once per host API)."""
    sd = _sd()
    key, all_devices, apis = _channels_key(kind), sd.query_devices(), sd.query_hostapis()
    for api in _api_order(sd):
        default = apis[api]["default_input_device" if kind == "in" else "default_output_device"]
        found = [(d["name"], i == default) for i, d in enumerate(all_devices)
                 if d["hostapi"] == api and d[key] > 0]
        if found:
            return found
    return []


def refresh():
    """Read the device list again (PortAudio reads it once). Only while this process has no stream open."""
    try:
        sd = _sd()
        sd._terminate()
        sd._initialize()
    except Exception:
        pass


def _open(kind, name, callback, blocksize):
    """Open and start a stream on the device with this name, trying each host API in turn (some devices only work
    with one of them). Returns (stream, channels)."""
    sd = _sd()
    key, all_devices = _channels_key(kind), sd.query_devices()
    errors = []
    for api in _api_order(sd):
        api_name = sd.query_hostapis(api)["name"]
        for i, d in enumerate(all_devices):
            # MME cuts names to 31 characters.
            same = d["name"] == name or (len(d["name"]) == 31 and name.startswith(d["name"]))
            if d["hostapi"] != api or d[key] <= 0 or not same:
                continue
            channels = min(2, d[key])
            extra = sd.WasapiSettings(auto_convert=True) if api_name == "Windows WASAPI" else None
            cls = sd.InputStream if kind == "in" else sd.OutputStream
            try:
                stream = cls(device=i, samplerate=RATE, channels=channels, dtype="int16", latency="low",
                             blocksize=blocksize, extra_settings=extra, callback=callback)
                stream.start()
                return stream, channels
            except Exception as e:
                errors.append(f"{api_name}: {e}")
    if not errors:
        raise AudioError(f"\"{name}\" isn't connected")
    raise AudioError(f"\"{name}\" won't open (" + "; ".join(errors) + ")")


PRIVACY_FIX = ("Open Settings > Privacy & security > Microphone and turn on \"Microphone access\" and \"Let desktop "
               "apps access your microphone\".")


def microphone_blocked():
    """The Windows privacy switches that stop programs from recording sound ([] when recording is allowed). They
    apply to virtual microphones as well, VB-CABLE's "CABLE Output" included."""
    if sys.platform != "win32":
        return []
    import winreg

    def value(root, path, name="Value"):
        try:
            with winreg.OpenKey(root, path) as k:
                return winreg.QueryValueEx(k, name)[0]
        except OSError:
            return None

    base = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"
    off = [label for label, v in (
        ("Microphone access (for the whole PC)", value(winreg.HKEY_LOCAL_MACHINE, base)),
        ("Microphone access", value(winreg.HKEY_CURRENT_USER, base)),
        ("Let desktop apps access your microphone", value(winreg.HKEY_CURRENT_USER, base + r"\NonPackaged")))
        if v == "Deny"]
    if value(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Policies\Microsoft\Windows\AppPrivacy",
             "LetAppsAccessMicrophone") == 2:
        off.append("a group policy (LetAppsAccessMicrophone)")
    return off


def _note(name):
    low = name.lower()
    if "vb-audio virtual cable" in low:
        return "virtual: the sound programs on this computer play into \"CABLE Input\""
    return "virtual" if "virtual" in low else ""


def list_microphones():
    try:
        mics = devices("in")
    except AudioError as e:
        print(f"  Sound isn't available: {e}")
        return
    for i, (name, default) in enumerate(mics):
        notes = [n for n in ("Windows default" if default else "", _note(name)) if n]
        print(f"  {i}: {name}" + (f"   ({'; '.join(notes)})" if notes else ""))
    if not mics:
        print("  No microphone found.")


def resolve_audio(spec):
    """Turn --audio into (kind, device name, readable label). kind is 'mic', 'test' or 'off'."""
    spec = (spec or "default").strip()
    low = spec.lower()
    if low in ("off", "none", "no"):
        return "off", None, "no sound"
    if low == "test":
        return "test", None, "test tone"
    try:
        mics = devices("in")
    except AudioError as e:
        return "off", None, f"no sound ({e})"
    names = [n for n, _ in mics]
    if low == "default":
        name = next((n for n, default in mics if default), names[0] if names else None)
        return ("mic", name, name) if name else ("off", None, "no sound (no microphone found)")
    if spec.isdigit() and int(spec) < len(names):
        return "mic", names[int(spec)], names[int(spec)]
    for n in names:  # the exact name first
        if low == n.lower():
            return "mic", n, n
    for n in names:
        if low in n.lower():
            return "mic", n, n
    raise SystemExit(f"No microphone name contains {spec!r}. Microphones: " + ", ".join(names or ["none"]) +
                     "\nRun choose-source.bat to pick one.")


def choose_audio(current, ask=None):
    """Show the sound sources as a numbered menu; returns the chosen --audio value. Enter keeps the current one."""
    from .util import menu
    try:
        mics = devices("in")
    except AudioError as e:
        print(f"\nSound isn't available on this computer: {e}")
        return current
    blocked = microphone_blocked()
    if blocked:
        print(f"\nNote: Windows doesn't let programs use microphones here ({'; '.join(blocked)}: off).\n"
              f"{PRIVACY_FIX}\nUntil then only the test tone works.")
    default = next((n for n, d in mics if d), None)
    entries = [("default", "Windows default microphone" + (f" (now: {default})" if default else ""), "")]
    entries += [(n, n, _note(n)) for n, _ in mics]
    entries += [("test", "Test tone (a short beep every second)", ""), ("off", "No sound (picture only)", "")]
    try:
        _, _, now = resolve_audio(current)
    except SystemExit:
        now = current
    if (current or "default").lower() == "default" and default:
        now = f"Windows default microphone ({default})"
    picked = menu("Sound sources on this computer", entries, now, ask)
    if picked is None:
        return current
    print(f"Sound source: {picked[1].split(' (now')[0]}")
    return picked[0]


def find_cable(hint=None):
    """The playback device the receiver plays into: the one named by --audio-device, else a virtual audio cable."""
    outs = [n for n, _ in devices("out")]
    if hint:
        for n in outs:
            if hint.lower() == n.lower():
                return n
        for n in outs:
            if hint.lower() in n.lower():
                return n
        raise AudioError(f"no playback device name contains {hint!r} (playback devices: {', '.join(outs) or 'none'})")
    for h in CABLE_HINTS:
        for n in outs:
            if h in n.lower():
                return n
    raise AudioError(cable_help(outs))


def cable_microphone(playback_name):
    """The recording side of a virtual cable, which meeting apps choose as their microphone: for
    "CABLE Input (VB-Audio Virtual Cable)" that is "CABLE Output (VB-Audio Virtual Cable)"."""
    m = re.search(r"\([^()]*\)\s*$", playback_name)
    if m:
        part = m.group(0).strip().lower()
        try:
            for n, _ in devices("in"):
                if part in n.lower():
                    return n
        except AudioError:
            pass
    return None


def in_remote_desktop():
    return sys.platform == "win32" and os.environ.get("SESSIONNAME", "").upper().startswith("RDP")


REMOTE_DESKTOP_NOTE = (
    "You're connected with Remote Desktop. When it plays the VPS's sound on your computer, Windows hides the other\n"
    "sound devices, VB-CABLE included. In Remote Desktop Connection: Show Options > Local Resources > Remote audio >\n"
    "Settings > \"Play on remote computer\", then reconnect. You then don't hear the meeting through Remote Desktop.\n"
    "Or keep \"Play on this computer\", set \"Record from this computer\" and choose \"Remote Audio\" as the microphone\n"
    "in the meeting: Remote Desktop then carries your computer's default microphone itself (send with --audio off).")


def cable_help(outs=()):
    if sys.platform != "win32":
        return ("no virtual audio cable found. Make one and name it with --audio-device, for example:\n"
                "    pactl load-module module-null-sink sink_name=remotecam\n"
                "then run the receiver with --audio-device remotecam and choose \"Monitor of remotecam\" as the "
                "microphone in the meeting.")
    text = (f"no virtual audio cable found (playback devices: {', '.join(outs) or 'none'}).\n"
            f"Install VB-CABLE (free) from {VBCABLE_URL}: unzip it, right-click VBCABLE_Setup_x64.exe >\n"
            "Run as administrator > Install Driver, restart the VPS, then start the receiver again.")
    if in_remote_desktop():
        text += "\nIf VB-CABLE is installed already: " + REMOTE_DESKTOP_NOTE[0].lower() + REMOTE_DESKTOP_NOTE[1:]
    return text


def default_output_is(name):
    """True when Windows plays its own sound (and the meeting's) into this device by default."""
    try:
        return any(d and n == name for n, d in devices("out"))
    except AudioError:
        return False


# ---------------------------------------------------------------- sources (sender)

class _Source:
    """A sound source: a thread that hands 10 ms of 48 kHz mono int16 to self.sink."""

    label = ""

    def __init__(self):
        self.sink = None
        self._peak = 0
        self._sink_failed = False
        self._thread = None
        self._stop = threading.Event()

    @property
    def running(self):
        return bool(self._thread and self._thread.is_alive())

    def start(self):
        if self.running:
            return
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(self._stop,), daemon=True, name="sound")
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(5)
            self._thread = None

    def peak_db(self):
        """The loudest moment since the last call, in dB below full scale; None when nothing was heard at all."""
        p, self._peak = self._peak, 0
        return None if p == 0 else 20 * np.log10(p / 32768)

    def _deliver(self, mono):
        self._peak = max(self._peak, int(np.abs(mono.astype(np.int32)).max()))
        sink = self.sink
        if sink is not None:
            try:
                sink(mono)
            except Exception as e:  # keep the source alive; one bad moment shouldn't end the sound for good
                if not self._sink_failed:
                    log(f"Sound couldn't be sent: {e}")
                    self._sink_failed = True


class MicSource(_Source):
    """A microphone (or any recording device, such as the "CABLE Output" of a virtual cable on this computer)."""

    def __init__(self, name):
        super().__init__()
        self.name = self.label = name

    def _run(self, stop):
        warned = False
        while not stop.is_set():
            frames = queue.Queue(maxsize=50)

            def callback(indata, n, t, status):
                try:
                    frames.put_nowait(indata.copy())
                except queue.Full:
                    pass

            try:
                stream, channels = _open("in", self.name, callback, FRAME)
            except Exception as e:
                if not warned:
                    blocked = microphone_blocked()
                    if blocked:
                        log(f"Windows doesn't let programs use microphones on this computer ({'; '.join(blocked)}: "
                            f"off). {PRIVACY_FIX} Then it starts by itself; the picture is sent meanwhile.")
                    else:
                        log(f"Can't open the microphone: {e}. Retrying...")
                    warned = True
                stop.wait(3)
                refresh()
                continue
            log(f"Microphone on: {self.name}")
            warned = False
            try:
                while not stop.is_set():
                    try:
                        data = frames.get(timeout=2)
                    except queue.Empty:
                        log(f"\"{self.name}\" stopped giving sound; reopening it.")
                        break
                    if channels == 1:
                        mono = data[:, 0]
                    else:
                        mono = ((data[:, 0].astype(np.int32) + data[:, 1]) // 2).astype(np.int16)
                    self._deliver(mono)
            finally:
                stream.close()
            if not stop.is_set():
                stop.wait(1)
                refresh()
        log("Microphone off.")


class ToneSource(_Source):
    """A short 880 Hz beep at the start of every second, for testing without a microphone."""

    label = "test tone"

    def _run(self, stop):
        n = 0
        t = np.arange(FRAME)
        next_at = time.perf_counter()
        while not stop.is_set():
            pos = n * FRAME
            if pos % RATE < RATE * 0.15:
                pcm = (np.sin(2 * np.pi * 880 * (pos + t) / RATE) * 8000).astype(np.int16)
            else:
                pcm = np.zeros(FRAME, np.int16)
            self._deliver(pcm)
            n += 1
            next_at += FRAME / RATE
            wait = next_at - time.perf_counter()
            if wait > 0:
                time.sleep(wait)
            elif wait < -0.2:
                next_at = time.perf_counter()  # fell far behind (the computer was busy): don't race to catch up


def make_source(kind, name):
    return MicSource(name) if kind == "mic" else ToneSource() if kind == "test" else None


# ---------------------------------------------------------------- Opus

def _codec(av, mode):
    for name in ("libopus", "opus"):
        try:
            return av.CodecContext.create(name, mode), name
        except Exception:
            continue
    raise AudioError("this build of PyAV has no Opus codec")


class OpusEncoder:
    def __init__(self, kbps):
        import av
        self._av = av
        c, name = _codec(av, "w")
        c.sample_rate = RATE
        c.layout = "mono"
        c.format = "s16" if name == "libopus" else "fltp"
        c.bit_rate = kbps * 1000
        c.time_base = Fraction(1, RATE)
        # lowdelay: 2.5 ms look-ahead instead of 6.5 ms; it suits speech and music alike at these bitrates.
        c.options = {"application": "lowdelay", "frame_duration": "10"} if name == "libopus" else {"strict": "-2"}
        c.open()
        self.ctx, self.kbps = c, kbps
        self.extradata = bytes(c.extradata or b"")
        self._pts = 0

    def encode(self, pcm):
        """10 ms of 48 kHz mono int16 in; Opus packets out (normally exactly one)."""
        av = self._av
        if self.ctx.format.name == "s16":
            frame = av.AudioFrame.from_ndarray(pcm.reshape(1, -1), format="s16", layout="mono")
        else:
            frame = av.AudioFrame.from_ndarray((pcm.astype(np.float32) / 32768).reshape(1, -1), format="fltp",
                                               layout="mono")
        frame.sample_rate = RATE
        frame.pts = self._pts
        frame.time_base = Fraction(1, RATE)
        self._pts += len(pcm)
        return [bytes(p) for p in self.ctx.encode(frame)]


class OpusDecoder:
    def __init__(self, extradata=b""):
        import av
        self._av = av
        c, _ = _codec(av, "r")
        c.sample_rate = RATE
        c.layout = "mono"
        if extradata:
            c.extradata = extradata
        self.ctx = c
        self._resampler = None
        self.errors = 0

    def decode(self, data):
        """One Opus packet in; 48 kHz mono int16 out, or None."""
        av = self._av
        try:
            frames = self.ctx.decode(av.Packet(data))
        except av.error.FFmpegError:
            self.errors += 1
            return None
        out = []
        for f in frames:
            if f.format.name != "s16" or f.layout.name != "mono" or f.sample_rate != RATE:
                if self._resampler is None:
                    self._resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
                out += [r.to_ndarray().reshape(-1) for r in self._resampler.resample(f)]
            else:
                out.append(f.to_ndarray().reshape(-1))
        return np.concatenate(out) if out else None


# ---------------------------------------------------------------- playback (receiver)

def _stretch(pcm, n):
    """Resample to exactly n samples (a tiny change of speed, inaudible at a few percent)."""
    x = np.linspace(0, len(pcm) - 1, n)
    return np.interp(x, np.arange(len(pcm)), pcm.astype(np.float64)).astype(np.int16)


class Playout:
    """The jitter buffer between the network and the sound device.

    push() adds decoded sound as it arrives; pull(n) is called by the sound device for the next n samples. What
    matters is the lowest the buffer gets, when sound arrives late: that low point should keep a small margin
    ("target") above empty, and no more, because everything above it is delay. So once a second it notes the low
    point of that second. A low point under the margin adds delay at once (it plays up to 2% slower until the margin
    is back); when the low points of the last 8 seconds all stayed above it, the extra comes out again (up to 5%
    faster for a moment). After a stall that ended in a burst (over 100 ms too much for 2 s), the extra is skipped
    in one go. The margin starts at the speed mode's floor, grows by 10 ms each time sound runs out and
    shrinks again by 5 ms after every 20 s without trouble. This also absorbs the two computers' sound clocks
    running at slightly different speeds.
    """

    MAX_MS, TOP_MS, HISTORY = 500, 300, 8

    def __init__(self, rate=RATE, floor_ms=25):
        self.rate = rate
        self._lock = threading.Lock()
        self.underruns = 0
        self.floor = self.target = self._ms(floor_ms)
        self.reset()

    def _ms(self, ms):
        return int(self.rate * ms / 1000)

    @property
    def level_ms(self):
        return self._level * 1000 / self.rate

    @property
    def target_ms(self):
        return self.target * 1000 / self.rate

    def set_floor(self, ms):
        with self._lock:
            self.floor = self.target = self._ms(ms)

    def reset(self, now=None):
        with self._lock:
            self._chunks, self._level = deque(), 0
            self._priming, self._adjust, self._fade_in = True, 0, False
            now = time.perf_counter() if now is None else now
            self._win_min, self._win_start, self._calm_since = None, now, now
            self._started = now
            self._lows = deque(maxlen=self.HISTORY)

    def push(self, pcm):
        with self._lock:
            self._chunks.append(pcm)
            self._level += len(pcm)
            if self._level > self._ms(self.MAX_MS):  # a long stall, then everything at once: skip ahead
                self._take(self._level - self.target)

    def _take(self, n):
        parts, need = [], n
        while need > 0 and self._chunks:
            c = self._chunks[0]
            if len(c) <= need:
                parts.append(c)
                self._chunks.popleft()
                need -= len(c)
            else:
                parts.append(c[:need])
                self._chunks[0] = c[need:]
                need = 0
        self._level -= n - need
        return np.concatenate(parts) if parts else np.zeros(0, np.int16)

    def pull(self, n, now=None):
        now = time.perf_counter() if now is None else now
        with self._lock:
            if self._priming:
                if self._level < self.target + n:
                    return np.zeros(n, np.int16)
                self._priming = False
                self._win_min, self._win_start = None, now
                out = self._take(n).astype(np.float64)
                k = min(48, n)
                out[:k] *= np.linspace(0, 1, k)  # fade in: no click when sound starts again
                return out.astype(np.int16)
            if self._level < n:  # ran dry: play what's left, fade it out, and wait for a bigger margin
                out = np.zeros(n, np.int16)
                got = self._take(self._level).astype(np.float64)
                if len(got):
                    k = min(48, len(got))
                    got[-k:] *= np.linspace(1, 0, k)
                    out[:len(got)] = got.astype(np.int16)
                self._priming, self._adjust = True, 0
                self._lows.clear()
                self.underruns += 1
                if now - self._started > 2:  # not for the hiccups while a stream starts up
                    self.target = min(self.target + self._ms(10), self._ms(self.TOP_MS))
                self._calm_since = now
                return out
            k = 0
            if self._adjust > 0:
                k = min(self._adjust, n // 20, self._level - n)
            elif self._adjust < 0:
                k = -min(-self._adjust, max(1, n // 50))
            out = self._take(n + k)
            if k:
                out = _stretch(out, n)
                self._adjust -= k
            if self._fade_in:
                out = out.astype(np.float64)
                out[:48] *= np.linspace(0, 1, 48)
                out = out.astype(np.int16)
                self._fade_in = False
            low = self._level
            self._win_min = low if self._win_min is None else min(self._win_min, low)
            if now - self._win_start >= 1.0:
                if self._adjust == 0:
                    self._lows.append(self._win_min)
                    slack = self._ms(5)
                    recent = min(list(self._lows)[-2:])
                    if self._win_min < self.target - slack:
                        self._adjust = self._win_min - self.target  # negative: play slower, add delay
                    elif len(self._lows) == self.HISTORY and min(self._lows) > self.target + slack:
                        self._adjust = min(self._lows) - self.target  # positive: play faster, remove delay
                    elif len(self._lows) >= 2 and recent > self.target + self._ms(100):
                        # Far too much, for 2 s in a row: a stall that ended in a burst. Skip it in one go.
                        skip = recent - self.target
                        self._take(skip)
                        out = out.astype(np.float64)
                        out[-48:] *= np.linspace(1, 0, 48)  # fade out; the next pull fades in again
                        out = out.astype(np.int16)
                        self._fade_in = True
                        self._lows = deque((v - skip for v in self._lows), maxlen=self.HISTORY)
                    if self._adjust:  # the remembered low points move by what is added or taken away
                        self._lows = deque((v - self._adjust for v in self._lows), maxlen=self.HISTORY)
                self._win_min, self._win_start = None, now
            if self.target > self.floor and now - self._calm_since > 20:
                self.target = max(self.floor, self.target - self._ms(5))
                self._calm_since = now
            return out


class AudioOutput:
    """Plays the sender's sound into the virtual cable. The sound device asks for sound from its own thread every
    ~10 ms, and gets silence while no sender is connected. sink= replaces the device (tests): a callable that gets
    each 10 ms of sound, called at real-time pace."""

    def __init__(self, device=None, sink=None):
        self.hint, self._sink = device, sink
        self.playout = Playout()
        self.device = self.microphone = None
        self._stream = None
        self._beat = 0.0
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._sink is not None:
            self.device = self.microphone = getattr(self._sink, "device", "Test Microphone")
            self._thread = threading.Thread(target=self._feed_sink, daemon=True, name="sound-out")
        else:
            self.device = find_cable(self.hint)
            self.microphone = cable_microphone(self.device) or f"the recording side of {self.device}"
            self._stream, _ = _open("out", self.device, self._callback, 0)
            self._beat = time.perf_counter()
            self._thread = threading.Thread(target=self._watch, daemon=True, name="sound-watch")
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(3)
        if self._stream is not None:
            try:
                self._stream.close()
            except Exception:
                pass

    def _callback(self, outdata, frames, t, status):
        self._beat = time.perf_counter()
        try:
            outdata[:] = self.playout.pull(frames).reshape(-1, 1)
        except Exception:
            outdata.fill(0)

    def _feed_sink(self):
        next_at = time.perf_counter()
        while not self._stop.is_set():
            self._sink(self.playout.pull(FRAME))
            next_at += FRAME / RATE
            wait = next_at - time.perf_counter()
            if wait > 0:
                time.sleep(wait)
            elif wait < -0.2:
                next_at = time.perf_counter()

    def _watch(self):
        """Reopen the device when it stops asking for sound (unplugged, or Remote Desktop changed the session's
        sound devices)."""
        warned = False
        while not self._stop.wait(1):
            if time.perf_counter() - self._beat < 2:
                continue
            if not warned:
                log(f"The virtual microphone stopped; reopening \"{self.device}\"...")
                warned = True
            try:
                self._stream.close()
            except Exception:
                pass
            refresh()
            try:
                self._stream, _ = _open("out", self.device, self._callback, 0)
                self._beat = time.perf_counter()
                log("The virtual microphone is back.")
                warned = False
            except Exception:
                self._stop.wait(4)
