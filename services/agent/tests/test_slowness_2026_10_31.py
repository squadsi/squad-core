"""Regression tests — 2026-10-31 slowness / hang incident (Alex, ini_677e5dfb8a,
step es84 / spec_ed6a1fe18e404ba4).

Finalize ran preflight; a failed build started the ratchet inline-fix agent,
whose bash tool ran a dotnet build in the builder SYNCHRONOUSLY on the worker
event loop. The loop froze > 240s -> worker deadman os._exit (3x: 14:56, 15:02,
15:22) -> lease takeover -> resumed finalize bailed on the dead finalize lock
(15-min TTL) -> job "completed" with nothing done -> step stalled until
step_watch resumed it 15 min later (same wedge again).
"""
from __future__ import annotations

import asyncio
import threading
import types

# ── 1. ratchet inline fix: tools run OFF the event loop ─────────────────

def _resp(tool: bool):
    tc = types.SimpleNamespace(id="t1", function=types.SimpleNamespace(name="bash", arguments='{"command": "dotnet build"}'))
    msg = types.SimpleNamespace(tool_calls=[tc] if tool else [],
                                model_dump=lambda: {"role": "assistant", "content": ""})
    return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg,
                                                                finish_reason="tool_calls" if tool else "stop")])


def test_ratchet_inline_fix_runs_tools_off_the_event_loop(monkeypatch):
    import litellm

    import claude_runner
    from agent.ci import ratchet
    from cost import explicit_charge

    calls = {"n": 0}

    def fake_completion(**kw):
        calls["n"] += 1
        return _resp(calls["n"] == 1)

    seen = {}

    def fake_exec_tool(name, args, cwd, bctx=None):
        seen["thread"] = threading.current_thread()
        seen["loop_running"] = _loop_running_here()
        return "ok"

    def _loop_running_here():
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False

    monkeypatch.setattr(litellm, "completion", fake_completion)
    monkeypatch.setattr(claude_runner, "_exec_tool", fake_exec_tool)
    monkeypatch.setattr(claude_runner, "_get_litellm_model", lambda stage: ("bedrock/x", "bedrock"))
    monkeypatch.setattr(explicit_charge, "charge_completion", lambda **kw: None)
    monkeypatch.setattr(ratchet, "safe_run",
                        lambda *a, **k: types.SimpleNamespace(ok=False, stdout=""), raising=False)

    async def main():
        main_thread = threading.current_thread()
        await ratchet._inline_fix("/tmp", "fix it", "proj_x")
        return main_thread

    main_thread = asyncio.run(main())
    assert "thread" in seen, "the tool was never executed"
    assert seen["thread"] is not main_thread
    assert seen["loop_running"] is False


def test_claude_runner_l1_validation_is_off_loop():
    import inspect

    import claude_runner
    src = inspect.getsource(claude_runner)
    assert "_ptv.run_validation(tmpdir)" not in src.replace(
        "asyncio.to_thread(_ptv.run_validation, tmpdir)", "")


# ── 2. finalize lock: dead holder -> stale fast + one delayed retry ──────

def test_finalize_lock_stale_s_env(monkeypatch):
    from v2.orchestration import finalize_lock as sp
    monkeypatch.delenv("SQ_FINALIZE_LOCK_STALE_S", raising=False)
    assert sp.stale_s() == 360
    monkeypatch.setenv("SQ_FINALIZE_LOCK_STALE_S", "10")
    assert sp.stale_s() == 120
    monkeypatch.setenv("SQ_FINALIZE_LOCK_STALE_S", "bad")
    assert sp.stale_s() == 360


def test_finalize_bail_schedules_one_delayed_retry(monkeypatch):
    import db
    from job_queue import durable
    from v2.orchestration import finalize_lock as sp

    monkeypatch.delenv("SQ_FINALIZE_LOCK_STALE_S", raising=False)
    monkeypatch.setattr(db, "fetch_one", lambda sql, p=None: {"holder": "fl_ct_dead_abc", "age_s": 100.0})
    monkeypatch.setattr(durable, "mode_for", lambda t: "on")
    got = {}

    def fake_enqueue(job_type, payload, **kw):
        got.update(job_type=job_type, payload=payload, **kw)
        return {"id": "aj_1", "_dedup": False}

    monkeypatch.setattr(durable, "enqueue", fake_enqueue)
    jid = sp.retry_after_bail({"tenant_id": "t1"}, "sid-1")
    assert jid == "aj_1"
    assert got["job_type"] == "spec.finalize" and got["payload"] == {"sid": "sid-1"}
    assert got["idempotency_key"] == "finalize_bail:sid-1:fl_ct_dead_abc"
    assert 270 <= got["delay_s"] <= 290          # 360 - 100 + 20


