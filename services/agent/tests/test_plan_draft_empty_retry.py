"""2026-10-27 — "the project reached plan but I can't find it to approve".

The plan job (initiative.plan) for an Arabic owner's project logged
project_plan_draft_empty: the "metadata" stage model (Claude Haiku 5.5) had no
entry in model_out_limit → the 8000 unknown default → both LLM tries stopped
at output_tokens == 8000 (adaptive thinking ate the budget) with the JSON cut
mid-string. The owner then got an ENGLISH guide card with a broken typed
command and a "📊 Project status" button that said "I'm drafting the plan".

Pinned here (synthetic fixtures only — no customer data):
  * Haiku 5.5 / Opus 5.5 output cap = 128K (model card)
  * llm_json retries with backoff and logs metadata only (never the answer)
  * an empty draft → ONE Arabic card "ما قدرت حضّر الخطة، عم نعيد المحاولة" +
    🔄 جرّب مرة تانية; the job retries (durable backoff); the last attempt
    dead-letters → ops Attention
  * the plan card buttons: ✅ اعتمد / ✏️ عدّل / ❓ سؤال
  * answered decisions never keep escalation timers
"""
from __future__ import annotations

import asyncio

import pytest

from chat import cards
from initiatives import approvals, code_map, escalation, gates, guide, memory, notify, plan_store, store
from initiatives import plan as pl

T, IID = "t_syn", "ini_syn"
FENCE = "\x60\x60\x60json\n"


# ── root cause: the output cap ───────────────────────────────────────────

@pytest.mark.parametrize("model", ["bedrock/global.anthropic.claude-haiku-5-5",
                                   "global.anthropic.claude-haiku-5-5",
                                   "bedrock/global.anthropic.claude-opus-5-5"])
def test_claude_55_output_cap_is_the_model_card_value(model):
    from contracts.model_limits import model_out_limit
    assert model_out_limit(model) == 128000      # was the 8000 unknown default


def test_older_claude_caps_unchanged():
    from contracts.model_limits import model_out_limit
    assert model_out_limit("bedrock/us.anthropic.claude-haiku-4-5") == 64000
    assert model_out_limit("bedrock/us.anthropic.claude-opus-4-5") == 64000
    assert model_out_limit("bedrock/us.anthropic.claude-sonnet-5") == 128000


# ── llm_json: retries with backoff, metadata-only logs ──────────────────

class _Rec:
    def __init__(self):
        self.events = []

    def _add(self, ev, **kw):
        self.events.append((ev, kw))

    info = warning = debug = _add


SECRET_PLAN = "Synthetic plan line that must never be logged"


def test_cut_answer_is_retried_after_a_backoff_and_never_logged(monkeypatch):
    rec = _Rec()
    monkeypatch.setattr(pl, "log", rec)
    calls, naps = [], []

    def call(system, prompt):
        calls.append(prompt)
        if len(calls) == 1:     # cut at the token cap: open string, open brackets
            return '{"features": [{"title": "' + SECRET_PLAN
        return '{"features": [{"title": "ok"}]}'
    out = pl.llm_json("s", "p", call=call, sleep=naps.append)
    assert out == {"features": [{"title": "ok"}]}
    assert naps == [pl.LLM_BACKOFF_S[0]] and "compact JSON" in calls[1]
    unusable = [kw for ev, kw in rec.events if ev == "plan_llm_unusable"]
    assert unusable and unusable[0]["truncated"] is True
    assert any(ev == "plan_llm_recovered" for ev, _ in rec.events)
    assert SECRET_PLAN not in repr(rec.events)            # no answer text, ever
    assert all("tail" not in kw for _, kw in rec.events)


def test_empty_answers_use_every_attempt_with_growing_backoff(monkeypatch):
    monkeypatch.setattr(pl, "log", _Rec())
    calls, naps = [], []
    assert pl.llm_json("s", "p", call=lambda s, p: calls.append(p) or "", sleep=naps.append) == {}
    assert len(calls) == pl.LLM_ATTEMPTS == 3
    assert naps == list(pl.LLM_BACKOFF_S)


