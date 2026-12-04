"""The writer agent: draft -> audit -> rewrite -> verify (-> repair), with a report.

Levels
  light     one model call: write or rewrite with the catalog in mind, then the rule check; a quick
            repair only if a strong tell survives
  standard  audit (model + rules) -> rewrite -> verify meaning and style -> up to 1 repair
  deep      as standard, with more thinking on the rewrite and up to 2 repairs
"""
from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import AsyncIterator

from . import lint as lintmod
from .backends import Backend, BackendError, CallResult
from .config import DATA_DIR, Settings
from .voices import PROFILE_SCHEMA, VoiceStore, allows_dashes, voice_block

log = logging.getLogger("humanwrite.pipeline")
PROMPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts")

LEVELS = ("light", "standard", "deep")
REGISTERS = ("auto", "casual", "professional", "academic", "technical", "creative", "reference")
MAX_REPAIRS = {"light": 1, "standard": 1, "deep": 2}

AUDIT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["register", "summary", "findings", "facts"],
    "properties": {
        "register": {"type": "string", "enum": list(REGISTERS[1:])},
        "summary": {"type": "string"},
        "findings": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["pattern", "quote", "severity", "fix"],
            "properties": {"pattern": {"type": "integer", "minimum": 1, "maximum": 26},
                           "quote": {"type": "string"},
                           "severity": {"type": "string", "enum": ["strong", "medium", "weak"]},
                           "fix": {"type": "string"}}}},
        "facts": {"type": "array", "items": {"type": "string"}},
    },
}
VERIFY_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["lost", "changed", "added", "remaining", "voice_match", "verdict", "repair_notes"],
    "properties": {
        "lost": {"type": "array", "items": {"type": "string"}},
        "changed": {"type": "array", "items": {"type": "string"}},
        "added": {"type": "array", "items": {"type": "string"}},
        "remaining": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["pattern", "quote"],
            "properties": {"pattern": {"type": "integer", "minimum": 1, "maximum": 26}, "quote": {"type": "string"}}}},
        "voice_match": {"type": "string", "enum": ["good", "partial", "poor", "n/a"]},
        "verdict": {"type": "string", "enum": ["pass", "repair"]},
        "repair_notes": {"type": "string"},
    },
}

STAGE_PROMPTS = {  # stage -> files composing its static system prompt (reference first, task last)
    "draft": ("catalog.md", "style.md", "writer.md"),
    "audit": ("catalog.md", "auditor.md"),
    "rewrite": ("catalog.md", "style.md", "rewriter.md"),
    "repair": ("catalog.md", "style.md", "rewriter.md"),
    "verify": ("catalog.md", "verifier.md"),
    "profile": ("profiler.md",),
}


@dataclass
class Options:
    level: str = "standard"
    register: str = "auto"
    voice_id: str | None = None
    formatting: str = "auto"  # auto | preserve | prose
    context: str = ""  # optional: audience, purpose, where the text will appear

    def validate(self):
        if self.level not in LEVELS:
            raise ValueError(f"level must be one of {', '.join(LEVELS)}")
        if self.register not in REGISTERS:
            raise ValueError(f"register must be one of {', '.join(REGISTERS)}")
        if self.formatting not in ("auto", "preserve", "prose"):
            raise ValueError("formatting must be auto, preserve or prose")


@dataclass
class Run:
    """Bookkeeping for one request: stage timings, usage and the report."""
    stages: list = field(default_factory=list)
    t0: float = field(default_factory=time.time)

    def add(self, stage: str, res: CallResult):
        self.stages.append({"stage": stage, **res.usage()})

    def totals(self) -> dict:
        return {"total_seconds": round(time.time() - self.t0, 2),
                "total_cost_usd": round(sum(s["cost_usd"] for s in self.stages), 5),
                "total_output_tokens": sum(s["output_tokens"] for s in self.stages)}


_OUR_TAGS = re.compile(r"<(/?)(text|findings|facts|settings|voice|revision|previous_draft|problems|original|rewrite|"
                       r"conversation|turn|instructions|reply_context|samples|sample|examples|example)\b", re.I)
_ZW = "​"


def _x(s: str) -> str:
    """Neutralize look-alikes of our own tags inside user text, so input can't close or fake a section.
    Everything else (including <, >, &) passes through unchanged, so code and math stay intact."""
    return _OUR_TAGS.sub(lambda m: "<" + _ZW + m.group(1) + m.group(2), s)


