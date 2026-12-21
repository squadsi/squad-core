"""Week-3 durable queue — UNIT tests (no DB): runner semantics against an
in-memory store that mirrors the SQL CAS contract, flag parsing, push-lock
invariants, migration/DDL pinning, session CAS + create-race handling.

The SQL itself (SKIP LOCKED races, lease expiry, unique index) is exercised
against a real Postgres in test_durable_queue_pg.py (integration)."""
from __future__ import annotations

import asyncio
import importlib.util
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from job_queue import durable as dq
from job_queue import durable_runner as dr
from job_queue import durable_schema as ds
from job_queue import push_lock

AGENT = Path(__file__).resolve().parents[1]


# ── in-memory store with the SAME owner-CAS contract as durable.py ──────

class MemStore:
    def __init__(self, lease=30.0):
        self.rows: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.lease = lease
        self.now = time.time
        self.keys: dict[str, str] = {}

    def enqueue(self, job_type, payload, *, idempotency_key, job_mode="exec",
                max_attempts=5, checkpoint=None):
        with self.lock:
            if idempotency_key in self.keys:
                r = dict(self.rows[self.keys[idempotency_key]])
                r["_dedup"] = True
                return r
            jid = f"aj_{len(self.rows)}"
            self.rows[jid] = {"id": jid, "job_type": job_type, "payload": payload,
                              "status": "queued", "attempts": 0,
                              "max_attempts": max_attempts, "run_after": 0.0,
                              "lease_owner": None, "lease_expires_at": None,
                              "checkpoint": checkpoint or {}, "mode": job_mode,
                              "error": None}
            self.keys[idempotency_key] = jid
            r = dict(self.rows[jid])
            r["_dedup"] = False
            return r

    def claim(self, owner, limit, *, job_mode=None, types=None):
        out = []
        with self.lock:
            t = self.now()
            for r in self.rows.values():
                if len(out) >= limit:
                    break
                if job_mode and r["mode"] != job_mode:
                    continue
                if types and r["job_type"] not in types:
                    continue
                ready = (r["status"] == "queued" and r["run_after"] <= t) or (
                    r["status"] == "leased" and r["lease_expires_at"] < t)
                if not ready:
                    continue
                prev = (r["lease_owner"], r["status"])
                r.update(status="leased", lease_owner=owner,
                         lease_expires_at=t + self.lease, attempts=r["attempts"] + 1)
                c = dict(r)
                c["prev_owner"], c["prev_status"] = prev
                c["checkpoint"] = dict(r["checkpoint"])
                out.append(c)
        return out

    def _own(self, jid, owner):
        r = self.rows.get(jid)
        return r if r and r["lease_owner"] == owner and r["status"] == "leased" else None

    def heartbeat(self, jid, owner, lease=None):
        with self.lock:
            r = self._own(jid, owner)
            if r:
                r["lease_expires_at"] = self.now() + self.lease
            return r is not None

    def save_checkpoint(self, jid, owner, cp, progress=None, message=None, lease=None):
        with self.lock:
            r = self._own(jid, owner)
            if r:
                r["checkpoint"] = dict(cp)
                r["lease_expires_at"] = self.now() + self.lease
            return r is not None

    def complete(self, jid, owner, message=""):
        with self.lock:
            r = self._own(jid, owner)
            if r:
                r.update(status="completed", lease_expires_at=None)
            return r is not None

    def fail(self, jid, owner, error, *, retryable=True):
        with self.lock:
            r = self._own(jid, owner)
            if not r:
                return None
            if retryable and r["attempts"] < r["max_attempts"]:
                r.update(status="queued", run_after=self.now() + 3600,
                         lease_owner=None, error=error)
            else:
                r.update(status="dead", lease_owner=None, error=error)
            return r["status"]

    def release(self, jid, owner):
        with self.lock:
            r = self._own(jid, owner)
            if r:
                r.update(status="queued", lease_owner=None, lease_expires_at=None,
                         run_after=0.0, attempts=max(0, r["attempts"] - 1))
            return r is not None

    def mark_dead(self, jid, owner, error):
        with self.lock:
            r = self._own(jid, owner)
            if r:
                r.update(status="dead", error=error, lease_owner=None)
            return r is not None

    def stats(self):
        return {"queued": sum(1 for r in self.rows.values() if r["status"] == "queued")}


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _fast_env(monkeypatch):
    monkeypatch.setenv("SQ_JOB_LEASE_S", "30")
    monkeypatch.setenv("SQ_JOB_HEARTBEAT_S", "1")


def _noop_registry():
    from job_queue import durable_handlers  # noqa: F401 — registers handlers
    return {"internal.noop": dr.handlers()["internal.noop"]}