def test_finalize_bail_no_holder_or_not_durable(monkeypatch):
    import db
    from job_queue import durable
    from v2.orchestration import finalize_lock as sp

    monkeypatch.setattr(durable, "enqueue", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no enqueue")))
    monkeypatch.setattr(durable, "mode_for", lambda t: "on")
    monkeypatch.setattr(db, "fetch_one", lambda sql, p=None: {"holder": None, "age_s": None})
    assert sp.retry_after_bail({"tenant_id": "t"}, "s") is None
    monkeypatch.setattr(durable, "mode_for", lambda t: "shadow")
    assert sp.retry_after_bail({"tenant_id": "t"}, "s") is None


def test_finalize_bail_never_raises(monkeypatch):
    import db
    from job_queue import durable
    from v2.orchestration import finalize_lock as sp
    monkeypatch.setattr(durable, "mode_for", lambda t: "on")
    monkeypatch.setattr(db, "fetch_one", lambda sql, p=None: (_ for _ in ()).throw(RuntimeError("db down")))
    assert sp.retry_after_bail({"tenant_id": "t"}, "s") is None


# ── 3. step_watch: live finalize / LLM work counts as progress ──────────

def test_step_watch_progress_counts_llm_calls_and_finalize_lock():
    from initiatives import step_watch
    sql = step_watch._SQL_PROGRESS
    assert "FROM costs c WHERE c.spec_id" in sql
    assert "finalize_started_at" in sql and "finalize_in_progress" in sql
    assert "\\d" not in sql


def test_finalize_acquire_uses_the_configurable_stale_window():
    import inspect

    from v2.orchestration import spec_pipeline_v2
    src = inspect.getsource(spec_pipeline_v2._finalize_per_todo_pipeline_v2)
    assert "INTERVAL '15 minutes'" not in src
    assert "_flock.stale_s()" in src and "_flock.retry_after_bail(session, sid)" in src

# ── 4. a running step's PR held by its bounds → ONE card; accept → finalize again ──

def _held_ev(age_s, repo="Acme Backend V1", spec="spec_x", project="proj_v1"):
    from datetime import datetime, timedelta, timezone
    return {"epic_spec": 84, "repo": repo, "allowed": ["Acme AI Project"], "spec_id": spec,
            "project_id": project,
            "_ts": datetime.now(timezone.utc) - timedelta(seconds=age_s)}


def test_held_violations_waits_then_reports_once_per_repo():
    from initiatives import step_bounds_held as sbh
    es = {"id": 84, "spec_id": "spec_x"}
    assert sbh.held_violations(es, [_held_ev(30)], set()) == []            # finalize still moving
    v = sbh.held_violations(es, [_held_ev(400), _held_ev(500)], set())
    assert len(v) == 1 and v[0]["repo"] == "Acme Backend V1" and v[0]["check"] == "repo"
    assert sbh.held_violations(es, [_held_ev(400, spec="older")], set()) == []
    assert sbh.held_violations(es, [_held_ev(400)], {"repo:acme backend v1"}) == []
    assert sbh.held_violations(es, [_held_ev(400)], {"accept"}) == []
    # a PR retry of an earlier spec's V1 branch: this spec has no V1 work -> no card
    assert sbh.held_violations(es, [_held_ev(400)], set(), projects={"proj_ai"}) == []
    assert len(sbh.held_violations(es, [_held_ev(400)], set(), projects={"proj_v1"})) == 1


def test_on_held_asks_one_card(monkeypatch):
    import db
    from initiatives import approvals, plan_store
    from initiatives import step_bounds as sb
    from initiatives import step_bounds_held as sbh

    evs = {sb.EV_PR_HELD: [_held_ev(400)], sb.EV_HELD_ASKED: []}
    monkeypatch.setattr(sb, "enabled", lambda: True)
    monkeypatch.setattr(sb, "_events", lambda ids, kind, strict=False: list(evs.get(kind, [])))
    monkeypatch.setattr(sb, "_exceptions", lambda es: set())
    monkeypatch.setattr(db, "fetch_one", lambda sql, p=None: {"session_id": "sess-1"})
    monkeypatch.setattr(db, "fetch_all", lambda sql, p=None: [{"project_id": "proj_v1"}])
    monkeypatch.setattr(db, "execute", lambda sql, p=None: 1)
    asked = []

    async def fake_ask(**kw):
        asked.append(kw)
        return 501

    recorded = []
    monkeypatch.setattr(approvals, "ask_open_question", fake_ask)
    monkeypatch.setattr(plan_store, "event", lambda eid, kind, data: recorded.append((kind, data)))
    es = {"id": 84, "epic_id": 29, "spec_id": "spec_x", "status": "dispatched", "title": "T"}
    out = asyncio.run(sbh.on_held("t1", {"id": "ini"}, es))
    assert out == {"asked": True, "question": 501}
    snap = asked[0]["snapshot_extra"][sb.SNAP_KEY]
    assert snap["finalize_sid"] == "sess-1" and snap["violations"][0]["repo"] == "Acme Backend V1"
    assert asked[0]["subject_kind"] == "epic_spec" and asked[0]["subject_key"] == "84"
    assert recorded[0][0] == sb.EV_HELD_ASKED
    # already asked for this spec → no second card
    evs[sb.EV_HELD_ASKED] = [{"epic_spec": 84, "spec_id": "spec_x"}]
    assert asyncio.run(sbh.on_held("t1", {"id": "ini"}, es)) == {"asked": False}
    assert len(asked) == 1
    # not a running step → nothing
    assert asyncio.run(sbh.on_held("t1", {"id": "ini"}, {**es, "status": "pr_open"})) == {"asked": False}


def test_accepting_a_held_pr_finalizes_again(monkeypatch):
    from initiatives import plan_store, store
    from initiatives import step_bounds as sb
    from job_queue import durable

    snap = {sb.SNAP_KEY: {"violations": [{"check": "repo", "repo": "Acme Backend V1"}],
                          "prs": [], "finalize_sid": "sess-1"}}
    monkeypatch.setattr(store, "_load", lambda raw: snap)
    monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: {"id": 84, "epic_id": 29, "title": "T"})
    monkeypatch.setattr(plan_store, "event", lambda *a, **k: None)
    monkeypatch.setattr(plan_store, "record_note", lambda **k: None)
    monkeypatch.setattr(sb, "_db", lambda: type("D", (), {"execute": staticmethod(lambda *a, **k: None)})())
    monkeypatch.setattr(durable, "mode_for", lambda t: "on")
    got = []
    monkeypatch.setattr(durable, "enqueue", lambda jt, p, **kw: got.append((jt, p, kw)) or {"id": "aj"})
    q = {"id": 388, "subject_key": "84", "raci_snapshot": "{}"}
    assert sb.on_answer("t1", "ini", q, "مقبولة هيك", "u1") == {"bounds_exception": 84}
    assert got and got[0][0] == "spec.finalize" and got[0][1] == {"sid": "sess-1"}
    assert got[0][2]["idempotency_key"] == "bounds_accept:sess-1:388"
    got.clear()
    assert sb.on_answer("t1", "ini", q, "🔧 fix it", "u1") is None and not got