def test_a_raising_call_is_retried_not_raised(monkeypatch):
    monkeypatch.setattr(pl, "log", _Rec())
    n = []

    def call(s, p):
        n.append(1)
        if len(n) < 3:
            raise TimeoutError("synthetic")
        return '{"features": []}'
    assert pl.llm_json("s", "p", call=call, sleep=lambda s: None) == {"features": []}


def test_answer_shape_is_metadata_only():
    assert pl.answer_shape('{"a": "x"}') == {"chars": 10, "fenced": False, "truncated": False}
    assert pl.answer_shape(FENCE + '{"a": [1, ')["truncated"] is True
    assert pl.answer_shape(FENCE + '{"a": [1, ')["fenced"] is True
    assert pl.answer_shape("")["truncated"] is False


# ── an empty draft: one clear Arabic card, then silent retries ─────────

def _env(monkeypatch, *, raw=None, ini_extra=None):
    from initiatives import architecture, question_queue
    sent, saved = [], []
    ini = {"id": IID, "tenant_id": T, "name": "Synthetic Funnels", "kind": "continuation",
           "status": "planning", "goal": "g", "lang": "ar",
           "charter_json": {"versions": [{"goal": "g"}]}, **(ini_extra or {})}
    monkeypatch.setattr(gates.flag, "is_active", lambda *a, **k: True)
    monkeypatch.setattr(store, "get", lambda *a, **k: dict(ini))
    monkeypatch.setattr(store, "initiative_repos", lambda *a, **k: [
        {"project_id": "p1", "repo_name": "repo-a"}])
    monkeypatch.setattr(store, "tenant_repos", lambda *a, **k: [{"project_id": "p1",
                                                                 "name": "repo-a"}])
    monkeypatch.setattr(store, "save_charter_key",
                        lambda t, i, k, v: saved.append((k, v)))
    monkeypatch.setattr(architecture, "project_lang", lambda ini: "ar")

    async def _no_gate(*a, **k):
        return []
    monkeypatch.setattr(architecture, "kickoff_gate", _no_gate)
    monkeypatch.setattr(architecture, "context_block", lambda *a, **k: "")
    monkeypatch.setattr(question_queue, "open_rows", lambda t, i: [])
    monkeypatch.setattr(escalation, "obsolete_stale", lambda t, i: saved.append(("sweep", i)))
    monkeypatch.setattr(code_map, "code_list", lambda *a, **k: [])
    monkeypatch.setattr(memory, "select", lambda *a, **k: {"block": "", "ids": [], "tokens": 0})
    monkeypatch.setattr(pl, "llm_json", lambda *a, **k: raw if raw is not None else {})
    monkeypatch.setattr(plan_store, "propose_plan", lambda **k: 501)
    monkeypatch.setattr(gates, "_a_user", lambda *a, **k: ({"A": "u_a"}, {"id": "u_a"}))

    async def _send(tenant_id, user, en, ar, **k):
        sent.append({"en": en, "ar": ar, **k})
        return {"sent": True}
    monkeypatch.setattr(notify, "send", _send)

    async def _req(**k):
        sent.append({"decision": k})
    monkeypatch.setattr(approvals, "request_decision", _req)
    return sent, saved


def test_first_empty_draft_tells_the_owner_once_in_arabic_with_no_command(monkeypatch):
    sent, saved = _env(monkeypatch)
    out = asyncio.run(gates.draft_plan(T, IID, attempt=1))
    assert out["reason"] == "llm_empty" and out["notified"] is True
    assert len(sent) == 1
    msg = sent[0]
    assert msg["kind"] == "plan_failed" and msg["lang"] == "ar"   # was "en" (the bug)
    assert "ما قدرت حضّر الخطة، عم نعيد المحاولة" in msg["ar"]
    assert "/project" not in msg["ar"] + msg["en"] and IID not in msg["ar"] + msg["en"]
    marker = [v for k, v in saved if k == gates.PLAN_STATE_KEY]
    assert marker and marker[0]["failed_at"] and marker[0]["reason"] == "llm_empty"
    assert ("sweep", IID) in saved                 # stale escalation timers swept


