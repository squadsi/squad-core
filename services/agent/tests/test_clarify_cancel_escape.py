"""test_clarify_cancel_escape.py — "Cancel" must actually cancel.

Founder, 2026-07-03 evening: replying "Cancel" to a clarification
question did NOTHING — evaluate_answer treated every reply as an
answer to re-score, and the Abandon decision type existed but was
never returned by anything nor handled by any caller. Pins:
  1. a cancel-intent reply (EN/AR) returns Abandon
  2. a normal answer still flows (never Abandon)
  3. the orchestrator caller closes the session and CONFIRMS
"""
from __future__ import annotations

import asyncio
import pathlib

import pytest

pytestmark = pytest.mark.unit

from clarification.gate import Abandon, evaluate_answer

ROOT = pathlib.Path(__file__).resolve().parent.parent

_SESSION = {
    "id": "clar_test", "clarification_round": 1,
    "data": {"original_text": "fix the Tamara return page",
             "clarification_history": [
                 {"round": 1, "questions": ["which page?"], "answer": None}]},
}


def _eval(answer: str):
    return asyncio.run(evaluate_answer(
        session=dict(_SESSION), answer_text=answer, tenant_id="ten_x"))


def test_cancel_returns_abandon():
    for word in ("Cancel", "cancel", "  CANCEL ", "إلغاء", "الغاء", "stop"):
        out = _eval(word)
        assert isinstance(out, Abandon), f"{word!r} must abandon, got {out}"
        assert out.reason == "user_cancelled"


def test_real_answer_is_never_abandon():
    out = _eval("the checkout completion page on the website")
    assert not isinstance(out, Abandon)


def test_caller_closes_session_and_confirms():
    src = (ROOT / "v2" / "orchestration" / "spec_orchestrator.py").read_text()
    block = src.split("isinstance(decision, _ClarAbandon)", 1)[1][:600]
    assert 'session_manager.close(pending["id"], "cancelled")' in block
    assert "clarify_cancelled" in block


def test_cancelled_string_is_localized():
    from i18n.strings import STRINGS
    bucket = STRINGS.get("clarify_cancelled") or {}
    assert bucket.get("en") and bucket.get("ar")
