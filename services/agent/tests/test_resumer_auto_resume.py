"""Pins for auto-resume of wedged stalls (2026-09-10) + the 2026-09-12 wiring fix.

Root cause: an event-loop starve freezes the executing milestone's heartbeat →
the spec hangs, and the stall sweep marked it `failed` (work lost). The backstop
RE-RUNS it instead — but it was DEAD until 2026-09-12: `_auto_resume_stalled`
reset status='pending' WITHOUT setting `data.retry_requested='true'`, and
`_scan_candidates` only dispatches rows with that marker — so a reset milestone
just sat pending and got re-swept to `failed`. The fix stamps retry_requested
(wiring the follow-up), enables it by default, and extends it to a never-claimed
PRE-EXEC orphan (a sibling whose execution job the consumer restart dropped).

File-level pins (resumer needs a live DB + 3.10+ unions).
"""
from __future__ import annotations

import os

_SRC = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "v2", "orchestration", "resumer.py",
)


def _src() -> str:
    with open(_SRC, encoding="utf-8") as fh:
        return fh.read()


def test_reset_actually_marks_retry_requested():
    # THE fix: resetting to 'pending' alone is a no-op — _scan_candidates requires
    # data.retry_requested='true'. Without this the backstop never re-dispatches.
    src = _src()
    seg = src.split("def _auto_resume_stalled", 1)[1].split("def _mark_failed", 1)[0]
    assert '"retry_requested": "true"' in seg, (
        "auto-resume must stamp retry_requested so the retry loop re-runs it"
    )
    # and _scan_candidates is what consumes that marker
    assert "(m.data->>'retry_requested') = 'true'" in src


def test_auto_resume_is_bounded():
    src = _src()
    assert "_AUTO_RESUME_MAX" in src, "auto-resume must be bounded (no spin loop)"
    assert "auto_resume_count" in src, "must track/limit resume attempts per milestone"
    assert "if n >= _AUTO_RESUME_MAX:" in src


def test_handles_executing_stall_and_pre_exec_orphan():
    src = _src()
    # executing stall (heartbeat froze mid-run)
    assert 'if (_AUTO_RESUME_STALLS and row["status"] == "executing"' in src
    # never-claimed pre-exec orphan (execution job lost to a consumer restart)
    assert 'row["status"] in ("planning", "pending")' in src
    assert 'row.get("claimed_at") is None' in src
    # the CAS-guarded reset is now parameterised on the row's status (not hardcoded)
    assert "status = 'pending'" in src
    assert "WHERE id = %s AND status = %s" in src


def test_liveness_gate_still_precedes_resume():
    # a still-billing executing run must be refreshed (not re-dispatched → no
    # double-run); the costs-table liveness check must run BEFORE auto-resume.
    src = _src()
    assert "_executor_alive_within(" in src
    i_live = src.index("_executor_alive_within(")
    i_resume = src.index('_auto_resume_stalled(row["milestone_id"], "executing")')
    assert i_live < i_resume, "liveness gate must precede auto-resume"