def test_later_attempts_retry_silently(monkeypatch):
    sent, saved = _env(monkeypatch)
    out = asyncio.run(gates.draft_plan(T, IID, attempt=2))
    assert out["reason"] == "llm_empty" and sent == []


def test_a_good_draft_clears_the_failed_marker_and_asks_for_approval(monkeypatch):
    plan = {"features": [{"title": "F", "milestones": [
        {"title": "M1", "outcome": "you can test it", "acceptance": ["works"],
         "specs": [{"title": f"s{i}", "brief": "b", "repo": "repo-a"} for i in range(5)]}]}]}
    from initiatives import architecture
    sent, saved = _env(monkeypatch, raw=plan, ini_extra={"charter_json": {
        "versions": [{"goal": "g"}], "plan": {"failed_at": "2026-10-27T08:16:35Z"}}})

    async def _no_arch(*a, **k):
        return []
    monkeypatch.setattr(architecture, "ask_for_plan", _no_arch)
    out = asyncio.run(gates.draft_plan(T, IID, attempt=2))
    assert out["ok"] is True and out["decision_id"] == 501
    assert (gates.PLAN_STATE_KEY, {}) in saved
    assert [s for s in sent if "decision" in s][0]["decision"]["kind"] == "plan_approval"


def test_job_retries_with_backoff_then_dead_letters_for_ops(monkeypatch):
    from job_queue.durable_runner import PermanentJobError

    async def _empty(*a, **k):
        return {"ok": False, "reason": "llm_empty"}
    monkeypatch.setattr(gates, "draft_plan", _empty)
    payload = {"tenant_id": T, "initiative_id": IID}
    with pytest.raises(gates.PlanDraftEmpty):           # retryable → durable backoff
        asyncio.run(gates.run_plan_job({"id": "aj_1", "attempts": 1, "max_attempts": 4,
                                        "payload": payload}, None))
    with pytest.raises(PermanentJobError):              # last attempt → dead → Attention
        asyncio.run(gates.run_plan_job({"id": "aj_1", "attempts": 4, "max_attempts": 4,
                                        "payload": payload}, None))


def test_other_outcomes_complete_the_job(monkeypatch):
    async def _waits(*a, **k):
        return {"ok": False, "reason": "questions_open"}
    monkeypatch.setattr(gates, "draft_plan", _waits)
    asyncio.run(gates.run_plan_job({"id": "aj_2", "attempts": 1, "payload": {}}, None))


def test_plan_jobs_get_room_to_retry(monkeypatch):
    seen = {}
    monkeypatch.setattr(gates.flag, "is_active", lambda *a, **k: True)
    from job_queue import durable as dq
    monkeypatch.setattr(dq, "enqueue", lambda jt, p, **k: seen.update(k) or {"id": "aj"})
    gates.schedule_plan(T, IID, key="x")
    assert seen["max_attempts"] == gates.PLAN_MAX_ATTEMPTS >= 3


def test_dead_plan_job_is_a_danger_attention_item():
    from api.ops_v2 import attention
    items = attention.build_items({"jobs": [{
        "id": "aj_1", "tenant_id": T, "job_type": "initiative.plan", "status": "dead",
        "attempts": 4, "max_attempts": 4, "age_s": 5,
        "error": "permanent:plan_draft_empty after 4 attempts"}]})
    assert items[0]["severity"] == "danger" and "initiative.plan" in items[0]["title"]


# ── the guide step + the 🔄 button ─────────────────────────────────────

