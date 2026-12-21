"""Projects: initiative.tick is deploy/restart safe, and real dispatch can be
enabled for ONE tenant via the flag store.

* the next tick is enqueued BEFORE the current one runs (a worker killed
  mid-tick never breaks the chain; lease-recovered retries dedupe by bucket);
* ticks of one project never overlap (TTL lock, fail closed);
* a dispatch interrupted between the claim and the brief is resumed, never
  failed / left waiting forever;
* SQ_PROJECTS_DISPATCH resolves tenant-scoped from feature_flags.
"""
from __future__ import annotations

import asyncio
import sys
import time
import types
from datetime import datetime, timezone

from initiatives import execution
from v2.epics import orchestrator as eo

T = "tenant_int"


def _patch_run(monkeypatch, *, executing=True, lock=True, tick_out=None, order=None):
    order = order if order is not None else []
    monkeypatch.setattr(execution, "_still_executing", lambda t, i: executing)
    monkeypatch.setattr(execution, "schedule_tick",
                        lambda t, i, **k: order.append(("schedule", k.get("delay_s"))))
    monkeypatch.setattr(execution, "_tick_lock",
                        lambda i, h, release=False: order.append(
                            ("release" if release else "lock", i)) or (True if release else lock))
    monkeypatch.setattr(execution, "dispatch_mode", lambda t: "dry_run")

    async def _tick(t, i, orch=None):
        order.append(("tick", i))
        if isinstance(tick_out, BaseException):
            raise tick_out
        return tick_out or {"action": "advanced"}
    monkeypatch.setattr(execution, "tick", _tick)
    return order


def _job():
    return {"id": "job1", "payload": {"tenant_id": T, "initiative_id": "ini_1"}}


def test_next_tick_is_enqueued_before_the_tick_runs(monkeypatch):
    order = _patch_run(monkeypatch)
    asyncio.run(execution.run(_job(), types.SimpleNamespace(payload=None)))
    assert [o[0] for o in order] == ["schedule", "lock", "tick", "release"]
    assert order[0][1] == execution.tick_seconds()


def test_worker_killed_mid_tick_keeps_the_chain_and_releases(monkeypatch):
    order = _patch_run(monkeypatch, tick_out=asyncio.CancelledError())
    try:
        asyncio.run(execution.run(_job(), types.SimpleNamespace(payload=None)))
    except asyncio.CancelledError:
        pass
    kinds = [o[0] for o in order]
    assert kinds[0] == "schedule" and "release" in kinds


def test_overlapping_tick_is_skipped_but_chain_kept(monkeypatch):
    order = _patch_run(monkeypatch, lock=False)
    asyncio.run(execution.run(_job(), types.SimpleNamespace(payload=None)))
    assert [o[0] for o in order] == ["schedule", "lock"]  # no tick, no release


def test_finished_project_stops_the_chain(monkeypatch):
    order = _patch_run(monkeypatch, executing=False)
    asyncio.run(execution.run(_job(), types.SimpleNamespace(payload=None)))
    assert order == []


def test_tick_lock_fails_closed(monkeypatch):
    from job_queue import push_lock

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(push_lock, "try_acquire", boom)
    assert execution._tick_lock("ini_1", "h") is False


def test_schedule_tick_dedupes_retries_in_the_same_bucket(monkeypatch):
    from job_queue import durable as dq
    keys = []
    monkeypatch.setattr(dq, "enqueue", lambda jt, p, **k: keys.append(k["idempotency_key"]))
    monkeypatch.setattr(time, "time", lambda: 1_000_000.0)
    execution.schedule_tick(T, "ini_1", delay_s=execution.tick_seconds())
    execution.schedule_tick(T, "ini_1", delay_s=execution.tick_seconds())  # lease-recovered retry
    assert len(keys) == 2 and keys[0] == keys[1]


# ── interrupted dispatch ─────────────────────────────────────────────────

def test_interrupted_dispatch_decision():
    now = time.time()
    old = datetime.fromtimestamp(now - eo.INTAKE_GRACE_S - 5, tz=timezone.utc)
    fresh = datetime.fromtimestamp(now - 30, tz=timezone.utc)
    assert eo.interrupted_dispatch(None, ever=False, now=now) == "create"
    assert eo.interrupted_dispatch(None, ever=True, now=now) == ""   # ended session → fail path
    assert eo.interrupted_dispatch({"state": "intake", "updated_at": old}, ever=True, now=now) == "feed"
    assert eo.interrupted_dispatch({"state": "intake", "updated_at": fresh}, ever=True, now=now) == ""
    assert eo.interrupted_dispatch({"state": "spec_generating", "updated_at": old},
                                   ever=True, now=now) == ""
    assert eo.interrupted_dispatch({"state": "intake"}, ever=True, now=now) == ""


class _Orch:
    def __init__(self):
        self.fed = []

    async def handle_message(self, phone, text, channel, chat_id, tenant_id, workspace_id):
        self.fed.append((phone, text, channel))


def _sm(monkeypatch, sess):
    from v2.orchestration import session_manager
    created = []
    monkeypatch.setattr(session_manager, "get_active_session", lambda p, t: sess)
    monkeypatch.setattr(session_manager, "create_session",
                        lambda p, t, w, channel="", chat_id="": created.append(p) or {})
    return created


