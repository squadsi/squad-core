"""Regression: 2026-10-21 04:16 UTC, Slack session 94ea0801 (super-admin).

The user clicked the plan card's ✅ BUTTON and saw, in order:
  "Clicked ✅ by @a.example" -> edge ack "✅ تمام، بلّشت" -> a 7s
  "*هل توافق على الخطة بالكامل؟* ... ✅ Confirm — ابدأ العمل ❌ Back — ..."
  prompt -> work started after the auto-confirm.
"Started" then "confirm?" is a contradiction, and English labels leaked into
an Arabic message.

Pinned contract (v2/orchestration/approve_direct.py, kill switch
button-approve-direct default on):
  * approve BUTTON = confirmation: no confirm prompt, execution starts at once,
    exactly one ack (the edge one; orchestrator dedups on the utils/once key)
  * TYPED approve, router approve >= 0.85, scope=all, single pending plan ->
    starts directly, one ack
  * TYPED ambiguous / low confidence -> confirm prompt, NO start ack until the
    confirm resolves; the ack goes out when the intent fires
  * confirm prompt fully in the session language (localized button labels)
"""
from __future__ import annotations

import asyncio
import contextvars
import importlib
from types import SimpleNamespace

import pytest

from v2.orchestration import approve_direct as ad
from v2.orchestration import confirm_prompts as cp
from v2.orchestration import session_ux as sux

SID = "94ea0801-4703-43cf-aebe-124ea7c9a499"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    sux._reset_for_tests()
    yield
    sux._reset_for_tests()


def _sess(state="spec_pending_approval", lang="ar"):
    return {"id": SID, "phone": "user_5a446d973911b80c", "tenant_id": "tenant_aa",
            "state": state, "context_summary": f"[lang:{lang}]", "task_number": 1500,
            "thread_ts": "1792909000.000100", "messages": [],
            "data": {"spec_id": "spec_66fcf4c", "ctx": {"planned_milestone_ids": ["m1"]}}}


class _World:
    """Orchestrator with the DB / pipeline edges stubbed; records what the
    user would see."""

    def __init__(self, monkeypatch, *, single_plan=True):
        import v2.orchestration.spec_orchestrator as so
        from v2.orchestration import feedback_window as fw
        # conftest pops v2.spec / session_manager from sys.modules between
        # tests: patch the objects the code under test will actually resolve.
        spec_mod = importlib.import_module("v2.spec")
        sms = {id(m): m for m in (so.session_manager,
                                  importlib.import_module("v2.orchestration.session_manager"))}

        self.acks, self.states, self.windows, self.started = [], [], [], []

        async def _wa_send(*a, **k):
            pass

        async def _where(wa, phone, text, channel, chat_id, thread):
            self.acks.append(text)

        monkeypatch.setattr(sux, "send_where_user_is", _where)
        for sm in sms.values():
            monkeypatch.setattr(sm, "add_message", lambda *a, **k: None)
            monkeypatch.setattr(sm, "update", lambda sid, **k: self.states.append(k.get("state")))
        monkeypatch.setattr(spec_mod, "get_spec", lambda sid: {"id": sid, "state": "pending"})
        monkeypatch.setattr(spec_mod, "list_todos_for_spec",
                            lambda sid: [{"id": "t1", "state": "pending"}, {"id": "t2", "state": "pending"}])
        monkeypatch.setattr(spec_mod, "update_spec", lambda *a, **k: None)
        monkeypatch.setattr(spec_mod, "update_todo", lambda *a, **k: None)

        def _open(sid, **k):
            self.windows.append(k)
        monkeypatch.setattr(fw, "open_window", _open)
        monkeypatch.setattr(fw, "close_window", lambda sid: None)

        def _mark(sid):
            w = self.windows[-1]
            return fw.PendingIntent(action=w["action"], scope=w["scope"], points=w["points"],
                                    feedback_buffer="", opened_at=0, fire_at=0, phase="firing")
        monkeypatch.setattr(fw, "mark_firing", _mark)
        monkeypatch.setattr(ad, "is_single_pending_plan", lambda s: single_plan)
        self.o = so.SpecOrchestrator(_wa_send)

        async def _noop(*a, **k):
            return None

        async def _start(session, spec, approved, *a, **k):
            self.started.append([t["id"] for t in approved])
            return ""
        monkeypatch.setattr(self.o, "_flag_high_risk_for_technician", _noop)
        monkeypatch.setattr(self.o, "_start_execution", _start)

    async def gate(self, text, session=None):
        s = session or _sess()
        out = await self.o._handle_spec_approval(s, text, "tenant_aa", "w", "slack", "D0B2")
        await asyncio.sleep(0)
        return out

    async def plans_gate(self, text, session=None):
        s = session or _sess("spec_plans_pending_approval")
        out = await self.o._handle_pipeline_gate(s, text, stage="plans", tenant_id="tenant_aa",
                                                 workspace_id="w", channel="slack", chat_id="D0B2")
        await asyncio.sleep(0)
        return out


