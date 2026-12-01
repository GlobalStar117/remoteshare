"""Rule-based tell finder and text metrics. Fast, free, deterministic; runs on every input and output.

It catches the mechanical patterns of the catalog (dashes, stock words, chat leftovers, formatting by
rule, set phrases). Structural tells that need judgment are left to the model-based audit. The score is
a density of writing tells, NOT a probability that a text was machine-written.
"""
from __future__ import annotations

import re
import statistics

PATTERN_NAMES = {
    1: "Not X but Y", 2: "One-line closer or dramatic fragments", 3: "Saying that sounds deep",
    4: "Staged run-up", 5: "Arguing with no one", 6: "Forced triad", 7: "Repeated sentence openings",
    8: "Dashes as connectors", 9: "Stacked qualifiers", 10: "Hyphenated pair after the noun",
    11: "Hidden actor", 12: "Overused AI word", 13: "Inflated significance", 14: "Vague association",
    15: "Shallow -ing tail", 16: "Sales language", 17: "Borrowed authority", 18: "Avoiding is/are/has",
    19: "Bold as decoration", 20: "Decorative heading", 21: "Curly quotes", 22: "Chatbot residue",
    23: "Knowledge-limit disclaimer", 24: "Heading repeated", 25: "Writing about the document",
    26: "Re-explaining what the reader knows",
}
STRONG = {1, 2, 3, 4, 5, 22}
WEIGHT = {"strong": 3, "medium": 2, "weak": 1}

_P = lambda *alts: re.compile(r"\b(?:" + "|".join(alts) + r")\b", re.I)  # noqa: E731

