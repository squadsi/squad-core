"""2026-06-21: answering several open questions in ONE message resolved only the
FIRST — forcing one message per question. A reply that enumerates answers must
consume one open question per answer-segment."""
from __future__ import annotations

from v2.feature_design_state import answer_segments, apply_reply


def _state(n_q: int) -> dict:
    return {"open_questions": [f"Q{i}" for i in range(n_q)], "round": 0}


def test_bulleted_multi_answer_resolves_all():
    s = apply_reply(_state(3), "• after payment\n• no specific courses\n• validity from admin",
                    "correct")
    assert s["open_questions"] == []          # all three consumed in one reply


def test_single_line_answer_consumes_one():
    s = apply_reply(_state(3), "from the entire catalog", "correct")
    assert s["open_questions"] == ["Q1", "Q2"]   # only the first


def test_more_answers_than_questions_is_capped():
    s = apply_reply(_state(1), "1) a\n2) b\n3) c", "refine")
    assert s["open_questions"] == []          # capped — never negative-index


def test_arabic_bulleted_answers():
    s = apply_reply(_state(2), "• بعد الدفع\n• لا دورات محددة", "correct")
    assert s["open_questions"] == []


def test_answer_segments_strips_bullets_and_numbers():
    assert answer_segments("• a\n2) b\n- c") == ["a", "b", "c"]
    assert answer_segments("just one line") == ["just one line"]
    assert answer_segments("") == []
