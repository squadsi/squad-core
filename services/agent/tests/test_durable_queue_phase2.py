"""Week-3 PHASE 2 (durable-queue on) — routing chokepoints, exec handlers,
resume rules. No DB: the DB seams are monkeypatched."""
from __future__ import annotations

import asyncio

import pytest

from job_queue import durable as dq
from job_queue import durable_exec as dx
from job_queue import durable_hooks as dh
from job_queue import durable_runner as dr


def _sess(state="executing", todo_idx=None, todo_ids=("a", "b", "c")):
    v2 = {"todo_ids": list(todo_ids), "spec_id": "spec_1"}
    if todo_idx is not None:
        v2["todo_idx"] = todo_idx
    return {"id": "sid-123456789012", "state": state, "tenant_id": "t1",
            "workspace_id": "w1", "data": {"todo_pipeline_v2": v2}}


@pytest.fixture
def enq(monkeypatch):
    calls = []

    def fake_enqueue(job_type, payload, *, idempotency_key, **kw):
        calls.append((job_type, payload, idempotency_key, kw))
        return {"id": "aj_x", "_dedup": False}
    monkeypatch.setattr(dq, "enqueue", fake_enqueue)
    monkeypatch.setattr(dq, "generation_key", lambda prefix: prefix + "#0")
    return calls


def test_route_todo_enqueues_outside_a_job(monkeypatch, enq):
    assert dh.route_todo(_sess(), {"id": "spec_1"}, 2, "fix it") is True
    [(jt, payload, key, kw)] = enq
    assert jt == "spec.todo" and payload["idx"] == 2 and payload["feedback"] == "fix it"
    assert key == "todo:sid-123456789012:2:1#0" and kw["tenant_id"] == "t1"


def test_route_todo_inside_job_runs_inline(monkeypatch, enq):
    tok = dq._IN_JOB.set("aj_running")
    try:
        assert dh.route_todo(_sess(), {"id": "spec_1"}, 2, "") is False
    finally:
        dq._IN_JOB.reset(tok)
    assert enq == []


def test_route_failure_falls_back_to_legacy(monkeypatch):
    monkeypatch.setattr(dq, "generation_key", lambda p: p + "#0")

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(dq, "enqueue", boom)
    assert dh.route_todo(_sess(), {"id": "spec_1"}, 0, "") is False
    assert dh.route_pipeline(_sess(), {"id": "spec_1"}, [{"id": "a"}]) is False


def test_detached_context_is_outside_the_job():
    tok = dq._IN_JOB.set("aj_1")
    try:
        ctx = dh.detached_context()
        assert ctx.run(dq.in_durable_job) is False
        assert dq.in_durable_job() is True
    finally:
        dq._IN_JOB.reset(tok)


def test_kickoff_chokepoint_returns_before_session_lock(monkeypatch):
    from v2.orchestration import spec_pipeline_v2 as sp
    monkeypatch.setattr(dh, "route_todo", lambda *a, **k: True)

    def no_lock(sid):
        raise AssertionError("lock must not be taken when the job was enqueued")
    monkeypatch.setattr("v2.heartbeat.try_acquire_session_kickoff", no_lock)

    async def go():
        await sp._kickoff_todo_v2(session=_sess(), spec={"id": "spec_1"}, idx=0,
                                  feedback="", wa_send=None)
    asyncio.run(go())


# ── exec handlers ────────────────────────────────────────────────────────

def test_resume_idx_rules():
    s = _sess(todo_idx=2)
    assert dx.resume_idx(s, 1, resumed=False) == 1      # fresh: exactly as asked
    assert dx.resume_idx(s, 1, resumed=True) == 2       # resume: pipeline advanced
    assert dx.resume_idx(s, 3, resumed=True) == 3       # never go backwards
    assert dx.resume_idx(_sess(), 1, resumed=True) == 1


class _Ctx:
    def __init__(self, payload, resumed=False, checkpoint=None):
        self.payload = payload
        self.resumed = resumed
        self.checkpoint = checkpoint or {}
        self.saved = []

    async def save(self, cp, **kw):
        self.saved.append(cp)
        self.checkpoint = dict(cp)


def _patch_exec(monkeypatch, sess):
    kicked, released = [], []
    monkeypatch.setattr(dx, "_load", lambda sid, spec_id: (sess, {"id": "spec_1"}))
    monkeypatch.setattr(dx, "release_foreign_claims",
                        lambda sid, spec_id: released.append((sid, spec_id)) or {"ok": 1})

    async def fake_kick(**kw):
        kicked.append(kw)
    monkeypatch.setattr("v2.orchestration.spec_pipeline_v2._kickoff_todo_v2", fake_kick)
    monkeypatch.setattr("shared.wa_send", lambda *a, **k: None, raising=False)
    return kicked, released


