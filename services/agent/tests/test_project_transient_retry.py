"""test_project_transient_retry — a project step stopped by a TRANSIENT infra
failure is retried automatically; only when that keeps failing does the owner
see a card, with 🔁 Try again first (2026-10-29 Acme Funnels, goal 2:
three steps failed the pre-flight with "GitHub connection is temporarily
unavailable" after the worker restarts, and each card offered only ⏭️ Skip =
drop the step, or ✏️ Change).

Synthetic fixtures only.
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone

import pytest

from initiatives import execution, plan_store, progress, transient

T = "tenant_x"
PREFLIGHT_MSG = (
    "❌ I can't safely start this 1-todo task — infrastructure isn't ready:\n\n"
    "  • *Backend*: GitHub connection is temporarily unavailable — a transient hiccup, not a "
    "lost install. Please try again in a moment (no admin action needed).\n\nFix the "
    "underlying issue (or have an admin do it), then send the task again.")
REAPED_MSG = ("⚠️ Your task execution was interrupted (spec stuck past 30 min). I've marked it "
              "failed. Resend the task to retry — no PRs were created.")
MISSING_MSG = ("❌ I can't safely start this 1-todo task — infrastructure isn't ready:\n"
               "  • *Backend*: GitHub isn't connected for this repo's org — the SquadCode "
               "GitHub App isn't installed (or was removed).")
LONG_AGO = datetime.now(timezone.utc) - timedelta(hours=1)


# ── PURE ─────────────────────────────────────────────────────────────────

def test_classify_transient_vs_real():
    assert transient.classify(PREFLIGHT_MSG) == transient.PREFLIGHT
    assert transient.classify(REAPED_MSG) == transient.INTERRUPTED
    assert transient.classify(MISSING_MSG) == ""
    # one repo transient + one repo really missing → a real blocker, no auto-retry
    assert transient.classify(PREFLIGHT_MSG + "\n" + MISSING_MSG) == ""
    assert transient.classify("❌ Couldn't finish — tests failed") == ""
    assert transient.classify("") == ""


def test_decide_backoff_then_ask():
    pf = transient.PREFLIGHT
    assert transient.decide(pf, 0, 10) == ("wait", 110)
    assert transient.decide(pf, 0, 200) == ("retry", 0)
    assert transient.decide(pf, 0, None) == ("retry", 0)
    assert transient.decide(pf, 1, 300)[0] == "wait"
    assert transient.decide(pf, 2, 5000) == ("retry", 0)
    assert transient.decide(pf, 3, 99999) == ("ask", 0)          # used up
    assert transient.decide(transient.INTERRUPTED, 1, 99999) == ("ask", 0)
    assert transient.decide("", 0, 99999) == ("ask", 0)


def test_retry_answer_only_a_bare_retry():
    for a in ("retry", "Retry", "🔁", "try again", "جرّب مرة تانية", "جرب", "عيد", "retry!"):
        assert transient.retry_answer(a), a
    for a in ("again but use the v2 endpoint", "skip", "تخطى", "", "use the store helper"):
        assert not transient.retry_answer(a), a


_LATIN = re.compile(r"[A-Za-z]+")


def _english_words(ar: str) -> set:
    return set(_LATIN.findall(ar)) - {"GitHub", "PR", "Squad"}


def test_exhausted_card_texts_arabic_has_no_english():
    en, ar = transient.question_texts("V1: save a page", transient.PREFLIGHT, 3)
    assert "🔁 Try again" in en and "3 times" in en and "team has been alerted" in en
    assert "«🔁 جرّب مرة تانية»" in ar and "«⏭️ تخطّى»" in ar
    assert _english_words(ar.replace("V1: save a page", "")) == set()
    _en, ar1 = transient.question_texts("x", transient.INTERRUPTED, 1)
    assert "مرة وحدة" in ar1 and _english_words(ar1.replace("«x»", "")) == set()


# ── the tick ─────────────────────────────────────────────────────────────

def _env(monkeypatch, statuses, *, msg=PREFLIGHT_MSG, retries=0, rounds=0, updated=LONG_AGO):
    import initiatives.flag as fl
    import initiatives.store as st
    from v2.epics import orchestrator as eo
    specs = [{"id": i + 1, "epic_id": 1, "title": f"S{i + 1}", "repo": f"r{i}",
              "status": s, "spec_id": f"spec_{i + 1}" if s != "planned" else None,
              "depends_on": [], "updated_at": updated} for i, s in enumerate(statuses)]
    ms = [{"id": 11, "epic_id": 1, "n": 1, "status": "active", "checkin_state": "confirmed",
           "specs": specs}]
    monkeypatch.setattr(fl, "is_active", lambda t: True)
    monkeypatch.setattr(st, "get", lambda t, i: {"id": i, "status": "executing", "name": "P"})
    monkeypatch.setattr(execution, "initiator", lambda t, i: "u_a")
    monkeypatch.setattr(execution, "dispatch_mode", lambda t: "on")
    monkeypatch.setattr(execution, "recapture_prs", lambda specs: [])
    import initiatives.merge_sync as msync
    monkeypatch.setattr(msync, "reconcile", lambda *a, **k: [])
    monkeypatch.setattr(plan_store, "set_initiator", lambda *a: 0)
    monkeypatch.setattr(plan_store, "tree", lambda t, i: ms)
    monkeypatch.setattr(plan_store, "epics_of", lambda t, i: [])
    monkeypatch.setattr(plan_store, "spent_cents", lambda t, i: 0)
    monkeypatch.setattr(plan_store, "open_spec_questions", lambda t, i: set())
    monkeypatch.setattr(plan_store, "merged_titles", lambda ms: [])
    monkeypatch.setattr(transient, "restart_killed", lambda sid: False)
    ev, upd, sched, asked, dispatched = [], [], [], [], []
    failed_ids = [s["id"] for s in specs if s["status"] == "failed"]

    def events_for(ids, kind):
        if kind == "spec_msg":
            return [{"data_json": {"phone": f"epic:1:{i}", "message": msg}} for i in failed_ids]
        if kind == transient.EVENT:
            return [{"data_json": {"epic_spec": i, "round": rounds}}
                    for i in failed_ids for _ in range(retries)]
        if kind == transient.EVENT_A:
            return [{"data_json": {"epic_spec": i}} for i in failed_ids for _ in range(rounds)]
        return []
    monkeypatch.setattr(plan_store, "events_for", events_for)
    monkeypatch.setattr(plan_store, "event", lambda eid, kind, data: ev.append((kind, data)))
    monkeypatch.setattr(plan_store, "update_epic_spec", lambda t, i, **f: upd.append((i, f)))
    monkeypatch.setattr(execution, "schedule_tick", lambda t, i, **k: sched.append(k))

    async def prep(t, ini, m, es, ask=True):
        return {"brief": "b", "held": False, "injected": [], "tokens": 1}
    monkeypatch.setattr(execution, "prepare", prep)

    async def adv(es, **k):
        dispatched.append(es["id"])
        return {"action": "dispatched"}
    monkeypatch.setattr(eo, "advance_epic_spec", adv)
    monkeypatch.setattr(execution, "_repo_lookup", lambda t: {})
    from initiatives import approvals

    async def ask(**k):
        asked.append(k)
        return 77
    monkeypatch.setattr(approvals, "ask_open_question", ask)
    return {"ev": ev, "upd": upd, "sched": sched, "asked": asked, "dispatched": dispatched,
            "specs": specs}


def test_transient_failure_is_redispatched_not_asked(monkeypatch):
    e = _env(monkeypatch, ("merged", "failed"))
    out = asyncio.run(execution.tick(T, "ini_1", orch=object()))
    assert not e["asked"], "a transient failure must never ask skip/change"
    assert out["infra_retried"] == [2]
    assert e["upd"] == [(2, {"status": "planned", "spec_id": None})]   # fresh spec, same brief
    assert ("transient_retry", {"epic_spec": 2, "kind": "preflight", "attempt": 1, "round": 0,
                                "failed_spec": "spec_2", "by": "auto"}) in e["ev"]
    assert e["dispatched"] == [2], "re-dispatched in the same tick"


def test_transient_failure_waits_for_its_backoff_silently(monkeypatch):
    e = _env(monkeypatch, ("merged", "failed"), retries=1,
             updated=datetime.now(timezone.utc) - timedelta(seconds=30))
    out = asyncio.run(execution.tick(T, "ini_1", orch=object()))
    assert not e["asked"] and not e["dispatched"] and out["infra_waiting"] == [2]
    assert e["sched"] and e["sched"][0]["delay_s"] > 500          # backoff 600 s − 30 s
    assert e["sched"][0]["key"] == "infra_retry:2:1"


def test_retries_used_up_ask_the_retry_card_and_ops(monkeypatch):
    e = _env(monkeypatch, ("merged", "failed"), retries=3)
    out = asyncio.run(execution.tick(T, "ini_1", orch=object()))
    assert out["asked"] == [2] and not e["dispatched"] and len(e["asked"]) == 1
    q = e["asked"][0]
    assert q["subject_kind"] == "epic_spec" and q["subject_key"] == "2"
    assert q["snapshot_extra"]["infra_retry"]["kind"] == "preflight"
    assert q["snapshot_extra"]["infra_retry"]["attempts"] == 3
    assert "🔁" in q["question"] and "🔁 جرّب مرة تانية" in q["question_ar"]
    assert "ended without a pull request" not in q["question"]


def test_a_retry_round_gets_the_automatic_retries_again(monkeypatch):
    e = _env(monkeypatch, ("merged", "failed"), retries=3, rounds=1)
    # 3 retries were in round 0; the A pressed 🔁 → round 1 has none yet
    monkeypatch.setattr(plan_store, "events_for", _round_events(3))
    out = asyncio.run(execution.tick(T, "ini_1", orch=object()))
    assert out.get("infra_retried") == [2] and not e["asked"]


def _round_events(n_old):
    def events_for(ids, kind):
        if kind == "spec_msg":
            return [{"data_json": {"phone": "epic:1:2", "message": PREFLIGHT_MSG}}]
        if kind == transient.EVENT:
            return [{"data_json": {"epic_spec": 2, "round": 0}} for _ in range(n_old)]
        if kind == transient.EVENT_A:
            return [{"data_json": {"epic_spec": 2}}]
        return []
    return events_for


def test_interrupted_run_is_retried_once_only(monkeypatch):
    e = _env(monkeypatch, ("merged", "failed"), msg=REAPED_MSG)
    out = asyncio.run(execution.tick(T, "ini_1", orch=object()))
    assert out["infra_retried"] == [2] and not e["asked"]
    e = _env(monkeypatch, ("merged", "failed"), msg=REAPED_MSG, retries=1)
    out = asyncio.run(execution.tick(T, "ini_1", orch=object()))
    assert out["asked"] == [2]


def test_run_killed_by_worker_restarts_is_retried_not_asked(monkeypatch):
    """2026-10-29 04:39–05:47: 5 worker deadman restarts → recovery exhausted →
    generic "Couldn't finish" message; the milestones carry the signal."""
    generic = ("❌ Couldn't finish — 0 of 1 steps done, no pull request was opened; step 1 "
               "not done. ❌ Step 1 — it couldn't be completed automatically.")
    e = _env(monkeypatch, ("merged", "failed"), msg=generic)
    seen = []
    monkeypatch.setattr(transient, "restart_killed", lambda sid: seen.append(sid) or True)
    out = asyncio.run(execution.tick(T, "ini_1", orch=object()))
    assert out["infra_retried"] == [2] and not e["asked"] and "spec_2" in seen
    assert e["ev"][0][1]["kind"] == transient.INTERRUPTED
    # once retried, the next interruption asks (🔁 card)
    e = _env(monkeypatch, ("merged", "failed"), msg=generic, retries=1)
    monkeypatch.setattr(transient, "restart_killed", lambda sid: True)
    out = asyncio.run(execution.tick(T, "ini_1", orch=object()))
    assert out["asked"] == [2] and e["asked"][0]["snapshot_extra"]["infra_retry"]["kind"] ==         transient.INTERRUPTED


def test_restart_killed_sql_follows_todo_link():
    assert "JOIN todos t ON t.id = m.todo_id" in transient._SQL_RESTART_KILLED
    assert "t.spec_id = %s" in transient._SQL_RESTART_KILLED
    assert transient.restart_killed("") is False


def test_real_failure_still_asks_and_arabic_card_has_no_english_sentence(monkeypatch):
    e = _env(monkeypatch, ("merged", "failed"), msg="❌ Couldn't finish — the tests kept failing")
    out = asyncio.run(execution.tick(T, "ini_1", orch=object()))
    assert out["asked"] == [2] and "infra_retried" not in out
    q = e["asked"][0]
    assert "tests kept failing" in q["question"] and "skip" in q["question"]
    assert "snapshot_extra" not in q or not (q.get("snapshot_extra") or {}).get("infra_retry")
    ar = q["question_ar"].replace("«S2»", "")
    assert _english_words(ar) == set(), ar
    assert "«⏭️ تخطّى»" in ar


def test_arabic_squad_message_is_kept_in_the_arabic_card(monkeypatch):
    e = _env(monkeypatch, ("merged", "failed"), msg="❌ ما قدرت كمّل — الاختبارات فشلت")
    asyncio.run(execution.tick(T, "ini_1", orch=object()))
    assert "الاختبارات فشلت" in e["asked"][0]["question_ar"]


# ── the answer ───────────────────────────────────────────────────────────

def test_answer_retry_redispatches_with_the_same_brief(monkeypatch):
    upd, ev, sched = [], [], []
    monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: {
        "id": i, "brief": "b", "status": "failed", "initiative_id": "ini_1", "epic_id": 1})
    monkeypatch.setattr(plan_store, "update_epic_spec", lambda t, i, **f: upd.append((i, f)))
    monkeypatch.setattr(plan_store, "event", lambda eid, kind, data: ev.append((kind, data)))
    monkeypatch.setattr(execution, "schedule_tick", lambda *a, **k: sched.append(k))
    q = {"id": 9, "subject_kind": "epic_spec", "subject_key": "3"}
    res = execution.on_answer(tenant_id=T, initiative_id="ini_1", question=q, answer="retry",
                              user_id="u_a")
    assert res == {"retried_epic_spec": 3}
    assert upd == [(3, {"status": "planned", "spec_id": None})]   # brief untouched
    assert ev == [("retry_by_a", {"epic_spec": 3, "question_id": 9, "by": "u_a"})]
    assert sched and sched[0]["key"] == "answer:9"
    # skip still skips
    res = execution.on_answer(tenant_id=T, initiative_id="ini_1", question=q, answer="skip",
                              user_id="u_a")
    assert res == {"skipped_epic_spec": 3}


# ── the card ─────────────────────────────────────────────────────────────

def test_retry_card_kind_buttons_and_command():
    from chat import actions, cards
    dec = {"source": "question:squad", "subject_kind": "epic_spec",
           "raci_snapshot": {"infra_retry": {"kind": "preflight", "attempts": 3}}}
    assert cards.decision_kind(dec) == "spec_retry"
    assert cards.decision_kind({**dec, "raci_snapshot": {}}) == "spec_no_pr"
    ar = cards.build("spec_retry", "x", lang="ar")
    assert [b.key for b in ar.actions] == ["retry", "skip", "change"]
    assert ar.actions[0].label == "🔁 جرّب مرة تانية" and ar.actions[0].style == "primary"
    assert ar.actions[1].style != "primary"
    en = cards.build("spec_retry", "x", lang="en")
    assert en.actions[0].label == "🔁 Try again"
    assert actions.command_for("spec_retry", "retry", "ini_1", 9) == ("answer", "ini_1 9 retry")
    assert actions.command_for("spec_retry", "skip", "ini_1", 9) == ("answer", "ini_1 9 skip")
    assert "🔁" in cards.outcome_line("spec_retry", "retry", "", "", "", "ar")
    # the answer the button sends is a retry for on_answer
    assert transient.retry_answer(actions.command_for("spec_retry", "retry", "i", 9)[1].split()[-1])


# ── progress: no "⚠️ Stopped" while retrying; the 🔁 wording after ────────

def test_progress_quiet_while_retrying_and_infra_wording_after():
    ms = [{"id": 11, "epic_id": 1, "n": 1, "status": "active", "specs": [
        {"id": 2, "epic_id": 1, "title": "S2", "repo": "r", "status": "failed",
         "spec_id": "spec_2"}]}]
    assert not [e for e in progress.detect(ms, quiet={2}) if e["kind"] == "failed"]
    evs = [e for e in progress.detect(ms, infra={2}) if e["kind"] == "failed"]
    assert evs and evs[0].get("infra") is True
    plain = [e for e in progress.detect(ms) if e["kind"] == "failed"]
    assert plain and not plain[0].get("infra")


# ── pre-flight: a hiccup is flagged transient and never says "fix it" ─────

def test_preflight_transient_message_and_flag():
    from v2.preflight_spec import PreflightFailure, PreflightResult
    f = PreflightFailure(project_id="p", project_name="Backend", kind="token",
                         detail="GitHub connection is temporarily unavailable — a transient "
                                "hiccup", transient=True)
    r = PreflightResult(ok=False, duration_ms=1, failures=[f], repos_checked=0,
                        projects_checked=1)
    assert r.transient
    msg = r.customer_message(total_todos=2)
    assert "Fix the underlying issue" not in msg and "safe to send the task again" in msg
    assert transient.classify(msg) == transient.PREFLIGHT
    hard = PreflightFailure(project_id="p", project_name="Backend", kind="token",
                            detail="GitHub isn't connected")
    r2 = PreflightResult(ok=False, duration_ms=1, failures=[f, hard], repos_checked=0,
                         projects_checked=1)
    assert not r2.transient and "Fix the underlying issue" in r2.customer_message(1)


def test_preflight_token_is_retried_in_place():
    from v2 import preflight_spec as pf

    class NoTok(Exception):
        pass
    calls = []

    def flaky(t, r):
        calls.append(1)
        if len(calls) < 3:
            raise NoTok("momentary")
        return "tok"
    assert asyncio.run(pf._require_token_retrying(flaky, NoTok, "t", "o/r",
                                                  delays=(0, 0))) == "tok"
    assert len(calls) == 3

    def never(t, r):
        raise NoTok("gone")
    with pytest.raises(NoTok):
        asyncio.run(pf._require_token_retrying(never, NoTok, "t", "o/r", delays=(0,)))


# ── Ops Attention lists a step whose infra retries are used up ───────────

def test_ops_attention_project_infra_item():
    from api.ops_v2 import attention
    assert "project_infra" in attention.SOURCES
    items = attention.build_items({"project_infra": [{
        "id": 241, "tenant_id": T, "tenant_name": "Acme", "initiative_id": "ini_1",
        "subject_key": "65", "title": "'S' couldn't start", "kind": "preflight",
        "attempts": "3", "age_s": 60}]})
    assert items and items[0]["kind"] == "project_infra" and items[0]["severity"] == "danger"
    assert items[0]["key"] == "project_infra:241" and "3 automatic retries" in items[0]["title"]
    src = attention._src_project_infra.__code__.co_consts
    assert any("infra_retry" in str(c) for c in src)