def test_heartbeat_at_least_three_beats_per_lease(monkeypatch):
    monkeypatch.setenv("SQ_JOB_LEASE_S", "30")
    monkeypatch.setenv("SQ_JOB_HEARTBEAT_S", "25")
    assert dq.heartbeat_s() * 3 <= dq.lease_s()


def test_enqueue_shadow_is_noop_unless_shadow_and_never_raises(monkeypatch):
    assert dq.enqueue_shadow("spec.todo", {}, idempotency_key="k") is None

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(dq, "enqueue", boom)
    assert dq.enqueue_shadow("spec.todo", {}, idempotency_key="k") is None


# ── runner semantics ─────────────────────────────────────────────────────

def test_noop_completes_and_checkpoints_every_step():
    st = MemStore()
    st.enqueue("internal.noop", {"steps": 4, "step_s": 0}, idempotency_key="n1")
    reg = _noop_registry()

    async def go():
        r = dr.Runner(owner="A", store=st, registry=reg, poll_s=0.01)
        assert await r.poll_once() == 1
        await asyncio.wait([t for t, _ in r._running.values()], timeout=5)
    _run(go())
    row = st.rows["aj_0"]
    assert row["status"] == "completed"
    assert [h["step"] for h in row["checkpoint"]["history"]] == [0, 1, 2, 3]


def test_idempotent_enqueue_dedups():
    st = MemStore()
    a = st.enqueue("internal.noop", {}, idempotency_key="same")
    b = st.enqueue("internal.noop", {}, idempotency_key="same")
    assert a["id"] == b["id"] and b["_dedup"] and not a["_dedup"]
    assert len(st.rows) == 1


def test_drain_releases_lease_and_next_runner_resumes_from_checkpoint():
    st = MemStore()
    st.enqueue("internal.noop", {"steps": 6, "step_s": 0.05}, idempotency_key="d1")
    reg = _noop_registry()

    async def go():
        a = dr.Runner(owner="A", store=st, registry=reg, poll_s=0.01)
        await a.poll_once()
        await asyncio.sleep(0.13)               # ~2 steps committed
        res = await a.drain(timeout_s=2)
        assert res["mode"] == "release"
        row = st.rows["aj_0"]
        assert row["status"] == "queued" and row["lease_owner"] is None
        done_a = row["checkpoint"]["done"]
        assert 1 <= done_a < 6
        assert row["attempts"] == 0              # interrupted run refunded
        b = dr.Runner(owner="B", store=st, registry=reg, poll_s=0.01)
        await b.poll_once()
        await asyncio.wait([t for t, _ in b._running.values()], timeout=5)
        return done_a
    done_a = _run(go())
    row = st.rows["aj_0"]
    steps = [h["step"] for h in row["checkpoint"]["history"]]
    owners = [h["owner"] for h in row["checkpoint"]["history"]]
    assert row["status"] == "completed"
    assert steps == list(range(6)), "every step exactly once, in order"
    assert set(owners[:done_a]) == {"A"} and set(owners[done_a:]) == {"B"}


def test_lease_expiry_takeover_resumes_without_duplicate_steps():
    """Owner A 'crashes' (no release) after 2 committed steps; once its lease
    expires, B's claim takes over and resumes at step 2."""
    st = MemStore()
    st.enqueue("internal.noop", {"steps": 5, "step_s": 0}, idempotency_key="c1")
    [job] = st.claim("A", 1)
    st.save_checkpoint(job["id"], "A", {"done": 2, "history": [
        {"step": 0, "owner": "A"}, {"step": 1, "owner": "A"}]})
    assert st.claim("B", 1) == []                       # lease still live
    st.rows[job["id"]]["lease_expires_at"] = time.time() - 1   # A died
    reg = _noop_registry()

    async def go():
        b = dr.Runner(owner="B", store=st, registry=reg, poll_s=0.01)
        assert await b.poll_once() == 1
        await asyncio.wait([t for t, _ in b._running.values()], timeout=5)
        return b
    b = _run(go())
    row = st.rows[job["id"]]
    assert row["status"] == "completed"
    assert [h["step"] for h in row["checkpoint"]["history"]] == [0, 1, 2, 3, 4]
    assert b.counters["resumed"] == 1
    # the zombie owner can no longer write anything
    assert not st.heartbeat(job["id"], "A")
    assert not st.save_checkpoint(job["id"], "A", {"done": 99})
    assert not st.complete(job["id"], "A")