def _in_click(fn, *, action="", sid=SID):
    """Run fn inside a request context bound like main.py binds a click."""
    from v2.orchestration import action_dispatch as adp

    async def _run():
        adp.bind_click_context(action, sid, "1792909000.000100")
        return await fn()
    return contextvars.copy_context().run(lambda: asyncio.ensure_future(_run()))


def _intent(conf, intent="approve", scope="all"):
    return SimpleNamespace(intent=intent, confidence=conf, scope=scope, points=[])


# ── button path ────────────────────────────────────────────────────────

@pytest.mark.asyncio()
async def test_sq_action_button_starts_directly_no_confirm_single_ack(monkeypatch):
    w = _World(monkeypatch)
    # the edge already posted its ack for this click (shares the once key)
    assert sux.claim_once(sux.approve_ack_key(SID), ttl_s=sux.APPROVE_ACK_TTL_S)
    out = await _in_click(lambda: w.gate("✅"))
    assert "Confirm" not in (out or "") and "تأكيد" not in (out or "")
    assert "؟" not in (out or "") and "?" not in (out or "")
    assert w.started == [["t1", "t2"]]                       # execution started now
    assert w.windows[-1]["action"] == "approve" and w.windows[-1]["scope"] == "all"
    assert w.acks == []                                      # edge ack was the only one


@pytest.mark.asyncio()
async def test_structured_approve_button_without_edge_ack_acks_once(monkeypatch):
    w = _World(monkeypatch)
    out = await _in_click(lambda: w.gate(""), action="approve_plan")
    assert w.started == [["t1", "t2"]] and "?" not in (out or "")
    assert w.acks == ["✅ تمام، بلّشت"]
    # pre_route on the same click must not post a second one
    assert not sux.post_approve_ack(w.o, _sess(), "slack", "D0B2")


@pytest.mark.asyncio()
async def test_button_on_plans_gate_starts_directly(monkeypatch):
    from v2.orchestration import spec_pipeline as sp
    w = _World(monkeypatch)
    fired = []

    async def _plans(**k):
        fired.append(k["approved_indices"])
    monkeypatch.setattr(sp, "on_plans_approved", _plans)
    out = await _in_click(lambda: w.plans_gate("✅"))
    await asyncio.sleep(0.01)
    assert out == "" and fired == [[]]
    assert w.acks == ["✅ تمام، بلّشت"]


# ── typed path ─────────────────────────────────────────────────────────

@pytest.mark.asyncio()
@pytest.mark.parametrize("text", ["✅", "ok", "تمام"])
async def test_typed_high_confidence_starts_directly(monkeypatch, text):
    w = _World(monkeypatch)
    ad.remember_intent(SID, _intent(0.9))
    out = await w.gate(text)
    assert w.started == [["t1", "t2"]] and "?" not in (out or "")
    assert w.acks == ["✅ تمام، بلّشت"]


@pytest.mark.asyncio()
async def test_typed_high_confidence_but_other_plan_pending_keeps_confirm(monkeypatch):
    w = _World(monkeypatch, single_plan=False)
    ad.remember_intent(SID, _intent(0.95))
    out = await w.gate("✅")
    assert w.started == [] and "نبدأ بتنفيذ الخطة كاملة؟" in out
    assert w.acks == []


