import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from transcriber import align, formats  # noqa: E402
from transcriber.asr import Word  # noqa: E402


def words(spec):
    """spec: list of (text, start, end, speaker)."""
    return [Word(s, e, t, 1.0, k) for t, s, e, k in spec]


def test_assign_by_overlap_and_gaps():
    ws = words([(" Hello", 0.0, 0.5, -1), (" there.", 0.5, 1.0, -1), (" Hi", 3.0, 3.3, -1), (" again", 9.0, 9.3, -1)])
    segs = [(0.0, 1.1, 7), (2.9, 4.0, 3)]
    align.assign_speakers(ws, segs)
    assert [w.speaker for w in ws] == [7, 7, 3, 3]  # last word: in a gap far from any segment -> previous speaker
    assert align.renumber(ws) == 2 and [w.speaker for w in ws] == [0, 0, 1, 1]


def test_refine_moves_boundary_to_sentence_end():
    # "...for this | Call. So I think" -> the change belongs after "Call."
    ws = words([(" thanks", 0.0, 0.3, 0), (" for", 0.3, 0.5, 0), (" this", 0.5, 0.8, 0),
                (" call.", 0.85, 1.2, 1), (" So", 1.9, 2.0, 1), (" I", 2.0, 2.1, 1), (" think", 2.1, 2.4, 1)])
    align.refine_boundaries(ws)
    assert [w.speaker for w in ws] == [0, 0, 0, 0, 1, 1, 1]


def test_refine_moves_boundary_back_to_pause():
    # "...or something. Got | It. Got it." -> "Got it." belongs to the second speaker
    ws = words([(" or", 0.0, 0.2, 0), (" something.", 0.2, 0.8, 0), (" Got", 1.6, 1.8, 0),
                (" it.", 1.8, 2.0, 1), (" Got", 2.3, 2.5, 1), (" it.", 2.5, 2.7, 1)])
    align.refine_boundaries(ws)
    assert [w.speaker for w in ws] == [0, 0, 1, 1, 1, 1]


def test_smooth_removes_midsentence_flicker_keeps_interjection():
    ws = words([(" I", 0.0, 0.2, 0), (" was", 0.2, 0.4, 0), (" still", 0.42, 0.6, 1), (" in", 0.62, 0.7, 0),
                (" school.", 0.7, 1.1, 0)])
    align.smooth(ws)
    assert {w.speaker for w in ws} == {0}
    ws = words([(" I", 0.0, 0.2, 0), (" agree.", 0.2, 0.6, 0), (" Yeah.", 1.2, 1.5, 1), (" So", 2.2, 2.4, 0),
                (" then", 2.4, 2.6, 0)])
    align.smooth(ws)
    assert [w.speaker for w in ws] == [0, 0, 1, 0, 0]  # a real interjection, surrounded by pauses


def test_turns_and_formats():
    ws = words([(" hello", 0.0, 0.4, 0), (" there.", 0.4, 0.9, 0), (" Hi.", 1.5, 1.8, 1), (" Back", 12.0, 12.3, 1),
                (" later.", 12.3, 12.8, 1)])
    ts = align.turns(ws)
    assert [(t.speaker, t.text) for t in ts] == [(0, "Hello there."), (1, "Hi."), (1, "Back later.")]
    names = ["Ana", "Ben"]
    txt = formats.to_txt(ts, names, {"file": "a.mp4", "duration": 13.0, "speakers": 2, "language": "en"})
    assert "[0:00:00] Ana:\nHello there." in txt and "[0:00:12] Ben:\nBack later." in txt
    srt = formats.to_srt(ts, names, True)
    assert srt.startswith("1\n00:00:00,000 --> 00:00:00,900\n[Ana] hello there.")
    vtt = formats.to_vtt(ts, names, True)
    assert vtt.startswith("WEBVTT") and "<v Ben>Hi." in vtt
    assert '"word": " hello"' in formats.to_json(ts, names, {"file": "a"})


def test_cues_split_long_turns():
    ws = words([(f" w{i}", i * 0.5, i * 0.5 + 0.4, 0) for i in range(40)])
    cs = formats.cues(align.turns(ws))
    assert len(cs) >= 3 and all(b - a <= formats.CUE_MAX_S + 0.5 for a, b, _, _ in cs)
