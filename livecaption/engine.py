"""CaptionEngine: capture -> VAD segmentation -> Whisper -> speaker ID -> events.

Threads
  capture (driver)  -> audio_q
  pipeline          : VAD + segmentation, level meter, control commands
  asr (GPU)         : finals first, otherwise refresh the partial of the open utterance
  embed pool (CPU)  : speaker embeddings, overlapped with GPU decoding

Everything the UI sees goes through ``emit(dict)`` (thread-safe).
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

import numpy as np

from audio import SR, list_sources, open_capture, resolve_source
from vad import Segmenter, StreamingVAD, Utterance

log = logging.getLogger("livecaption.engine")

LANG_NAMES = {
    "auto": "Auto-detect", "en": "English", "es": "Spanish", "fr": "French", "de": "German", "it": "Italian",
    "pt": "Portuguese", "nl": "Dutch", "ru": "Russian", "uk": "Ukrainian", "pl": "Polish", "tr": "Turkish",
    "ar": "Arabic", "hi": "Hindi", "bn": "Bengali", "ur": "Urdu", "fa": "Persian", "zh": "Chinese",
    "ja": "Japanese", "ko": "Korean", "vi": "Vietnamese", "th": "Thai", "id": "Indonesian", "ms": "Malay",
    "tl": "Tagalog", "sv": "Swedish", "no": "Norwegian", "da": "Danish", "fi": "Finnish", "el": "Greek",
    "he": "Hebrew", "cs": "Czech", "ro": "Romanian", "hu": "Hungarian", "ta": "Tamil", "te": "Telugu",
    "my": "Burmese", "sw": "Swahili",
}


def _model_cached(name: str) -> bool:
    import os

    if os.path.isdir(name):
        return True
    try:
        from faster_whisper.utils import download_model

        download_model(name, local_files_only=True)
        return True
    except Exception:
        return False


class CaptionEngine:
    def __init__(self, cfg, emit: Callable[[dict], None]):
        self.cfg = cfg
        self.emit = emit
        self.status = "loading"
        self.status_msg = "Starting…"
        self.device = "?"
        self.history: list[dict] = []
        self.sources: list[dict] = []
        self.source_id: str | None = None
        self.source_name = ""
        self.language = cfg.language  # "auto" or ISO code
        self.sticky_lang: str | None = None
        self._since_detect = 0
        self._low_conf = False
        self.hints = cfg.hints or ""
        self.paused = False
        self._t0 = time.monotonic()

        self.audio_q: queue.Queue = queue.Queue(maxsize=2000)
        self.final_q: queue.Queue = queue.Queue()
        self._capture = None
        self._stop = threading.Event()
        self._busy = False
        self._lock = threading.Lock()
        self._seq = 0
        self._partial_spk: dict[int, int | None] = {}
        self._recent: deque = deque(maxlen=6)  # last lines + embeddings, for retroactive speaker fixes
        self._embed_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="embed")
        self.asr = None
        self.bank = None
        self.seg: Segmenter | None = None
        self.stats = {"rtf": 0.0, "latency_ms": 0, "partial_ms": 0}

    # ================================================================== lifecycle

    def start(self):
        threading.Thread(target=self._boot, name="boot", daemon=True).start()

    def _set_status(self, status: str, msg: str = ""):
        self.status, self.status_msg = status, msg
        self.emit({"type": "status", "status": status, "message": msg, "device": self.device,
                   "source": self.source_id, "source_name": self.source_name, "paused": self.paused})

    def _boot(self):
        try:
            self.sources = list_sources()
            note = "" if _model_cached(self.cfg.model) else " (first run: downloading ~1.6 GB, one time only)"
            self._set_status("loading", f"Loading {self.cfg.model} speech model…{note}")
            from asr import Transcriber

            self.asr = Transcriber(self.cfg.model, self.cfg.device, self.cfg.compute_type)
            self.device = f"{self.asr.device.upper()} · {self.asr.compute_type}"
            self._set_status("loading", "Loading speaker model…")
            from speakers import SpeakerBank

            self.bank = SpeakerBank(self.cfg.speaker_model, self.cfg.voices, threshold=self.cfg.threshold)
            self.seg = Segmenter(StreamingVAD(), self._on_utterance, self._on_drop, silence_ms=self.cfg.silence_ms)
            threading.Thread(target=self._pipeline_loop, name="pipeline", daemon=True).start()
            threading.Thread(target=self._asr_loop, name="asr", daemon=True).start()
            self.emit({"type": "speakers", "speakers": self.bank.describe()})
            self.emit({"type": "sources", "sources": self.sources})
            self.set_source(self.cfg.source)
        except Exception as e:
            log.exception("startup failed")
            self._set_status("error", str(e))

    def idle(self) -> bool:
        """No audio queued, no open utterance, nothing being transcribed."""
        return (self.audio_q.empty() and self.final_q.empty() and not self._busy
                and self.seg is not None and not self.seg.in_speech)

    def shutdown(self):
        self._stop.set()
        self._close_capture()
        if self.bank:
            self.bank.save_if_dirty(force=True)

    # ================================================================== audio source

    def _close_capture(self):
        cap, self._capture = self._capture, None
        if cap is not None:
            try:
                cap.stop()
            except Exception:
                log.exception("closing capture")

    def set_source(self, spec: str):
        try:
            sid = resolve_source(spec, self.sources)
        except Exception as e:
            self._set_status("error", str(e))
            return
        prev = self.source_id
        self._close_capture()
        self.audio_q.put(("cmd", "flush"))
        try:
            kw = {"speed": self.cfg.file_speed, "on_end": lambda: log.info("file finished")} if sid.startswith("file:") else {}
            cap = open_capture(sid, self._on_audio, **kw)
            cap.start()
        except Exception as e:
            log.exception("opening %s", sid)
            self.emit({"type": "notice", "message": f"Can't open that audio source: {e}"})
            if prev and prev != sid and not prev.startswith("file:"):
                self.set_source(prev)  # go back to what was working
            else:
                self._set_status("error", f"Can't open audio source: {e}")
            return
        self._capture, self.source_id, self.source_name = cap, sid, cap.name
        log.info("listening to %s (%s)", cap.name, sid)
        self._set_status("paused" if self.paused else "listening", "")

    def refresh_sources(self):
        self.sources = list_sources()
        self.emit({"type": "sources", "sources": self.sources})

    def _on_audio(self, chunk: np.ndarray):  # driver thread
        if chunk.size:
            try:
                self.audio_q.put_nowait(("audio", chunk, time.monotonic()))
            except queue.Full:
                pass  # pipeline is stalled; dropping is better than unbounded latency

    # ================================================================== pipeline thread

    def _pipeline_loop(self):
        seg = self.seg
        last_audio = time.monotonic()
        level_acc, level_n, last_level = 0.0, 0, 0.0
        while not self._stop.is_set():
            try:
                item = self.audio_q.get(timeout=0.1)
            except queue.Empty:
                item = None
            now = time.monotonic()
            if item is None:
                # loopback delivers *nothing* while the PC is silent - treat a gap as silence
                if seg.in_speech and now - last_audio > self.cfg.silence_ms / 1000:
                    seg.flush()
                if now - last_level > 0.25:
                    self.emit({"type": "level", "db": -90})
                    last_level = now
                continue
            if item[0] == "cmd":
                self._pipeline_cmd(item[1])
                continue
            _, chunk, arrived = item
            # session clock: follow wall time across gaps in the stream
            expected = seg.now() + len(chunk) / SR
            wall = arrived - self._t0
            if wall - expected > 0.5 and not seg.in_speech:
                seg.clock_offset += wall - expected
            last_audio = now
            if self.paused:
                continue
            seg.feed(chunk)
            level_acc += float(np.mean(chunk * chunk))
            level_n += 1
            if now - last_level > 0.08:
                db = 10 * np.log10(level_acc / max(level_n, 1) + 1e-10)
                self.emit({"type": "level", "db": round(max(-90.0, db), 1), "speech": seg.in_speech})
                level_acc, level_n, last_level = 0.0, 0, now

    def _pipeline_cmd(self, cmd: str):
        if cmd == "flush":
            self.seg.flush()
        elif cmd == "reset":
            self.seg.reset(drop=True)
        elif cmd == "clear":
            self.seg.reset(drop=True)
            self.seg.pos, self.seg.clock_offset = 0, 0.0
            self._t0 = time.monotonic()

    def _on_utterance(self, u: Utterance):  # pipeline thread
        self.final_q.put((u, time.monotonic()))

    def _on_drop(self, utt_id: int):
        self.emit({"type": "drop", "utt": utt_id})

    # ================================================================== ASR thread

    def _lang_for(self, duration: float, final: bool) -> str | None:
        """Language detection costs a second encoder pass (~2x latency), so in auto mode we
        detect until confident, then stick with it - re-checking every ~8 finals or when
        the model suddenly gets unsure (someone switched language)."""
        if self.language != "auto":
            return self.language
        if self.sticky_lang is None:
            return None
        if final and duration >= 2.5 and (self._since_detect >= 8 or self._low_conf):
            return None
        return self.sticky_lang

    def _prompt(self) -> str | None:
        # Whisper imitates the prompt's *style*: a bare lowercase word list makes it drop
        # capitalisation and punctuation, so hints go in as a well-formed sentence.
        parts = []
        hints = " ".join(self.hints.split()).strip(" .,;")
        if hints:
            parts.append(f"Glossary: {hints}.")
        if self.cfg.context:
            ctx = " ".join(h["text"] for h in self.history[-3:])
            if ctx:
                parts.append(ctx[-300:])
        return " ".join(parts) or None

    def _asr_loop(self):
        partial_len: dict[int, int] = {}
        tent_len: dict[int, int] = {}
        last_partial_t = 0.0
        while not self._stop.is_set():
            try:
                job = self.final_q.get(timeout=0.02)
            except queue.Empty:
                job = None
            if job is not None:
                self._busy = True
                try:
                    self._do_final(*job)
                except Exception:
                    log.exception("final transcription failed")
                    self.emit({"type": "drop", "utt": job[0].utt_id})
                finally:
                    self._busy = False
                continue

            if self.paused or self.seg is None:
                continue
            snap = self.seg.snapshot()
            if snap is None:
                continue
            uid, audio = snap
            n = len(audio)
            if n < int(0.5 * SR) or n - partial_len.get(uid, 0) < int(0.25 * SR):
                continue
            if time.monotonic() - last_partial_t < self.cfg.partial_interval:
                continue
            if self.seg.trailing_silence_ms() >= 160:
                continue  # speaker paused - the final is moments away; keep the GPU free for it
            try:
                r = self.asr.transcribe(audio, final=False, language=self._lang_for(n / SR, False), prompt=self._prompt())
            except Exception:
                log.exception("partial transcription failed")
                continue
            if len(partial_len) > 50:
                partial_len.clear()
            partial_len[uid] = n
            last_partial_t = time.monotonic()
            self.stats["partial_ms"] = int(r.seconds * 1000)
            snap2 = self.seg.snapshot()
            if snap2 is None or snap2[0] != uid:
                continue  # utterance closed while we were decoding - the final will replace it
            from asr import is_phantom

            if r.text and not is_phantom(r, n / SR):
                self.emit({"type": "partial", "utt": uid, "text": r.text, "speaker": self._partial_spk.get(uid)})
            # live speaker guess: first at 1.5 s of speech, then refreshed every ~2 s
            if n >= int(1.5 * SR) and n - tent_len.get(uid, -10 * SR) >= 2 * SR:
                if len(tent_len) > 50:
                    tent_len.clear()
                tent_len[uid] = n
                self._embed_pool.submit(self._tentative_speaker, uid, audio)

    def _tentative_speaker(self, uid: int, audio: np.ndarray):
        try:
            sid, _ = self.bank.tentative(self.bank.embed(audio[-8 * SR :]))
        except Exception:
            return
        snap = self.seg.snapshot()
        if snap is not None and snap[0] == uid:
            self._partial_spk[uid] = sid
            self.emit({"type": "partial_speaker", "utt": uid, "speaker": sid})

    def _do_final(self, u: Utterance, queued_at: float):
        from asr import is_phantom

        dur = len(u.audio) / SR
        emb_future = self._embed_pool.submit(self.bank.embed, u.audio)  # CPU, overlaps with GPU decode
        prompt = self._prompt()
        lang = self._lang_for(dur, True)
        r = self.asr.transcribe(u.audio, final=True, language=lang, prompt=prompt)
        emb = emb_future.result()
        self._partial_spk.pop(u.utt_id, None)
        if self.language == "auto":
            if lang is None:
                self._since_detect = 0
                if r.language_prob >= 0.6 and dur >= 1.0:
                    self.sticky_lang = r.language
            else:
                self._since_detect += 1
            self._low_conf = r.avg_logprob < -0.9
        if is_phantom(r, dur, prompt):
            log.debug("dropped phantom %r (nsp=%.2f lp=%.2f)", r.text, r.no_speech_prob, r.avg_logprob)
            self.emit({"type": "drop", "utt": u.utt_id})
            return

        spk, sim, created, confident = self.bank.assign(emb, dur)
        latency = time.monotonic() - queued_at
        self.stats.update(rtf=round(r.seconds / max(dur, 1e-3), 3), latency_ms=int(latency * 1000))
        with self._lock:
            self._seq += 1
            entry = {
                "id": self._seq, "utt": u.utt_id, "start": round(u.start, 2), "end": round(u.end, 2),
                "text": r.text, "speaker": spk.id, "lang": r.language, "sim": None if sim is None else round(sim, 2),
            }
            self.history.append(entry)
            if len(self.history) > 20000:
                del self.history[:1000]
        self.emit({"type": "final", **entry, "stats": dict(self.stats)})
        log.info("[%s] %s  (%.0f ms decode, %.2fs audio, sim %s)", spk.label, r.text, r.seconds * 1000, dur,
                 "new" if sim is None else f"{sim:.2f}")

        roster_changed = created or spk.count == 1
        # 1) one voice split into two speakers early on? merge them once their centroids agree
        for src, dst in self.bank.consolidate():
            log.info("merged speaker %d into %d (voices converged)", src, dst)
            self._relabel(src, dst)
            roster_changed = True
        # 2) revisit recent short/unsure lines now that the voice models know more
        self._recent.append({"line": entry["id"], "emb": emb, "dur": dur, "speaker": entry["speaker"], "confident": confident})
        roster_changed |= self._revisit_recent()

        if roster_changed or spk.count % 5 == 0:
            self.emit({"type": "speakers", "speakers": self.bank.describe()})
        else:
            self.emit({"type": "speaker_stats", "id": spk.id, "talk_time": round(spk.talk_time, 1), "count": spk.count})
        self.bank.save_if_dirty()

    def _revisit_recent(self) -> bool:
        changed = False
        for rec in self._recent:
            if rec["confident"] or rec["emb"] is None:
                continue
            best, sim = self.bank._best(rec["emb"])
            cur = self.bank.similarity(rec["emb"], rec["speaker"])
            if best is None or best.id == rec["speaker"]:
                continue
            if sim >= self.bank.threshold - 0.1 and sim > cur + 0.08:
                log.info("line %d re-attributed %d -> %d (%.2f vs %.2f)", rec["line"], rec["speaker"], best.id, sim, cur)
                self.bank.move_line(rec["speaker"], best.id, rec["dur"])
                rec["speaker"] = best.id
                with self._lock:
                    for h in reversed(self.history):
                        if h["id"] == rec["line"]:
                            h["speaker"] = best.id
                            break
                self.emit({"type": "line_speaker", "line": rec["line"], "speaker": best.id})
                changed = True
        return changed

    # ================================================================== UI commands

    def hello(self) -> dict:
        return {
            "type": "hello",
            "status": self.status, "message": self.status_msg, "device": self.device, "paused": self.paused,
            "source": self.source_id, "source_name": self.source_name, "sources": self.sources,
            "language": self.language, "languages": LANG_NAMES, "hints": self.hints,
            "threshold": self.bank.threshold if self.bank else self.cfg.threshold,
            "model": self.asr.model_name if self.asr else self.cfg.model,
            "history": list(self.history), "stats": dict(self.stats),
            "speakers": self.bank.describe() if self.bank else [],
        }

    def command(self, msg: dict):
        t = msg.get("type")
        if t == "set_source":
            self.set_source(msg["id"])
        elif t == "refresh_sources":
            self.refresh_sources()
        elif t == "pause":
            self.paused = bool(msg.get("paused", True))
            self.audio_q.put(("cmd", "reset"))
            self._set_status("paused" if self.paused else "listening")
        elif t == "set_language":
            self.language = msg.get("language") or "auto"
            self.sticky_lang = None
            self.emit({"type": "config", "language": self.language})
        elif t == "set_hints":
            self.hints = str(msg.get("hints", ""))[:500]
            self.emit({"type": "config", "hints": self.hints})
        elif t == "set_threshold" and self.bank:
            self.bank.threshold = float(min(0.95, max(0.1, msg["threshold"])))
            self.emit({"type": "config", "threshold": self.bank.threshold})
        elif t == "rename" and self.bank:
            keep = self.bank.rename(int(msg["id"]), str(msg.get("name", "")))
            if keep != int(msg["id"]):
                self._relabel(int(msg["id"]), keep)
            self.emit({"type": "speakers", "speakers": self.bank.describe()})
        elif t == "merge" and self.bank:
            src, dst = int(msg["from"]), int(msg["to"])
            self.bank.merge(src, dst)
            self._relabel(src, dst)
            self.emit({"type": "speakers", "speakers": self.bank.describe()})
        elif t == "forget" and self.bank:
            self.bank.forget(int(msg["id"]))
            self.emit({"type": "speakers", "speakers": self.bank.describe()})
        elif t == "reassign" and self.bank:  # fix one line's speaker by hand
            with self._lock:
                for h in self.history:
                    if h["id"] == int(msg["line"]):
                        h["speaker"] = int(msg["speaker"])
            self.emit({"type": "line_speaker", "line": int(msg["line"]), "speaker": int(msg["speaker"])})
        elif t == "clear":
            with self._lock:
                self.history.clear()
                self._recent.clear()
            self.audio_q.put(("cmd", "clear"))
            if self.bank:
                self.bank.reset_session()
            self.emit({"type": "cleared"})
            self.emit({"type": "speakers", "speakers": self.bank.describe() if self.bank else []})

    def _relabel(self, src: int, dst: int):
        with self._lock:
            for h in self.history:
                if h["speaker"] == src:
                    h["speaker"] = dst
            for rec in self._recent:
                if rec["speaker"] == src:
                    rec["speaker"] = dst
        self.emit({"type": "relabel", "from": src, "to": dst})