RULES: list[tuple[int, re.Pattern, str]] = [
    (1, re.compile(r"\bnot (?:just|only|merely|simply)\b[^.?!\n]{0,90}?\bbut\b", re.I), "strong"),
    (1, re.compile(r"\b(?:it|this|that)(?:'s| is) not\b[^.?!\n]{1,70}?[,;]\s*(?:it|this|that)(?:'s| is)\b", re.I), "strong"),
    (1, re.compile(r"\b(?:it|this|that) (?:isn't|is not|does not|doesn't) (?:just |merely |only )?(?:about|mean)\b[^.?!\n]{0,90}[.!]\s+(?:it|this|that)(?:'s| is| means)\b", re.I), "strong"),
    (1, re.compile(r"\b(?:isn't|is not|aren't|are not|wasn't|was not|doesn't|does not)\s+(?:just|only|merely|simply)\b"
                   r"[^.?!\n]{1,80}?(?:[,;:—–]|\s--)\s*(?:it|they|this|that|he|she|we)(?:'s|'re| is| are| was|\s+\w+s)\b",
                   re.I), "strong"),
    (1, re.compile(r",\s+no (?:guessing|fluff|surprises|hassle|strings attached|exceptions|excuses)\b", re.I), "strong"),
    (2, _P(r"that's the real (?:win|story|point)", r"let that sink in", r"read that again", r"that distinction matters",
           r"and that matters", r"this changes everything", r"the message was clear", r"full stop"), "strong"),
    (3, _P(r"at its core", r"the real question is", r"what really matters", r"the heart of the matter",
           r"the deeper (?:issue|truth|question)", r"is the (?:language|currency|architecture) of", r"becomes a trap",
           r"in reality,"), "strong"),
    (4, _P(r"let's (?:dive|delve|explore|unpack|break (?:it|this) down|take a (?:closer )?look)",
           r"here's (?:what you need to know|the thing|the deal|the kicker)", r"the thing is,", r"without further ado",
           r"real talk", r"let's be honest", r"buckle up", r"heads up"), "strong"),
    (4, re.compile(r"(?:^|\n)\s*(?:honestly|look|truthfully)\?", re.I), "strong"),
    (5, _P(r"to be clear,", r"don't get me wrong", r"i'm not saying", r"this isn't (?:mainly |just |really )?about",
           r"a tempting approach would be", r"one might be tempted", r"you might think"), "strong"),
    (9, _P(r"could potentially", r"might arguably", r"may possibly", r"could possibly", r"potentially could",
           r"it is (?:entirely )?possible that"), "weak"),
    (12, _P(r"delve[sd]?", r"delving", r"tapestry", r"testament", r"pivotal", r"meticulous(?:ly)?", r"intricate",
            r"intricacies", r"interplay", r"underscor(?:e|es|ed|ing)", r"showcas(?:e|es|ed|ing)", r"garner(?:s|ed)?",
            r"bolster(?:s|ed|ing)?", r"enduring", r"vibrant", r"seamless(?:ly)?", r"realm", r"embark(?:s|ed|ing)?",
            r"crucial", r"additionally", r"leverag(?:e|es|ed|ing)", r"elevat(?:e|es|ing)", r"unlock(?:s|ing)? the",
            r"empower(?:s|ing)?", r"navigat(?:e|es|ing) the (?:complexities|landscape|world)", r"deep dive",
            r"in today's (?:fast-paced|digital|ever-changing)", r"ever-evolving", r"key (?:factor|role|insight|takeaway|aspect|component|element|consideration|player|benefit|driver)s?",
            r"(?:evolving|digital|competitive|business|media|tech) landscape", r"foster(?:s|ed|ing)?",
            r"highlight(?:s|ed|ing) (?:the|its|their|how|a|an)", r"align(?:s|ed)? with", r"robust (?:framework|solution|approach)"), "medium"),
    (13, _P(r"stands as a testament", r"a testament to", r"pivotal (?:moment|role)", r"plays? a (?:key|crucial|vital|pivotal|significant|central) role",
            r"marking a (?:significant |pivotal |major )?(?:shift|turning point|milestone)", r"reflects a broader",
            r"the future looks bright", r"exciting times (?:lie )?ahead", r"setting the stage for", r"indelible mark",
            r"a step in the right direction", r"(?:lasting|enduring) legacy", r"cannot be overstated", r"game[- ]changer"), "medium"),
    (14, _P(r"in connection with", r"associated with"), "weak"),
    (15, re.compile(r",\s(?:highlighting|underscoring|emphasizing|reflecting|symbolizing|showcasing|fostering|ensuring|"
                    r"cultivating|contributing to|encompassing|solidifying|cementing)\b", re.I), "medium"),
    (16, _P(r"nestled", r"in the heart of", r"breathtaking", r"stunning", r"rich (?:cultural )?heritage", r"renowned",
            r"must-visit", r"groundbreaking", r"world-class", r"diverse array", r"cutting-edge", r"state-of-the-art"), "medium"),
    (17, _P(r"experts (?:say|believe|argue|agree|suggest)", r"studies (?:show|suggest|have shown)", r"research (?:shows|suggests)",
            r"observers (?:note|have noted)", r"industry reports"), "weak"),
    (18, re.compile(r"\b(?:serves|stands|functions|acts|operates) as (?:a|an|the)\b|\bboasts\b", re.I), "medium"),
    (22, _P(r"great question", r"certainly!", r"of course!", r"absolutely!", r"i hope this helps", r"hope this helps",
            r"let me know if", r"feel free to", r"would you like me to", r"do you want me to", r"want me to",
            r"happy to help", r"i'd be happy to", r"is there anything else", r"you're absolutely right",
            r"as an ai", r"i hope you find", r"in conclusion,", r"in summary,", r"to sum up,"), "strong"),
    (23, _P(r"as of my (?:last|latest) (?:update|knowledge|training)", r"my knowledge cutoff", r"while (?:specific )?details are limited",
            r"not publicly available", r"not widely documented", r"based on (?:the )?available information", r"it is believed that"), "medium"),
    (25, _P(r"this (?:section|article|guide|post|document) (?:covers|explores|discusses|will)", r"the table below",
            r"in this (?:article|post|guide|section), (?:we|i)(?:'ll| will)"), "weak"),
]

_SMALL = {"a", "an", "the", "and", "or", "but", "for", "nor", "of", "in", "on", "at", "to", "by", "with", "vs", "via", "as"}
_EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿⭐✅❌→➡]")
_CODE_BLOCK = re.compile(r"```.*?```|~~~.*?~~~", re.S)
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_URL = re.compile(r"https?://\S+")
_WORD = re.compile(r"[A-Za-z][A-Za-z'’-]*")