def test_lease_lost_cancels_the_handler():
    st = MemStore()
    calls = {"after": 0}

    async def slow(job, ctx):
        await asyncio.sleep(0.05)
        st.rows[job["id"]]["lease_owner"] = "THIEF"   # someone took it
        await asyncio.sleep(5)
        calls["after"] += 1

    st.enqueue("t.slow", {}, idempotency_key="l1")

    async def go():
        r = dr.Runner(owner="A", store=st, registry={"t.slow": slow}, poll_s=0.01)
        await r.poll_once()
        await asyncio.wait([t for t, _ in r._running.values()], timeout=4)
        return r
    t0 = time.time()
    r = _run(go())
    assert time.time() - t0 < 4
    assert calls["after"] == 0
    assert r.counters["lease_lost"] >= 1
    assert st.rows["aj_0"]["lease_owner"] == "THIEF"


def test_error_retries_then_dead_letters():
    st = MemStore()

    async def bad(job, ctx):
        raise ValueError("nope")
    st.enqueue("t.bad", {}, idempotency_key="b1", max_attempts=2)

    async def once():
        r = dr.Runner(owner="A", store=st, registry={"t.bad": bad}, poll_s=0.01)
        await r.poll_once()
        await asyncio.wait([t for t, _ in r._running.values()], timeout=3)
    _run(once())
    assert st.rows["aj_0"]["status"] == "queued" and st.rows["aj_0"]["run_after"] > time.time()
    st.rows["aj_0"]["run_after"] = 0
    _run(once())
    assert st.rows["aj_0"]["status"] == "dead"
    assert "nope" in st.rows["aj_0"]["error"]


def test_permanent_error_and_unknown_type_go_dead():
    st = MemStore()

    async def perm(job, ctx):
        raise dr.PermanentJobError("bad payload")
    st.enqueue("t.perm", {}, idempotency_key="p1")
    st.enqueue("t.unknown", {}, idempotency_key="p2")

    async def once():
        r = dr.Runner(owner="A", store=st, registry={"t.perm": perm}, poll_s=0.01)
        r._registry = {"t.perm": perm}
        await r.poll_once()
        await asyncio.wait([t for t, _ in r._running.values()], timeout=3)
        # unknown type: not claimable by a runner without a handler
        return r
    _run(once())
    assert st.rows["aj_0"]["status"] == "dead"
    assert st.rows["aj_1"]["status"] == "queued"


