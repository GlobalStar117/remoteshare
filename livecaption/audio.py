"""Audio sources -> 16 kHz mono float32 chunks.

Sources:
  * system audio  - WASAPI loopback of an output device (Windows, via PyAudioWPatch)
  * microphone    - any input device (via sounddevice; WASAPI devices on Windows)
  * file          - decode any audio/video file and stream it in real time (testing / replays)

Every capture calls ``on_audio(np.ndarray[float32])`` from its own thread with
16 kHz mono samples. Nothing heavy happens in the callback: downmix + resample only.
"""
from __future__ import annotations

import logging
import sys
import threading
import time
from typing import Callable

import numpy as np

SR = 16000
log = logging.getLogger("livecaption.audio")

OnAudio = Callable[[np.ndarray], None]


class Resampler:
    """Streaming high-quality resampler (libswresample via PyAV) to 16 kHz mono."""

    def __init__(self, rate: int):
        self.rate = int(rate)
        self._r = None
        if self.rate != SR:
            import av

            self._r = av.AudioResampler(format="flt", layout="mono", rate=SR)

    def __call__(self, mono: np.ndarray) -> np.ndarray:
        mono = np.ascontiguousarray(mono, dtype=np.float32)
        if self._r is None or mono.size == 0:
            return mono
        import av

        frame = av.AudioFrame.from_ndarray(mono[None, :], format="flt", layout="mono")
        frame.sample_rate = self.rate
        out = self._r.resample(frame)
        if not out:
            return np.zeros(0, np.float32)
        return np.concatenate([f.to_ndarray().reshape(-1) for f in out]).astype(np.float32, copy=False)


# --------------------------------------------------------------------------- listing


def _wasapi_hostapi() -> int | None:
    import sounddevice as sd

    for i, h in enumerate(sd.query_hostapis()):
        if "WASAPI" in h["name"]:
            return i
    return None


def list_sources() -> list[dict]:
    """All capturable sources: [{id, kind: system|mic, name, default}]."""
    sources: list[dict] = []

    if sys.platform == "win32":
        try:
            import pyaudiowpatch as pyaudio

            pa = pyaudio.PyAudio()
            try:
                try:
                    default_lb = pa.get_default_wasapi_loopback()["index"]
                except Exception:
                    default_lb = None
                for d in pa.get_loopback_device_info_generator():
                    sources.append(
                        {
                            "id": f"loopback:{d['index']}",
                            "kind": "system",
                            "name": d["name"].replace(" [Loopback]", ""),
                            "default": d["index"] == default_lb,
                        }
                    )
            finally:
                pa.terminate()
        except Exception as e:  # pragma: no cover - depends on host
            log.warning("system-audio capture unavailable: %s", e)

    try:
        import sounddevice as sd

        api = _wasapi_hostapi() if sys.platform == "win32" else None
        if api is None:
            api = sd.default.hostapi
        default_in = sd.query_hostapis(api)["default_input_device"]
        for i, d in enumerate(sd.query_devices()):
            if d["hostapi"] != api or d["max_input_channels"] <= 0 or "[Loopback]" in d["name"]:
                continue
            sources.append({"id": f"mic:{i}", "kind": "mic", "name": d["name"], "default": i == default_in})
    except Exception as e:  # pragma: no cover
        log.warning("microphone listing failed: %s", e)

    return sources


def resolve_source(spec: str, sources: list[dict] | None = None) -> str:
    """Turn 'system' / 'mic' / 'mic:3' / a file path into a concrete source id."""
    spec = (spec or "").strip()
    if spec.startswith(("loopback:", "mic:", "file:")):
        return spec
    sources = sources if sources is not None else list_sources()
    kind = {"system": "system", "loopback": "system", "speakers": "system", "mic": "mic", "microphone": "mic"}.get(spec.lower())
    if kind:
        pool = [s for s in sources if s["kind"] == kind]
        if not pool:
            raise RuntimeError(f"no {kind} audio device found")
        return next((s for s in pool if s["default"]), pool[0])["id"]
    # partial name match, e.g. --source "headset"
    for s in sources:
        if spec.lower() in s["name"].lower():
            return s["id"]
    import os

    if os.path.exists(spec):
        return "file:" + spec
    raise RuntimeError(f"unknown audio source: {spec!r}")


# --------------------------------------------------------------------------- captures


