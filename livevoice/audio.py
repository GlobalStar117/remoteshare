"""Audio plumbing: device discovery, jitter buffer, noise gate, file decoding."""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import threading
from collections import deque

import numpy as np
import sounddevice as sd
import soxr

SR = 16000
PREFERRED_APIS = ("Windows WASAPI", "Core Audio", "ALSA", "PulseAudio", "Windows DirectSound", "MME")


# ============================================================================ devices


def _api_name(idx: int) -> str:
    return sd.query_hostapis(idx)["name"]


_open_lock = threading.Lock()
_open_streams = 0


def stream_opened():
    global _open_streams
    with _open_lock:
        _open_streams += 1


def stream_closed():
    global _open_streams
    with _open_lock:
        _open_streams = max(0, _open_streams - 1)


def rescan() -> bool:
    """Re-read the device list (PortAudio caches it). Only possible while no stream is open:
    re-initialising PortAudio would kill running streams."""
    with _open_lock:
        if _open_streams:
            return False
        sd._terminate()
        sd._initialize()
        return True


def list_devices(all_apis: bool = False, fresh: bool = False) -> dict:
    """Devices grouped as inputs/outputs. Ids are "<host api>::<name>" so they survive re-plugging
    (PortAudio indices shift). By default only the best host API per platform is shown
    (WASAPI on Windows: lowest shared-mode latency)."""
    if fresh:
        rescan()
    devs = sd.query_devices()
    apis = [a["name"] for a in sd.query_hostapis()]
    best = next((a for a in PREFERRED_APIS if a in apis), apis[0] if apis else "")
    out = {"inputs": [], "outputs": [], "api": best}
    seen: dict[str, int] = {}
    for i, d in enumerate(devs):
        api = _api_name(d["hostapi"])
        if not all_apis and api != best:
            continue
        if api == "Windows WDM-KS":  # kernel streaming: exclusive + fragile
            continue
        kind = "i" if d["max_input_channels"] > 0 else "o"
        key = f"{kind}:{api}::{d['name']}"
        seen[key] = seen.get(key, 0) + 1
        name = d["name"] if seen[key] == 1 else f"{d['name']} #{seen[key]}"  # e.g. two HDMI outputs
        base = {"id": f"{api}::{name}", "name": name, "api": api, "index": i,
                "sr": int(d["default_samplerate"])}
        if d["max_input_channels"] > 0:
            out["inputs"].append({**base, "channels": d["max_input_channels"],
                                  "virtual": _is_virtual(d["name"])})
        if d["max_output_channels"] > 0:
            out["outputs"].append({**base, "channels": d["max_output_channels"],
                                   "virtual": _is_virtual(d["name"])})
    try:
        ha = next(a for a in sd.query_hostapis() if a["name"] == best)
        di, do = ha.get("default_input_device", -1), ha.get("default_output_device", -1)
    except StopIteration:
        di = do = -1
    for d in out["inputs"]:
        d["default"] = d["index"] == di
    for d in out["outputs"]:
        d["default"] = d["index"] == do
    return out


def _is_virtual(name: str) -> bool:
    n = name.lower()
    return any(k in n for k in ("cable", "vb-audio", "voicemeeter", "virtual", "blackhole", "loopback"))


def resolve(dev_id: str | None, kind: str) -> dict | None:
    """Device id -> current device dict (None for "off"/missing)."""
    if not dev_id:
        return None
    devs = list_devices(all_apis=True, fresh=True)["inputs" if kind == "input" else "outputs"]
    hit = next((d for d in devs if d["id"] == dev_id), None)
    if hit is None:  # same name on another host API (e.g. settings moved between machines)
        name = dev_id.split("::", 1)[-1]
        hit = next((d for d in devs if d["name"] == name), None)
    return hit


def default_devices() -> tuple[str | None, str | None]:
    """Sensible first-run routing: default mic in, VB-CABLE (virtual mic) out if installed."""
    d = list_devices(fresh=True)
    inp = next((x["id"] for x in d["inputs"] if x["default"] and not x["virtual"]), None) or \
        next((x["id"] for x in d["inputs"] if not x["virtual"]), None)
    cable = next((x["id"] for x in d["outputs"] if "cable input" in x["name"].lower()), None)
    out = cable or next((x["id"] for x in d["outputs"] if x["default"]), None)
    return inp, out


# ============================================================================ buffers


class Fifo:
    """Thread-safe float32 FIFO (mono)."""

    def __init__(self):
        self._q: deque[np.ndarray] = deque()
        self._n = 0
        self._lock = threading.Lock()

    def __len__(self):
        return self._n

    def write(self, x: np.ndarray):
        if len(x):
            with self._lock:
                self._q.append(x)
                self._n += len(x)

    def read(self, k: int) -> np.ndarray:
        with self._lock:
            parts, need = [], k
            while need > 0 and self._q:
                a = self._q[0]
                if len(a) <= need:
                    parts.append(self._q.popleft())
                    need -= len(a)
                else:
                    parts.append(a[:need])
                    self._q[0] = a[need:]
                    need = 0
            got = k - need
            self._n -= got
        return np.concatenate(parts) if parts else np.zeros(0, np.float32)

    def skip(self, k: int) -> int:
        return len(self.read(k))

    def clear(self):
        with self._lock:
            self._q.clear()
            self._n = 0


