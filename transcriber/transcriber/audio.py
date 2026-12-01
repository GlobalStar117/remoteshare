"""Decode any audio/video file to 16 kHz mono float32 with ffmpeg."""
from __future__ import annotations

import glob
import os
import shutil
import subprocess

import numpy as np

SR = 16000


def find_ffmpeg() -> str | None:
    p = shutil.which("ffmpeg")
    if p:
        return p
    base = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Packages")
    hits = glob.glob(os.path.join(base, "Gyan.FFmpeg*", "**", "ffmpeg.exe"), recursive=True)
    return max(hits, key=os.path.getmtime) if hits else None


def load(path: str) -> np.ndarray:
    ff = find_ffmpeg()
    if not ff:
        raise RuntimeError("ffmpeg not found. Install it (winget install Gyan.FFmpeg) and try again.")
    p = subprocess.run([ff, "-v", "error", "-nostdin", "-i", path, "-vn", "-ac", "1", "-ar", str(SR),
                        "-f", "f32le", "pipe:1"], capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(f"could not decode {path}: {p.stderr.decode(errors='replace')[:400]}")
    x = np.frombuffer(p.stdout, dtype=np.float32).copy()
    if not len(x):
        raise RuntimeError(f"{path} has no audio track")
    return x
