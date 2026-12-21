"""2026-10-31 (owner): two web-portal fixes.

1. Typing a cancel while Squad asks a clarifying question started a NEW
   clarification. Live trace (web, tenant_7a7d587bffbc9085): the reply
   "cancel — this was only an internal test, no work needed" was not a
   whole-message cancel word → evaluate_answer scored it as the ANSWER →
   Proceed with original+answer → routing.fresh_message → grounded discovery
   emitted clar_7f83… superseding clar_0ba2…. Same shared intake for
   Slack/WA/TG/web; "وقف" was not a cancel word anywhere.
2. Members (non-admin roles) saw a red "admin role required" banner: the
   portal fetched the admin-only /api/v1/workspaces + /api/v1/projects on
   every load. /auth/me now reports user.is_admin so the client never calls
   them for members.
"""
from __future__ import annotations

import asyncio
import pathlib

import pytest

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parent.parent

from v2.orchestration.text_intents import _is_cancel, is_cancel_intent  # noqa: E402

CANCELS = [
    "cancel", "Cancel", "stop", "STOP!", "إلغاء", "الغي", "ألغِ", "وقف", "وقّف", "توقف",
    "cancel — this was only an internal test, no work needed",
    "cancel please", "please cancel", "cancel it", "cancel the request", "stop for now",
    "no, cancel", "ok stop", "never mind", "nevermind", "forget it",
    "الغي الطلب", "وقف من فضلك", "لا خلص وقف", "إلغاء لو سمحت", "وقف، كان مجرد تجربة",
    "stop - just testing", "انسى الموضوع", "كنسل",
]
ANSWERS = [
    "the checkout completion page on the website",
    "stop the timer at zero", "stop showing the banner on mobile", "stop-loss orders",
    "cancel button should be red", "وقف التايمر عند الصفر", "الغي زر الدفع القديم واعمل جديد",
    "no", "yes", "لا", "the cancel flow in billing", "I want a stop button",
    "nope, the dashboard page", "",
]


@pytest.mark.parametrize("text", CANCELS)
def test_cancel_intents(text):
    assert is_cancel_intent(text), text


@pytest.mark.parametrize("text", ANSWERS)
def test_real_answers_are_not_cancel(text):
    assert not is_cancel_intent(text), text


def test_bare_word_set_gains_levantine_stop():
    assert _is_cancel("وقف") and _is_cancel("الغيه") and _is_cancel("كانسل")


# ── clarification gate: cancel phrase → Abandon (no new questions) ──────
_SESSION = {
    "id": "clar_web", "clarification_round": 1, "phone": "web:usr_x", "channel": "web",
    "data": {"original_text": "E2E web check: hi Squad",
             "clarification_history": [{"round": 1, "questions": ["which page?"], "answer": None}]},
}


@pytest.mark.parametrize("text", ["cancel — this was only an internal test, no work needed",
                                  "وقف", "الغي", "stop please", "إلغاء الطلب"])
def test_gate_abandons_on_cancel_phrase(text, monkeypatch):
    from clarification import gate

    async def _no_questions(**_kw):  # must never be reached on a cancel
        raise AssertionError("generate_questions called on a cancel")
    monkeypatch.setattr(gate, "generate_questions", _no_questions)
    out = asyncio.run(gate.evaluate_answer(session=dict(_SESSION), answer_text=text,
                                           tenant_id="tenant_7a7d587bffbc9085"))
    assert isinstance(out, gate.Abandon) and out.reason == "user_cancelled"


def test_repeat_guard_lets_cancel_phrase_through():
    from v2.memory_wiring import repeat_guard_answer
    pending = {"id": "clar_rg", "data": {"repeat_guard": True, "original_text": "x"}}
    called = []
    out = repeat_guard_answer(pending, "cancel please", inherit=called.append,
                              transition=called.append)
    assert out is None and called == []


def test_kickoff_interview_uses_same_vocabulary():
    from initiatives import kickoff_state as ks
    for w in ("الغي", "وقف", "cancel please", "إلغاء", "بطل", "exit"):
        assert ks.is_cancel(w), w
    assert not ks.is_cancel("stop sending duplicate emails")


def test_orphan_guard_catches_cancel_phrase_with_nothing_open():
    from v2.orchestration import spec_orchestrator as sp
    assert sp._is_cancel_phrase("cancel — just a test")
    assert sp._is_cancel_phrase("وقف من فضلك")
    assert not sp._is_cancel_phrase("add a cancel button to checkout")
    src = (ROOT / "v2" / "orchestration" / "spec_orchestrator.py").read_text()
    assert "_is_orphan_approval_token(text) or _is_cancel_phrase(text)" in src


def test_abandon_reply_is_in_user_language():
    from i18n.strings import STRINGS
    b = STRINGS["clarify_cancelled"]
    assert "تم الإلغاء" in b["ar"] and "Cancelled" in b["en"]
    src = (ROOT / "v2" / "orchestration" / "spec_orchestrator.py").read_text()
    block = src.split("isinstance(decision, _ClarAbandon)", 1)[1][:700]
    assert 'session_manager.close(pending["id"], "cancelled")' in block


# ── /auth/me reports is_admin (members never call admin endpoints) ──────
class _Req:
    cookies: dict = {}
    headers: dict = {}


def _me(monkeypatch, role):
    from api import auth
    from security import admin_roles
    sess = {"user_id": "usr_m", "tenant_id": "tenant_t", "email": "m@x.io", "name": "M",
            "plan": "team"}
    monkeypatch.setattr(auth, "get_current_user", lambda _r: sess)
    monkeypatch.setattr(auth, "load_json", lambda name: {
        "tenants": {"tenant_t": {"name": "T"}},
        "workspaces": {"ws1": {"name": "Main", "tenant_id": "tenant_t"},
                       "ws2": {"name": "Other", "tenant_id": "tenant_other"}},
        "projects": {"p1": {"name": "App", "tenant_id": "tenant_t", "workspace_id": "ws1",
                            "repos": {"r": {"url": "u"}}}},
    }[name])
    monkeypatch.setattr(admin_roles, "session_admin_role", lambda s: role)
    return asyncio.run(auth.get_me(_Req()))


def test_me_member_is_not_admin_and_keeps_member_safe_lists(monkeypatch):
    out = _me(monkeypatch, None)
    assert out["user"]["is_admin"] is False
    assert [w["id"] for w in out["tenant"]["workspaces"]] == ["ws1"]
    assert [p["id"] for p in out["tenant"]["projects"]] == ["p1"]


def test_me_admin_is_admin(monkeypatch):
    assert _me(monkeypatch, "owner")["user"]["is_admin"] is True


def test_me_fails_closed(monkeypatch):
    from security import admin_roles

    def boom(_s):
        raise RuntimeError("db down")
    out = _me(monkeypatch, None)
    monkeypatch.setattr(admin_roles, "session_admin_role", boom)
    from api import auth
    out = asyncio.run(auth.get_me(_Req()))
    assert out["user"]["is_admin"] is False
