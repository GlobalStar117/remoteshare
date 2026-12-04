"""Streaming Silero VAD + utterance segmentation.

The Segmenter turns a continuous 16 kHz stream into *utterances*:
  - speech starts when P(speech) >= threshold (with ~300 ms pre-roll so first syllables survive)
  - speech ends after ``silence_ms`` below (threshold - 0.15)  (hysteresis, no flapping)
  - very long monologues are split at the quietest point so latency stays bounded

While an utterance is still open, ``snapshot()`` exposes the audio so far for
low-latency *partial* transcription; when it closes, ``on_final`` gets the clip.
"""
from __future__ import annotations

import os
import threading
from collections import deque
from dataclasses import dataclass
from typing import Callable

import numpy as np

SR = 16000
WIN = 512  # 32 ms @ 16 kHz - what Silero expects
CTX = 64


def default_vad_path() -> str:
    import faster_whisper

    assets = os.path.join(os.path.dirname(faster_whisper.__file__), "assets")
    for name in sorted(os.listdir(assets), reverse=True):
        if name.startswith("silero") and name.endswith(".onnx"):
            return os.path.join(assets, name)
    raise FileNotFoundError("Silero VAD model not found in faster_whisper/assets")


class StreamingVAD:
    """Silero VAD (v6, LSTM state carried across 32 ms windows)."""

    def __init__(self, path: str | None = None):
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        opts.log_severity_level = 4
        self._sess = ort.InferenceSession(path or default_vad_path(), providers=["CPUExecutionProvider"], sess_options=opts)
        self.reset()

    def reset(self):
        self._h = np.zeros((1, 1, 128), np.float32)
        self._c = np.zeros((1, 1, 128), np.float32)
        self._ctx = np.zeros(CTX, np.float32)

    def __call__(self, frame: np.ndarray) -> float:
        x = np.concatenate([self._ctx, frame])[None, :]
        p, self._h, self._c = self._sess.run(None, {"input": x, "h": self._h, "c": self._c})
        self._ctx = frame[-CTX:]
        return float(np.asarray(p).reshape(-1)[0])


@dataclass
class Utterance:
    utt_id: int
    audio: np.ndarray
    start: float  # seconds on the session clock
    end: float