def test_claimed_but_never_started_is_resumed_not_failed(monkeypatch):
    created = _sm(monkeypatch, None)
    monkeypatch.setattr(eo, "_session_ever", lambda p, t: False)
    monkeypatch.setattr(eo, "_update_spec", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("must not fail the spec")))
    orch = _Orch()
    spec = {"id": 7, "epic_id": 3, "status": "dispatched", "brief": "do x"}
    out = asyncio.run(eo.advance_epic_spec(spec, tenant_id=T, workspace_id="w", orch=orch))
    assert out["action"] == "resumed_create"
    assert created == ["epic:3:7"] and orch.fed == [("epic:3:7", "do x", "epic")]


def test_session_never_fed_is_fed_once_more(monkeypatch):
    old = datetime.fromtimestamp(time.time() - eo.INTAKE_GRACE_S - 5, tz=timezone.utc)
    created = _sm(monkeypatch, {"state": "intake", "updated_at": old, "data": {}})
    orch = _Orch()
    spec = {"id": 7, "epic_id": 3, "status": "dispatched", "brief": "do x"}
    out = asyncio.run(eo.advance_epic_spec(spec, tenant_id=T, workspace_id="w", orch=orch))
    assert out["action"] == "resumed_feed" and not created and len(orch.fed) == 1


def test_ended_session_still_fails_and_pings(monkeypatch):
    _sm(monkeypatch, None)
    monkeypatch.setattr(eo, "_session_ever", lambda p, t: True)
    upd, pings = [], []
    monkeypatch.setattr(eo, "_update_spec", lambda rid, **k: upd.append(k))

    async def ping(e, txt):
        pings.append(txt)
    spec = {"id": 7, "epic_id": 3, "status": "dispatched", "brief": "do x"}
    out = asyncio.run(eo.advance_epic_spec(spec, tenant_id=T, workspace_id="w",
                                           orch=_Orch(), ping=ping))
    assert out["action"] == "failed_no_session" and upd == [{"status": "failed"}] and pings


def test_session_ever_fails_safe(monkeypatch):
    import db

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(db, "get_cursor", boom)
    assert eo._session_ever("epic:1:2", T) is True


# ── tenant-scoped dispatch flag + worker orchestrator ───────────────────

def test_dispatch_mode_is_tenant_scoped_from_flag_store(monkeypatch):
    import flags.service as fs
    import initiatives.flag as fl
    monkeypatch.delenv("SQ_PROJECTS_DISPATCH", raising=False)
    store = {"tenant_int": "on"}
    monkeypatch.setattr(fs, "get", lambda key, tenant_id=None, user_id=None, default=None:
                        store.get(tenant_id, default) if key == "SQ_PROJECTS_DISPATCH" else default)
    monkeypatch.setattr(fl, "is_on", lambda t: t == "tenant_int")
    assert execution.dispatch_mode("tenant_int") == "on"
    assert execution.dispatch_mode("tenant_customer") == "dry_run"
    store["tenant_customer"] = "on"          # flag on but tenant not projects on
    assert execution.dispatch_mode("tenant_customer") == "dry_run"
    store["tenant_int"] = "garbage"          # invalid → env → dry_run
    assert execution.dispatch_mode("tenant_int") == "dry_run"


def test_worker_orchestrator_without_importing_main(monkeypatch):
    monkeypatch.delitem(sys.modules, "main", raising=False)
    monkeypatch.setattr(execution, "_worker_orch", None)
    built = []

    class FakeOrch:
        def __init__(self, send):
            built.append(send)
    fake_mod = types.ModuleType("v2.orchestration.spec_orchestrator")
    fake_mod.SpecOrchestrator = FakeOrch
    monkeypatch.setitem(sys.modules, "v2.orchestration.spec_orchestrator", fake_mod)
    o1, o2 = execution._orchestrator(), execution._orchestrator()
    assert isinstance(o1, FakeOrch) and o1 is o2 and len(built) == 1
    assert "main" not in sys.modules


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


def test_pr_urls_come_from_milestones_via_todos(monkeypatch):
    """milestones has no spec_id column — the PR urls hang under todos.spec_id."""
    import db
    from v2.epics import driver
    cur = _Cur([{"pr_url": "https://g/p/2"}, {"pr_url": "https://g/p/1"}, {"pr_url": ""}])
    monkeypatch.setattr(db, "get_cursor", lambda: cur)
    assert driver.pr_urls_from_spec("spec_x") == ["https://g/p/1", "https://g/p/2"]
    sql, args = cur.sql[0]
    assert "JOIN todos t ON t.id = m.todo_id" in sql and "t.spec_id = %s" in sql
    assert "WHERE spec_id" not in sql and args == ("spec_x",)


def test_failed_epic_spec_with_a_real_pr_is_recaptured(monkeypatch):
    from v2.epics import driver
    monkeypatch.setattr(driver, "pr_urls_from_spec",
                        lambda sid: ["https://g/p/1"] if sid == "s1" else [])
    updates = []
    monkeypatch.setattr(eo, "_update_spec", lambda rid, **f: updates.append((rid, f)))
    specs = [{"id": 1, "status": "failed", "spec_id": "s1", "pr_urls": []},
             {"id": 2, "status": "failed", "spec_id": "s2", "pr_urls": []},   # really no PR
             {"id": 3, "status": "planned", "spec_id": None, "pr_urls": []},
             {"id": 4, "status": "pr_open", "spec_id": "s1", "pr_urls": ["x"]}]
    assert execution.recapture_prs(specs) == [1]
    assert updates == [(1, {"status": "pr_open", "pr_urls": ["https://g/p/1"]})]
    assert specs[0]["status"] == "pr_open" and specs[1]["status"] == "failed"
