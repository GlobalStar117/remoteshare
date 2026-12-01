"""Output formats: TXT (readable), SRT / VTT (subtitles with speakers), JSON (everything, with word times)."""
from __future__ import annotations

import json
import re

from .align import Turn

CUE_MAX_S = 7.0
CUE_MAX_CHARS = 90


def ts(s: float) -> str:
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _sub_ts(s: float, sep: str) -> str:
    ms = int(round(s * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    sec, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{sec:02d}{sep}{ms:03d}"


def to_txt(turns: list[Turn], names: list[str], meta: dict) -> str:
    head = [f"Transcript: {meta['file']}",
            f"Duration: {ts(meta['duration'])} | Speakers: {meta['speakers']} | Language: {meta['language']}"]
    if meta["speakers"] > 1:
        head.append("Speaker labels are assigned automatically from the voices; check them before quoting anyone.")
    body = [f"[{ts(t.start)}] {names[t.speaker]}:\n{t.text}\n" for t in turns]
    return "\n".join(head) + "\n\n" + "\n".join(body)


def cues(turns: list[Turn]) -> list[tuple[float, float, int, str]]:
    """Split turns into subtitle cues (<= 7 s, <= 90 chars), preferring sentence ends."""
    out = []
    for t in turns:
        cur = []
        for w in t.words:
            cur.append(w)
            text = "".join(x.text for x in cur).strip()
            sentence_end = bool(re.search(r"[.!?]$", w.text.strip()))
            too_long = (w.end - cur[0].start) >= CUE_MAX_S or len(text) >= CUE_MAX_CHARS
            if too_long or (sentence_end and len(text) >= 40):
                out.append((cur[0].start, w.end, t.speaker, text))
                cur = []
        if cur:
            out.append((cur[0].start, cur[-1].end, t.speaker, "".join(x.text for x in cur).strip()))
    return out


def to_srt(turns: list[Turn], names: list[str], multi: bool) -> str:
    lines = []
    for i, (a, b, spk, text) in enumerate(cues(turns), 1):
        label = f"[{names[spk]}] " if multi else ""
        lines.append(f"{i}\n{_sub_ts(a, ',')} --> {_sub_ts(b, ',')}\n{label}{text}\n")
    return "\n".join(lines)


def to_vtt(turns: list[Turn], names: list[str], multi: bool) -> str:
    lines = ["WEBVTT", ""]
    for a, b, spk, text in cues(turns):
        voice = f"<v {names[spk]}>" if multi else ""
        lines.append(f"{_sub_ts(a, '.')} --> {_sub_ts(b, '.')}\n{voice}{text}\n")
    return "\n".join(lines)


def to_json(turns: list[Turn], names: list[str], meta: dict) -> str:
    return json.dumps({
        **meta,
        "speaker_names": names,
        "turns": [{"speaker": names[t.speaker], "start": round(t.start, 2), "end": round(t.end, 2), "text": t.text,
                   # "word" keeps Whisper's leading space, so "".join(words) rebuilds the text exactly
                   "words": [{"start": round(w.start, 2), "end": round(w.end, 2), "word": w.text,
                              "prob": round(w.prob, 3)} for w in t.words]} for t in turns],
    }, ensure_ascii=False, indent=1)


WRITERS = {"txt", "srt", "vtt", "json"}
