"""pytest #14853 run 2 (2026-12-22): «Drop step 5 …» while the plan card waited went to the initiatives owner ask
(«Which project? Open it first (📊 status)») — a pending plan card owns drop / remove / change step N."""
from __future__ import annotations

import asyncio

import pytest

from chat import router


@pytest.mark.parametrize("state,expected", [
    ("spec_todos_pending_approval", True), ("pending_approval", True), ("spec_plans_pending_confirmation", True),
    ("spec_awaiting_dialogue", True), ("executing", False), ("", False), ("completed", False),
])
def test_plan_card_pending_states(state, expected):
    assert router.plan_card_pending("p", "t", get_active=lambda ph, t: {"state": state} if state else None) is expected


def test_plan_card_pending_never_raises():
    def boom(*a):
        raise RuntimeError("db down")
    assert router.plan_card_pending("p", "t", get_active=boom) is False


@pytest.mark.parametrize("text", [
    "📝 Drop step 5 — this request is only about pytest, the sandbox is not part of it.",
    "remove step 3", "delete step #2 please", "شيل الخطوة 5",
])
def test_drop_step_with_a_pending_plan_card_is_a_plan_tweak(monkeypatch, text):
    from initiatives import owner_ask
    assert (owner_ask.parse(text) or {}).get("op") == "drop_step"
    monkeypatch.setattr(owner_ask, "enabled", lambda tid="": True)
    monkeypatch.setattr(router, "plan_card_pending", lambda phone, tid: True)

    async def never(*a, **k):
        raise AssertionError("owner_ask must not see a plan tweak")
    monkeypatch.setattr(owner_ask, "maybe_typed", never)
    out = asyncio.run(router._pr_triage(phone="p", text=text, channel="web", chat_id="c", tenant_id="t"))
    assert out is None          # falls through to the request's own plan-revision path


def test_drop_step_without_a_plan_card_still_reaches_owner_ask(monkeypatch):
    from chat import cards, pending
    from initiatives import flag, owner_ask
    monkeypatch.setattr(owner_ask, "enabled", lambda tid="": True)
    monkeypatch.setattr(router, "plan_card_pending", lambda phone, tid: False)
    monkeypatch.setattr(pending, "resolve_user", lambda *a: {"id": "u1"})
    monkeypatch.setattr(flag, "user_live", lambda *a: True)
    monkeypatch.setattr(cards, "cards_enabled", lambda *a: True)
    seen = []

    async def typed(origin, user, text):
        seen.append(text)
        return "card"
    monkeypatch.setattr(owner_ask, "maybe_typed", typed)
    assert asyncio.run(router._pr_triage(phone="p", text="drop step 2 of goal 6", channel="web", chat_id="c",
                                         tenant_id="t")) == "card"
    assert seen == ["drop step 2 of goal 6"]
