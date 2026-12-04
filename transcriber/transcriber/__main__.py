"""python -m transcriber FILE [FILE ...] [options]  -> FILE.transcript.txt / .srt / .vtt / .json"""
from __future__ import annotations

import argparse
import os
import sys
import time

from . import __version__, align, audio, formats, models


def _bar(label: str):
    """Progress on one console line; at most once a second, and only when a person is watching."""
    t0 = time.time()
    last = [0.0]
    tty = sys.stdout.isatty()

    def cb(done, total):
        now = time.time()
        if not tty or now - last[0] < 1.0:
            return
        last[0] = now
        pct = 100 * done / total if total else 100
        sys.stdout.write(f"\r  {label} {pct:5.1f}%  ({now - t0:4.0f}s)")
        sys.stdout.flush()
    return cb


def run(path: str, a) -> list[str]:
    name = os.path.basename(path)
    print(f"\n{name}")
    t0 = time.time()
    x = audio.load(path)
    dur = len(x) / audio.SR
    print(f"  {formats.ts(dur)} of audio")

    from .asr import transcribe

    lang = None if a.language == "auto" else a.language
    tr = transcribe(x, model=a.model, language=lang, device="cpu" if a.cpu else "auto",
                    progress=_bar("transcribing"))
    print(f"\r  transcribed: {len(tr.words)} words, language {tr.language} ({tr.language_prob:.0%})"
          f"  [{time.time() - t0:.0f}s]")
    if not tr.words:
        print("  no speech found")
        return []

    if a.speakers == "1" or a.no_speakers:
        for w in tr.words:
            w.speaker = 0
        nspk = 1
    else:
        from .diarize import diarize

        t1 = time.time()
        segs = diarize(x, None if a.speakers == "auto" else int(a.speakers), a.threshold, _bar("finding speakers"),
                       fast=a.fast)
        align.assign_speakers(tr.words, segs)
        align.smooth(tr.words)  # 1. drop mid-sentence flickers
        align.refine_boundaries(tr.words)  # 2. move each speaker change to the nearest natural break
        align.smooth(tr.words)  # 3. clean up anything step 2 left behind
        nspk = align.renumber(tr.words)
        print(f"\r  speakers: {nspk} found  [{time.time() - t1:.0f}s]" + " " * 20)

    names = [f"Speaker {i + 1}" for i in range(nspk)]
    if a.names:
        for i, n in enumerate(n.strip() for n in a.names.split(",")):
            if i < nspk and n:
                names[i] = n
    turns = align.turns(tr.words)
    meta = {"file": name, "duration": round(dur, 2), "language": tr.language, "speakers": nspk,
            "model": a.model, "tool": f"transcriber {__version__}"}

    out_dir = a.out_dir or os.path.dirname(os.path.abspath(path))
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.join(out_dir, os.path.splitext(name)[0] + ".transcript")
    written = []
    multi = nspk > 1
    for fmt in a.formats:
        body = {"txt": lambda: formats.to_txt(turns, names, meta),
                "srt": lambda: formats.to_srt(turns, names, multi),
                "vtt": lambda: formats.to_vtt(turns, names, multi),
                "json": lambda: formats.to_json(turns, names, meta)}[fmt]()
        p = f"{stem}.{fmt}"
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(body)
        written.append(p)
    talk = {}
    for t in turns:
        talk[names[t.speaker]] = talk.get(names[t.speaker], 0) + (t.end - t.start)
    print("  talk time: " + ", ".join(f"{k} {v / 60:.1f} min" for k, v in talk.items()))
    print(f"  done in {time.time() - t0:.0f}s:")
    for p in written:
        print(f"    {p}")
    return written


def main():
    ap = argparse.ArgumentParser(prog="transcribe", description="Transcribe audio/video with speaker labels (all local).")
    ap.add_argument("files", nargs="*", help="audio or video files")
    ap.add_argument("--speakers", default="auto", help="auto (default) or the exact number of speakers, e.g. 2")
    ap.add_argument("--names", default="", help='rename speakers in order of first appearance, e.g. "Alex,Kato"')
    ap.add_argument("--language", default="auto", help="auto, or a code such as en, ja, zh")
    ap.add_argument("--model", default="large-v3-turbo", help="Whisper model (large-v3-turbo, large-v3, medium, ...)")
    ap.add_argument("--formats", default="txt,srt", help="any of txt,srt,vtt,json or 'all' (default txt,srt)")
    ap.add_argument("--out-dir", default="", help="where to write (default: next to each input file)")
    ap.add_argument("--threshold", type=float, default=0.5,
                    help="speaker clustering threshold when --speakers auto (lower = more speakers)")
    ap.add_argument("--no-speakers", action="store_true", help="skip speaker detection")
    ap.add_argument("--fast", action="store_true", help="faster speaker detection (~2.4x), slightly less precise")
    ap.add_argument("--cpu", action="store_true", help="run Whisper on the CPU")
    ap.add_argument("--download-models", action="store_true", help="fetch the speaker models and exit")
    a = ap.parse_args()
    a.formats = sorted(formats.WRITERS) if a.formats == "all" else [f.strip() for f in a.formats.split(",") if f.strip()]
    bad = [f for f in a.formats if f not in formats.WRITERS]
    if bad:
        ap.error(f"unknown format(s): {', '.join(bad)}")
    if a.speakers != "auto" and not a.speakers.isdigit():
        ap.error("--speakers must be auto or a number")
    if a.download_models:
        models.ensure()
        print("speaker models ready in", models.MODELS)
        return
    if not a.files:
        ap.print_help()
        return
    failed = 0
    for f in a.files:
        try:
            run(f, a)
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"\n  ERROR: {e}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
