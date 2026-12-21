"""Regression for the 2026-09-11 contradictory todo-preview message.

spec_ad2f27bd: a milestone parked for a clarification (awaiting_user_input) —
park_and_ask delivered "planner needs clarification — reply with your answer".
But _format_todo_preview_message ALSO ran and emitted an unconditional
"✅ Step 1 of 2 done" header followed by "⚠️ Todo did not fully succeed:
❌ ... didn't land — send the task again". So the customer was told, for the
same step, BOTH "reply with your answer" AND "send the task again".

Fix:
  * a parked (awaiting_user_input) step renders "⏸ waiting for your answer",
    not "done" + "didn't land" — park_and_ask owns the real question.
  * the "✅ done" header is emitted ONLY when the todo actually succeeded;
    otherwise "⚠️ needs attention".

File-level pin (spec_pipeline_v2 needs a live DB + 3.10 unions).
"""
from __future__ import annotations

import os

_SRC = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "v2", "orchestration", "spec_pipeline_v2.py",
)


def _src() -> str:
    with open(_SRC, encoding="utf-8") as fh:
        return fh.read()


def test_parked_step_shows_waiting_not_done_or_failed():
    src = _src()
    assert 'if any(ms.get("awaiting_user_input") for ms in ms_list):' in src, (
        "a parked (awaiting_user_input) step must be detected and rendered as "
        "'waiting for your answer' — not 'done' + 'didn't land, send again'."
    )
    # 2026-10-29 spec_982def7f: the parked step renders NOTHING — the question
    # message (park_and_ask) is the one surface; the banner doubled every question.
    assert 'return ""' in src.split('if any(ms.get("awaiting_user_input") for ms in ms_list):', 1)[1][:400]


def test_done_header_is_conditional_on_success():
    src = _src()
    # The unconditional '✅ Step ... done' header is gone.
    assert 'head = f"\\n✅ *Step {idx + 1} of {total} done*"\n' not in src, (
        "the '✅ Step done' header is unconditional again — a failed todo will "
        "be crowned 'done' above a 'did not fully succeed' body."
    )
    assert 'if todo_result.get("ok")\n' in src
    assert "needs attention" in src