class Sink:
    """One output device fed from the conversion thread.

    Jitter buffer: playback starts once `target` samples are queued, and re-primes after an
    underrun. Clock drift between the input and output devices slowly fills the buffer; the
    excess is trimmed during quiet moments, so latency never creeps up."""

    MAX_EXTRA_MS = 120.0  # adaptive growth limit on top of the configured buffer
    CALM_S = 15.0  # no dropout for this long -> shrink the adaptive part again

    def __init__(self, device: dict, buffer_ms: float, gain: float = 1.0, block_ms: float = 10.0):
        self.dev = device
        self.sr = device["sr"]
        self.channels = min(2, device["channels"])
        self.fifo = Fifo()
        self.rs = soxr.ResampleStream(SR, self.sr, 1, dtype="float32", quality="HQ") if self.sr != SR else None
        self.gain = gain
        self.base = int(self.sr * buffer_ms / 1000)
        self.extra = 0  # adaptive part: grows on dropouts, decays when calm
        self.block = max(32, int(self.sr * block_ms / 1000))
        self.primed = False
        self.underruns = 0
        self.trimmed = 0
        self._calm = 0
        self._min_level = None
        self._min_window = 0
        self.stream: sd.OutputStream | None = None

    @property
    def target(self) -> int:
        return self.base + self.extra

    def target_ms(self) -> float:
        return self.target * 1000.0 / self.sr

    def set_buffer(self, buffer_ms: float):
        self.base = int(self.sr * buffer_ms / 1000)
        self.extra = 0

    def level_ms(self) -> float:
        return len(self.fifo) * 1000.0 / self.sr

    def write16k(self, y16: np.ndarray):
        y = self.rs.resample_chunk(y16) if self.rs is not None else y16
        self.fifo.write(np.ascontiguousarray(y, dtype=np.float32))

    def _callback(self, outdata, frames, time_info, status):
        if not self.primed:
            if len(self.fifo) >= self.target + frames:
                self.primed = True
            else:
                outdata.fill(0)
                return
        y = self.fifo.read(frames)
        if len(y) < frames:
            self.underruns += 1
            self.primed = False
            # adaptive jitter buffer: each dropout buys 10 ms more cushion (up to MAX_EXTRA_MS)
            self.extra = min(int(self.MAX_EXTRA_MS * self.sr / 1000), self.extra + self.sr // 100)
            self._calm = 0
            if len(y):  # fade the partial block out instead of clicking
                y = y * np.linspace(1, 0, len(y), dtype=np.float32)
            y = np.concatenate([y, np.zeros(frames - len(y), np.float32)])
        else:
            self._calm += frames
            if self._calm >= self.CALM_S * self.sr and self.extra > 0:
                self.extra = max(0, self.extra - self.sr // 200)  # give back 5 ms
                self._calm = 0
        # drift control: track the buffer's low-water mark over ~2 s
        lvl = len(self.fifo)
        self._min_level = lvl if self._min_level is None else min(self._min_level, lvl)
        self._min_window += frames
        if self._min_window >= 2 * self.sr:
            excess = self._min_level - self.target - int(0.02 * self.sr)
            quiet = float(np.max(np.abs(y))) < 0.003
            if excess > 0 and (quiet or excess > 0.15 * self.sr):
                self.trimmed += self.fifo.skip(excess)
            self._min_level, self._min_window = None, 0
        y = y * self.gain
        outdata[:] = y[:, None] if self.channels == 1 else np.repeat(y[:, None], self.channels, axis=1)

    def open(self):
        extra = sd.WasapiSettings(exclusive=False) if self.dev["api"] == "Windows WASAPI" else None
        stream_opened()
        try:
            self.stream = sd.OutputStream(device=self.dev["index"], samplerate=self.sr, channels=self.channels,
                                          dtype="float32", blocksize=self.block, latency="low",
                                          callback=self._callback, extra_settings=extra)
            self.stream.start()
        except Exception:
            self.stream = None
            stream_closed()
            raise

    @property
    def device_latency_ms(self) -> float:
        return (self.stream.latency * 1000.0) if self.stream is not None else 0.0

    def close(self):
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
            stream_closed()


class Source:
    """Input device -> 16 kHz mono blocks (the callback only queues; resampling is off-thread)."""

    def __init__(self, device: dict, on_data, block_ms: float = 10.0):
        self.dev = device
        self.sr = device["sr"]
        self.channels = min(2, device["channels"])
        self.block = max(32, int(self.sr * block_ms / 1000))
        self.rs = soxr.ResampleStream(self.sr, SR, 1, dtype="float32", quality="HQ") if self.sr != SR else None
        self.on_data = on_data
        self.overflows = 0
        self.stream: sd.InputStream | None = None

    def _callback(self, indata, frames, time_info, status):
        if status.input_overflow:
            self.overflows += 1
        x = indata[:, 0] if self.channels == 1 else indata.mean(axis=1)
        self.on_data(np.array(x, dtype=np.float32))

    def to16k(self, x: np.ndarray) -> np.ndarray:
        return self.rs.resample_chunk(x) if self.rs is not None else x

    def open(self):
        extra = sd.WasapiSettings(exclusive=False) if self.dev["api"] == "Windows WASAPI" else None
        stream_opened()
        try:
            self.stream = sd.InputStream(device=self.dev["index"], samplerate=self.sr, channels=self.channels,
                                         dtype="float32", blocksize=self.block, latency="low",
                                         callback=self._callback, extra_settings=extra)
            self.stream.start()
        except Exception:
            self.stream = None
            stream_closed()
            raise

    @property
    def device_latency_ms(self) -> float:
        return (self.stream.latency * 1000.0) if self.stream is not None else 0.0

    def close(self):
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
            stream_closed()


# ============================================================================ processing


class Gate:
    """Noise gate on 10 ms frames with hold + smooth ramps (no clicks). threshold <= -90 dB = off."""

    def __init__(self, threshold_db: float = -50.0, hold_s: float = 0.25, attack_s: float = 0.005,
                 release_s: float = 0.08):
        self.threshold_db = threshold_db
        self.hold_s, self.attack_s, self.release_s = hold_s, attack_s, release_s
        self.env = 0.0
        self.hold_left = 0.0
        self.is_open = False
        self._rem = np.zeros(0, np.float32)

    def process(self, x: np.ndarray) -> np.ndarray:
        if self.threshold_db <= -90:
            self.is_open = True
            return x
        out = np.empty_like(x)
        f = 160
        for i in range(0, len(x), f):
            fr = x[i:i + f]
            rms = float(np.sqrt(np.mean(fr * fr) + 1e-12))
            db = 20 * np.log10(rms)
            if db > self.threshold_db:
                self.hold_left = self.hold_s
            else:
                self.hold_left = max(0.0, self.hold_left - len(fr) / SR)
            target = 1.0 if self.hold_left > 0 else 0.0
            rate = len(fr) / SR / (self.attack_s if target > self.env else self.release_s)
            new = min(target, self.env + rate) if target > self.env else max(target, self.env - rate)
            out[i:i + f] = fr * np.linspace(self.env, new, len(fr), dtype=np.float32)
            self.env = new
        self.is_open = self.env > 0.5
        return out


def db(x: np.ndarray) -> float:
    if not len(x):
        return -120.0
    return float(20 * np.log10(np.sqrt(np.mean(np.square(x, dtype=np.float64))) + 1e-9))


def peak_db(x: np.ndarray) -> float:
    if not len(x):
        return -120.0
    return float(20 * np.log10(float(np.max(np.abs(x))) + 1e-9))


# ============================================================================ files


def load_audio(src, sr: int = SR) -> np.ndarray:
    """Decode a file path or bytes to mono float32 at `sr`. soundfile handles WAV/FLAC/OGG/MP3;
    anything else (M4A, MP4, WebM...) goes through ffmpeg when it is installed."""
    import soundfile as sf

    data = src if isinstance(src, (bytes, bytearray)) else None
    try:
        x, in_sr = sf.read(io.BytesIO(data) if data is not None else src, dtype="float32", always_2d=True)
        x = x.mean(axis=1)
    except Exception:
        ff = shutil.which("ffmpeg") or _winget_ffmpeg()
        if not ff:
            raise ValueError("unsupported audio format (install ffmpeg for M4A/MP4/WebM)")
        cmd = [ff, "-v", "error", "-i", "pipe:0" if data is not None else str(src), "-ac", "1", "-ar", str(sr),
               "-f", "f32le", "pipe:1"]
        p = subprocess.run(cmd, input=data, capture_output=True, timeout=600)
        if p.returncode != 0:
            raise ValueError("could not decode audio: " + p.stderr.decode(errors="replace")[:300])
        return np.frombuffer(p.stdout, dtype=np.float32).copy()
    if in_sr != sr:
        x = soxr.resample(x, in_sr, sr, quality="HQ")
    return np.ascontiguousarray(x, dtype=np.float32)


def _winget_ffmpeg() -> str | None:
    base = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Packages")
    if not os.path.isdir(base):
        return None
    for d in os.listdir(base):
        if d.lower().startswith("gyan.ffmpeg"):
            for root, _dirs, files in os.walk(os.path.join(base, d)):
                if "ffmpeg.exe" in files:
                    return os.path.join(root, "ffmpeg.exe")
    return None


def wav_bytes(x: np.ndarray, sr: int = SR) -> bytes:
    import soundfile as sf

    buf = io.BytesIO()
    sf.write(buf, np.clip(x, -1, 1), sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()
