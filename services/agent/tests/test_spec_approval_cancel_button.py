"""Regression for the 2026-09-09 "cancel doesn't work" bug.

Background
==========
The spec-level approval gate (`_handle_spec_approval`, state
spec_pending_approval) REUSES the button action_ids approve_analysis /
revise_analysis / cancel_task (see the "Per-button action_ids" block in
spec_orchestrator.py). A button click carries the action_id but EMPTY text.

`_handle_spec_approval` only dispatched the legacy per-todo buttons
(approve_todo / revise_todo). A cancel_task / approve_analysis /
revise_analysis click therefore fell through to
`parse_user_intent(text="")`, which returns an "Empty input" nudge — so the
click was silently DROPPED. A customer clicking ❌ Cancel on a plan awaiting
approval saw nothing happen and the spec sat in pending_approval forever.

The two pipeline gates (_handle_pipeline_gate) and the confirmation phase
(_handle_confirmation) all handled `btn == "cancel_task"`; this gate did not.

Fix
===
`_handle_spec_approval` now dispatches the standard action buttons, mirroring
_handle_pipeline_gate: approve_analysis/approve_plan → ✅, revise_analysis/
revise_plan → 📝, and cancel_task → cancel the spec + close the session.

Source-level pins (the handler needs a live orchestrator + DB session to
invoke, and the module uses 3.10+ union syntax that won't import on the 3.9
test venv), matching tests/test_resumer_last_executor_signal.py.
"""
from __future__ import annotations

import os
import re

_SRC_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "v2", "orchestration", "spec_orchestrator.py",
)


def _handle_spec_approval_src() -> str:
    """Slice out the _handle_spec_approval method body by source scan
    (avoids importing the 3.10+-union module on the 3.9 venv)."""
    lines = open(_SRC_PATH, encoding="utf-8").read().splitlines()
    start = None
    for i, ln in enumerate(lines):
        if re.match(r"\s+async def _handle_spec_approval\(", ln):
            start = i
            break
    assert start is not None, "could not locate _handle_spec_approval"
    # Method ends at the next same-indent `def`/`async def`.
    body = [lines[start]]
    for ln in lines[start + 1:]:
        if re.match(r"    (async )?def \w+\(", ln):
            break
        body.append(ln)
    return "\n".join(body)


def test_spec_gate_cancels_on_cancel_task_button():
    """A cancel_task button click at the spec-level approval gate must
    cancel the spec — not fall through to the 'Empty input' nudge."""
    src = _handle_spec_approval_src()
    assert 'btn == "cancel_task"' in src, (
        "_handle_spec_approval no longer dispatches the cancel_task button "
        "— a ❌ Cancel button click (empty text) will die as 'Empty input' "
        "and leave the spec stuck in pending_approval. See "
        "test_spec_approval_cancel_button.py."
    )
    # The cancel branch must actually cancel + close (not just ack).
    assert 'state="cancelled"' in src, (
        "cancel_task branch must set the spec state to cancelled."
    )
    assert 'close(sid, "cancelled")' in src, (
        "cancel_task branch must close the session as cancelled."
    )


def test_spec_gate_dispatches_approve_and_revise_buttons():
    """Approve/Revise buttons (empty text) must also be dispatched here,
    mirroring _handle_pipeline_gate — otherwise they die as 'Empty input'
    too."""
    src = _handle_spec_approval_src()
    assert 'btn in ("approve_analysis", "approve_plan")' in src, (
        "_handle_spec_approval no longer maps approve_analysis/approve_plan "
        "buttons — an approve button click would drop to 'Empty input'."
    )
    assert 'btn in ("revise_analysis", "revise_plan")' in src, (
        "_handle_spec_approval no longer maps revise_analysis/revise_plan "
        "buttons — a revise button click would drop to 'Empty input'."
    )
