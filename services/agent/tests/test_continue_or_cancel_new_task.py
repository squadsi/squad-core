"""Regression for the 2026-09-10 "customer task auto-cancelled" bug.

At the Continue-or-Cancel prompt (state waiting_for_continue_or_new), a new
task the customer types is classified INTENT_NEW_TASK, which the handler maps
to cancel ("cancel current + start new"). The cancel branch only re-ran a
STASHED `pending_new_message`; when the stash was empty/stale it answered
"Task cancelled. Send your new task when ready." — dropping a task the
customer had just sent. Symptom: customer sends a Slack task → "📥 Got it" →
"Task cancelled", and can't get anything to run.

Fix: the cancel branch falls back to the CURRENT message when the intent is a
new task and the stash is empty — so a real task is executed, never dropped.
Bare cancels ("2"/"cancel"/"❌") and plain cancel intents still end cleanly.

Source-level pins (the handler needs a live orchestrator + LLM router + DB, and
the module uses 3.10+ unions that won't import on the 3.9 test venv), matching
tests/test_resumer_last_executor_signal.py.
"""
from __future__ import annotations

import os

_SRC = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "v2", "orchestration", "spec_orchestrator.py",
)


def _src() -> str:
    with open(_SRC, encoding="utf-8") as fh:
        return fh.read()


def test_new_task_intent_is_tracked():
    assert "_is_new_task_intent = (_intent == INTENT_NEW_TASK)" in _src(), (
        "the continue-or-cancel handler must track new-task intent separately "
        "so a real task at the prompt isn't dropped as a bare cancel."
    )


def test_cancel_branch_falls_back_to_current_message():
    src = _src()
    assert '_new_task = pending or (text or "").strip()' in src, (
        "cancel branch no longer falls back to the current message — a new "
        "task with an empty stash will be dropped again (2026-09-10 bug)."
    )
    assert "and (pending or _is_new_task_intent)" in src, (
        "the run-the-task guard must allow the current message when the intent "
        "is a new task (not only when a stash exists)."
    )
    # The old drop-only shape (return handle_new_message ONLY for `pending`)
    # must be gone.
    assert "if pending and not _is_bare_cancel:\n                return await self._handle_new_message(\n                    phone, pending," not in src, (
        "the pending-only cancel branch is back — the current-message fallback "
        "was lost."
    )