def strip_code(text: str) -> str:
    """Remove code, inline code and URLs (never judged as prose)."""
    t = _CODE_BLOCK.sub(" ", text)
    t = _INLINE_CODE.sub(" ", t)
    return _URL.sub(" ", t)


def sentences(text: str) -> list[str]:
    t = re.sub(r"^\s*(?:#{1,6}\s.*|[-*+]\s+|\d+[.)]\s+)", " ", text, flags=re.M)  # drop heading lines, list markers
    t = re.sub(r"\s+", " ", t)
    parts = re.split(r"(?<=[.!?])[\"')\]]?\s+(?=[\"'(\[]?[A-Z0-9])", t)
    return [p.strip() for p in parts if len(_WORD.findall(p)) > 0]


def _quote(text: str, start: int, end: int, pad: int = 30) -> str:
    a, b = max(0, start - pad), min(len(text), end + pad)
    q = re.sub(r"\s+", " ", text[a:b]).strip()
    return (q[:117] + "...") if len(q) > 120 else q


def count_dashes(text: str) -> int:
    t = strip_code(text)
    t = re.sub(r"(?<=\d)\s?[–—]\s?(?=\d)", "-", t)  # numeric ranges are fine
    return len(re.findall(r"[—–]|\s--\s", t))


def metrics(text: str) -> dict:
    prose = strip_code(text)
    words = _WORD.findall(prose)
    sents = sentences(prose)
    lens = [len(_WORD.findall(s)) for s in sents]
    paras = [p for p in re.split(r"\n\s*\n", prose.strip()) if p.strip()]
    mean = statistics.mean(lens) if lens else 0.0
    sd = statistics.pstdev(lens) if len(lens) > 1 else 0.0
    n = max(1, len(words))
    contractions = len(re.findall(r"\b\w+(?:'|’)(?:s|t|re|ve|ll|d|m)\b", prose, re.I))
    return {
        "words": len(words), "sentences": len(sents), "paragraphs": len(paras),
        "avg_sentence_words": round(mean, 1), "sentence_length_sd": round(sd, 1),
        # coefficient of variation of sentence length; uniform rhythm (low values) reads as machine-made
        "sentence_variety": round(sd / mean, 2) if mean else 0.0,
        "dashes_per_1000_words": round(count_dashes(text) * 1000 / n, 1),
        "bold_spans": len(re.findall(r"\*\*[^*\n]+\*\*|__[^_\n]+__", text)),
        "list_items": len(re.findall(r"^\s*(?:[-*+]|\d+[.)])\s+", text, re.M)),
        "headings": len(re.findall(r"^\s*#{1,6}\s", text, re.M)),
        "contractions_per_100_words": round(contractions * 100 / n, 1),
    }


