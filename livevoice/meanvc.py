"""Streaming MeanVC2 voice conversion.

    Models  - weights, loaded once per mode and shared (ASR encoder, DiT, vocoder)
    Stream  - one conversion session: all the streaming caches + the target voice
    SpeakerEncoder - WavLM-Large + ECAPA-TDNN; turns a voice sample into a 256-d embedding

Pipeline (16 kHz mono):
    audio -> fbank (25/10 ms) -> Fast-U2++ streaming ASR -> content features (BN, 40 ms)
          -> x4 interpolate to 10 ms -> DiT flow-matching (chunk + 40 ms look-ahead, KV cache)
          -> mel (80 x 10 ms) -> Vocos -> audio

Compared with the upstream runtime/run_rt.py:
  * input of ANY size is accepted (upstream used a fixed 160 ms block, which made the "40 ms" model
    as slow as the 120 ms one);
  * a constant RoPE offset replaces the ever-growing one: identical attention (RoPE is relative and
    the cache holds un-rotated keys), no 40 s cache reset (an audible glitch upstream), and static
    shapes - so the DiT step and the vocoder run as CUDA graphs (~10x less launch overhead);
  * models and per-stream state are separate, so live audio and file conversion can run side by side;
  * output is sample-aligned with input, which the latency meter relies on.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass

import numpy as np
import torch
import torch.nn.functional as F
import torchaudio.compliance.kaldi as kaldi

from meanvc2.dit import DiT

log = logging.getLogger("livevoice.meanvc")

SR = 16000
HOP = 160  # samples per mel frame (10 ms)
HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.join(HERE, "meanvc2")
DEFAULT_MODELS_DIR = os.path.join(HERE, "models")


@dataclass(frozen=True)
class Mode:
    key: str
    label: str
    vc_ckpt: str
    vc_config: str
    asr_ckpt: str
    bn_window: int  # fbank frames per ASR call
    bn_stride: int  # fbank frames advanced per ASR call (= ASR output quantum)
    asr_cache: int
    asr_offset_init: int
    asr_offset_step: int
    chunk: int  # DiT chunk, in 10 ms frames
    block: int = 4  # DiT look-ahead, in 10 ms frames

    @property
    def quantum_ms(self) -> int:  # audio needed before the ASR can emit new content
        return self.bn_stride * 10

    @property
    def burst_slack_ms(self) -> int:
        """Extra output cushion needed because output arrives in uneven bursts: each ASR quantum
        yields `q` frames but the DiT emits `chunk` frames per step (quality: 120/120/240 ms per
        160 ms -> 80 ms swing; fast: a steady 80 per 80 -> 0)."""
        q, need = self.quantum_ms // 10, self.chunk + self.block
        avail = cum = 0
        lo = hi = None
        for k in range(64):
            avail += q
            out = 0
            while avail >= need:
                avail -= self.chunk
                out += self.chunk
            cum += out - q
            if k >= 8:  # past start-up
                lo = cum if lo is None else min(lo, cum)
                hi = cum if hi is None else max(hi, cum)
        return int((hi - lo) * 10)


MODES = {
    "fast": Mode("fast", "Low latency (40 ms model)", "meanvc2_40ms_40ms.safetensors", "config_40ms_40ms.json",
                 "fastu2pp_80ms.pt", 11, 8, 4, 4, 2, chunk=4),
    "quality": Mode("quality", "Quality (120 ms model)", "meanvc2_120ms_40ms.safetensors", "config_120ms_40ms.json",
                    "fastu2pp_160ms.pt", 19, 16, 8, 8, 4, chunk=12),
}


def pick_device(pref: str = "auto") -> str:
    if pref == "auto":
        return "cuda" if torch.cuda.is_available() else "cpu"
    if pref == "cuda" and not torch.cuda.is_available():
        log.warning("CUDA requested but not available - using CPU")
        return "cpu"
    return pref


_vocoders: dict[str, torch.jit.ScriptModule] = {}
_vocoder_lock = threading.Lock()


class VocosDecode:
    """Vocos decode re-expressed so it can be CUDA-graph captured.

    The TorchScript vocoder ends with `assert (window_envelope > 1e-11).all()`, a GPU->CPU sync that
    graph capture forbids. Everything else is reproduced op for op (backbone, magnitude/phase head,
    "same"-padding iSTFT via irfft + overlap-add fold); the window envelope only depends on the
    frame count, so it is computed - and checked - once per length, outside any graph."""

    def __init__(self, vocoder):
        self.v = vocoder
        ist = vocoder.head.istft
        self.padding = str(ist.padding)
        self.n_fft, self.hop, self.win = int(ist.n_fft), int(ist.hop_length), int(ist.win_length)
        self.pad = (self.win - self.hop) // 2
        self._env: dict[tuple, torch.Tensor] = {}

    @property
    def capturable(self) -> bool:
        return self.padding == "same" or (self.padding == "center" and self.win == self.n_fft)

    def _span(self, T: int) -> tuple[int, int, int]:
        """(overlap-add length, first kept sample, last kept sample)"""
        if self.padding == "same":
            size = (T - 1) * self.hop + self.win
            return size, self.pad, size - self.pad
        size = self.n_fft + self.hop * (T - 1)  # torch.istft(center=True), default length
        start = self.n_fft // 2
        return size, start, start + self.hop * (T - 1)

    def envelope(self, T: int, device) -> torch.Tensor:
        key = (T, str(device))
        if key not in self._env:
            w = self.v.head.istft.window.to(device)
            size, a, b = self._span(T)
            wsq = torch.square(w).expand(1, T, -1).transpose(1, 2)
            env = F.fold(wsq, (1, size), (1, self.win), stride=(1, self.hop)).squeeze()[a:b]
            if not bool(torch.all(env > 1e-11)):
                raise RuntimeError("vocoder window envelope is degenerate")
            self._env[key] = env
        return self._env[key]

    def __call__(self, mel: torch.Tensor) -> torch.Tensor:
        if not self.capturable:
            return self.v.decode(mel)
        h = self.v.head
        x = self.v.backbone(mel, None)
        x = h.out(x).transpose(1, 2)
        mag, p = torch.chunk(x, 2, 1)
        mag = torch.clamp(torch.exp(mag), max=100.0)
        spec = torch.complex(mag * torch.cos(p), mag * torch.sin(p))
        T = spec.shape[-1]
        frames = torch.fft.irfft(spec, self.n_fft, dim=1, norm="backward") * h.istft.window[None, :, None]
        size, a, b = self._span(T)
        y = F.fold(frames, (1, size), (1, self.win), stride=(1, self.hop))[:, 0, 0, a:b]
        return y / self.envelope(T, mel.device)


def _load_vocoder(models_dir: str, device: str):
    with _vocoder_lock:
        if device not in _vocoders:
            voc = torch.jit.load(os.path.join(models_dir, "vocos.pt"), map_location="cpu")
            voc.eval()
            _vocoders[device] = voc.to(device)
        return _vocoders[device]


class Models:
    """Weights for one mode. Thread-safe to share; each Stream holds its own state."""

    def __init__(self, mode: str = "fast", device: str = "auto", models_dir: str = DEFAULT_MODELS_DIR):
        self.mode = MODES[mode]
        self.device = pick_device(device)
        # the ASR encoder runs on the CPU; 4 threads measured best (lowest mean and p99) - more
        # threads only add wake-up jitter
        torch.set_num_threads(max(1, min(4, os.cpu_count() or 4)))
        if self.device == "cuda":
            # upstream: cuDNN conv kernels drift from the training numerics
            torch.backends.cudnn.enabled = False
        t0 = time.perf_counter()
        m = self.mode
        # Fast-U2++ ASR (TorchScript). Runs on CPU like upstream: tiny per-call work, where a
        # GPU round-trip costs more than it saves.
        self.asr = torch.jit.load(os.path.join(models_dir, m.asr_ckpt), map_location="cpu")
        self.asr.eval()
        with open(os.path.join(PKG, m.vc_config), encoding="utf-8") as f:
            cfg = json.load(f)
        self.vc = DiT(**cfg["model"])
        from safetensors.torch import load_file

        sd = load_file(os.path.join(models_dir, m.vc_ckpt))
        res = self.vc.load_state_dict(sd, strict=False)
        # cache_embed exists in the runtime DiT but is only used with a mel prompt cache (never in
        # streaming, cache=None), and the released checkpoints don't contain it.
        missing = [k for k in res.missing_keys if not k.startswith("cache_embed.")]
        if missing or res.unexpected_keys:
            raise RuntimeError(f"{m.vc_ckpt}: weight mismatch - missing {missing[:5]}, "
                               f"unexpected {res.unexpected_keys[:5]}")
        self.vc.float().eval().to(self.device)
        # Longest KV cache any layer keeps ((t_p + 1) chunks). RoPE depends only on relative
        # positions and the cache stores un-rotated keys, so a CONSTANT position offset this large
        # gives the same attention as upstream's ever-growing offset - and static shapes, which is
        # what makes CUDA-graph replay possible (and removes upstream's 40 s cache reset).
        self.cache_lens = [(blk.attn.processor.t_p + 1) * m.chunk for blk in self.vc.transformer_blocks]
        self.rope_offset = max(self.cache_lens)
        self.vocoder = _load_vocoder(models_dir, self.device)
        self.vocos = VocosDecode(self.vocoder)
        log.info("loaded %s on %s in %.1fs", m.key, self.device, time.perf_counter() - t0)

    def voice(self, embedding: np.ndarray):
        """Speaker embedding [256] -> (spk tensor [1,256], precomputed timbre memory)."""
        spk = torch.as_tensor(np.asarray(embedding, dtype=np.float32).reshape(1, -1), device=self.device)
        with torch.no_grad():
            gtm = self.vc.gtm(spk)
        return spk, gtm


class Stream:
    """One streaming conversion. push() any amount of 16 kHz float32 audio, get converted audio back.

    Output is sample-aligned with input: output sample i corresponds to input sample i, and
    `pending` samples (the pipeline's look-ahead) are still inside the caches."""

    ASR_OFFSET_WRAP = 4000

    def __init__(self, models: Models, embedding: np.ndarray, steps: int = 2, seed: int | None = None,
                 graph: bool | None = None):
        self.m = models
        self.mode = models.mode
        self.dev = models.device
        self.steps = int(max(1, min(4, steps)))
        self.gen = torch.Generator(device=self.dev)
        if seed is not None:
            self.gen.manual_seed(seed)
        else:
            self.gen.seed()
        # CUDA graph of one DiT step: the eager step is launch-bound (~400 tiny kernels, ~15 ms);
        # the replay is ~1 ms. Captured once the KV cache reaches its steady-state size.
        self.use_graph = (self.dev == "cuda") if graph is None else (graph and self.dev == "cuda")
        self._g = None
        self._g_live = False
        self._vg = None  # vocoder graph
        self.spk = self.gtm = None
        self.set_voice(embedding)
        # vocoder overlap-add (same constants as upstream)
        self.voc_overlap = 2
        self.wav_overlap = HOP
        self.wav_pad = (self.voc_overlap - 1) * HOP - self.wav_overlap
        self.fade_out = np.linspace(1, 0, self.wav_overlap, dtype=np.float32)
        self.fade_in = np.linspace(0, 1, self.wav_overlap, dtype=np.float32)
        self._w4 = torch.tensor([0.25, 0.5, 0.75, 1.0]).view(1, 1, 4, 1)
        self.reset()

    # ------------------------------------------------------------------ state
    def set_voice(self, embedding: np.ndarray):
        spk, gtm = self.m.voice(embedding)
        if self._g is not None:  # the graph reads these exact buffers
            self.spk.copy_(spk)
            self.gtm[0].copy_(gtm[0])
            self.gtm[1].copy_(gtm[1])
        else:
            self.spk, self.gtm = spk, gtm

    def reset(self):
        m = self.mode
        self.samples_cache = np.zeros(0, dtype=np.float32)
        self.frames_done = 0
        self.frame_cache = None
        self.enc_cache = None
        self.asr_offset = m.asr_offset_init
        self.asr_att = torch.zeros(6, 4, m.asr_cache, 128)
        self.asr_cnn = torch.zeros(6, 1, 256, 8)
        self.kv = None
        self._g_live = False  # graph (if any) resumes once the cache is full again
        self.noise_cache = None
        self.voc_cache = None
        self.last_wav = None
        self.bn_buf = None
        self.n_in = 0
        self.n_out = 0
        self.last_timing = {}

    @property
    def pending(self) -> int:
        """Input samples not yet returned as output (pipeline delay, in samples)."""
        return self.n_in - self.n_out

    # ------------------------------------------------------------------ stages
    @torch.no_grad()
    def _encode(self, samples: np.ndarray):
        m = self.mode
        buf = np.concatenate((self.samples_cache, samples)) if self.samples_cache.size else samples
        # fbank in fixed-size groups: each frame only depends on its own 25 ms of samples, but the
        # batched FFT / filterbank matmul rounds differently for different batch sizes. Fixed groups
        # keep the output bit-identical however the input is chunked. Group sizes follow the ASR:
        # one full window first, then one stride at a time - so every frame is computed exactly
        # when the next ASR call needs it (no added latency).
        groups = []
        while True:
            n = m.bn_window if self.frames_done == 0 else m.bn_stride
            span = (n - 1) * HOP + 400
            if len(buf) < span:
                break
            groups.append(kaldi.fbank(torch.from_numpy(buf[:span] * 32768.0).unsqueeze(0), frame_length=25,
                                      frame_shift=10, snip_edges=True, num_mel_bins=80, energy_floor=0.0,
                                      dither=0.0, sample_frequency=SR))
            buf = buf[n * HOP:]
            self.frames_done += n
        self.samples_cache = buf
        if not groups:
            return None
        fb = torch.cat(groups, dim=0)
        if self.frame_cache is not None:
            fb = torch.cat([self.frame_cache, fb], dim=0)
        if self.asr_offset >= self.ASR_OFFSET_WRAP:
            self.asr_offset = max(self.asr_att.size(2), self.asr_offset - self.ASR_OFFSET_WRAP)
        outs, i = [], 0
        while i + m.bn_window <= fb.shape[0]:
            out, self.asr_att, self.asr_cnn = self.m.asr(
                fb[i:i + m.bn_window].unsqueeze(0),
                torch.tensor(self.asr_offset, dtype=torch.int64),
                torch.tensor(m.asr_cache, dtype=torch.int64),
                self.asr_att, self.asr_cnn)
            outs.append(out.squeeze(0))
            self.asr_offset += m.asr_offset_step
            i += m.bn_stride
        self.frame_cache = fb[i:]
        if not outs:
            return None
        bn = torch.cat(outs, 0).unsqueeze(0)  # [1, N, 256] at 40 ms
        n_new = bn.shape[1]
        # anchor = previous frame (first call: the first frame itself), so every call maps to the
        # same quarter-step grid whatever the input chunking is
        anchor = self.enc_cache if self.enc_cache is not None else bn[:, :1, :]
        bn = torch.cat([anchor, bn], 1)
        self.enc_cache = bn[:, -1:, :]
        # 40 ms -> 10 ms frames: each new frame f_k becomes 4 frames on the line from f_{k-1} to f_k
        # at 1/4, 2/4, 3/4, 4/4 - upstream's align_corners 5 -> 17 interpolation (same (1-w)a + wb
        # form), written out so the arithmetic is identical for any number of new frames, which
        # makes the output bit-for-bit independent of how the input was chunked.
        prev, cur = bn[:, :-1, None, :], bn[:, 1:, None, :]
        w = self._w4.to(bn.dtype)
        up = (1 - w) * prev + w * cur  # [1, n_new, 4, 256]
        return up.reshape(1, 4 * n_new, bn.shape[-1])

    def _kv_full(self) -> bool:
        return self.kv is not None and all(k.shape[2] == n for (k, _v), n in zip(self.kv, self.m.cache_lens))

    def _dit(self, x, t, r, cond, kv):
        return self.m.vc(x, t, r, cache=None, cond=cond, spks=self.spk, offset=self.m.rope_offset,
                         is_inference=True, kv_cache=kv, gtm_kv=self.gtm)

    def _capture(self):
        """Record one DiT step into a CUDA graph with static input/output buffers."""
        S = self.mode.chunk + self.mode.block
        self._gx = torch.zeros(1, S, 80, device=self.dev)
        self._gcond = torch.zeros(1, S, 256, device=self.dev)
        self._gt = torch.ones(1, device=self.dev)
        self._gr = torch.zeros(1, device=self.dev)
        self._gkv = [(k.clone(), v.clone()) for k, v in self.kv]
        self.spk = self.spk.clone()
        self.gtm = (self.gtm[0].clone(), self.gtm[1].clone())
        side = torch.cuda.Stream()
        side.wait_stream(torch.cuda.current_stream())
        with torch.cuda.stream(side):  # warm-up on a side stream, as CUDA-graph capture requires
            for _ in range(3):
                self._dit(self._gx, self._gt, self._gr, self._gcond, self._gkv)
        torch.cuda.current_stream().wait_stream(side)
        g = torch.cuda.CUDAGraph()
        with torch.cuda.graph(g, capture_error_mode="thread_local"):
            self._gu, self._gkv_out = self._dit(self._gx, self._gt, self._gr, self._gcond, self._gkv)
        self._g = g
        log.debug("captured DiT CUDA graph (%s)", self.mode.key)

    @torch.no_grad()
    def _vc(self, cond: torch.Tensor) -> torch.Tensor:
        m, n = self.mode, self.steps
        x = torch.randn(1, cond.shape[1], 80, device=self.dev, dtype=cond.dtype, generator=self.gen)
        if self.noise_cache is not None:
            x[:, :m.block, :] = self.noise_cache
        self.noise_cache = x[:, -m.block:, :].clone()
        dt = 1.0 / n
        if self.use_graph and not self._g_live and self._kv_full():
            try:
                if self._g is None:
                    self._capture()
                for (k, v), (kk, vv) in zip(self._gkv, self.kv):
                    k.copy_(kk)
                    v.copy_(vv)
                self._g_live = True
            except Exception:  # capture unsupported -> stay eager
                log.exception("CUDA graph capture failed; using eager mode")
                self.use_graph, self._g = False, None
        if self._g_live:
            self._gcond.copy_(cond)
            for i in range(n):
                t = 1.0 - i * dt
                self._gx.copy_(x)
                self._gt.fill_(t)
                self._gr.fill_(max(0.0, t - dt))
                self._g.replay()
                x = x - dt * self._gu
            for (k, v), (kk, vv) in zip(self._gkv, self._gkv_out):  # roll the cache forward
                k.copy_(kk)
                v.copy_(vv)
            self.kv = self._gkv
        else:
            new_kv = self.kv
            for i in range(n):
                t = 1.0 - i * dt
                tt = torch.full((1,), t, device=self.dev)
                rr = torch.full((1,), max(0.0, t - dt), device=self.dev)
                u, new_kv = self._dit(x, tt, rr, cond, self.kv)
                x = x - dt * u
            self.kv = new_kv
        return x[:, :m.chunk, :].transpose(1, 2)  # [1, 80, chunk]

    def _decode(self, mel: torch.Tensor) -> torch.Tensor:
        """Vocos decode; CUDA-graphed for the steady-state shape. A graph matters even more here
        than for the DiT: between bursts the GPU drops to its idle clock, and the eager vocoder
        (hundreds of small kernels) then takes ~11 ms instead of ~4."""
        steady = self.mode.chunk + self.voc_overlap
        dec = self.m.vocos
        if self.use_graph and dec.capturable and mel.shape[-1] == steady:
            if self._vg is None:
                self._vin = torch.zeros(1, 80, steady, device=self.dev)
                dec.envelope(steady, self.dev)  # computed + checked outside the graph
                side = torch.cuda.Stream()
                side.wait_stream(torch.cuda.current_stream())
                with torch.cuda.stream(side):
                    for _ in range(3):
                        dec(self._vin)
                torch.cuda.current_stream().wait_stream(side)
                g = torch.cuda.CUDAGraph()
                with torch.cuda.graph(g, capture_error_mode="thread_local"):
                    self._vout = dec(self._vin)
                self._vg = g
            self._vin.copy_(mel)
            self._vg.replay()
            return self._vout
        return dec(mel)

    @torch.no_grad()
    def _vocode(self, mel: torch.Tensor) -> np.ndarray:
        if self.voc_cache is not None:
            mel = torch.cat([self.voc_cache, mel], dim=-1)
        self.voc_cache = mel[:, :, -self.voc_overlap:]
        wav = self._decode((mel + 1) / 2).squeeze().float().cpu().numpy()
        if self.last_wav is not None:
            wav = wav[self.wav_pad:]
            front = self.last_wav * self.fade_out + wav[:self.wav_overlap] * self.fade_in
            out = np.concatenate([front, wav[self.wav_overlap:-self.wav_overlap]])
        else:
            out = wav[:-self.wav_overlap]
        self.last_wav = wav[-self.wav_overlap:]
        return out

    def _run_dit(self, final: bool = False) -> list[np.ndarray]:
        m = self.mode
        need = m.chunk + m.block
        parts = []
        while self.bn_buf is not None and self.bn_buf.shape[1] >= (m.chunk if final else need):
            if self.bn_buf.shape[1] >= need:
                cond = self.bn_buf[:, :need, :]
            else:  # end of file: repeat the last frame as look-ahead
                cur = self.bn_buf[:, :m.chunk, :]
                cond = torch.cat([cur, self.bn_buf[:, -1:, :].repeat(1, need - cur.shape[1], 1)], 1)
            self.bn_buf = self.bn_buf[:, m.chunk:, :]
            parts.append(self._vocode(self._vc(cond)))
        return parts

    # ------------------------------------------------------------------ API
    def push(self, samples: np.ndarray) -> np.ndarray:
        samples = np.ascontiguousarray(samples, dtype=np.float32)
        self.n_in += len(samples)
        t0 = time.perf_counter()
        bn = self._encode(samples)
        if bn is not None:
            bn = bn.to(self.dev)
            self.bn_buf = bn if self.bn_buf is None else torch.cat([self.bn_buf, bn], 1)
        t1 = time.perf_counter()
        parts = self._run_dit()
        if parts:  # stage timings of the last push that produced audio (diagnostics)
            self.last_timing = {"encode_ms": (t1 - t0) * 1000, "dit_vocoder_ms": (time.perf_counter() - t1) * 1000,
                                "graph": self._g_live}
        if not parts:
            return np.zeros(0, dtype=np.float32)
        out = np.concatenate(parts)
        self.n_out += len(out)
        return out

    def flush(self) -> np.ndarray:
        """End of input: drain everything (file conversion only)."""
        m = self.mode
        # pad with silence so the ASR emits its last frames, then drain the DiT buffer
        tail = self.push(np.zeros(HOP * (m.bn_window + m.bn_stride), dtype=np.float32))
        parts = [tail, *self._run_dit(final=True)]
        if self.bn_buf is not None and self.bn_buf.shape[1] > 0:
            n_rem = self.bn_buf.shape[1]
            last = self.bn_buf[:, -1:, :]
            cur = last.repeat(1, m.chunk, 1)
            cur[:, :n_rem, :] = self.bn_buf
            self.bn_buf = None
            parts.append(self._vocode(self._vc(torch.cat([cur, last.repeat(1, m.block, 1)], 1))))
        if self.last_wav is not None:
            parts.append(self.last_wav)
            self.last_wav = None
        out = np.concatenate([p for p in parts if len(p)]) if parts else np.zeros(0, np.float32)
        self.n_out += len(out) - len(tail)
        return out


def convert_array(models: Models, embedding: np.ndarray, audio16k: np.ndarray, steps: int = 2,
                  seed: int = 1234, block: int = 2560, lock: threading.Lock | None = None) -> np.ndarray:
    """Offline conversion through the same streaming path; output has the input's length."""
    st = Stream(models, embedding, steps=steps, seed=seed)
    out = []
    for i in range(0, len(audio16k), block):
        if lock:
            with lock:
                out.append(st.push(audio16k[i:i + block]))
        else:
            out.append(st.push(audio16k[i:i + block]))
    if lock:
        with lock:
            out.append(st.flush())
    else:
        out.append(st.flush())
    y = np.concatenate(out) if out else np.zeros(0, np.float32)
    n = len(audio16k)
    return y[:n] if len(y) >= n else np.pad(y, (0, n - len(y)))


# ============================================================================ speaker encoder


class SpeakerEncoder:
    """WavLM-Large + ECAPA-TDNN -> 256-d voice embedding. Heavy (~1.2 GB): load, use, close()."""

    MAX_SEG_S = 20.0

    def __init__(self, device: str = "auto", models_dir: str = DEFAULT_MODELS_DIR):
        from meanvc2.speaker import init_speaker_model

        self.device = pick_device(device)
        t0 = time.perf_counter()
        self.model = init_speaker_model(os.path.join(models_dir, "wavlm_large_finetune.pth"), self.device,
                                        wavlm_config=os.path.join(PKG, "wavlm_large_cfg.json"))
        log.info("speaker encoder ready on %s in %.1fs", self.device, time.perf_counter() - t0)

    @torch.no_grad()
    def embed(self, audio16k: np.ndarray) -> np.ndarray:
        seg = int(self.MAX_SEG_S * SR)
        embs, weights = [], []
        for i in range(0, len(audio16k), seg):
            piece = audio16k[i:i + seg]
            if len(piece) < SR and embs:  # fold a short tail into the previous segments
                break
            x = torch.from_numpy(np.ascontiguousarray(piece, dtype=np.float32)).unsqueeze(0).to(self.device)
            embs.append(self.model(x).squeeze(0).float().cpu().numpy())
            weights.append(len(piece))
        return np.average(np.stack(embs), axis=0, weights=weights).astype(np.float32)

    def close(self):
        self.model = None
        if self.device == "cuda":
            torch.cuda.empty_cache()
