"""test_clarify_not_a_new_task.py — founder rules, 2026-07-03 evening.

1. A clarifying question must NEVER look like a new task: the clar_
   session is seeded with the customer's original request as its first
   user message, so every panel that titles sessions from the first
   message shows the request — not "Untitled task".
2. Squad must not interrogate confident requests: an all-complete
   inventory (typical for BUG reports — the code exists, it misbehaves)
   only asks when the discovery report is ALSO weak (confidence < 0.7).
   clar_89b asked about the Tamara return-page fix at confidence 0.85.
"""
from __future__ import annotations

import pathlib

import pytest

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_open_clarification_seeds_original_request_as_first_message():
    src = (ROOT / "clarification" / "state.py").read_text()
    insert = src.split("INSERT INTO v2_sessions", 1)[1][:600]
    assert "messages" in insert, "clar_ session must carry a messages seed"
    seed = src.split("_seed_msgs", 1)[1][:300]
    assert '"role": "user"' in seed
    assert "original_text" in seed


def test_no_gap_ask_requires_weak_report():
    src = (ROOT / "v2" / "orchestration" / "spec_orchestrator.py").read_text()
    # The all-complete-inventory ("no gap") ask stays gated on a WEAK report —
    # `(_no_gap and _weak)` — so a confident bug report proceeds to spec_gen (the
    # dup-guard answers "already built" when true). 2026-09-27 added a SEPARATE
    # OR-clause for MULTIPLE material forks (_has_material_open_questions); it does
    # not loosen the no-gap gate, which must still require _weak.
    assert "(_no_gap and _weak)" in src, (
        "the all-complete-inventory ask must stay gated on a weak report — "
        "confident bug reports proceed to spec_gen (dup-guard answers "
        "'already built' when true)"
    )
    assert "self._has_material_open_questions(_clar_questions)) and _clar_questions:" in src, (
        "the material-forks OR-clause must be wired into the same discovery gate"
    )
    gate = src.split("_weak = ", 1)[1][:80]
    assert "0.7" in gate