class MicCapture:
    def __init__(self, index: int, on_audio: OnAudio):
        import sounddevice as sd

        info = sd.query_devices(index)
        self.name = info["name"]
        self._on_audio = on_audio
        # Some USB mics advertise 2 channels but only open in mono (or the reverse), and a few
        # refuse WASAPI entirely - try every reasonable combination before giving up.
        attempts = [(index, c) for c in dict.fromkeys((max(1, min(2, int(info["max_input_channels"]))), 1))]
        stem = info["name"][:31]  # MME truncates names to 31 chars
        for api_name in ("Windows DirectSound", "MME"):
            for i, d in enumerate(sd.query_devices()):
                if i != index and d["max_input_channels"] > 0 and d["name"][:31] == stem and sd.query_hostapis(d["hostapi"])["name"] == api_name:
                    attempts.append((i, 1))
        last = None
        for dev, ch in attempts:
            try:
                rate = int(sd.query_devices(dev)["default_samplerate"])
                self._res = Resampler(rate)
                self._stream = sd.InputStream(device=dev, samplerate=rate, channels=ch, dtype="float32",
                                              blocksize=int(rate * 0.032), latency="low", callback=self._cb)
                self._stream.start()
                self._stream.stop()
                return
            except Exception as e:
                last = e
                log.info("mic %s (%d ch) failed: %s", dev, ch, str(e)[:80])
        raise RuntimeError(f"can't open microphone {self.name!r}: {last}")

    def _cb(self, indata, frames, t, status):
        try:
            self._on_audio(self._res(indata.mean(axis=1)))
        except Exception:  # never raise inside the audio thread
            log.exception("mic callback")

    def start(self):
        self._stream.start()

    def stop(self):
        try:
            self._stream.stop()
            self._stream.close()
        except Exception:
            pass


class LoopbackCapture:
    """Captures what the PC is playing (Windows WASAPI loopback)."""

    def __init__(self, index: int, on_audio: OnAudio):
        import pyaudiowpatch as pyaudio

        self._pa = pyaudio.PyAudio()
        info = self._pa.get_device_info_by_index(index)
        self.name = info["name"].replace(" [Loopback]", "")
        rate = int(info["defaultSampleRate"])
        self._ch = int(info["maxInputChannels"])
        self._res = Resampler(rate)
        self._on_audio = on_audio
        self._continue = pyaudio.paContinue
        self._stream = self._pa.open(
            format=pyaudio.paFloat32,
            channels=self._ch,
            rate=rate,
            input=True,
            input_device_index=index,
            frames_per_buffer=int(rate * 0.032),
            stream_callback=self._cb,
            start=False,
        )

    def _cb(self, data, n, time_info, status):
        try:
            a = np.frombuffer(data, np.float32)
            if self._ch > 1:
                a = a.reshape(-1, self._ch).mean(axis=1)
            self._on_audio(self._res(a))
        except Exception:
            log.exception("loopback callback")
        return (None, self._continue)

    def start(self):
        self._stream.start_stream()

    def stop(self):
        try:
            self._stream.stop_stream()
            self._stream.close()
        finally:
            self._pa.terminate()


def decode_file(path: str) -> np.ndarray:
    """Decode any audio/video file to 16 kHz mono float32."""
    import av

    out = []
    with av.open(path) as c:
        res = av.AudioResampler(format="flt", layout="mono", rate=SR)
        for frame in c.decode(c.streams.audio[0]):
            frame.pts = None
            out += [f.to_ndarray().reshape(-1) for f in res.resample(frame)]
        out += [f.to_ndarray().reshape(-1) for f in res.resample(None)]
    return np.concatenate(out).astype(np.float32) if out else np.zeros(0, np.float32)


class FileCapture:
    """Streams a media file at real-time speed (or faster with ``speed``)."""

    def __init__(self, path: str, on_audio: OnAudio, speed: float = 1.0, on_end: Callable[[], None] | None = None):
        import os

        self.name = os.path.basename(path)
        self._audio = decode_file(path)
        self._on_audio = on_audio
        self._speed = max(0.1, float(speed))
        self._on_end = on_end
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="file-capture", daemon=True)

    def _run(self):
        step = 512
        t0 = time.monotonic()
        pos = 0
        a = self._audio
        while pos < len(a) and not self._stop.is_set():
            self._on_audio(a[pos : pos + step])
            pos += step
            delay = t0 + pos / SR / self._speed - time.monotonic()
            if delay > 0:
                self._stop.wait(delay)
        if not self._stop.is_set():
            self._on_audio(np.zeros(SR, np.float32))  # trailing silence closes the last utterance
            if self._on_end:
                self._on_end()

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()


def open_capture(source_id: str, on_audio: OnAudio, **kw):
    kind, _, arg = source_id.partition(":")
    if kind == "loopback":
        return LoopbackCapture(int(arg), on_audio)
    if kind == "mic":
        return MicCapture(int(arg), on_audio)
    if kind == "file":
        return FileCapture(arg, on_audio, **kw)
    raise ValueError(f"bad source id {source_id!r}")
