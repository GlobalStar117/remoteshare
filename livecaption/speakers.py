"""Online speaker diarization + recognition.

Each finished utterance gets a 256-d voice embedding (WeSpeaker ResNet34 via sherpa-onnx).
It is matched by cosine similarity against every known speaker's centroid:

  * similarity >= threshold      -> that speaker (centroid adapts)
  * else, utterance long enough  -> a new "Speaker N"
  * else (short "yeah"/"ok")     -> the previous speaker (too little audio to trust)

Naming a speaker saves their voiceprint to ``voices.json`` so they are recognised by
name in future sessions. Voiceprints never leave this machine.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from dataclasses import dataclass, field

import numpy as np

SR = 16000
log = logging.getLogger("livecaption.speakers")

MODEL_URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/{name}"
DEFAULT_MODEL = "wespeaker_en_voxceleb_resnet34_LM.onnx"
N_COLORS = 10
MAX_WEIGHT = 90.0  # seconds of speech a centroid "remembers" - keeps it adaptive


def ensure_model(path: str) -> str:
    if os.path.exists(path):
        return path
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    url = MODEL_URL.format(name=os.path.basename(path))
    log.info("downloading speaker model %s", url)
    tmp = path + ".part"
    urllib.request.urlretrieve(url, tmp)
    os.replace(tmp, path)
    return path


def _unit(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


@dataclass
class Speaker:
    id: int
    color: int
    name: str | None = None  # None -> "Speaker N"
    number: int = 0
    vec: np.ndarray | None = None  # weighted sum of unit embeddings
    weight: float = 0.0
    saved: bool = False  # voiceprint persisted in voices.json
    heard: bool = False  # spoke in this session
    talk_time: float = 0.0
    count: int = 0
    first_heard: float = field(default_factory=time.monotonic)

    @property
    def label(self) -> str:
        return self.name or f"Speaker {self.number}"

    @property
    def centroid(self) -> np.ndarray:
        return _unit(self.vec)

    def add(self, emb: np.ndarray, w: float):
        self.vec = emb * w if self.vec is None else self.vec + emb * w
        self.weight += w
        if self.weight > MAX_WEIGHT:
            self.vec *= MAX_WEIGHT / self.weight
            self.weight = MAX_WEIGHT


class SpeakerBank:
    def __init__(self, model_path: str, store_path: str, threshold: float = 0.5, min_new_s: float = 1.0, threads: int = 4):
        import sherpa_onnx

        ensure_model(model_path)
        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=model_path, num_threads=threads, provider="cpu")
        if not cfg.validate():
            raise RuntimeError(f"bad speaker model config: {model_path}")
        self._ex = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
        self._ex_lock = threading.Lock()
        self.model_name = os.path.basename(model_path)
        self.dim = self._ex.dim
        self.store_path = store_path
        self.threshold = threshold
        self.min_new_s = min_new_s

        self._lock = threading.RLock()
        self.speakers: dict[int, Speaker] = {}
        self._next_id = 1
        self._next_number = 1
        self._color_cursor = 0
        self.last: Speaker | None = None
        self._dirty = False
        self._last_save = 0.0
        self._load_store()

    # ------------------------------------------------------------ embeddings

    def embed(self, audio: np.ndarray) -> np.ndarray | None:
        if audio is None or len(audio) < int(0.5 * SR):
            return None
        with self._ex_lock:
            s = self._ex.create_stream()
            s.accept_waveform(SR, np.ascontiguousarray(audio, dtype=np.float32))
            s.input_finished()
            if not self._ex.is_ready(s):
                return None
            e = np.asarray(self._ex.compute(s), dtype=np.float32)
        return _unit(e)

    # ------------------------------------------------------------ matching

    def _best(self, emb: np.ndarray) -> tuple[Speaker | None, float]:
        best, best_sim = None, -1.0
        for s in self.speakers.values():
            if s.vec is None:
                continue
            sim = float(np.dot(emb, s.centroid))
            if sim > best_sim:
                best, best_sim = s, sim
        return best, best_sim

    def tentative(self, emb: np.ndarray | None) -> tuple[int | None, float]:
        """Best guess for an utterance in progress - does not change any state."""
        if emb is None:
            return (self.last.id if self.last else None), 0.0
        with self._lock:
            best, sim = self._best(emb)
            if best is not None and sim >= self.threshold:
                return best.id, sim
            return None, sim

    def similarity(self, emb: np.ndarray | None, sid: int) -> float:
        s = self.speakers.get(sid)
        if emb is None or s is None or s.vec is None:
            return -1.0
        return float(np.dot(emb, s.centroid))

    def assign(self, emb: np.ndarray | None, duration: float) -> tuple[Speaker, float, bool, bool]:
        """Commit an utterance to a speaker.
        Returns (speaker, similarity, created_new, confident)."""
        with self._lock:
            created, confident = False, True
            if emb is None:
                spk, sim, confident = self.last, 0.0, False
                if spk is None:
                    spk, created = self._new(), True
            else:
                best, sim = self._best(emb)
                if best is not None and sim >= self.threshold:
                    spk = best
                elif duration >= self.min_new_s or best is None:
                    spk, created = self._new(), True
                else:  # short clip that matches nobody well: guess, and let the engine revisit it later
                    confident = False
                    spk = best if (best is not None and sim >= self.threshold - 0.12) else (self.last or best)
                if confident:
                    spk.add(emb, min(duration, 10.0))  # don't learn from unsure short clips
            if not spk.heard:
                spk.heard = True
                spk.first_heard = time.monotonic()
            spk.talk_time += duration
            spk.count += 1
            self.last = spk
            if spk.saved:
                self._dirty = True
            return spk, (None if created else sim), created, confident

    def move_line(self, src: int, dst: int, duration: float):
        """Bookkeeping when one caption line is re-attributed."""
        with self._lock:
            a, b = self.speakers.get(src), self.speakers.get(dst)
            if a:
                a.talk_time = max(0.0, a.talk_time - duration)
                a.count = max(0, a.count - 1)
            if b:
                b.talk_time += duration
                b.count += 1
                b.heard = True

    def consolidate(self) -> list[tuple[int, int]]:
        """Merge speakers whose voice centroids have converged (one person split in two early on).
        Centroid-vs-centroid is far less noisy than clip-vs-centroid, so the same threshold
        (+ a small margin) is a safe bar. Returns [(merged_away, kept)]."""
        merges = []
        with self._lock:
            while True:
                pool = [s for s in self.speakers.values() if s.vec is not None and s.weight >= 2.0 and (s.heard or s.saved)]
                pair = None
                for i, a in enumerate(pool):
                    for b in pool[i + 1 :]:
                        if a.name and b.name and a.name.lower() != b.name.lower():
                            continue
                        if not (a.heard or b.heard):
                            continue
                        if float(np.dot(a.centroid, b.centroid)) >= self.threshold + 0.05:
                            pair = (a, b)
                            break
                    if pair:
                        break
                if not pair:
                    return merges
                a, b = pair
                # keep the named / saved / earlier one
                rank = lambda s: (not s.name, not s.saved, not s.heard, s.first_heard)  # noqa: E731
                keep, drop = (a, b) if rank(a) <= rank(b) else (b, a)
                self.merge(drop.id, keep.id)
                merges.append((drop.id, keep.id))

    def _new(self, name: str | None = None) -> Speaker:
        used = {s.color for s in self.speakers.values() if s.heard}
        color = self._color_cursor % N_COLORS
        for i in range(N_COLORS):
            c = (self._color_cursor + i) % N_COLORS
            if c not in used:
                color = c
                break
        self._color_cursor = color + 1
        s = Speaker(id=self._next_id, color=color, name=name)
        if name is None:
            s.number = self._next_number
            self._next_number += 1
        self._next_id += 1
        self.speakers[s.id] = s
        return s

    # ------------------------------------------------------------ user actions

    def rename(self, sid: int, name: str) -> int:
        """Name a speaker (and remember their voice). Naming two speakers the same merges them.
        Returns the id that survives."""
        name = " ".join((name or "").split())[:40]
        with self._lock:
            s = self.speakers[sid]
            if not name:
                return self.forget(sid)
            twin = next((o for o in self.speakers.values() if o.id != sid and o.name and o.name.lower() == name.lower()), None)
            if twin is not None:
                self.merge(sid, twin.id)
                return twin.id
            s.name, s.saved = name, True
            self._save()
            return sid

    def merge(self, src: int, dst: int):
        with self._lock:
            if src == dst:
                return
            a, b = self.speakers.pop(src), self.speakers[dst]
            if a.vec is not None:
                b.vec = a.vec if b.vec is None else b.vec + a.vec
                b.weight += a.weight
            b.talk_time += a.talk_time
            b.count += a.count
            b.heard = b.heard or a.heard
            if not b.name and a.name:
                b.name = a.name
            b.saved = b.saved or a.saved
            if self.last is a:
                self.last = b
            self._save()

    def forget(self, sid: int) -> int:
        """Delete the saved voiceprint; the speaker becomes anonymous again."""
        with self._lock:
            s = self.speakers[sid]
            if not s.heard:
                del self.speakers[sid]
            else:
                s.name, s.saved = None, False
                if not s.number:
                    s.number = self._next_number
                    self._next_number += 1
            self._save()
            return sid

    def reset_session(self):
        """New session: forget anonymous speakers, keep saved voices."""
        with self._lock:
            self.save_if_dirty(force=True)
            for sid in [k for k, s in self.speakers.items() if not s.saved]:
                del self.speakers[sid]
            for s in self.speakers.values():
                s.heard, s.talk_time, s.count = False, 0.0, 0
            self._next_number = 1
            self._color_cursor = 0
            self.last = None

    def describe(self) -> list[dict]:
        with self._lock:
            out = []
            for s in sorted(self.speakers.values(), key=lambda s: (not s.heard, s.first_heard if s.heard else 0, s.id)):
                out.append(
                    {"id": s.id, "label": s.label, "named": bool(s.name), "color": s.color, "saved": s.saved,
                     "heard": s.heard, "talk_time": round(s.talk_time, 1), "count": s.count}
                )
            return out

    # ------------------------------------------------------------ persistence

    def _load_store(self):
        if not os.path.exists(self.store_path):
            return
        try:
            data = json.load(open(self.store_path, encoding="utf-8"))
        except Exception as e:
            log.warning("could not read %s: %s", self.store_path, e)
            return
        if data.get("model") != self.model_name:
            log.warning("voices.json was made with %s; ignoring saved voices", data.get("model"))
            return
        for v in data.get("voices", []):
            vec = np.asarray(v["embedding"], np.float32)
            if vec.shape != (self.dim,):
                continue
            s = self._new(name=v["name"])
            w = float(v.get("weight", 10.0))
            s.vec, s.weight, s.saved = _unit(vec) * w, w, True
        log.info("loaded %d saved voice(s)", len(data.get("voices", [])))

    def _save(self):
        voices = [
            {"name": s.name, "embedding": [round(float(x), 6) for x in s.centroid], "weight": round(s.weight, 2)}
            for s in self.speakers.values()
            if s.saved and s.name and s.vec is not None
        ]
        tmp = self.store_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"model": self.model_name, "voices": voices}, f)
        os.replace(tmp, self.store_path)
        self._dirty, self._last_save = False, time.monotonic()

    def save_if_dirty(self, force: bool = False):
        with self._lock:
            if self._dirty and (force or time.monotonic() - self._last_save > 30):
                self._save()