def _clean(s: str) -> str:
    return s.replace("<" + _ZW, "<").strip()


def _looks_structured(text: str) -> bool:
    return bool(re.search(r"^\s*(?:#{1,6}\s|[-*+]\s|\d+[.)]\s|\|.*\||```)", text, re.M))


def _findings_block(findings: list[dict]) -> str:
    if not findings:
        return "<findings>\nNone recorded; find them yourself.\n</findings>"
    rows = []
    for f in findings:
        fix = f" Fix: {f['fix']}" if f.get("fix") else ""
        rows.append(f"- pattern {f['pattern']} ({f['severity']}): \"{f['quote']}\".{fix}")
    return "<findings>\n" + _x("\n".join(rows)) + "\n</findings>"


def _facts_block(facts: list[str]) -> str:
    if not facts:
        return ""
    return "<facts>\n" + _x("\n".join(f"- {x}" for x in facts)) + "\n</facts>"


def _register(opts: "Options", voice: dict | None, audit: dict | None) -> str:
    if opts.register != "auto":
        return opts.register
    if voice:
        return f"as in the voice card for {voice['name']}"
    if audit:
        return audit.get("register", "professional")
    return "auto (infer it from the text)"


def _already_clean(audit: dict, before: dict, voice: dict | None, opts: "Options") -> bool:
    """The audit found nothing and the rule check only weak signals: rewriting would only add risk."""
    if voice or opts.level == "deep":
        return False
    weighty = [f for f in before["findings"] if f["severity"] != "weak"]
    model = [f for f in audit.get("findings", []) if f.get("severity") != "weak"]
    return not weighty and not model


def _dedupe(model: list[dict], rules: list[dict]) -> list[dict]:
    out = list(model)
    seen = {(f["pattern"], f["quote"][:40].lower()) for f in model}
    for f in rules:
        key = (f["pattern"], f["quote"][:40].lower())
        if key not in seen and not any(f["pattern"] == m["pattern"] and f["quote"][:25].lower() in m["quote"].lower()
                                       for m in model):
            out.append(f)
            seen.add(key)
    return out