def lint(text: str, allow_dashes: bool = False) -> dict:
    """Return {"findings": [...], "metrics": {...}, "score": float, "rating": str}."""
    prose = strip_code(text)
    found: list[dict] = []

    def add(pattern, severity, quote):
        found.append({"pattern": pattern, "name": PATTERN_NAMES[pattern], "severity": severity,
                      "quote": quote, "source": "rules"})

    for pattern, rx, sev in RULES:
        for m in rx.finditer(prose):
            add(pattern, sev, _quote(prose, m.start(), m.end()))

    # 2: short one-sentence paragraph after a longer paragraph
    paras = [p.strip() for p in re.split(r"\n\s*\n", prose.strip()) if p.strip()]
    for prev, p in zip(paras, paras[1:]):
        if (not re.match(r"^(?:#|[-*+]\s|\d+[.)]\s|>|\|)", p) and len(sentences(p)) == 1
                and len(_WORD.findall(p)) <= 7 and len(_WORD.findall(prev)) >= 25 and p.endswith((".", "!"))):
            add(2, "medium", p[:120])
    # 2: rows of fragments, and spaced-period emphasis ("every. single. day.")
    for m in re.finditer(r"(?:\b(?:No|Not|Zero|Just)\b[^.!?\n]{0,25}[.!]\s+){3,}", prose):
        add(2, "strong", _quote(prose, m.start(), m.end(), 0))
    for m in re.finditer(r"\b([a-z]+)\. ([a-z]+)\. ([a-z]+)\.", prose):
        add(2, "medium", _quote(prose, m.start(), m.end(), 0))

    # 6: forced triads, only when dense
    triads = list(re.finditer(r"\b\w+(?: \w+)?, \w+(?: \w+)?,? and \w+(?: \w+)?\b", prose))
    nwords = max(1, len(_WORD.findall(prose)))
    if len(triads) >= 3 and len(triads) * 300 / nwords >= 2:
        for m in triads[:5]:
            add(6, "weak", _quote(prose, m.start(), m.end(), 0))

    # 7: three or more sentences in a row starting with the same word
    sents = sentences(prose)
    run_word, run_len = None, 0
    for s in sents:
        w = (_WORD.findall(s) or [""])[0].lower()
        if w == run_word:
            run_len += 1
            if run_len == 3:
                add(7, "medium", s[:120])
        else:
            run_word, run_len = w, 1

    # 8: dashes
    nd = count_dashes(text)
    if nd and not allow_dashes:
        rate = nd * 1000 / nwords
        sev = "strong" if rate >= 6 or nd >= 4 else ("medium" if nd >= 2 else "weak")
        for m in list(re.finditer(r"[—–]|\s--\s", re.sub(r"(?<=\d)\s?[–—]\s?(?=\d)", "-", prose)))[:6]:
            add(8, sev, _quote(prose, m.start(), m.end(), 25))

    # 19: bold labels in lists, decorative bold
    labels = re.findall(r"^\s*(?:[-*+]|\d+[.)])\s+\*\*[^*\n]{1,60}\*\*:?", text, re.M)
    if labels:
        add(19, "strong" if len(labels) >= 3 else "medium", labels[0].strip()[:120])
    bolds = re.findall(r"\*\*[^*\n]{1,80}\*\*", text)
    if len(bolds) - len(labels) >= 3:
        add(19, "medium", ", ".join(b for b in bolds[:4]))

    # 20: Title Case headings, emoji in headings or list items, rules between sections
    for h in re.findall(r"^\s*#{1,6}\s+(.+)$", text, re.M):
        ws = [w for w in re.findall(r"[A-Za-z][\w'-]*", h)]
        big = [w for w in ws[1:] if w.lower() not in _SMALL]
        if len(big) >= 2 and all(w[0].isupper() for w in big):
            add(20, "medium", h[:120])
        if _EMOJI.search(h):
            add(20, "medium", h[:120])
    emoji_items = re.findall(r"^\s*(?:[-*+]|\d+[.)])?\s*[\U0001F300-\U0001FAFF☀-➿✅].{0,60}", text, re.M)
    if len(emoji_items) >= 2:
        add(20, "medium", emoji_items[0].strip()[:120])
    if len(re.findall(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$", text, re.M)) >= 2:
        add(20, "weak", "horizontal rules between sections")

    # 21: curly quotes
    if re.search(r"[“”]", prose):
        add(21, "weak", (re.search(r".{0,30}[“”].{0,30}", prose) or re.search(r"[“”]", prose)).group(0))

    # 24: heading followed by a short sentence that repeats it
    for m in re.finditer(r"^\s*#{1,6}\s+(.+)\n\s*\n([^\n]{1,60}[.!])\s*\n", text, re.M):
        hw = set(w.lower() for w in _WORD.findall(m.group(1)))
        sw = set(w.lower() for w in _WORD.findall(m.group(2)))
        if hw and len(hw & sw) >= max(1, len(hw) // 2):
            add(24, "medium", m.group(2)[:120])

    # density score
    met = metrics(text)
    total = sum(WEIGHT[f["severity"]] for f in found)
    score = round(total * 100 / max(1, met["words"]), 2)
    rating = "clean" if score < 1 else "light" if score < 3 else "noticeable" if score < 6 else "heavy"
    if met["sentences"] >= 8 and met["sentence_variety"] < 0.35:
        rating += " (uniform sentence rhythm)"
    return {"findings": found, "metrics": met, "score": score, "rating": rating}


def strong_findings(report: dict) -> list[dict]:
    return [f for f in report["findings"] if f["severity"] == "strong" or f["pattern"] in STRONG]