def test_status_after_a_failed_draft_offers_try_again_not_drafting():
    f = guide.Facts(status="planning", kind="continuation", plan_failed=True)
    step = guide.next_step(f, name="X", lang="ar")
    assert step.key == "replan" and "ما قدرت حضّر الخطة، عم نعيد المحاولة" in step.text
    assert cards.localize_label(step.label, "ar") == "🔄 جرّب مرة تانية"
    ok = guide.next_step(guide.Facts(status="planning", kind="continuation"), name="X", lang="ar")
    assert ok.key == "status"                       # unchanged when nothing failed


def test_plan_failed_reads_the_marker():
    assert gates.plan_failed({"charter_json": {"plan": {"failed_at": "x"}}})
    assert not gates.plan_failed({"charter_json": {"plan": {}}})
    assert not gates.plan_failed({"charter_json": {}})
    assert not gates.plan_failed({})


def _retry_env(monkeypatch, *, pending=None, active=False):
    from initiatives import architecture
    saved, queued = [], []
    monkeypatch.setattr(gates, "pending_gate", lambda t, i: pending)
    monkeypatch.setattr(gates, "_plan_job_active", lambda t, i: active)
    monkeypatch.setattr(store, "save_charter_key", lambda t, i, k, v: saved.append((k, v)))
    monkeypatch.setattr(architecture, "answered", lambda t, i: [{"text": "DB: Postgres"}])
    monkeypatch.setattr(gates, "schedule_plan",
                        lambda t, i, **k: queued.append(k) or {"id": "aj_new"})
    return saved, queued


def test_try_again_queues_a_fresh_draft_with_the_binding_note(monkeypatch):
    saved, queued = _retry_env(monkeypatch)
    r = gates.retry_plan(T, {"id": IID, "status": "planning"}, user_id="u_a")
    assert r["queued"] is True and queued[0]["key"].startswith("retry:")
    assert "binding" in queued[0]["note"] and queued[0]["requested_by"] == "u_a"
    assert (gates.PLAN_STATE_KEY, {}) in saved
    gates.retry_plan(T, {"id": IID, "status": "planning"}, user_id="u_a")
    assert queued[0]["key"] != queued[1]["key"]


def test_try_again_never_doubles_a_queued_draft_or_replaces_a_ready_plan(monkeypatch):
    _, queued = _retry_env(monkeypatch, active=True)
    assert gates.retry_plan(T, {"id": IID, "status": "planning"}, user_id="u")["reason"] \
        == "already_queued"
    _, queued2 = _retry_env(monkeypatch, pending={"id": 9, "decision_type": "plan_approval"})
    assert gates.retry_plan(T, {"id": IID, "status": "planning"}, user_id="u")["reason"] \
        == "plan_ready"
    assert queued == [] and queued2 == []


def test_failed_text_is_plain_in_both_languages():
    assert gates.failed_text("X", "ar") == "مشروع «X»: ما قدرت حضّر الخطة، عم نعيد المحاولة."
    assert "retrying" in gates.failed_text("X", "en")


# ── the plan card: ✅ اعتمد / ✏️ عدّل / ❓ سؤال ─────────────────────────

def test_plan_card_buttons_in_arabic():
    labels = [cards.localize_label(b.label, "ar") for b in cards.BUTTONS["plan"]]
    assert labels == ["✅ اعتمد", "✏️ عدّل", "❓ سؤال"]
    assert [b.key for b in cards.BUTTONS["plan"]] == ["approve", "change", "ask"]