def test_run_spec_todo_fresh_runs_requested_idx(monkeypatch):
    kicked, released = _patch_exec(monkeypatch, _sess(todo_idx=0))
    ctx = _Ctx({"sid": "sid-123456789012", "idx": 1, "feedback": "x"})
    asyncio.run(dx.run_spec_todo({}, ctx))
    assert kicked[0]["idx"] == 1 and kicked[0]["feedback"] == "x"
    assert released == [] and ctx.checkpoint["started"] is True


def test_run_spec_todo_resume_releases_foreign_claims_and_skips_done(monkeypatch):
    kicked, released = _patch_exec(monkeypatch, _sess(todo_idx=2))
    ctx = _Ctx({"sid": "sid-123456789012", "idx": 1, "feedback": "x"}, resumed=True)
    asyncio.run(dx.run_spec_todo({}, ctx))
    assert released and kicked[0]["idx"] == 2 and kicked[0]["feedback"] == ""


def test_run_spec_todo_terminal_session_is_noop(monkeypatch):
    kicked, _ = _patch_exec(monkeypatch, _sess(state="cancelled"))
    asyncio.run(dx.run_spec_todo({}, _Ctx({"sid": "s", "idx": 0})))
    assert kicked == []


def test_run_spec_pipeline_initialised_state_resumes_not_restarts(monkeypatch):
    kicked, _ = _patch_exec(monkeypatch, _sess(todo_idx=1))
    called = []

    async def fresh(**kw):
        called.append(kw)
    monkeypatch.setattr("v2.orchestration.spec_pipeline_v2.run_per_todo_pipeline_serial_v2", fresh)
    asyncio.run(dx.run_spec_pipeline({}, _Ctx({"sid": "s", "approved_todo_ids": ["a"]},
                                               resumed=True)))
    assert called == [] and kicked[0]["idx"] == 1


def test_run_spec_pipeline_fresh_entry_loads_approved_todos_in_order(monkeypatch):
    sess = _sess(todo_ids=())
    sess["data"]["todo_pipeline_v2"] = {}
    _patch_exec(monkeypatch, sess)
    rows = {"a": {"id": "a"}, "b": {"id": "b"}, "c": {"id": "c"}}
    monkeypatch.setattr(dx, "approved_todos",
                        lambda spec_id, wanted: [rows[i] for i in wanted if i in rows])
    called = []

    async def fresh(**kw):
        called.append(kw)
    monkeypatch.setattr("v2.orchestration.spec_pipeline_v2.run_per_todo_pipeline_serial_v2", fresh)
    asyncio.run(dx.run_spec_pipeline({}, _Ctx({"sid": "s", "approved_todo_ids": ["c", "a"]})))
    assert [t["id"] for t in called[0]["approved_todos"]] == ["c", "a"]


# ── runner details used by phase 2 ──────────────────────────────────────

def test_long_lease_for_exec_spec_jobs_only(monkeypatch):
    monkeypatch.setenv("SQ_JOB_LEASE_S", "30")
    monkeypatch.setenv("SQ_JOB_LEASE_SPEC_S", "180")
    assert dq.lease_for("spec.todo") == 180 and dq.lease_for("spec.pipeline") == 180
    assert dq.lease_for("spec.todo", dq.MODE_SHADOW) == 30
    assert dq.lease_for("internal.noop") == 30


def test_runner_never_double_spawns_its_own_reclaimed_job():
    r = dr.Runner(owner="A", store=dq, registry={}, poll_s=0.01)
    r._running["aj_1"] = (object(), object())
    r._spawn({"id": "aj_1", "job_type": "t", "attempts": 2})
    assert r.counters["claimed"] == 0 and len(r._running) == 1


def test_tenant_canary_routes_only_listed_tenants(monkeypatch, enq):
    monkeypatch.setenv("SQ_DURABLE_QUEUE_TENANTS", "t_owner, t_other")
    assert dq.mode_for("t_owner") == "on" and dq.mode_for("t1") == "shadow"
    assert dh.route_todo(_sess(), {"id": "spec_1"}, 0, "") is False      # t1: legacy
    s = _sess()
    s["tenant_id"] = "t_owner"
    assert dh.route_todo(s, {"id": "spec_1"}, 0, "") is True
    monkeypatch.setenv("SQ_DURABLE_QUEUE_TENANTS", "")
    assert dq.mode_for("anyone") == "on"


def test_route_finalize_and_handler(monkeypatch, enq):
    assert dh.route_finalize(_sess()) is True and enq[-1][0] == "spec.finalize"
    assert enq[-1][2] == "finalize:sid-123456789012#0"
    assert dq.lease_for("spec.finalize") == dq.lease_for("spec.todo")
    from job_queue import durable_handlers  # noqa: F401
    assert "spec.finalize" in dr.handlers()


def test_finalize_chokepoint_returns_before_body(monkeypatch):
    from v2.orchestration import spec_pipeline_v2 as sp
    monkeypatch.setattr(dh, "route_finalize", lambda s: True)
    asyncio.run(sp._finalize_per_todo_pipeline_v2(session={"id": "x"}, wa_send=None))
