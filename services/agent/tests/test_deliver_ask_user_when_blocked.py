"""Regression for the 2026-09-11 "customer never asked" bug (P1).

When the planner returns a milestone that is BOTH `blocked` AND `ask_user`
(it has a clarification question), the pipeline's early return
`if plan_error or blocked:` fired FIRST — before the `if ask_user:` branch that
calls park_and_ask. So the question was written onto the milestone row but
never delivered: the customer was never asked and the spec died
(spec_a2dbfe1c). SISA flagged this as "customers lost while waiting".

Fix: the blocked/error early-return is skipped when `ask_user` is set, so a
pending question is always delivered (park_and_ask) instead of silently failing.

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


def test_blocked_early_return_excludes_ask_user():
    src = _src()
    assert "if (plan_error or blocked) and not ask_user:" in src, (
        "the blocked/error early-return must be skipped when ask_user is set — "
        "otherwise a blocked-with-question milestone is failed before "
        "park_and_ask can deliver the question (2026-09-11 spec_a2dbfe1c)."
    )
    # The unguarded form (which caused the bug) must be gone.
    assert "\n    if plan_error or blocked:\n" not in src, (
        "the unguarded 'if plan_error or blocked:' early-return is back — a "
        "pending clarification question will be dropped again."
    )