class Pipeline:
    def __init__(self, settings: Settings, backend: Backend, voices: VoiceStore):
        self.settings = settings
        self.backend = backend
        self.voices = voices
        self.system: dict[str, tuple[str, str]] = {}
        out_dir = os.path.join(DATA_DIR, "prompts")
        os.makedirs(out_dir, exist_ok=True)
        for stage, files in STAGE_PROMPTS.items():
            text = "\n\n".join(open(os.path.join(PROMPTS, f), encoding="utf-8").read().strip() for f in files) + "\n"
            path = os.path.join(out_dir, f"{stage}.md")
            if not os.path.isfile(path) or open(path, encoding="utf-8").read() != text:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(text)
            self.system[stage] = (path, text)

    # ------------------------------------------------------------------ helpers
    async def _call(self, run: Run, stage: str, prompt: str, schema=None, effort=None) -> CallResult:
        path, text = self.system[stage]
        res = await self.backend.complete(stage, path, text, prompt, schema=schema, effort=effort)
        run.add(stage, res)
        return res

    def _voice(self, opts: Options) -> dict | None:
        if not opts.voice_id:
            return None
        try:
            return self.voices.get(opts.voice_id)
        except KeyError:
            raise ValueError(f"unknown voice_id {opts.voice_id!r}")

    @staticmethod
    def _settings_block(opts: Options, register: str, voice: dict | None, formatting: str) -> str:
        dashes = (f"allowed at about {voice['stats']['dashes_per_1000_words']} per 1000 words, as in the voice samples"
                  if allows_dashes(voice) else "not allowed outside code and numeric ranges")
        lines = [f"level: {opts.level}", f"register: {register}", f"formatting: {formatting}", f"dashes: {dashes}"]
        if opts.context:
            lines.append(f"context: {opts.context}")
        return "<settings>\n" + _x("\n".join(lines)) + "\n</settings>"

    # ------------------------------------------------------------------ stages
    async def _audit(self, run: Run, text: str, opts: Options, voice, extra: str = "") -> dict:
        prompt = (f"<text>\n{_x(text)}\n</text>\n\n{extra}"
                  f"{self._settings_block(opts, opts.register, voice, 'n/a')}\n\n"
                  "Mark the tells in the text, list the facts to keep, and name its register.")
        res = await self._call(run, "audit", prompt, schema=AUDIT_SCHEMA)
        return res.data or {"register": "professional", "summary": "", "findings": [], "facts": []}

    def _rewrite_prompt(self, text, opts, register, voice, formatting, findings, facts, revision=None, extra=""):
        parts = [f"<text>\n{_x(text)}\n</text>", _findings_block(findings), _facts_block(facts), extra,
                 self._settings_block(opts, register, voice, formatting), voice_block(voice)]
        if revision:
            draft, problems = revision
            parts.append("<revision>\n<previous_draft>\n" + _x(draft) + "\n</previous_draft>\n<problems>\n"
                         + _x("\n".join(f"- {p}" for p in problems)) + "\n</problems>\n</revision>")
            parts.append("Revise your previous draft to fix the problems listed. Output only the full revised text.")
        else:
            parts.append("Rewrite the text. Output only the rewritten text.")
        return "\n\n".join(p for p in parts if p)

    async def _verify(self, run, original, rewrite, opts, register, voice, facts) -> dict:
        prompt = "\n\n".join(p for p in (
            f"<original>\n{_x(original)}\n</original>", f"<rewrite>\n{_x(rewrite)}\n</rewrite>",
            _facts_block(facts), self._settings_block(opts, register, voice, "n/a"), voice_block(voice),
            "Review the rewrite.") if p)
        res = await self._call(run, "verify", prompt, schema=VERIFY_SCHEMA)
        return res.data or {}

    @staticmethod
    def _problems(verify: dict, after: dict) -> list[str]:
        probs = []
        for k, label in (("lost", "Lost from the original"), ("changed", "Changed from the original"),
                         ("added", "Not supported by the original")):
            probs += [f"{label}: {x}" for x in verify.get(k, [])]
        probs += [f"Pattern {r['pattern']} remains: \"{r['quote']}\"" for r in verify.get("remaining", [])]
        if verify.get("voice_match") == "poor":
            probs.append("The voice does not match the voice card.")
        seen = {p.lower() for p in probs}
        for f in lintmod.strong_findings(after):
            p = f"Pattern {f['pattern']} ({f['name']}) remains: \"{f['quote']}\""
            if p.lower() not in seen:
                probs.append(p)
        if verify.get("repair_notes") and verify.get("verdict") == "repair":
            probs.append("Reviewer notes: " + verify["repair_notes"])
        return probs

    # ------------------------------------------------------------------ public: humanize
    async def humanize(self, text: str, opts: Options, chat_context: str = "") -> dict:
        opts.validate()
        text = text.strip()
        if not text:
            raise ValueError("text is empty")
        run = Run()
        voice = self._voice(opts)
        allow = allows_dashes(voice)
        formatting = opts.formatting if opts.formatting != "auto" else ("preserve" if _looks_structured(text) else "prose")
        extra = (f"<reply_context>\nThis text is a chat reply to this user message:\n{_x(chat_context)}\n</reply_context>\n\n"
                 if chat_context else "")
        before = lintmod.lint(text, allow_dashes=allow)
        audit = None
        if opts.level == "light":
            register = _register(opts, voice, None)
            findings, facts = before["findings"], []
        else:
            audit = await self._audit(run, text, opts, voice, extra)
            register = _register(opts, voice, audit)
            findings = _dedupe(audit.get("findings", []), before["findings"])
            facts = audit.get("facts", [])
            if _already_clean(audit, before, voice, opts):  # nothing to fix: don't rewrite good text
                rep = self._report(opts, register, voice, before, audit, before, {}, 0, run)
                rep["unchanged"] = True
                return {"text": text, "report": rep}

        effort = "high" if opts.level == "deep" else None
        res = await self._call(run, "rewrite", self._rewrite_prompt(text, opts, register, voice, formatting,
                                                                     findings, facts, extra=extra), effort=effort)
        out = _clean(res.text)
        verify: dict = {}
        repairs = 0
        for attempt in range(MAX_REPAIRS[opts.level] + 1):
            after = lintmod.lint(out, allow_dashes=allow)
            if opts.level == "light":
                problems = [f"Pattern {f['pattern']} ({f['name']}) remains: \"{f['quote']}\""
                            for f in lintmod.strong_findings(after)]
            else:
                verify = await self._verify(run, text, out, opts, register, voice, facts)
                problems = self._problems(verify, after)
            if not problems or attempt == MAX_REPAIRS[opts.level]:
                break
            repairs += 1
            res = await self._call(run, "repair", self._rewrite_prompt(
                text, opts, register, voice, formatting, findings, facts, revision=(out, problems), extra=extra),
                effort=effort)
            out = _clean(res.text) or out
        after = lintmod.lint(out, allow_dashes=allow)
        return {"text": out, "report": self._report(opts, register, voice, before, audit, after, verify, repairs, run)}

    def _report(self, opts, register, voice, before, audit, after, verify, repairs, run) -> dict:
        rep = {
            "level": opts.level, "register": register, "voice": voice["name"] if voice else None,
            "before": {k: before[k] for k in ("score", "rating", "metrics")} | {"findings": before["findings"]},
            "after": {k: after[k] for k in ("score", "rating", "metrics")} | {"findings": after["findings"]},
            "repairs": repairs, "stages": run.stages, **run.totals(),
        }
        if audit is not None:
            rep["audit"] = {"summary": audit.get("summary", ""), "findings": audit.get("findings", []),
                            "facts_checked": len(audit.get("facts", []))}
        if verify:
            rep["fidelity"] = {k: verify.get(k) for k in ("verdict", "lost", "changed", "added", "voice_match")}
            rep["remaining_by_reviewer"] = verify.get("remaining", [])
        return rep

    # ------------------------------------------------------------------ public: streaming humanize
    async def humanize_stream(self, text: str, opts: Options, chat_context: str = "") -> AsyncIterator[dict]:
        """Events: {"type": "stage", ...}, {"type": "delta", "text"}, {"type": "done", "text", "report"}.
        The final rewrite streams live; meaning and style are verified afterwards and reported (there is
        no repair pass in streaming mode, since the text has already been sent)."""
        opts.validate()
        text = text.strip()
        if not text:
            raise ValueError("text is empty")
        run = Run()
        voice = self._voice(opts)
        allow = allows_dashes(voice)
        formatting = opts.formatting if opts.formatting != "auto" else ("preserve" if _looks_structured(text) else "prose")
        extra = (f"<reply_context>\nThis text is a chat reply to this user message:\n{_x(chat_context)}\n</reply_context>\n\n"
                 if chat_context else "")
        before = lintmod.lint(text, allow_dashes=allow)
        audit = None
        if opts.level == "light":
            register, findings, facts = _register(opts, voice, None), before["findings"], []
        else:
            yield {"type": "stage", "stage": "audit"}
            audit = await self._audit(run, text, opts, voice, extra)
            register = _register(opts, voice, audit)
            findings, facts = _dedupe(audit.get("findings", []), before["findings"]), audit.get("facts", [])
            if _already_clean(audit, before, voice, opts):
                yield {"type": "delta", "text": text}
                rep = self._report(opts, register, voice, before, audit, before, {}, 0, run)
                rep["unchanged"] = True
                yield {"type": "done", "text": text, "report": rep}
                return
        yield {"type": "stage", "stage": "rewrite"}
        path, sys_text = self.system["rewrite"]
        st = self.backend.stream("rewrite", path, sys_text,
                                 self._rewrite_prompt(text, opts, register, voice, formatting, findings, facts, extra=extra),
                                 effort="high" if opts.level == "deep" else None)
        parts = []
        async for chunk in st:
            parts.append(chunk)
            yield {"type": "delta", "text": chunk}
        run.add("rewrite", st.result)
        out = _clean("".join(parts))
        verify: dict = {}
        if opts.level != "light":
            yield {"type": "stage", "stage": "verify"}
            verify = await self._verify(run, text, out, opts, register, voice, facts)
        after = lintmod.lint(out, allow_dashes=allow)
        yield {"type": "done", "text": out,
               "report": self._report(opts, register, voice, before, audit, after, verify, 0, run)}

    # ------------------------------------------------------------------ public: chat
    def _draft_prompt(self, messages: list[dict], opts: Options, voice) -> str:
        turns, instructions = [], []
        for m in messages:
            role, content = m["role"], m["content"]
            if role in ("system", "developer"):
                instructions.append(content)
            elif role in ("user", "assistant"):
                turns.append(f'<turn role="{role}">\n{_x(content)}\n</turn>')
        if not turns or not any('role="user"' in t for t in turns):
            raise ValueError("messages must contain at least one user message")
        register = opts.register if opts.register != "auto" else "auto (pick what suits the conversation)"
        parts = ["<conversation>\n" + "\n".join(turns) + "\n</conversation>"]
        if instructions:
            parts.append("<instructions>\n" + _x("\n\n".join(instructions)) + "\n</instructions>")
        parts += [self._settings_block(opts, register, voice, opts.formatting if opts.formatting != "auto" else
                                       "prose unless the request calls for structure"), voice_block(voice),
                  "Write the next assistant reply. Output only the reply."]
        return "\n\n".join(p for p in parts if p)

    async def chat(self, messages: list[dict], opts: Options) -> dict:
        opts.validate()
        voice = self._voice(opts)
        run = Run()
        draft = await self._call(run, "draft", self._draft_prompt(messages, opts, voice))
        last_user = next(m["content"] for m in reversed(messages) if m["role"] == "user")
        if opts.level == "light":
            allow = allows_dashes(voice)
            text = _clean(draft.text)
            before = after = lintmod.lint(text, allow_dashes=allow)
            strong = lintmod.strong_findings(before)
            repairs = 0
            if strong:  # one cheap targeted fix
                res = await self._call(run, "repair", self._rewrite_prompt(
                    text, opts, opts.register if opts.register != "auto" else "auto (infer it from the text)", voice,
                    "preserve" if _looks_structured(text) else "prose", strong, []))
                text, repairs = _clean(res.text) or text, 1
                after = lintmod.lint(text, allow_dashes=allow)
            return {"text": text, "report": self._report(opts, opts.register, voice, before, None, after, {}, repairs, run)}
        result = await self.humanize(draft.text, opts, chat_context=last_user)
        result["report"]["stages"] = run.stages + result["report"]["stages"]
        result["report"]["total_seconds"] = round(time.time() - run.t0, 2)
        result["report"]["total_cost_usd"] = round(sum(s["cost_usd"] for s in result["report"]["stages"]), 5)
        result["report"]["draft"] = draft.text.strip()
        return result

    async def chat_stream(self, messages: list[dict], opts: Options) -> AsyncIterator[dict]:
        opts.validate()
        voice = self._voice(opts)
        run = Run()
        prompt = self._draft_prompt(messages, opts, voice)
        last_user = next(m["content"] for m in reversed(messages) if m["role"] == "user")
        if opts.level == "light":  # the draft itself is the answer: stream it live
            yield {"type": "stage", "stage": "draft"}
            path, sys_text = self.system["draft"]
            st = self.backend.stream("draft", path, sys_text, prompt)
            parts = []
            async for chunk in st:
                parts.append(chunk)
                yield {"type": "delta", "text": chunk}
            run.add("draft", st.result)
            text = _clean("".join(parts))
            rep = lintmod.lint(text, allow_dashes=allows_dashes(voice))
            yield {"type": "done", "text": text,
                   "report": self._report(opts, opts.register, voice, rep, None, rep, {}, 0, run)}
            return
        yield {"type": "stage", "stage": "draft"}
        draft = await self._call(run, "draft", prompt)
        async for ev in self.humanize_stream(draft.text, opts, chat_context=last_user):
            if ev["type"] == "done":
                ev["report"]["stages"] = run.stages + ev["report"]["stages"]
                ev["report"]["total_seconds"] = round(time.time() - run.t0, 2)
                ev["report"]["draft"] = draft.text.strip()
            yield ev

    # ------------------------------------------------------------------ public: voices, analysis
    async def create_voice(self, name: str, samples: list[str], notes: str = "") -> dict:
        samples = [s.strip() for s in samples if s and s.strip()]
        words = sum(len(s.split()) for s in samples)
        if not name.strip():
            raise ValueError("name is required")
        if words < lintmod_min_words():
            raise ValueError(f"need at least {lintmod_min_words()} words of samples (got {words}); 500+ works better")
        run = Run()
        prompt = ("<samples>\n" + "\n".join(f"<sample>\n{_x(s)}\n</sample>" for s in samples) + "\n</samples>\n\n"
                  "Describe this voice.")
        res = await self._call(run, "profile", prompt, schema=PROFILE_SCHEMA)
        return self.voices.save(name.strip(), samples, res.data or {}, notes)

    async def analyze(self, text: str, deep: bool = False) -> dict:
        rep = lintmod.lint(text)
        out = {"score": rep["score"], "rating": rep["rating"], "metrics": rep["metrics"], "findings": rep["findings"],
               "note": "Density of writing tells per 100 words. It measures style, not authorship."}
        if deep:
            run = Run()
            audit = await self._audit(run, text, Options(), None)
            out["audit"] = audit
            out["stages"] = run.stages
        return out


def lintmod_min_words() -> int:
    from .voices import MIN_SAMPLE_WORDS
    return MIN_SAMPLE_WORDS
