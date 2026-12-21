"""2026-11-02 unstick-funnels: a project step interrupted by OUR restart resumes by itself
 + the owner closing a confirmed env-run step's PR on GitHub is his
«done without merge» (no_merge.on_pr_closed)."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from initiatives import no_merge
from initiatives import resume_interrupted as ri

# ── resume_interrupted: PURE ──────────────────────────────────────────────


def test_step_phone():
    assert ri.is_step_phone("epic:31:115")
    assert not ri.is_step_phone("usr_123")
    assert not ri.is_step_phone(None)


@pytest.mark.parametrize("sess,ok", [
    ({"state": "cancelled", "data": {"cancel_reason": "interrupted_restart"}}, True),
    ({"state": "cancelled", "data": json.dumps({"cancel_reason": "interrupted_restart"})}, True),
    ({"state": "failed", "data": {"cancel_reason": "interrupted_lease_lost"}}, True),
    ({"state": "cancelled", "data": {}}, False),            # a real close (user / no projects)
    ({"state": "cancelled", "data": None}, False),
    ({"state": "intake", "data": {"cancel_reason": "interrupted_restart"}}, False),  # alive
    ({"state": "completed", "data": {"cancel_reason": "interrupted_restart"}}, False),
    (None, False),
])
def test_was_interrupted(sess, ok):
    assert ri.was_interrupted(sess) is ok


def test_decide_retries_max_two():
    last = {"state": "cancelled", "data": {"cancel_reason": "interrupted_restart"}}
    assert ri.decide(last, 0) == "retry"
    assert ri.decide(last, 1) == "retry"
    assert ri.decide(last, 2) == ""          # exhausted → the old failure / owner ping
    assert ri.decide(last, 5) == ""
    assert ri.decide(last, 0, on=False) == ""   # flag off → legacy
    assert ri.decide({"state": "cancelled", "data": {}}, 0) == ""


def test_plan_retry_records_and_counts(monkeypatch):
    rec = []
    monkeypatch.setattr(ri, "enabled", lambda t="": True)
    monkeypatch.setattr(ri, "last_session", lambda p, t: {
        "id": "ea8238de-1", "state": "cancelled", "data": {"cancel_reason": "interrupted_restart"}})
    n = {"v": 0}
    monkeypatch.setattr(ri, "attempts", lambda e, r: n["v"])
    monkeypatch.setattr(ri, "record", lambda *a, **k: rec.append(k))
    assert ri.plan_retry("t", 31, 115, "epic:31:115", "ini") == 1
    n["v"] = 1
    assert ri.plan_retry("t", 31, 115, "epic:31:115", "ini") == 2
    n["v"] = 2
    assert ri.plan_retry("t", 31, 115, "epic:31:115", "ini") == 0
    assert [r["attempt"] for r in rec] == [1, 2]
    assert rec[0]["reason"] == "interrupted_restart"


def test_plan_retry_not_interrupted(monkeypatch):
    monkeypatch.setattr(ri, "enabled", lambda t="": True)
    monkeypatch.setattr(ri, "last_session", lambda p, t: {"id": "x", "state": "cancelled",
                                                          "data": {}})
    monkeypatch.setattr(ri, "attempts", lambda e, r: 0)
    monkeypatch.setattr(ri, "record", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    assert ri.plan_retry("t", 31, 115, "epic:31:115") == 0


def test_attempts_unknown_is_exhausted(monkeypatch):
    import initiatives.plan_store as ps
    monkeypatch.setattr(ps, "events_for", lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
    assert ri.attempts(31, 115) == ri.MAX_ATTEMPTS


def test_attempts_counts_only_this_step(monkeypatch):
    import initiatives.plan_store as ps
    monkeypatch.setattr(ps, "events_for", lambda ids, kind: [
        {"data_json": {"epic_spec": 115}}, {"data_json": json.dumps({"epic_spec": 115})},
        {"data_json": {"epic_spec": 114}}])
    assert ri.attempts(31, 115) == 2


def test_stamp_sql_shape():
    sql = ri.stamp_cancel_sql()
    assert "state='cancelled'" in sql and "cancel_reason" in sql and sql.count("%s") == 3


# ── recovery: never «send your task again» for a step; fresh sessions untouched ─────

class _Cur:
    def __init__(self, log):
        self.log = log

    def execute(self, sql, params=None):
        self.log.append((sql, params))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_db(monkeypatch, log):
    import db
    monkeypatch.setattr(db, "get_cursor", lambda *a, **k: _Cur(log))


def test_recovery_fresh_intake_left_alone(monkeypatch):
    log = []
    _fake_db(monkeypatch, log)
    monkeypatch.setattr(ri, "enabled", lambda t="": True)
    # the 18:47 case: a 42 s old intake session (live on the peer worker)
    assert ri.recovery_handled({"phone": "epic:31:115", "tenant_id": "t"}, "ea8238de", "intake",
                              42) is True
    assert log == []
    # a fresh NON-step intake is left alone too
    assert ri.recovery_handled({"phone": "usr_1", "tenant_id": "t"}, "s1", "intake", 10) is True
    assert log == []


def test_recovery_old_step_cancelled_silently(monkeypatch):
    log = []
    _fake_db(monkeypatch, log)
    monkeypatch.setattr(ri, "enabled", lambda t="": True)
    assert ri.recovery_handled({"phone": "epic:31:115", "tenant_id": "t"}, "sid1",
                              "spec_generating", 900) is True
    assert len(log) == 1 and log[0][1] == (ri.MARK, "spec_generating", "sid1")


def test_recovery_old_chat_session_legacy(monkeypatch):
    log = []
    _fake_db(monkeypatch, log)
    monkeypatch.setattr(ri, "enabled", lambda t="": True)
    # a person's chat session: legacy branch (cancel + tell them) still runs
    assert ri.recovery_handled({"phone": "usr_1", "tenant_id": "t"}, "s", "intake", 900) is False
    assert log == []


def test_recovery_flag_off_legacy(monkeypatch):
    monkeypatch.setattr(ri, "enabled", lambda t="": False)
    assert ri.recovery_handled({"phone": "epic:31:115", "tenant_id": "t"}, "s", "intake", 42) \
        is False


def test_recovery_wired():
    import inspect

    from v2 import recovery_agent as ra
    src = inspect.getsource(ra._recover_from_restart)
    assert "_ri_handled(sess, sid, state, age_sec)" in src
    assert "send your task again" in inspect.getsource(ra)   # legacy chat branch kept


# ── orchestrator: an interrupted step is re-dispatched, not failed / asked ─────────────

class _Orch:
    def __init__(self):
        self.fed = []

    async def handle_message(self, phone, text, ch, chat, tenant, ws):
        self.fed.append((phone, text))


def _orch_env(monkeypatch, *, retry, blockers=()):
    from initiatives import gate_guard
    from v2.epics import orchestrator as eo
    from v2.orchestration import session_manager
    st = {"updates": [], "created": 0, "pings": []}
    monkeypatch.setattr(gate_guard, "blocking_for_epic", lambda e, r: list(blockers))
    monkeypatch.setattr(gate_guard, "ids", lambda b: [x.get("id") for x in b])
    monkeypatch.setattr(session_manager, "get_active_session", lambda p, t: None)
    monkeypatch.setattr(eo, "_session_ever", lambda p, t: True)
    monkeypatch.setattr(eo, "_update_spec", lambda rid, **k: st["updates"].append(k))
    monkeypatch.setattr(eo, "_seed_epic_lang", lambda s, p: None)

    def _create(*a, **k):
        st["created"] += 1
        return {"id": "new"}
    monkeypatch.setattr(session_manager, "create_session", _create)
    monkeypatch.setattr(ri, "enabled", lambda t="": True)
    monkeypatch.setattr(ri, "last_session", lambda p, t: {
        "id": "old", "state": "cancelled",
        "data": {"cancel_reason": "interrupted_restart"} if retry else {}})
    monkeypatch.setattr(ri, "attempts", lambda e, r: 0)
    monkeypatch.setattr(ri, "record", lambda *a, **k: None)
    return eo, st


def _spec():
    return {"id": 115, "epic_id": 31, "status": "dispatched", "brief": "B",
            "initiative_id": "ini_x"}


def test_orchestrator_resumes_interrupted(monkeypatch):
    eo, st = _orch_env(monkeypatch, retry=True)
    orch = _Orch()

    async def ping(e, t):
        st["pings"].append(t)
    out = asyncio.run(eo.advance_epic_spec(_spec(), tenant_id="t", workspace_id="w", orch=orch,
                                           ping=ping))
    assert out["action"] == "resumed_interrupted"
    assert st["created"] == 1 and orch.fed == [(orch.fed[0][0], "B")]
    assert st["pings"] == [] and st["updates"] == []          # no failure, no owner question


def test_orchestrator_real_close_still_fails(monkeypatch):
    eo, st = _orch_env(monkeypatch, retry=False)
    orch = _Orch()

    async def ping(e, t):
        st["pings"].append(t)
    out = asyncio.run(eo.advance_epic_spec(_spec(), tenant_id="t", workspace_id="w", orch=orch,
                                           ping=ping))
    assert out["action"] == "failed_no_session"
    assert st["updates"] == [{"status": "failed"}] and len(st["pings"]) == 1 and not orch.fed


def test_orchestrator_resume_respects_gate(monkeypatch):
    eo, st = _orch_env(monkeypatch, retry=True, blockers=[{"id": 9}])
    orch = _Orch()

    async def ping(e, t):
        st["pings"].append(t)
    out = asyncio.run(eo.advance_epic_spec(_spec(), tenant_id="t", workspace_id="w", orch=orch,
                                           ping=ping))
    assert out["action"] == "held_for_decision" and not orch.fed and st["updates"] == []


# ── no_merge: the owner closed the PR himself ─────────────────────────────

ES = {"id": 114, "status": "pr_open", "pr_urls": ["https://github.com/A/v1/pull/78"]}


def test_closed_counts():
    assert no_merge.closed_counts(ES, "acme-owner", confirmed=True, offered=True)
    assert not no_merge.closed_counts(ES, "squadcodeai[bot]", confirmed=True, offered=True)
    assert not no_merge.closed_counts(ES, "", confirmed=True, offered=True)
    assert not no_merge.closed_counts(ES, "acme-owner", confirmed=False, offered=True)
    assert not no_merge.closed_counts(ES, "acme-owner", confirmed=True, offered=False)
    assert not no_merge.closed_counts({**ES, "status": "merged"}, "acme-owner", confirmed=True,
                                      offered=True)


def test_on_pr_closed_applies(monkeypatch):
    from initiatives import env_run, execution, plan_store, store
    calls = {}
    monkeypatch.setattr(no_merge, "enabled", lambda t="": True)
    monkeypatch.setattr(no_merge, "_steps_for_pr", lambda u: [{"id": 114, "tenant_id": "t"}])
    monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: {**ES, "initiative_id": "ini",
                                                               "epic_id": 31})
    monkeypatch.setattr(env_run, "confirmed", lambda es: True)
    monkeypatch.setattr(no_merge, "asked", lambda es: True)
    monkeypatch.setattr(execution, "initiator", lambda t, i: "u_owner")
    monkeypatch.setattr(store, "get_user", lambda u, t: {"id": u, "name": "N"})
    monkeypatch.setattr(store, "get", lambda t, i: {"id": i})

    def _acc(t, iid, es_id, user, **k):
        calls["acc"] = (t, iid, es_id, user["id"], k)
        return {"ok": True, "closed": []}
    monkeypatch.setattr(no_merge, "accept", _acc)

    async def _cards(t, uid, es_id, line):
        calls["line"] = line
        return 1

    async def _batch(t, iid):
        calls["batch"] = iid
    monkeypatch.setattr(no_merge, "_close_own_cards", _cards)
    monkeypatch.setattr(no_merge, "_refresh_batch", _batch)
    import initiatives.progress as pg
    monkeypatch.setattr(pg, "_user_lang", lambda *a: "ar")
    out = asyncio.run(no_merge.on_pr_closed("https://github.com/A/v1/pull/78", "acme-owner"))
    assert out and out[0]["ok"]
    t, iid, es_id, uid, k = calls["acc"]
    assert (t, iid, es_id, uid) == ("t", "ini", 114, "u_owner")
    assert k["close_pr"] is True and k["reason"] == "owner_closed_pr_on_github:acme-owner"
    assert "#78" in calls["line"] and "بلا merge" in calls["line"] and calls["batch"] == "ini"


def test_on_pr_closed_bot_ignored(monkeypatch):
    from initiatives import env_run, plan_store
    monkeypatch.setattr(no_merge, "enabled", lambda t="": True)
    monkeypatch.setattr(no_merge, "_steps_for_pr", lambda u: [{"id": 114, "tenant_id": "t"}])
    monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: dict(ES))
    monkeypatch.setattr(env_run, "confirmed", lambda es: True)
    monkeypatch.setattr(no_merge, "asked", lambda es: True)
    monkeypatch.setattr(no_merge, "accept", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    assert asyncio.run(no_merge.on_pr_closed("u", "squadcodeai[bot]")) == []


def test_on_pr_closed_never_raises(monkeypatch):
    monkeypatch.setattr(no_merge, "_steps_for_pr", lambda u: (_ for _ in ()).throw(RuntimeError()))
    assert asyncio.run(no_merge.on_pr_closed("u", "x")) == []


def test_merged_final_calls_hook_on_unmerged(monkeypatch):
    from v2 import merged_final_state as mfs
    seen = []

    async def hook(url, closer):
        seen.append((url, closer))
        return []
    monkeypatch.setattr(no_merge, "on_pr_closed", hook)
    monkeypatch.setattr(mfs, "enabled", lambda: True)
    monkeypatch.setattr(mfs, "sessions_for_pr", lambda u, b: [])
    payload = {"action": "closed", "sender": {"login": "acme-owner"},
               "repository": {"full_name": "A/v1"},
               "pull_request": {"html_url": "https://github.com/A/v1/pull/78", "number": 78,
                                "merged": False, "head": {"ref": "b"}}}
    asyncio.run(mfs.handle_pull_request(payload))
    assert seen == [("https://github.com/A/v1/pull/78", "acme-owner")]
    seen.clear()
    payload["pull_request"]["merged"] = True
    import v2.contracts.merge_guard as mg
    monkeypatch.setattr(mg, "note_revert", lambda p: None)
    asyncio.run(mfs.handle_pull_request(payload))
    assert seen == []
