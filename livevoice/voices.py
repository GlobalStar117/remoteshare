"""Voice library: target voices with their consent record.

voices/<id>/profile.json   name, owner, consent, sample quality
voices/<id>/reference.wav  the voice sample (16 kHz mono) - for recorded consent it also holds the
                           spoken consent statement, so the evidence stays with the voice
voices/<id>/embedding.npy  256-d speaker embedding (what the converter actually uses)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import uuid

import numpy as np

from audio import SR, wav_bytes

CONSENT_METHODS = {
    "recorded": "Voice owner recorded a spoken consent statement in LiveVoice",
    "written": "Operator confirmed the voice owner gave written or recorded permission",
    "self": "Operator's own voice",
    "synthetic": "Synthetic / licensed stock voice",
}

MIN_SPEECH_S = 5.0
RECOMMENDED_SPEECH_S = 15.0
MAX_REF_S = 60.0


def consent_statement(owner: str, purpose: str, date: str | None = None) -> str:
    date = date or time.strftime("%B %d, %Y")
    purpose = purpose.strip() or "the project described to me"
    return (f"My name is {owner.strip()}. Today is {date}. I agree that this recording of my voice may be "
            f"used to create a synthetic copy of my voice with LiveVoice, for {purpose}.")


READING_PASSAGE = (
    "When the sunlight strikes raindrops in the air, they act as a prism and form a rainbow. "
    "The rainbow is a division of white light into many beautiful colors. These take the shape of a "
    "long round arch, with its path high above, and its two ends apparently beyond the horizon. "
    "There is, according to legend, a boiling pot of gold at one end. People look, but no one ever "
    "finds it. When a man looks for something beyond his reach, his friends say he is looking for "
    "the pot of gold at the end of the rainbow."
)


def analyse(x: np.ndarray) -> dict:
    """Speech duration, noise floor and clipping of a voice sample, with plain-English warnings."""
    f = 400  # 25 ms
    n = len(x) // f
    if n == 0:
        return {"duration_s": 0.0, "speech_s": 0.0, "snr_db": 0.0, "clipped_pct": 0.0,
                "warnings": ["The sample is empty."], "ok": False}
    fr = x[:n * f].reshape(n, f)
    rms_db = 20 * np.log10(np.sqrt(np.mean(fr * fr, axis=1)) + 1e-9)
    loud = float(np.percentile(rms_db, 95))
    # noise floor = the quietest 3% of 25 ms frames (pauses between words); in continuous speech
    # with no pauses this overestimates the noise, so it only warns when the floor is clearly high
    floor = float(np.percentile(rms_db, 3))
    speech = rms_db > max(floor + 12, loud - 35)
    speech_s = float(speech.sum() * f / SR)
    snr = min(60.0, loud - floor)
    clipped = float(np.mean(np.abs(x) > 0.985) * 100)
    w = []
    if speech_s < MIN_SPEECH_S:
        w.append(f"Only {speech_s:.0f} s of speech - at least {MIN_SPEECH_S:.0f} s is needed "
                 f"({RECOMMENDED_SPEECH_S:.0f}+ s recommended).")
    elif speech_s < RECOMMENDED_SPEECH_S:
        w.append(f"{speech_s:.0f} s of speech works; {RECOMMENDED_SPEECH_S:.0f}+ s gives a closer match.")
    if snr < 30:
        w.append(f"Background noise is noticeable (speech only ~{snr:.0f} dB above the pauses). "
                 "A quiet room and a closer mic help.")
    if clipped > 0.1:
        w.append(f"{clipped:.1f}% of the sample is clipped (too loud). Lower the mic gain.")
    if loud < -40:
        w.append("The sample is very quiet. Move closer to the mic or raise its gain.")
    return {"duration_s": round(len(x) / SR, 2), "speech_s": round(speech_s, 1), "snr_db": round(snr, 1),
            "clipped_pct": round(clipped, 2), "warnings": w, "ok": speech_s >= MIN_SPEECH_S}


def prepare(x: np.ndarray) -> np.ndarray:
    """Trim leading/trailing silence, cap the length, normalise the level (peak -3 dBFS)."""
    x = np.asarray(x, dtype=np.float32)
    x = x - float(np.mean(x)) if len(x) else x
    f = 400
    n = len(x) // f
    if n > 4:
        rms_db = 20 * np.log10(np.sqrt(np.mean(x[:n * f].reshape(n, f) ** 2, axis=1)) + 1e-9)
        thr = max(float(np.percentile(rms_db, 10)) + 10, float(np.percentile(rms_db, 95)) - 40)
        idx = np.where(rms_db > thr)[0]
        if len(idx):
            a = max(0, (idx[0] - 8) * f)
            b = min(len(x), (idx[-1] + 9) * f)
            x = x[a:b]
    x = x[:int(MAX_REF_S * SR)]
    peak = float(np.max(np.abs(x))) if len(x) else 0.0
    if peak > 1e-4:
        x = x * (0.708 / peak)
    return x.astype(np.float32)


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32] or "voice"
    return f"{s}-{uuid.uuid4().hex[:6]}"


class VoiceLibrary:
    def __init__(self, root: str):
        self.root = root
        os.makedirs(root, exist_ok=True)
        self._lock = threading.Lock()
        self._emb_cache: dict[str, np.ndarray] = {}

    def _dir(self, vid: str) -> str:
        if not re.fullmatch(r"[a-z0-9-]{1,64}", vid or ""):
            raise KeyError(vid)
        return os.path.join(self.root, vid)

    def list(self) -> list[dict]:
        out = []
        for vid in sorted(os.listdir(self.root)):
            p = os.path.join(self.root, vid, "profile.json")
            if os.path.isfile(p):
                try:
                    with open(p, encoding="utf-8") as f:
                        out.append(json.load(f))
                except (OSError, ValueError):
                    continue
        out.sort(key=lambda v: v.get("created", 0))
        return out

    def get(self, vid: str) -> dict:
        with open(os.path.join(self._dir(vid), "profile.json"), encoding="utf-8") as f:
            return json.load(f)

    def exists(self, vid: str | None) -> bool:
        try:
            return bool(vid) and os.path.isfile(os.path.join(self._dir(vid), "profile.json"))
        except KeyError:
            return False

    def embedding(self, vid: str) -> np.ndarray:
        if vid not in self._emb_cache:
            self._emb_cache[vid] = np.load(os.path.join(self._dir(vid), "embedding.npy")).astype(np.float32)
        return self._emb_cache[vid]

    def reference_path(self, vid: str) -> str:
        return os.path.join(self._dir(vid), "reference.wav")

    def create(self, *, name: str, owner: str, purpose: str, method: str, audio16k: np.ndarray,
               embed, statement: str = "", note: str = "") -> dict:
        """`embed(audio16k) -> np.ndarray[256]` is called on the prepared sample."""
        name, owner = name.strip(), owner.strip()
        if not name or not owner:
            raise ValueError("Voice name and voice owner are required.")
        if method not in CONSENT_METHODS:
            raise ValueError("Choose how consent was given.")
        x = prepare(audio16k)
        q = analyse(x)
        if not q["ok"]:
            raise ValueError(" ".join(q["warnings"]) or "The sample is too short.")
        emb = np.asarray(embed(x), dtype=np.float32).reshape(-1)
        if emb.shape[0] != 256 or not np.all(np.isfinite(emb)):
            raise RuntimeError("speaker embedding failed")
        vid = _slug(name)
        d = self._dir(vid)
        os.makedirs(d)
        try:
            with open(os.path.join(d, "reference.wav"), "wb") as f:
                f.write(wav_bytes(x))
            np.save(os.path.join(d, "embedding.npy"), emb)
            profile = {
                "id": vid, "name": name, "owner": owner, "created": time.time(),
                "consent": {
                    "method": method, "method_text": CONSENT_METHODS[method], "purpose": purpose.strip(),
                    "statement": statement.strip(), "note": note.strip(),
                    "date": time.strftime("%Y-%m-%d %H:%M:%S"),
                },
                "sample": q,
            }
            with open(os.path.join(d, "profile.json"), "w", encoding="utf-8") as f:
                json.dump(profile, f, indent=2, ensure_ascii=False)
        except Exception:
            shutil.rmtree(d, ignore_errors=True)
            raise
        return profile

    def rename(self, vid: str, name: str) -> dict:
        with self._lock:
            p = self.get(vid)
            p["name"] = name.strip() or p["name"]
            with open(os.path.join(self._dir(vid), "profile.json"), "w", encoding="utf-8") as f:
                json.dump(p, f, indent=2, ensure_ascii=False)
            return p

    def delete(self, vid: str):
        with self._lock:
            shutil.rmtree(self._dir(vid), ignore_errors=True)
            self._emb_cache.pop(vid, None)
