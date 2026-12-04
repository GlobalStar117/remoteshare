"""Whisper (faster-whisper / CTranslate2) speech recognition tuned for live captions.

* partials: greedy decoding of the open utterance - cheap, refreshed several times a second
* finals:   beam search + temperature fallback, previous captions as context prompt
* hallucination guard: drops Whisper's classic phantom lines ("Thanks for watching!")
  when the audio doesn't support them
"""
from __future__ import annotations

import logging
import os
import re
import sys
import time
from dataclasses import dataclass

import numpy as np

SR = 16000
log = logging.getLogger("livecaption.asr")


def _add_cuda_dll_dirs():
    """Make pip-installed NVIDIA runtime DLLs (cuBLAS / cuDNN) visible on Windows."""
    if sys.platform != "win32":
        return
    import importlib.util

    for pkg in ("nvidia.cublas", "nvidia.cudnn", "nvidia.cuda_runtime", "nvidia.cuda_nvrtc"):
        try:
            spec = importlib.util.find_spec(pkg)
        except (ImportError, ValueError):
            continue
        for loc in (spec.submodule_search_locations or []) if spec else []:
            b = os.path.join(loc, "bin")
            if os.path.isdir(b):
                os.add_dll_directory(b)
                os.environ["PATH"] = b + os.pathsep + os.environ.get("PATH", "")


_add_cuda_dll_dirs()

from faster_whisper import WhisperModel  # noqa: E402  (after DLL setup)

# Lines Whisper famously invents on silence / music / noise.
_PHANTOMS = {
    "thank you", "thank you.", "thanks for watching", "thanks for watching!", "thank you for watching",
    "thank you for watching.", "thank you so much for watching", "please subscribe", "subscribe",
    "like and subscribe", "bye", "bye.", "bye bye", "you", "so", "okay", "oh", "uh", "um", "hmm",
    "subtitles by the amara.org community", "transcription by castingwords", "...", ".", "",
    "продолжение следует...", "ご視聴ありがとうございました", "字幕由amara.org社区提供", "sous-titres réalisés par la communauté d'amara.org",
}
_norm_re = re.compile(r"[\s\.\!\?,…]+$")


@dataclass
class Result:
    text: str
    language: str
    language_prob: float
    avg_logprob: float
    no_speech_prob: float
    seconds: float  # compute time


class Transcriber:
    def __init__(self, model: str = "large-v3-turbo", device: str = "auto", compute_type: str = "auto", cpu_threads: int = 4):
        import ctranslate2

        if device == "auto":
            device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
        self.model_name = model
        self.device, self.compute_type = device, compute_type
        try:
            self._load(model, device, compute_type, cpu_threads)
        except Exception as e:
            if device != "cuda":
                raise
            log.warning("GPU init failed (%s) - falling back to CPU", e)
            if model.startswith("large") and model != "large-v3-turbo":
                model = "large-v3-turbo"
            self._load(model, "cpu", "auto", cpu_threads)

    def _load(self, model, device, compute_type, cpu_threads):
        if compute_type == "auto":
            compute_type = "float16" if device == "cuda" else "int8"
        t = time.perf_counter()
        self.model = WhisperModel(model, device=device, compute_type=compute_type, cpu_threads=cpu_threads)
        # warm-up: loads cuBLAS/cuDNN kernels so the first real caption isn't slow (and fails fast if DLLs are missing)
        list(self.model.transcribe(np.zeros(SR, np.float32), language="en", beam_size=1, without_timestamps=True)[0])
        self.device, self.compute_type, self.model_name = device, compute_type, model
        log.info("Whisper %s on %s/%s ready in %.1fs", model, device, compute_type, time.perf_counter() - t)

    def transcribe(self, audio: np.ndarray, *, final: bool, language: str | None, prompt: str | None) -> Result:
        t = time.perf_counter()
        segments, info = self.model.transcribe(
            audio,
            language=language,
            task="transcribe",
            beam_size=5 if final else 1,
            best_of=1,
            temperature=(0.0, 0.2, 0.4, 0.6) if final else 0.0,
            compression_ratio_threshold=2.4,
            log_prob_threshold=-1.0,
            no_speech_threshold=0.6,
            condition_on_previous_text=False,
            initial_prompt=prompt or None,
            without_timestamps=True,
            vad_filter=False,
            suppress_blank=True,
        )
        segs = list(segments)
        text = "".join(s.text for s in segs).strip()
        avg = float(np.mean([s.avg_logprob for s in segs])) if segs else -9.0
        nsp = float(max((s.no_speech_prob for s in segs), default=1.0))
        return Result(text, info.language, float(info.language_probability), avg, nsp, time.perf_counter() - t)


def is_phantom(r: Result, duration: float, prompt: str | None = None) -> bool:
    """True when the text is very likely a hallucination rather than real speech."""
    t = r.text.strip()
    if not t or not re.search(r"\w", t):
        return True
    key = _norm_re.sub("", t.lower())
    if key in _PHANTOMS or t.lower() in _PHANTOMS:
        # legit "thank you" exists - keep it only when the model is confident and audio is speech
        if r.no_speech_prob > 0.2 or r.avg_logprob < -0.45 or duration < 0.6:
            return True
    if r.no_speech_prob > 0.75 and r.avg_logprob < -0.6:
        return True
    # repetition loops ("the the the the ...")
    words = t.split()
    if len(words) >= 8 and len(set(w.lower() for w in words)) / len(words) < 0.25:
        return True
    # echoing the context prompt back on unclear audio
    if prompt and len(t) > 12 and t in prompt and r.avg_logprob < -0.5:
        return True
    return False
