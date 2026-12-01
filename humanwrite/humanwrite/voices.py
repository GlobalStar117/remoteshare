"""Voice library: a person's writing samples turned into a voice card the writer and editor follow."""
from __future__ import annotations

import json
import os
import re
import time
import uuid

from .lint import metrics

PROFILE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["summary", "sentences", "openings_and_transitions", "punctuation", "vocabulary", "tone",
                 "person", "formatting", "quirks", "do", "avoid", "excerpts"],
    "properties": {
        "summary": {"type": "string"},
        "sentences": {"type": "string"},
        "openings_and_transitions": {"type": "string"},
        "punctuation": {"type": "string"},
        "vocabulary": {"type": "string"},
        "tone": {"type": "string"},
        "person": {"type": "string"},
        "formatting": {"type": "string"},
        "quirks": {"type": "array", "items": {"type": "string"}},
        "do": {"type": "array", "items": {"type": "string"}},
        "avoid": {"type": "array", "items": {"type": "string"}},
        "excerpts": {"type": "array", "items": {"type": "string"}},
    },
}

MIN_SAMPLE_WORDS = 150


class VoiceStore:
    def __init__(self, root: str):
        self.root = root
        os.makedirs(root, exist_ok=True)

    def _path(self, vid: str) -> str:
        if not re.fullmatch(r"[a-z0-9-]{1,64}", vid or ""):
            raise KeyError(vid)
        return os.path.join(self.root, vid + ".json")

    def list(self) -> list[dict]:
        out = []
        for fn in sorted(os.listdir(self.root)):
            if fn.endswith(".json"):
                try:
                    with open(os.path.join(self.root, fn), encoding="utf-8") as f:
                        v = json.load(f)
                    v.pop("samples", None)
                    out.append(v)
                except (OSError, ValueError):
                    pass
        return sorted(out, key=lambda v: v.get("created", 0))

    def get(self, vid: str) -> dict:
        try:
            with open(self._path(vid), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, KeyError):
            raise KeyError(vid)

    def save(self, name: str, samples: list[str], card: dict, notes: str = "") -> dict:
        joined = "\n\n".join(samples)
        stats = metrics(joined)
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32] or "voice"
        vid = f"{slug}-{uuid.uuid4().hex[:6]}"
        v = {"id": vid, "name": name, "notes": notes, "created": time.time(), "sample_words": stats["words"],
             "stats": {k: stats[k] for k in ("avg_sentence_words", "sentence_variety", "dashes_per_1000_words",
                                              "contractions_per_100_words")},
             "card": card, "samples": samples}
        with open(self._path(vid), "w", encoding="utf-8") as f:
            json.dump(v, f, indent=2, ensure_ascii=False)
        v.pop("samples")
        return v

    def delete(self, vid: str):
        os.remove(self._path(vid))


def allows_dashes(voice: dict | None) -> bool:
    return bool(voice) and voice["stats"].get("dashes_per_1000_words", 0) >= 2.0


def voice_block(voice: dict | None) -> str:
    """The <voice> section handed to the writer, editor and reviewer."""
    if not voice:
        return ""
    c, s = voice["card"], voice["stats"]
    lines = [f'Voice card for "{voice["name"]}": {c["summary"]}',
             f"Sentences: {c['sentences']}",
             f"Openings and transitions: {c['openings_and_transitions']}",
             f"Punctuation: {c['punctuation']}",
             f"Vocabulary: {c['vocabulary']}",
             f"Tone: {c['tone']}",
             f"Person: {c['person']}",
             f"Formatting: {c['formatting']}"]
    if c.get("quirks"):
        lines.append("Quirks worth keeping: " + "; ".join(c["quirks"]))
    if c.get("do"):
        lines.append("Do: " + "; ".join(c["do"]))
    if c.get("avoid"):
        lines.append("Avoid: " + "; ".join(c["avoid"]))
    lines.append(f"Measured in their samples: about {s['avg_sentence_words']} words per sentence "
                 f"(variety {s['sentence_variety']}), {s['dashes_per_1000_words']} dashes per 1000 words "
                 f"(match this rate), {s['contractions_per_100_words']} contractions per 100 words.")
    ex = "".join(f"<example>\n{e.strip()}\n</example>\n" for e in c.get("excerpts", [])[:3] if e.strip())
    if ex:
        lines.append("Passages in this voice (match the style, never copy the content):\n<examples>\n" + ex + "</examples>")
    return "<voice>\n" + "\n".join(lines) + "\n</voice>"
