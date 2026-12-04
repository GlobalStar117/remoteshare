"""LiveVoice self-test: correctness + speed of the streaming converter on this machine.

    .venv\\Scripts\\python.exe tests\\selftest.py --source speech.wav --target voice_sample.wav [--out outdir]

Checks
  1. output length == input length (sample-aligned streaming)
  2. chunk-size invariance: random 10-75 ms pushes give the same audio as 160 ms pushes
  3. long run past 40 s (upstream's cache reset point): no NaN, no level jump there
  4. speed: worst/mean time per conversion step vs the real-time budget, per mode and device
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from audio import SR, load_audio, wav_bytes  # noqa: E402
from meanvc import MODES, Models, SpeakerEncoder, Stream, convert_array  # noqa: E402


def stream_with(models, emb, x, sizes, seed=7):
    st = Stream(models, emb, steps=2, seed=seed)
    out, i, k = [], 0, 0
    while i < len(x):
        n = sizes[k % len(sizes)]
        out.append(st.push(x[i:i + n]))
        i += n
        k += 1
    return np.concatenate(out), st


def timing(models, emb, seconds=20.0, push_ms=10):
    st = Stream(models, emb, steps=2, seed=1)
    rng = np.random.default_rng(0)
    x = (rng.standard_normal(int(SR * seconds)) * 0.05).astype(np.float32)
    n = SR * push_ms // 1000
    for i in range(0, SR, n):  # warm-up
        st.push(x[i:i + n])
    st.reset()
    burst = []
    for i in range(0, len(x), n):
        t0 = time.perf_counter()
        y = st.push(x[i:i + n])
        dt = (time.perf_counter() - t0) * 1000
        if len(y):
            burst.append(dt)
    b = np.array(burst)
    return float(b.mean()), float(np.percentile(b, 99)), float(b.max())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True)
    ap.add_argument("--target", required=True)
    ap.add_argument("--out", default="")
    ap.add_argument("--devices", default="cuda,cpu")
    a = ap.parse_args()
    src = load_audio(a.source)
    tgt = load_audio(a.target)
    ok = True

    enc = SpeakerEncoder("auto")
    emb = enc.embed(tgt)
    enc.close()
    print(f"target embedding: dim={emb.shape[0]} norm={np.linalg.norm(emb):.2f}")

    for dev in a.devices.split(","):
        import torch

        if dev == "cuda" and not torch.cuda.is_available():
            print("cuda: not available, skipped")
            continue
        for key, mode in MODES.items():
            m = Models(key, dev)
            tag = f"[{dev}/{key}]"
            # 1. length
            y = convert_array(m, emb, src, steps=2, seed=7)
            same_len = len(y) == len(src)
            ok &= same_len
            finite = bool(np.all(np.isfinite(y)))
            ok &= finite
            print(f"{tag} length {len(y)} vs {len(src)}: {'OK' if same_len else 'FAIL'}; finite: {finite}; "
                  f"out rms {20 * np.log10(np.sqrt(np.mean(y ** 2)) + 1e-9):.1f} dB")
            if a.out:
                os.makedirs(a.out, exist_ok=True)
                with open(os.path.join(a.out, f"converted_{dev}_{key}.wav"), "wb") as f:
                    f.write(wav_bytes(y))
            # 2. chunk invariance
            y1, _ = stream_with(m, emb, src, [2560])
            rng = np.random.default_rng(3)
            y2, _ = stream_with(m, emb, src, list(rng.integers(160, 1200, 64)))
            n = min(len(y1), len(y2))
            d = y1[:n] - y2[:n]
            # float rounding (interpolation grid, GPU kernels) is fine; anything audible is not
            snr = 20 * np.log10((np.sqrt(np.mean(y1[:n] ** 2)) + 1e-9) / (np.sqrt(np.mean(d ** 2)) + 1e-12))
            exact = len(y1) == len(y2) and not np.any(d)
            inv = exact or (snr > 40 and abs(len(y1) - len(y2)) <= 2560)
            ok &= inv
            what = "bit-identical" if exact else f"signal/difference {snr:.0f} dB, peak diff {np.max(np.abs(d)):.1e}"
            print(f"{tag} chunk invariance: {what} ({len(y1)} vs {len(y2)} samples): {'OK' if inv else 'FAIL'}")
            # 3. long run past 40 s
            long = np.tile(src, int(np.ceil(55 * SR / len(src))))[:55 * SR]
            yl, st = stream_with(m, emb, long, [1280])
            wrap = 40 * SR  # upstream reset its attention cache here; LiveVoice must stay smooth
            lvl = lambda s, a_, b_: float(np.sqrt(np.mean(s[a_:b_] ** 2)) + 1e-6)  # noqa: E731
            # level change over the 40 s mark, output vs input (the input may itself pause there)
            win = 3200
            out_j = 20 * np.log10(lvl(yl, wrap, wrap + win) / lvl(yl, wrap - win, wrap))
            in_j = 20 * np.log10(lvl(long, wrap, wrap + win) / lvl(long, wrap - win, wrap))
            stable = bool(np.all(np.isfinite(yl))) and len(yl) > 50 * SR and abs(out_j - in_j) < 10
            ok &= stable
            print(f"{tag} 55 s run: {len(yl) / SR:.1f} s out, level change at 40 s: output {out_j:+.1f} dB vs "
                  f"input {in_j:+.1f} dB: {'OK' if stable else 'FAIL'}")
            # 4. speed
            mean, p99, mx = timing(m, emb)
            budget = mode.quantum_ms
            fast_enough = p99 < budget * 0.8
            ok &= fast_enough or dev == "cpu"
            print(f"{tag} step time mean {mean:.1f} ms, p99 {p99:.1f} ms, max {mx:.1f} ms; budget {budget} ms "
                  f"-> load {mean / budget * 100:.0f}% {'OK' if fast_enough else 'TOO SLOW'}")
            del m
    print("\nRESULT:", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