def test_plan_question_is_answered_never_recorded(monkeypatch):
    from chat import actions
    hit = []

    async def _q(tenant_id, a, user, text, lang):
        hit.append(a["kind"])
        return actions.ClickResult(False, "reason", "clarify")
    monkeypatch.setattr(actions, "_arch_question", _q)
    monkeypatch.setattr(actions.repo, "claim", lambda *a, **k: pytest.fail("recorded"))
    res = asyncio.run(actions.decide(T, {"id": "a1", "kind": "plan", "initiative_id": IID,
                                         "decision_id": 9, "subject_json": {"lang": "ar"}},
                                     {"id": "u_a"}, key="ask", text="why 3 goals?",
                                     channel="slack"))
    assert hit == ["plan"] and res.state == "clarify"


# ── escalations: never chase an answered decision ───────────────────────

class _Cur:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    def execute(self, sql, args=()):
        self.sql.append((sql, args))

    def fetchall(self):
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_cancel_for_decision_cancels_only_queued_timers_of_that_decision(monkeypatch):
    from job_queue import durable as dq
    cur = _Cur([{"id": "aj_a"}, {"id": "aj_b"}])
    monkeypatch.setattr(dq, "_cursor", lambda: cur)
    assert escalation.cancel_for_decision(T, 160, reason="answered") == ["aj_a", "aj_b"]
    sql, args = cur.sql[0]
    assert "status = 'queued'" in sql and "payload->>'decision_id'" in sql
    assert args[1:] == (T, escalation.JOB_TYPE, "160")


def test_sweep_cancels_timers_whose_decision_is_no_longer_open(monkeypatch):
    from job_queue import durable as dq
    cur = _Cur([{"did": "160"}, {"did": "165"}, {"did": "158"}])
    monkeypatch.setattr(dq, "_cursor", lambda: cur)
    status = {160: "active", 165: "proposed", 158: "superseded"}
    monkeypatch.setattr(store, "get_decision", lambda t, d: {"id": d, "status": status[d]})
    cancelled = []
    monkeypatch.setattr(escalation, "cancel_for_decision",
                        lambda t, d, reason: cancelled.append(d) or [f"aj_{d}"])
    assert escalation.obsolete_stale(T, IID) == ["aj_160", "aj_158"]
    assert cancelled == [160, 158]                    # the open question keeps its timer
    sql, args = cur.sql[0]
    assert "status = 'queued'" in sql and args == (T, escalation.JOB_TYPE, IID)


def test_cleanup_never_raises(monkeypatch):
    from job_queue import durable as dq

    def _boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(dq, "_cursor", _boom)
    assert escalation.cancel_for_decision(T, 1, reason="x") == []
    assert escalation.obsolete_stale(T, IID) == []


def test_answering_a_question_cancels_its_timers(monkeypatch):
    hits = []
    dec = {"id": 161, "source": "question:squad", "status": "proposed", "subject_kind": "",
           "raci_snapshot": {}, "initiative_id": IID}

    class _C:
        def execute(self, *a):
            pass

        def fetchone(self):
            return dict(dec)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _DB:
        def get_cursor(self):
            return _C()
    monkeypatch.setattr(store, "_db", lambda: _DB())
    monkeypatch.setattr(store, "may_decide", lambda d, u: True)
    monkeypatch.setattr(escalation, "cancel_for_decision",
                        lambda t, d, reason: hits.append((t, d, reason)) or [])
    from initiatives import question_queue
    monkeypatch.setattr(question_queue, "schedule_advance", lambda *a: None)
    store.answer_question(tenant_id=T, initiative_id=IID, decision_id=161, user_id="u_a",
                          answer="ok")
    assert hits == [(T, 161, "answered")]


def test_escalation_of_an_answered_decision_sends_nothing(monkeypatch):
    monkeypatch.setattr(escalation.flag, "is_active", lambda *a: True)
    monkeypatch.setattr(store, "get_decision", lambda t, d: {"id": d, "status": "active"})

    async def _no(*a, **k):
        pytest.fail("spam")
    monkeypatch.setattr(notify, "send", _no)
    out = asyncio.run(escalation.escalate({"tenant_id": T, "decision_id": 160, "step": 0}))
    assert out["outcome"] == "already_decided"