@pytest.mark.asyncio()
@pytest.mark.parametrize("text,conf", [("✅", 0.7), ("ok", 0.6), ("تمام", 0.8)])
async def test_typed_ambiguous_shows_confirm_without_early_ack(monkeypatch, text, conf):
    w = _World(monkeypatch)
    ad.remember_intent(SID, _intent(conf))
    s = _sess()
    # pre_route runs before the gate: a typed approval must NOT be acked early
    assert await sux.pre_route(w.o, s, text, s["phone"], "tenant_aa", "w", "slack", "D0B2") is None
    out = await w.gate(text, s)
    assert w.started == [] and "spec_pending_confirmation" in w.states
    assert "تأكيد — ابدأ العمل" in out and "بلّشت" not in out
    assert w.acks == []
    # the confirm resolves (✅ or the 7s auto-confirm) -> work starts, ONE ack
    await w.o._fire_pending_intent(s, "tenant_aa", "w", "slack", "D0B2")
    await asyncio.sleep(0)
    assert w.started == [["t1", "t2"]] and w.acks == ["✅ تمام، بلّشت"]


@pytest.mark.asyncio()
async def test_typed_approve_with_detail_keeps_confirm(monkeypatch):
    w = _World(monkeypatch)
    ad.remember_intent(SID, _intent(0.95))
    out = await w.gate("✅ بس خلّي الزر أزرق")
    assert w.started == [] and "تأكيد" in out


def test_router_verdict_is_per_session():
    ad.remember_intent("other-session", _intent(0.99))
    assert ad.routed_intent(SID) is None
    assert ad.skip_confirm_reason(_sess(), "✅", None) == ""


def test_thanks_is_not_a_typed_approval(monkeypatch):
    monkeypatch.setattr(ad, "is_single_pending_plan", lambda s: True)
    ad.remember_intent(SID, _intent(0.95))
    assert ad.skip_confirm_reason(_sess(), "شكرا", None) == ""
    assert ad.skip_confirm_reason(_sess(), "تمام", None) == "typed_high_confidence"


def test_single_pending_plan_fails_closed(monkeypatch):
    db = importlib.import_module("db")

    def _boom():
        raise RuntimeError("no db")
    monkeypatch.setattr(db, "get_cursor", _boom)
    assert ad.is_single_pending_plan(_sess()) is False


# ── localization ───────────────────────────────────────────────────────

def test_confirm_prompt_arabic_has_no_english_labels():
    for out in (cp.spec_prompt("ar", action="approve", scope="all", points=[]),
                cp.spec_prompt("ar", action="approve", scope="points", points=[1, 3]),
                cp.stage_prompt("ar", stage="plans", action="approve", scope="all", points=[]),
                cp.stage_prompt("ar", stage="analyses", action="revise", scope="all", points=[]),
                cp.spec_prompt("ar", action="revise", scope="all", points=[], feedback="بس الواجهة")):
        assert not any(w in out for w in ("Confirm", "Back", "Approve", "auto-confirm", "Send", "Reply")), out
    out = cp.spec_prompt("ar", action="approve", scope="points", points=[1, 3])
    assert "الخطوة 1، 3" in out


def test_confirm_prompt_buttons_are_the_tail_and_localized():
    from v2.audience import split_action_tail
    ar = cp.spec_prompt("ar", action="approve", scope="all", points=[])
    body, tail = split_action_tail(ar)
    assert tail.splitlines() == ["  ✅ تأكيد — ابدأ العمل", "  ❌ رجوع — بدون تغيير"] or \
        tail.splitlines() == ["✅ تأكيد — ابدأ العمل", "  ❌ رجوع — بدون تغيير"]
    assert "7" in body
    en = cp.spec_prompt("en", action="approve", scope="all", points=[])
    assert en.startswith("*Approve the whole plan?*")
    assert en.rstrip().endswith("❌ Back — keep things as they are")
    assert cp.stage_prompt("en", stage="plans", action="approve", scope="points", points=[2]) \
        .startswith("*Approve the plans (step 2)?*")


@pytest.mark.asyncio()
async def test_gate_prompt_follows_session_language(monkeypatch):
    w = _World(monkeypatch)
    out_en = await w.gate("✅ 1", _sess(lang="en"))
    assert out_en.startswith("*Approve step 1?*") and "✅ Confirm — start the work" in out_en
    out_ar = await w.gate("✅ 1", _sess(lang="ar"))
    assert out_ar.startswith("*نبدأ بتنفيذ الخطوة 1؟*") and "Confirm" not in out_ar
