"""Regression: the content-free "I drafted a plan… confirm exactly what should
change?" phantom clarify must NEVER reach a customer.

Root: _emit_grounded_clarification used to SUBSTITUTE that filler when the real
questions all failed the customer-safe sanitizer, then park the customer on it.
Now it drops the filler + any unsafe question and, if nothing specific survives,
PROCEEDS (returns False) instead of asking a non-question. Source-pin — importing
the orchestrator pulls heavy deps.
"""
from __future__ import annotations

import pathlib

import pytest

pytestmark = pytest.mark.unit

_SRC = (pathlib.Path(__file__).resolve().parent.parent
        / "v2" / "orchestration" / "spec_orchestrator.py").read_text()


def _fn() -> str:
    i = _SRC.index("async def _emit_grounded_clarification")
    j = _SRC.index("\n    async def ", i + 1)
    return _SRC[i:j]


def test_phantom_filler_is_not_substituted_anymore():
    body = _fn()
    # the old behaviour: substitute the filler + park. Must be gone.
    assert "clarify_confirm_change" not in body
    assert "I drafted a plan but need one detail" not in body


def test_no_safe_question_proceeds_instead_of_asking_a_non_question():
    body = _fn()
    # the filler is filtered out even if an upstream path (repair) emits it
    assert "need one detail to finalize" in body           # the guard token
    # and when nothing safe survives, we PROCEED (return False), not send filler
    assert "return False" in body
    assert "no_safe_question_proceeding" in body
