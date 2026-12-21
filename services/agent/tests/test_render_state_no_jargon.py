"""2026-06-21: the refine re-render leaked pipeline-internal grounding state
('⚠ unverified / غير مؤكَّد') onto product-decision answers, confusing the user
('I answered — why unconfirmed?'). The customer line must show the decision
only; grounded/unverified stays internal (on the decision dict, for the gate)."""
from __future__ import annotations

from v2.feature_design_state import render_state

_STATE = {
    "goal": "World Cup bundle offer",
    "round": 2,
    "acceptance_criteria": ["Buyer gets N courses for a fixed price"],
    "open_questions": [],
    "decisions": [
        {"kind": "correct", "text": "الصلاحية من لوحة التحكم", "grounded": False, "evidence": []},
        {"kind": "correct", "text": "لا دورات محددة", "grounded": False, "evidence": []},
    ],
}


def test_no_unverified_marker_leaks_ar():
    out = render_state(_STATE, max_rounds=8, lang="ar")
    assert "غير مؤكَّد" not in out and "مؤسَّس" not in out
    assert "الصلاحية من لوحة التحكم" in out      # the decision still shows


def test_no_unverified_marker_leaks_en():
    out = render_state(_STATE, max_rounds=8, lang="en")
    assert "unverified" not in out and "grounded" not in out
    assert "لا دورات محددة" in out


def test_internal_grounded_state_preserved_on_dict():
    # the render dropped the marker, but the gate still has the signal
    assert _STATE["decisions"][0]["grounded"] is False
