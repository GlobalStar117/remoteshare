"""LiveVoice engine: input device -> 16 kHz -> gate -> MeanVC2 stream -> output device(s).

One worker thread does all conversion; device callbacks only move samples. Commands arrive from
the UI (any thread) via command(); state/stats leave via emit(dict).
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import sys
import threading
import time

import numpy as np

import audio
from audio import SR, Fifo, Gate, Sink, Source, db, peak_db
from meanvc import MODES, Models, SpeakerEncoder, Stream, convert_array, pick_device
from voices import CONSENT_METHODS, READING_PASSAGE, VoiceLibrary, analyse, consent_statement

log = logging.getLogger("livevoice.engine")
HERE = os.path.dirname(os.path.abspath(__file__))

DEFAULTS = {
    "input": None, "output": None, "monitor": None,
    "mode": "fast", "steps": 1, "voice": None,
    "in_gain_db": 0.0, "out_gain_db": 0.0, "monitor_gain_db": 0.0,
    "gate_db": -55.0, "buffer_ms": 40, "all_apis": False,
}
LIVE_KEYS = {"in_gain_db", "out_gain_db", "monitor_gain_db", "gate_db", "buffer_ms", "steps", "voice"}
RESTART_KEYS = {"input", "output", "monitor", "mode"}
MAX_RECORD_S = 75


def _gain(db_: float) -> float:
    return float(10 ** (float(db_) / 20))


def _boost_thread_priority():
    if sys.platform == "win32":
        try:
            ctypes.windll.kernel32.SetThreadPriority(ctypes.windll.kernel32.GetCurrentThread(), 2)  # HIGHEST
        except Exception:
            pass


class LiveEngine:
    def __init__(self, cfg, emit):
        self.cfg = cfg
        self.emit = emit
        self.device = pick_device(cfg.device)
        self.settings_path = os.path.join(cfg.data_dir, "settings.json")
        self.settings = dict(DEFAULTS)
        self._load_settings()
        self.voices = VoiceLibrary(os.path.join(cfg.data_dir, "voices"))
        self.models: dict[str, Models] = {}
        self._models_lock = threading.Lock()  # loading
        self.gpu_lock = threading.Lock()  # one conversion step at a time (live + file jobs)
        self.status, self.message = "stopped", ""
        self.bypass = False
        self.mute = False
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._inq = Fifo()
        self._stream: Stream | None = None
        self._sinks: list[Sink] = []
        self._session_file = None
        self._session_path = ""
        self._session_lock = threading.Lock()
        self.stats = {}
        # enrollment
        self._rec_lock = threading.Lock()
        self._rec_stream = None
        self._rec_chunks: list[np.ndarray] = []
        self._rec_audio: np.ndarray | None = None
        self._encoder: SpeakerEncoder | None = None
        self._encoder_lock = threading.Lock()
        self._encoder_timer: threading.Timer | None = None

    # ================================================================ settings
    def _load_settings(self):
        try:
            with open(self.settings_path, encoding="utf-8") as f:
                saved = json.load(f)
            self.settings.update({k: v for k, v in saved.items() if k in DEFAULTS})
        except (OSError, ValueError):
            if self.device == "cpu":  # the 40 ms model needs ~100% of a CPU; 120 ms needs ~40%
                self.settings["mode"] = "quality"
        if self.settings["input"] is None and self.settings["output"] is None:
            try:
                self.settings["input"], self.settings["output"] = audio.default_devices()
            except Exception:
                log.exception("device scan failed")
        if self.settings["mode"] not in MODES:
            self.settings["mode"] = "fast"

    def _save_settings(self):
        tmp = self.settings_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.settings, f, indent=2)
        os.replace(tmp, self.settings_path)

    # ================================================================ state out
    def hello(self) -> dict:
        try:
            devices = audio.list_devices(self.settings["all_apis"], fresh=True)
        except Exception as e:
            devices = {"inputs": [], "outputs": [], "api": "", "error": str(e)}
        return {
            "type": "hello", "settings": self.settings, "devices": devices, "voices": self.voices.list(),
            "status": self.status, "message": self.message, "bypass": self.bypass, "mute": self.mute,
            # typical end-to-end latency measured on an RTX 4060 + WASAPI (model, compute, buffer, devices)
            "modes": {k: {"label": m.label, "typical_ms": {"fast": 300, "quality": 450}.get(k, 0)}
                      for k, m in MODES.items()},
            "compute": self.device, "consent_methods": CONSENT_METHODS, "passage": READING_PASSAGE,
            "session": self._session_path,
        }

    def _set_status(self, status: str, message: str = ""):
        self.status, self.message = status, message
        self.emit({"type": "status", "status": status, "message": message})
        (log.error if status == "error" else log.info)("status: %s %s", status, message)

    # ================================================================ commands in
    def command(self, msg: dict):
        t = msg.get("type")
        if t == "start":
            self.start()
        elif t == "stop":
            self.stop()
        elif t == "set":
            self.update({k: v for k, v in msg.items() if k != "type"})
        elif t == "bypass":
            self.bypass = bool(msg.get("on"))
            self.emit({"type": "flags", "bypass": self.bypass, "mute": self.mute})
        elif t == "mute":
            self.mute = bool(msg.get("on"))
            self.emit({"type": "flags", "bypass": self.bypass, "mute": self.mute})
        elif t == "devices":
            self.emit({"type": "devices", "devices": audio.list_devices(self.settings["all_apis"], fresh=True)})
        elif t == "record_start":
            self.record_start(msg.get("device") or self.settings["input"])
        elif t == "record_stop":
            self.record_stop()
        elif t == "record_discard":
            self.record_stop(discard=True)
        elif t == "voice_delete":
            self.voices.delete(msg["id"])
            if self.settings["voice"] == msg["id"]:
                self.update({"voice": None})
            self.emit({"type": "voices", "voices": self.voices.list()})
        elif t == "voice_rename":
            self.voices.rename(msg["id"], str(msg.get("name", "")))
            self.emit({"type": "voices", "voices": self.voices.list()})
        elif t == "session_record":
            self.session_record(bool(msg.get("on")))
        else:
            log.warning("unknown command %r", t)

    def update(self, changes: dict):
        changes = {k: v for k, v in changes.items() if k in DEFAULTS}
        if "mode" in changes and changes["mode"] not in MODES:
            changes.pop("mode")
        if "voice" in changes and changes["voice"] and not self.voices.exists(changes["voice"]):
            changes.pop("voice")
        if not changes:
            return
        restart = any(k in RESTART_KEYS and self.settings.get(k) != v for k, v in changes.items())
        self.settings.update(changes)
        self._save_settings()
        self.emit({"type": "settings", "settings": self.settings})
        if "all_apis" in changes:
            self.emit({"type": "devices", "devices": audio.list_devices(self.settings["all_apis"], fresh=True)})
        if self.status in ("running", "loading"):
            if restart:
                self.stop()
                self.start()
            else:
                self._apply_live(changes)

    def _apply_live(self, changes: dict):
        st = self._stream
        if st is not None:
            if "voice" in changes:
                if changes["voice"]:
                    with self.gpu_lock:
                        st.set_voice(self.voices.embedding(changes["voice"]))
            if "steps" in changes:
                st.steps = int(max(1, min(4, int(changes["steps"]))))
        if "buffer_ms" in changes:
            slack = MODES[self.settings["mode"]].burst_slack_ms
            for s in self._sinks:
                s.set_buffer(float(changes["buffer_ms"]) + slack)
        if "monitor_gain_db" in changes and len(self._sinks) > 1:
            self._sinks[1].gain = _gain(changes["monitor_gain_db"])
        # in/out gain + gate are read by the worker every block

    # ================================================================ models
    def get_models(self, mode: str) -> Models:
        with self._models_lock:
            if mode not in self.models:
                self.models[mode] = Models(mode, self.device, self.cfg.models_dir)
            return self.models[mode]

    # ================================================================ live run
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="convert", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=5)
        self._thread = None

    def _run(self):
        _boost_thread_priority()
        s = self.settings
        src = None
        self._sinks = []
        try:
            vid = s["voice"]
            if not vid or not self.voices.exists(vid):
                raise UserError("Pick a target voice first (or add one).")
            dev_in = audio.resolve(s["input"], "input")
            dev_out = audio.resolve(s["output"], "output")
            dev_mon = audio.resolve(s["monitor"], "output") if s["monitor"] else None
            if dev_in is None:
                raise UserError("Input device not found - pick a microphone.")
            if dev_out is None and dev_mon is None:
                raise UserError("Output device not found - pick where the converted voice goes.")
            if dev_out and _same_cable(dev_in["name"], dev_out["name"]):
                raise UserError("Input and output are the same virtual cable - that would feed back.")
            mode = MODES[s["mode"]]
            self._set_status("loading", f"Loading {mode.label} on {self.device.upper()}...")
            models = self.get_models(mode.key)
            st = Stream(models, self.voices.embedding(vid), steps=int(s["steps"]))
            with self.gpu_lock:
                # warm-up: TorchScript profiling passes + CUDA-graph capture. The stream is NOT reset
                # afterwards - it has only heard silence, and keeping its state means the very first
                # real audio already runs on the captured graphs (no slow eager steps -> no dropouts).
                for _ in range(15):
                    st.push(np.zeros(SR // 10, np.float32))
            self._stream = st

            self._inq.clear()

            def on_in(x):
                self._inq.write(x)
                self._wake.set()

            src = Source(dev_in, on_in)
            buf = float(s["buffer_ms"]) + mode.burst_slack_ms
            if dev_out:
                self._sinks.append(Sink(dev_out, buf))  # output gain is applied before the split
            if dev_mon:
                self._sinks.append(Sink(dev_mon, buf, _gain(s["monitor_gain_db"])))
            for k in self._sinks:
                k.open()
            src.open()
            self._set_status("running", f"{mode.label} - {self.device.upper()}")
            self._loop(src, st, mode)
        except UserError as e:
            self._set_status("error", str(e))
            return
        except Exception as e:
            log.exception("live conversion failed")
            self._set_status("error", f"{type(e).__name__}: {e}")
            return
        finally:
            if src:
                src.close()
            for k in self._sinks:
                k.close()
            self._sinks = []
            self._stream = None
            self.session_record(False)
        self._set_status("stopped")

    def _loop(self, src: Source, st: Stream, mode):
        gate = Gate(self.settings["gate_db"])
        ema = lambda old, new, a: new if old is None else old + a * (new - old)  # noqa: E731
        pipe_ms = buf_ms = None
        load = 0.0
        peak_proc = 0.0
        in_pk = out_pk = -120.0
        last_emit = last_data = time.monotonic()
        warned_silent = False
        while not self._stop.is_set():
            self._wake.wait(0.05)
            self._wake.clear()
            x = self._inq.read(len(self._inq))
            now = time.monotonic()
            if not len(x):
                if now - last_data > 2.0 and not warned_silent:
                    warned_silent = True
                    self.emit({"type": "warning", "message": "No audio is arriving from the input device."})
                continue
            last_data, warned_silent = now, False
            x16 = src.to16k(x)
            if not len(x16):
                continue
            x16 = x16 * _gain(self.settings["in_gain_db"])
            in_pk = max(in_pk - 1.5, peak_db(x16))
            gate.threshold_db = float(self.settings["gate_db"])
            g = gate.process(x16)

            t0 = time.perf_counter()
            n_out_before = st.n_out
            with self.gpu_lock:
                t_locked = time.perf_counter()
                yc = st.push(g)
            proc = time.perf_counter() - t0
            if len(yc):
                peak_proc = max(peak_proc * 0.98, proc * 1000)
                if proc * 1000 > 0.75 * mode.quantum_ms:
                    tm = st.last_timing
                    log.warning("slow step %.0f ms (budget %d): lock wait %.0f, encode %.0f, dit+vocoder %.0f, "
                                "graph=%s, input backlog %.0f ms", proc * 1000, mode.quantum_ms,
                                (t_locked - t0) * 1000, tm.get("encode_ms", 0), tm.get("dit_vocoder_ms", 0),
                                tm.get("graph"), len(g) / SR * 1000)
                # a sample's delay = how long it waited in the model (oldest sample of this burst)
                # + the compute time of this burst + the queue in front of it in the output buffer
                pipe_ms = ema(pipe_ms, (st.n_in - n_out_before) / SR * 1000 + proc * 1000, 0.2)
            load = ema(load, proc / (len(g) / SR), 0.05)

            y = g if self.bypass else yc
            if self.mute:
                y = np.zeros_like(y)
            if len(y):
                y = np.clip(y * _gain(self.settings["out_gain_db"]), -1.0, 1.0)
                out_pk = max(out_pk - 1.5, peak_db(y))
                if self._sinks:
                    buf_ms = ema(buf_ms, self._sinks[0].level_ms(), 0.2)
                for k in self._sinks:
                    k.write16k(y)
                with self._session_lock:
                    if self._session_file is not None:
                        self._session_file.write(y)

            if now - last_emit >= 0.1:
                last_emit = now
                dev_ms = src.device_latency_ms + (self._sinks[0].device_latency_ms if self._sinks else 0)
                model_ms = 0.0 if self.bypass else (pipe_ms or 0.0)
                total = dev_ms + model_ms + (buf_ms or 0.0)
                self.stats = {
                    "type": "stats", "in_db": round(in_pk, 1), "out_db": round(out_pk, 1),
                    "gate": gate.is_open, "latency_ms": round(total), "device_ms": round(dev_ms),
                    "model_ms": round(model_ms), "buffer_ms": round(buf_ms or 0),
                    "target_ms": round(self._sinks[0].target_ms()) if self._sinks else 0,
                    "load": round(load * 100), "proc_ms": round(peak_proc, 1), "quantum_ms": mode.quantum_ms,
                    "underruns": sum(k.underruns for k in self._sinks), "overflows": src.overflows,
                    "trimmed_ms": round(sum(k.trimmed / k.sr for k in self._sinks) * 1000),
                }
                self.emit(self.stats)

    # ================================================================ session recording
    def session_record(self, on: bool):
        import soundfile as sf

        with self._session_lock:
            if on and self._session_file is None and self.status == "running":
                d = os.path.join(self.cfg.data_dir, "recordings")
                os.makedirs(d, exist_ok=True)
                self._session_path = os.path.join(d, time.strftime("livevoice-%Y%m%d-%H%M%S.wav"))
                self._session_file = sf.SoundFile(self._session_path, "w", SR, 1, "PCM_16")
            elif not on and self._session_file is not None:
                self._session_file.close()
                self._session_file = None
            else:
                return
        self.emit({"type": "session", "recording": self._session_file is not None, "path": self._session_path})

    # ================================================================ enrollment
    def record_start(self, dev_id: str | None):
        import sounddevice as sd

        with self._rec_lock:
            if self._rec_stream is not None:
                return
            dev = audio.resolve(dev_id, "input")
            if dev is None:
                self.emit({"type": "rec_error", "message": "Pick a microphone first."})
                return
            self._rec_chunks = []
            self._rec_audio = None
            self._rec_sr = dev["sr"]
            channels = min(2, dev["channels"])
            t_start = time.monotonic()

            def cb(indata, frames, time_info, status):
                x = indata[:, 0] if channels == 1 else indata.mean(axis=1)
                self._rec_chunks.append(np.array(x, dtype=np.float32))
                el = time.monotonic() - t_start
                self.emit({"type": "rec_level", "db": round(peak_db(x), 1), "elapsed": round(el, 1)})
                if el >= MAX_RECORD_S:
                    threading.Thread(target=self.record_stop, daemon=True).start()

            extra = sd.WasapiSettings(exclusive=False) if dev["api"] == "Windows WASAPI" else None
            audio.stream_opened()
            try:
                self._rec_stream = sd.InputStream(device=dev["index"], samplerate=dev["sr"], channels=channels,
                                                  dtype="float32", blocksize=int(dev["sr"] * 0.05), callback=cb,
                                                  extra_settings=extra)
                self._rec_stream.start()
            except Exception as e:
                self._rec_stream = None
                audio.stream_closed()
                self.emit({"type": "rec_error", "message": f"Could not open the microphone: {e}"})
                return
        self.emit({"type": "rec_state", "recording": True})

    def record_stop(self, discard: bool = False):
        import soxr

        with self._rec_lock:
            if self._rec_stream is None:
                return
            try:
                self._rec_stream.stop()
                self._rec_stream.close()
            finally:
                self._rec_stream = None
                audio.stream_closed()
            raw = np.concatenate(self._rec_chunks) if self._rec_chunks else np.zeros(0, np.float32)
            sr = self._rec_sr
            self._rec_chunks = []
            self._rec_audio = None if discard else (soxr.resample(raw, sr, SR) if sr != SR else raw)
        q = analyse(self._rec_audio) if self._rec_audio is not None else None
        self.emit({"type": "rec_state", "recording": False, "analysis": q})

    def take_recording(self) -> np.ndarray:
        with self._rec_lock:
            if self._rec_audio is None:
                raise UserError("Record the voice sample first.")
            return self._rec_audio

    def embed(self, audio16k: np.ndarray) -> np.ndarray:
        with self._encoder_lock:
            if self._encoder_timer:
                self._encoder_timer.cancel()
            if self._encoder is None:
                self.emit({"type": "busy", "message": "Loading the speaker encoder (first time ~10 s)..."})
                self._encoder = SpeakerEncoder(self.device, self.cfg.models_dir)
            emb = self._encoder.embed(audio16k)
            # free ~1.2 GB of (V)RAM when no more voices are added for a while
            self._encoder_timer = threading.Timer(180, self._release_encoder)
            self._encoder_timer.daemon = True
            self._encoder_timer.start()
            return emb

    def _release_encoder(self):
        with self._encoder_lock:
            if self._encoder is not None:
                self._encoder.close()
                self._encoder = None
                log.info("speaker encoder released")

    def add_voice(self, *, audio16k: np.ndarray, name: str, owner: str, purpose: str, method: str,
                  statement: str = "", note: str = "") -> dict:
        p = self.voices.create(name=name, owner=owner, purpose=purpose, method=method, audio16k=audio16k,
                               embed=self.embed, statement=statement, note=note)
        self.emit({"type": "voices", "voices": self.voices.list()})
        if not self.settings["voice"]:
            self.update({"voice": p["id"]})
        return p

    # ================================================================ files
    def convert_file(self, audio16k: np.ndarray, voice: str, mode: str, steps: int) -> np.ndarray:
        if not self.voices.exists(voice):
            raise UserError("Unknown voice.")
        if mode not in MODES:
            raise UserError("Unknown mode.")
        models = self.get_models(mode)
        return convert_array(models, self.voices.embedding(voice), audio16k, steps=steps, lock=self.gpu_lock)

    def shutdown(self):
        self.stop()
        self.record_stop(discard=True)
        self._release_encoder()


class UserError(Exception):
    """A problem the user can fix; shown as-is in the UI."""


def _same_cable(a: str, b: str) -> bool:
    a, b = a.lower(), b.lower()
    return "vb-audio virtual" in a and "vb-audio virtual" in b


def consent_text(owner: str, purpose: str) -> str:
    return consent_statement(owner, purpose)
