"""Who spoke when: pyannote segmentation-3.0 + WeSpeaker embeddings (sherpa-onnx, CPU), then a cleanup
pass that this project adds on top.

Why the cleanup: the clustering puts short, noisy fragments (half-second pieces of a sentence, overlaps,
laughs) into an extra small "speaker". Asked for exactly two speakers, it then merges the two real voices
and keeps the junk group, so one person gets everything. Instead we cluster freely, keep the big clusters
as the real speakers, and give every fragment of a small cluster to the real speaker its own voice is
closest to.
"""
from __future__ import annotations

import os

import numpy as np

from . import models

SR = 16000
MINOR_MIN_S = 20.0  # in auto mode a cluster with less speech than this (or < 4% of all speech) is not a speaker
MINOR_MIN_FRAC = 0.04


def _segments(audio, num_clusters: int, threshold: float, threads: int, progress, shift: float = 0.1):
    import sherpa_onnx

    seg_path, emb_path = models.ensure()
    config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(model=seg_path,
                                                                               window_shift_ratio=shift),
            num_threads=threads),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=emb_path, num_threads=threads),
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=num_clusters, threshold=threshold),
        min_duration_on=0.2,
        min_duration_off=0.3,
    )
    if not config.validate():
        raise RuntimeError("speaker model configuration is invalid (models missing?)")
    sd = sherpa_onnx.OfflineSpeakerDiarization(config)

    def cb(done, total):
        if progress:
            progress(done, total)
        return 0

    res = sd.process(audio, callback=cb).sort_by_start_time()
    return [(float(s.start), float(s.end), int(s.speaker)) for s in res]


class _Embedder:
    def __init__(self, threads: int):
        import sherpa_onnx

        _, emb_path = models.ensure()
        self.ex = sherpa_onnx.SpeakerEmbeddingExtractor(
            sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=emb_path, num_threads=threads))

    def __call__(self, audio: np.ndarray, start: float, end: float, min_len: float = 0.8) -> np.ndarray | None:
        if end - start < min_len:  # too short to measure on its own: widen symmetrically
            c = (start + end) / 2
            start, end = c - min_len / 2, c + min_len / 2
        a, b = max(0, int(start * SR)), min(len(audio), int(min(end, start + 12.0) * SR))
        if b - a < int(0.3 * SR):
            return None
        st = self.ex.create_stream()
        st.accept_waveform(SR, np.ascontiguousarray(audio[a:b], dtype=np.float32))
        st.input_finished()
        if not self.ex.is_ready(st):
            return None
        v = np.asarray(self.ex.compute(st), dtype=np.float32)
        n = float(np.linalg.norm(v))
        return v / n if n > 0 else None


def diarize(audio: np.ndarray, num_speakers: int | None = None, threshold: float = 0.5,
            progress=None, fast: bool = False) -> list[tuple[float, float, int]]:
    """Return [(start, end, speaker)] sorted by start. num_speakers=None estimates the count
    (threshold: lower finds more speakers, higher merges them). fast: analysis windows step 25% instead of
    10% (about 2.4x faster, slightly less precise around speaker changes)."""
    threads = max(1, min(8, (os.cpu_count() or 4) // 2))
    shift = 0.25 if fast else 0.1
    segs = _segments(audio, -1, threshold, threads, progress, shift)
    dur: dict[int, float] = {}
    for s, e, k in segs:
        dur[k] = dur.get(k, 0.0) + e - s
    if num_speakers:
        # need at least as many clusters as requested speakers: split finer if the clustering merged them
        thr = threshold
        while len(dur) < num_speakers and thr > 0.2:
            thr = round(thr - 0.1, 2)
            segs = _segments(audio, -1, thr, threads, None, shift)
            dur = {}
            for s, e, k in segs:
                dur[k] = dur.get(k, 0.0) + e - s
        major = sorted(dur, key=dur.get, reverse=True)[:num_speakers]
    else:
        total = sum(dur.values()) or 1.0
        major = [k for k, d in dur.items() if d >= max(MINOR_MIN_S, MINOR_MIN_FRAC * total)]
        major = major or [max(dur, key=dur.get)]
    if len(major) == len(dur):
        return segs

    emb = _Embedder(threads)
    centroids = {}
    for k in major:
        mine = sorted((x for x in segs if x[2] == k and x[1] - x[0] >= 1.0), key=lambda x: x[0] - x[1])[:40]
        mine = mine or [x for x in segs if x[2] == k]
        vecs, w = [], []
        for s, e, _ in mine:
            v = emb(audio, s, e)
            if v is not None:
                vecs.append(v)
                w.append(min(e - s, 12.0))
        if vecs:
            c = np.average(np.stack(vecs), axis=0, weights=w)
            centroids[k] = c / np.linalg.norm(c)
    out = []
    for i, (s, e, k) in enumerate(segs):
        if k not in major:
            v = emb(audio, s, e)
            if v is not None and centroids:
                k = max(centroids, key=lambda m: float(v @ centroids[m]))
            else:  # unmeasurable: take the nearest real speaker's segment in time
                near = min((x for x in segs if x[2] in major), key=lambda x: min(abs(x[0] - e), abs(x[1] - s)))
                k = near[2]
        out.append((s, e, k))
    return out