def test_claim_race_in_memory_contract_exclusive():
    st = MemStore()
    for i in range(200):
        st.enqueue("internal.noop", {}, idempotency_key=f"r{i}")
    got: list[str] = []
    glock = threading.Lock()

    def worker(name):
        while True:
            batch = st.claim(name, 3)
            if not batch:
                return
            with glock:
                got.extend(j["id"] for j in batch)
    ts = [threading.Thread(target=worker, args=(f"W{i}",)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(got) == 200 and len(set(got)) == 200


def test_in_job_contextvar_set_only_inside_handler():
    st = MemStore()
    seen = {}

    async def h(job, ctx):
        seen["in"] = dq.in_durable_job()
        seen["id"] = dq.current_job_id()
    st.enqueue("t.cv", {}, idempotency_key="cv")

    async def go():
        r = dr.Runner(owner="A", store=st, registry={"t.cv": h}, poll_s=0.01)
        await r.poll_once()
        await asyncio.wait([t for t, _ in r._running.values()], timeout=3)
    assert not dq.in_durable_job()
    _run(go())
    assert seen == {"in": True, "id": "aj_0"}
    assert not dq.in_durable_job()


def test_shadow_observer_completes_when_session_terminal(monkeypatch):
    from job_queue import durable_handlers as dh
    states = iter(["executing", "executing", "completed"])
    monkeypatch.setattr(dh, "_load_session", lambda sid: {
        "state": next(states), "data": {"todo_pipeline_v2": {
            "todo_ids": ["a", "b"], "todo_idx": 1, "completed_todos": [{}]}}})
    monkeypatch.setenv("SQ_DURABLE_SHADOW_POLL_S", "1")
    monkeypatch.setattr(dh, "_poll_s", lambda: 0.01)
    st = MemStore()
    st.enqueue("spec.pipeline", {"sid": "s1"}, idempotency_key="sh1", job_mode="shadow")

    async def go():
        r = dr.Runner(owner="A", store=st, registry={"spec.pipeline": dh.spec_pipeline},
                      poll_s=0.01)
        await r.poll_once()
        await asyncio.wait([t for t, _ in r._running.values()], timeout=3)
    _run(go())
    row = st.rows["aj_0"]
    assert row["status"] == "completed"
    assert row["checkpoint"]["state"] == "completed" and row["checkpoint"]["total"] == 2


def test_shadow_and_exec_pools_are_separate():
    st = MemStore()
    for i in range(3):
        st.enqueue("t.x", {}, idempotency_key=f"s{i}", job_mode="shadow")
    st.enqueue("t.x", {}, idempotency_key="e0", job_mode="exec")

    async def h(job, ctx):
        await asyncio.sleep(0.2)

    async def go():
        r = dr.Runner(owner="A", store=st, registry={"t.x": h}, poll_s=0.01,
                      concurrency=1, shadow_concurrency=2)
        n = await r.poll_once()
        modes = sorted(c.job["mode"] for _, c in r._running.values())
        await asyncio.wait([t for t, _ in r._running.values()], timeout=3)
        return n, modes
    n, modes = _run(go())
    assert n == 3 and modes == ["exec", "shadow", "shadow"]


# ── push lock (item 8) ───────────────────────────────────────────────────

@pytest.mark.parametrize("want,ttl,kick", [("900", "600", "600"), ("300", "600", "600"),
                                           ("5000", "120", "600"), ("100", "600", "90")])
def test_push_timeout_always_below_every_lock_ttl(monkeypatch, want, ttl, kick):
    monkeypatch.setenv("SQ_PUSH_TIMEOUT_S", want)
    monkeypatch.setenv("SQ_PUSH_LOCK_TTL_S", ttl)
    monkeypatch.setattr(push_lock, "_kickoff_ttl_s", lambda: int(kick))
    pt = push_lock.push_timeout_s()
    assert pt < push_lock.lock_ttl_s()
    assert pt < max(int(kick), 90) or pt == 30
    assert push_lock.renew_every_s() * 6 <= push_lock.lock_ttl_s()


def test_default_push_timeout_below_kickoff_ttl():
    from v2.heartbeat import KICKOFF_STALE_AFTER_S
    assert push_lock.push_timeout_s() < KICKOFF_STALE_AFTER_S
    assert push_lock.push_timeout_s() < push_lock.lock_ttl_s()


def test_push_lock_fail_open_on_db_error(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(push_lock, "try_acquire", boom)

    async def go():
        async with push_lock.held("push:x:y") as ok:
            return ok
    assert _run(go()) is False


def test_push_lock_renews_while_alive_and_releases(monkeypatch):
    calls = {"renew": 0, "release": 0}
    monkeypatch.setattr(push_lock, "try_acquire", lambda n, h, t: True)

    def _renew(n, h):
        calls["renew"] += 1
        return True
    monkeypatch.setattr(push_lock, "renew", _renew)
    monkeypatch.setattr(push_lock, "release",
                        lambda n, h: calls.__setitem__("release", calls["release"] + 1) or True)
    monkeypatch.setattr(push_lock, "renew_every_s", lambda: 0.02)

    async def go():
        async with push_lock.held("push:x:y") as ok:
            await asyncio.sleep(0.15)
            return ok
    assert _run(go()) is True
    assert calls["renew"] >= 3 and calls["release"] == 1


def test_lheavy_push_routes_through_push_lock():
    src = (AGENT / "v2/orchestration/spec_pipeline_v2.py").read_text()
    assert "_push_lock.push_branch(" in src
    assert 'timeout=900, env=_git_auth' not in src


# ── migration / DDL pinning (item 9) ─────────────────────────────────────

def _load_migration():
    p = AGENT / "alembic/versions/088_durable_queue.py"
    spec = importlib.util.spec_from_file_location("mig088", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_migration_ddl_equals_module_ddl():
    m = _load_migration()
    for name in ("JOBS_TABLE_DDL", "JOBS_ALTER_DDL", "SYSTEM_LOCKS_DDL", "JOBS_INDEXES",
                 "SESSION_TERMINAL_SQL", "SESSION_UNIQUE_INDEX", "SESSION_UNIQUE_DDL",
                 "SESSION_DUPES_SQL"):
        assert getattr(m, name) == getattr(ds, name), name
    assert m.down_revision == "087" and m.revision == "088"


def test_indexes_built_concurrently_and_no_percent_signs():
    for _n, ddl in ds.JOBS_INDEXES:
        assert "CONCURRENTLY" in ddl and "IF NOT EXISTS" in ddl
    assert "CONCURRENTLY" in ds.SESSION_UNIQUE_DDL
    # psycopg3 (alembic driver) treats % as a placeholder even without params
    for s in (ds.SESSION_UNIQUE_DDL, ds.SESSION_DUPES_SQL, ds.JOBS_ALTER_DDL):
        assert "%" not in s


def test_session_index_predicate_matches_create_filter():
    import inspect

    import db
    src = inspect.getsource(db.create_v2_session)
    assert "('completed', 'expired', 'failed', 'cancelled', 'closed')" in src
    assert ds.SESSION_TERMINAL_SQL == "('completed', 'expired', 'failed', 'cancelled', 'closed')"
    import session_guard as sg
    assert sg.SESSION_TERMINAL_SQL == ds.SESSION_TERMINAL_SQL
    assert set(sg.SESSION_TERMINAL_STATES) == {"completed", "expired", "failed",
                                               "cancelled", "closed"}


def test_agent_statuses_disjoint_from_legacy_poller():
    legacy = {"pending", "running"}
    assert not (set(dq.ACTIVE_STATUSES) | set(dq.TERMINAL_STATUSES)) & legacy


# ── session CAS + create race (item 9), fake cursor ─────────────────────

class _Cur:
    def __init__(self, script):
        self.script = script
        self.sql: list[str] = []
        self._row = None

    def execute(self, sql, params=None):
        self.sql.append(" ".join(sql.split()))
        res = self.script(" ".join(sql.split()), params)
        if isinstance(res, Exception):
            raise res
        self._row = res

    def fetchone(self):
        return self._row


def _patch_cursor(monkeypatch, db, script):
    cur = _Cur(script)

    @contextmanager
    def gc():
        yield cur
    monkeypatch.setattr(db, "get_cursor", gc)
    return cur


class _LogCap:
    def __init__(self):
        self.lines: list[str] = []

    def warning(self, msg, *a, **k):
        self.lines.append(str(msg))

    info = warning


def _cap_guard_log(monkeypatch) -> _LogCap:
    import session_guard as sg
    cap = _LogCap()
    monkeypatch.setattr(sg, "_logger", cap)
    return cap


def test_update_cas_on_guards_resurrection(monkeypatch):
    import db
    cap = _cap_guard_log(monkeypatch)

    def script(sql, p):
        if sql.startswith("UPDATE v2_sessions"):
            return None                     # guard matched no row
        if sql.startswith("SELECT * FROM v2_sessions WHERE id"):
            return {"id": "s1", "state": "cancelled"}
        return None
    cur = _patch_cursor(monkeypatch, db, script)
    monkeypatch.setattr(db, "get_v2_session_by_id", lambda sid: {"id": sid, "state": "cancelled"})
    out = db.update_v2_session("s1", state="executing")
    upd = [s for s in cur.sql if s.startswith("UPDATE v2_sessions")][0]
    assert "AND state NOT IN ('completed', 'expired', 'failed', 'cancelled', 'closed')" in upd
    assert out["state"] == "cancelled"
    assert any("session_cas_rejected" in ln and "from=cancelled" in ln for ln in cap.lines)


def test_update_cas_terminal_write_never_guarded(monkeypatch):
    import db
    cur = _patch_cursor(monkeypatch, db, lambda s, p: {"id": "s1", "state": "cancelled"})
    db.update_v2_session("s1", state="cancelled")
    upd = [s for s in cur.sql if s.startswith("UPDATE v2_sessions")][0]
    assert "NOT IN" not in upd


def test_cas_v2_session_state_conflict_returns_none(monkeypatch):
    import db
    import session_guard as sg
    cur = _patch_cursor(monkeypatch, db, lambda s, p: None)
    assert sg.cas_v2_session_state("s1", ["executing"], "completed") is None
    assert "AND state = ANY(%s)" in cur.sql[0]
    cur2 = _patch_cursor(monkeypatch, db, lambda s, p: {"id": "s1", "state": "completed"})
    assert sg.cas_v2_session_state("s1", "executing", "completed")["state"] == "completed"
    assert "completed_at = COALESCE" in cur2.sql[0]
    with pytest.raises(ValueError):
        sg.cas_v2_session_state("s1", [], "x")


def test_create_v2_session_lost_race_returns_winner(monkeypatch):
    from psycopg2 import errors as pg_errors

    import db
    monkeypatch.setattr("security.v2_tenant_scope.require_tenant", lambda *a, **k: None,
                        raising=False)
    calls = {"insert": 0}

    def script(sql, p):
        if sql.startswith("INSERT INTO v2_sessions"):
            calls["insert"] += 1
            return pg_errors.UniqueViolation("duplicate key")
        if "left(id, 5) <> 'clar_'" in sql:
            return {"id": "winner-1", "state": "intake"}
        return None                          # first probe: no active row yet
    _patch_cursor(monkeypatch, db, script)
    out = db.create_v2_session("+15550001", tenant_id="t1")
    assert out["id"] == "winner-1" and calls["insert"] == 1