class Segmenter:
    def __init__(
        self,
        vad: StreamingVAD,
        on_final: Callable[[Utterance], None],
        on_drop: Callable[[int], None] = lambda _id: None,
        threshold: float = 0.5,
        silence_ms: int = 500,
        min_speech_ms: int = 250,
        max_utt_s: float = 15.0,
        preroll_ms: int = 300,
        postroll_ms: int = 200,
    ):
        self.vad = vad
        self.on_final = on_final
        self.on_drop = on_drop
        self.threshold = threshold
        self.silence_frames = max(1, int(silence_ms * SR / 1000 / WIN))
        self.min_speech_frames = max(1, int(min_speech_ms * SR / 1000 / WIN))
        self.max_frames = int(max_utt_s * SR / WIN)
        self.preroll_frames = max(1, int(preroll_ms * SR / 1000 / WIN))
        self.postroll_frames = int(postroll_ms * SR / 1000 / WIN)

        self._lock = threading.Lock()
        self._pending = np.zeros(0, np.float32)
        self._pre: deque[np.ndarray] = deque(maxlen=self.preroll_frames)
        self._frames: list[np.ndarray] = []
        self._probs: list[float] = []
        self._active = False
        self._silence = 0
        self._speech = 0
        self._next_id = 1
        self.utt_id = 0
        self._start_pos = 0
        self.pos = 0  # samples consumed (session clock = pos / SR + clock_offset)
        self.clock_offset = 0.0

    # ---------------------------------------------------------------- public

    @property
    def in_speech(self) -> bool:
        return self._active

    def set_silence_ms(self, ms: int):
        self.silence_frames = max(1, int(ms * SR / 1000 / WIN))

    def trailing_silence_ms(self) -> float:
        return self._silence * WIN * 1000 / SR if self._active else 0.0

    def now(self) -> float:
        return self.pos / SR + self.clock_offset

    def feed(self, chunk: np.ndarray):
        buf = np.concatenate([self._pending, chunk]) if self._pending.size else chunk
        n = len(buf) // WIN
        for i in range(n):
            self._frame(buf[i * WIN : (i + 1) * WIN])
        self._pending = buf[n * WIN :].copy()

    def snapshot(self) -> tuple[int, np.ndarray] | None:
        """(utt_id, audio so far) of the open utterance, or None."""
        with self._lock:
            if not self._active:
                return None
            frames = list(self._frames)
            uid = self.utt_id
        return uid, np.concatenate(frames)

    def flush(self):
        """Close the open utterance now (e.g. the audio stream went quiet / stopped)."""
        if self._active:
            self._finalize(trailing_silence=self._silence)

    def reset(self, drop: bool = True):
        with self._lock:
            uid, was_active = self.utt_id, self._active
            self._active = False
            self._frames, self._probs = [], []
            self._pre.clear()
            self._pending = np.zeros(0, np.float32)
        self.vad.reset()
        if drop and was_active:
            self.on_drop(uid)

    # ---------------------------------------------------------------- internals

    def _frame(self, f: np.ndarray):
        p = self.vad(f)
        self.pos += WIN
        if not self._active:
            self._pre.append(f)
            if p >= self.threshold:
                with self._lock:
                    self._active = True
                    self.utt_id = self._next_id
                    self._next_id += 1
                    self._frames = list(self._pre)
                    self._probs = [0.0] * (len(self._frames) - 1) + [p]
                    self._start_pos = self.pos - len(self._frames) * WIN
                    self._pre.clear()
                self._silence, self._speech = 0, 1
            return

        with self._lock:
            self._frames.append(f)
            self._probs.append(p)
        if p >= self.threshold:
            self._speech += 1
        if p >= self.threshold - 0.15:
            self._silence = 0
        else:
            self._silence += 1

        if self._silence >= self.silence_frames:
            self._finalize(trailing_silence=self._silence)
        elif len(self._frames) >= self.max_frames:
            self._split_long()

    def _emit(self, uid: int, frames: list[np.ndarray], start_pos: int, speech_frames: int):
        if speech_frames < self.min_speech_frames or not frames:
            self.on_drop(uid)
            return
        audio = np.concatenate(frames)
        start = start_pos / SR + self.clock_offset
        self.on_final(Utterance(uid, audio, start, start + len(audio) / SR))

    def _finalize(self, trailing_silence: int):
        keep = len(self._frames) - max(0, trailing_silence - self.postroll_frames)
        with self._lock:
            frames, uid, start_pos = self._frames[:keep], self.utt_id, self._start_pos
            tail = self._frames[-self.preroll_frames :]
            self._active = False
            self._frames, self._probs = [], []
            self._pre.clear()
            self._pre.extend(tail)
        speech = self._speech
        self._silence = self._speech = 0
        self._emit(uid, frames, start_pos, speech)

    def _split_long(self):
        # cut at the least speech-like frame in the last 4 s (but leave >= 1 s in the tail)
        lo = max(1, len(self._probs) - int(4 * SR / WIN))
        hi = max(lo + 1, len(self._probs) - int(1 * SR / WIN))
        cut = lo + int(np.argmin(self._probs[lo:hi])) + 1
        with self._lock:
            head, tail = self._frames[:cut], self._frames[cut:]
            head_probs, tail_probs = self._probs[:cut], self._probs[cut:]
            uid, start_pos = self.utt_id, self._start_pos
            self.utt_id = self._next_id
            self._next_id += 1
            self._frames, self._probs = tail, tail_probs
            self._start_pos = start_pos + cut * WIN
        self._speech = sum(1 for q in tail_probs if q >= self.threshold)
        self._emit(uid, head, start_pos, sum(1 for q in head_probs if q >= self.threshold))
