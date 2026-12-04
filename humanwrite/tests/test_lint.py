import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from humanwrite.lint import count_dashes, lint, metrics  # noqa: E402

AI_TEXT = """Great question! Let's dive into it.

In today's fast-paced digital landscape, remote work isn't just a trend — it's a fundamental shift. It serves as a testament to how teams adapt, highlighting the crucial interplay between trust and autonomy.

**Flexibility:** Workers choose their hours.
**Productivity:** Output rises.
**Wellbeing:** Stress falls.

That's the real win.

I hope this helps! Let me know if you'd like me to expand on any section."""

HUMAN_TEXT = """We moved the team to four remote days in March. Two people hated it at first, mostly because the
Monday standup kept running long, so we cut it to fifteen minutes and posted notes in the channel instead.

By June the complaints had stopped. Our release cadence didn't change much: eleven releases in the first
quarter, twelve in the second. I still miss the whiteboard sessions, though, and I'm not sure a video call
replaces them."""


def pats(r):
    return {f["pattern"] for f in r["findings"]}


def test_ai_text_is_flagged_broadly():
    r = lint(AI_TEXT)
    p = pats(r)
    for expected in (1, 2, 4, 8, 12, 13, 15, 18, 19, 22):
        assert expected in p, f"pattern {expected} missing from {sorted(p)}"
    assert r["score"] > 6 and r["rating"].startswith("heavy")


def test_human_text_is_clean():
    r = lint(HUMAN_TEXT)
    assert r["score"] < 1, r["findings"]
    assert r["rating"].startswith("clean")


def test_dashes_ignore_code_ranges_and_urls():
    t = "Pages 10–20 cover it. Run `a --b` and see https://x.io/a—b.\n```\nx — y\n```"
    assert count_dashes(t) == 0
    assert count_dashes("It worked — mostly.") == 1
    assert 8 not in pats(lint("It worked — mostly. " * 3, allow_dashes=True))


def test_metrics_sentence_variety():
    uniform = " ".join(["The cat sat on the mat today."] * 10)
    varied = "Short. " + "This sentence is quite a bit longer than the first one, by design. " + "Medium length here."
    assert metrics(uniform)["sentence_variety"] < 0.1
    assert metrics(varied)["sentence_variety"] > 0.5


def test_title_case_heading_and_bold_labels():
    t = "## Strategic Negotiations And Global Partnerships\n\n- **Speed:** fast\n- **Cost:** low\n- **Risk:** none\n"
    p = pats(lint(t))
    assert 20 in p and 19 in p