def test_on_held_blocks_the_step_so_answers_take_the_normal_paths(monkeypatch):
    import db
    from initiatives import approvals, plan_store
    from initiatives import step_bounds as sb
    from initiatives import step_bounds_held as sbh

    monkeypatch.setattr(sb, "enabled", lambda: True)
    monkeypatch.setattr(sb, "_events", lambda ids, kind, strict=False:
                        [_held_ev(400)] if kind == sb.EV_PR_HELD else [])
    monkeypatch.setattr(sb, "_exceptions", lambda es: set())
    monkeypatch.setattr(db, "fetch_one", lambda sql, p=None: {"session_id": "sess-1"})
    monkeypatch.setattr(db, "fetch_all", lambda sql, p=None: [{"project_id": "proj_v1"}])
    sqls = []
    monkeypatch.setattr(db, "execute", lambda sql, p=None: sqls.append((sql, p)) or 1)

    async def fake_ask(**kw):
        return 9

    monkeypatch.setattr(approvals, "ask_open_question", fake_ask)
    monkeypatch.setattr(plan_store, "event", lambda *a, **k: None)
    es = {"id": 84, "epic_id": 29, "spec_id": "spec_x", "status": "dispatched", "title": "T"}
    asyncio.run(sbh.on_held("t1", {"id": "ini"}, es))
    assert any("status = 'blocked'" in s and "status = 'dispatched'" in s and p == (84,) for s, p in sqls)


def test_redo_closes_the_parked_session(monkeypatch):
    import db
    from initiatives import control
    from initiatives import step_bounds_held as sbh

    monkeypatch.setattr(db, "fetch_one", lambda sql, p=None:
                        {"id": "sess-1", "state": "spec_executing_parallel", "data": {}})
    closed = []
    monkeypatch.setattr(control, "cancel_session", lambda s, reason: closed.append((s["id"], reason)))
    assert sbh.close_parked_session({"id": 84, "spec_id": "spec_x"}, reason="answer #388") is True
    assert closed == [("sess-1", "answer #388")]
    monkeypatch.setattr(db, "fetch_one", lambda sql, p=None: {"id": "s", "state": "completed"})
    assert sbh.close_parked_session({"id": 84, "spec_id": "spec_x"}, reason="x") is False
    assert sbh.close_parked_session({"id": 84}, reason="x") is False
