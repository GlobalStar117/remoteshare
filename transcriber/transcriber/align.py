"""Put words and speakers together: each word goes to the speaker who talks during it, then turns."""
from __future__ import annotations

import bisect
from dataclasses import dataclass, field

from .asr import Word

NEW_PARAGRAPH_GAP_S = 8.0  # same speaker, but a long silence: start a new block


@dataclass
class Turn:
    speaker: int
    start: float
    end: float
    words: list[Word] = field(default_factory=list)

    @property
    def text(self) -> str:
        t = "".join(w.text for w in self.words).strip()
        return t[:1].upper() + t[1:] if t else t


def assign_speakers(words: list[Word], segments: list[tuple[float, float, int]]) -> None:
    """Each word gets the speaker with the most overlap in time; words in gaps go to the nearest segment
    (within 1.5 s) or keep the previous word's speaker."""
    if not segments:
        for w in words:
            w.speaker = 0
        return
    starts = [s[0] for s in segments]
    max_len = max(e - s for s, e, _ in segments)
    prev = segments[0][2]
    for w in words:
        lo = bisect.bisect_left(starts, w.start - max_len)
        hi = bisect.bisect_right(starts, w.end)
        overlap: dict[int, float] = {}
        for s, e, spk in segments[lo:hi]:
            o = min(e, w.end) - max(s, w.start)
            if o > 0:
                overlap[spk] = overlap.get(spk, 0.0) + o
        if overlap:
            w.speaker = max(overlap, key=overlap.get)
        else:
            mid = (w.start + w.end) / 2
            near = min(segments, key=lambda x: 0 if x[0] <= mid <= x[1] else min(abs(mid - x[0]), abs(mid - x[1])))
            dist = min(abs(mid - near[0]), abs(mid - near[1]))
            w.speaker = near[2] if dist <= 1.5 else prev
        prev = w.speaker


REFINE_WINDOW = 3  # words either side of a speaker change that the boundary may move


def _boundary_score(words: list[Word], j: int) -> float:
    """How natural it is for a new speaker to start at word j: the pause before it, plus a bonus when
    the previous word ends a sentence (or a clause)."""
    gap = max(0.0, words[j].start - words[j - 1].end)
    prev = words[j - 1].text.strip()
    bonus = 0.3 if prev.endswith((".", "?", "!")) else 0.08 if prev.endswith((",", ";", ":")) else 0.0
    return gap + bonus


def refine_boundaries(words: list[Word]) -> None:
    """Speaker-change times and Whisper's word times disagree by a word or two, which produces
    "...for this / Call." or "Got / It. Got it.". Move each change to the most natural point within a few
    words: the longest pause, preferring a sentence end."""
    i = 1
    while i < len(words):
        if words[i].speaker == words[i - 1].speaker:
            i += 1
            continue
        a, b = words[i - 1].speaker, words[i].speaker
        lo = i
        while lo - 1 >= 1 and i - (lo - 1) <= REFINE_WINDOW and words[lo - 1].speaker == a:
            lo -= 1
        hi = i
        while hi + 1 < len(words) and (hi + 1) - i <= REFINE_WINDOW and words[hi].speaker == b:
            hi += 1
        best = max(range(lo, hi + 1), key=lambda j: (_boundary_score(words, j) + (0.02 if j == i else 0.0)))
        for k in range(min(best, i), max(best, i)):
            words[k].speaker = a if k < best else b
        i = max(best, i) + 1


def smooth(words: list[Word]) -> None:
    """Fix short flickers in the middle of someone's sentence: a run of up to three words of another
    speaker with no real pause on either side is almost always a boundary error, not an interjection."""
    i = 0
    while i < len(words):
        j = i
        while j < len(words) and words[j].speaker == words[i].speaker:
            j += 1
        if 0 < i and j < len(words) and words[i - 1].speaker == words[j].speaker:
            dur = words[j - 1].end - words[i].start
            gap_before = words[i].start - words[i - 1].end
            gap_after = words[j].start - words[j - 1].end
            ends_sentence = words[j - 1].text.strip().endswith((".", "?", "!"))
            if j - i <= 3 and dur < 1.2 and gap_before < 0.25 and gap_after < 0.25 and not ends_sentence:
                for k in range(i, j):
                    words[k].speaker = words[i - 1].speaker
        i = j


def renumber(words: list[Word]) -> int:
    """Speakers numbered by first appearance (0, 1, ...). Returns the speaker count."""
    order: dict[int, int] = {}
    for w in words:
        if w.speaker not in order:
            order[w.speaker] = len(order)
        w.speaker = order[w.speaker]
    return len(order)


def turns(words: list[Word]) -> list[Turn]:
    out: list[Turn] = []
    for w in words:
        if out and out[-1].speaker == w.speaker and w.start - out[-1].end < NEW_PARAGRAPH_GAP_S:
            out[-1].words.append(w)
            out[-1].end = w.end
        else:
            out.append(Turn(w.speaker, w.start, w.end, [w]))
    return out
