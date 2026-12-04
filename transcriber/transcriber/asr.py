"""Speech recognition: faster-whisper (CTranslate2) with word timestamps, on the GPU when there is one."""
from __future__ import annotations

import importlib.util
import os
import sys
from dataclasses import dataclass, field


def _cuda_dlls():
    """Make the pip-installed NVIDIA runtime DLLs (cuBLAS) visible on Windows."""
    if sys.platform != "win32":
        return
    for pkg in ("nvidia.cublas", "nvidia.cudnn", "nvidia.cuda_runtime"):
        try:
            spec = importlib.util.find_spec(pkg)
        except (ImportError, ValueError):
            continue
        for loc in (spec.submodule_search_locations or []) if spec else []:
            b = os.path.join(loc, "bin")
            if os.path.isdir(b):
                os.add_dll_directory(b)
                os.environ["PATH"] = b + os.pathsep + os.environ.get("PATH", "")


_cuda_dlls()


@dataclass
class Word:
    start: float
    end: float
    text: str  # includes its leading space, as Whisper emits it
    prob: float = 1.0
    speaker: int = -1


@dataclass
class Transcript:
    language: str
    language_prob: float
    duration: float
    words: list[Word] = field(default_factory=list)


def transcribe(audio, model: str = "large-v3-turbo", language: str | None = None, device: str = "auto",
               progress=None) -> Transcript:
    import ctranslate2
    from faster_whisper import WhisperModel

    if device == "auto":
        device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
    compute = "float16" if device == "cuda" else "int8"
    m = WhisperModel(model, device=device, compute_type=compute)
    segments, info = m.transcribe(
        audio, language=language, beam_size=5, vad_filter=True, word_timestamps=True,
        condition_on_previous_text=False,  # avoids Whisper's repetition loops on long recordings
    )
    t = Transcript(info.language, info.language_probability, info.duration)
    for seg in segments:
        for w in seg.words or []:
            if w.word.strip():
                t.words.append(Word(w.start, w.end, w.word, w.probability))
        if progress:
            progress(seg.end, info.duration)
    return t
