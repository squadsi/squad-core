"""Week-3 durable queue — INTEGRATION tests against a real Postgres (the
SQL contract itself): SKIP LOCKED claim races, lease-expiry takeover +
resume, idempotency, owner-CAS conflicts, backoff → dead-letter, runner
drain/resume, the active-session unique index under a create race, session
state CAS, and the push lock. Requires alembic head (088) on a *_test DB."""
from __future__ import annotations

import asyncio
import threading
import uuid

import pytest

pytestmark = pytest.mark.integration

from tests.conftest import DATABASE_URL  # noqa: E402

if not DATABASE_URL:
    pytest.skip("DATABASE_URL (a *_test db) not set", allow_module_level=True)

import db  # noqa: E402
import session_guard as sg  # noqa: E402
from job_queue import durable as dq  # noqa: E402
from job_queue import durable_runner as dr  # noqa: E402
from job_queue import push_lock  # noqa: E402


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("SQ_JOB_LEASE_S", "30")
    monkeypatch.setenv("SQ_JOB_HEARTBEAT_S", "1")
    with db.get_cursor() as cur:
        cur.execute("DELETE FROM jobs WHERE queue = 'agent'")
        cur.execute("DELETE FROM system_locks WHERE name LIKE 'push:test:%%'")
    yield


def _key():
    return f"t:{uuid.uuid4().hex}"


def _expire(jid):
    with db.get_cursor() as cur:
        cur.execute("UPDATE jobs SET lease_expires_at = NOW() - INTERVAL '1 second' "
                    "WHERE id = %s", (jid,))


def test_enqueue_idempotent():
    k = _key()
    a = dq.enqueue("internal.noop", {"steps": 1}, idempotency_key=k)
    b = dq.enqueue("internal.noop", {"steps": 9}, idempotency_key=k)
    assert a["id"] == b["id"] and b["_dedup"] and not a["_dedup"]
    assert b["payload"] == {"steps": 1}


def test_claim_race_skip_locked_is_exclusive():
    for _ in range(120):
        dq.enqueue("internal.noop", {}, idempotency_key=_key())
    got, lock = [], threading.Lock()

    def worker(i):
        owner = f"W{i}"
        while True:
            batch = dq.claim(owner, 4)
            if not batch:
                return
            with lock:
                got.extend(j["id"] for j in batch)
    ts = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(got) == 120 and len(set(got)) == 120


def test_lease_expiry_takeover_and_owner_cas():
    j = dq.enqueue("internal.noop", {}, idempotency_key=_key())
    [a] = dq.claim("A", 1)
    assert a["id"] == j["id"] and a["attempts"] == 1
    assert dq.claim("B", 1) == []                     # live lease
    assert dq.save_checkpoint(a["id"], "A", {"done": 2})
    _expire(a["id"])
    [b] = dq.claim("B", 1)
    assert b["id"] == a["id"] and b["prev_owner"] == "A" and b["prev_status"] == "leased"
    assert b["checkpoint"] == {"done": 2} and b["attempts"] == 2
    # the old owner is fenced off from every write
    assert not dq.heartbeat(a["id"], "A")
    assert not dq.save_checkpoint(a["id"], "A", {"done": 99})
    assert not dq.complete(a["id"], "A")
    assert dq.fail(a["id"], "A", "x") is None
    assert not dq.release(a["id"], "A")
    assert dq.heartbeat(b["id"], "B") and dq.complete(b["id"], "B")
    assert dq.get(b["id"])["status"] == "completed"


def test_backoff_then_dead_letter():
    j = dq.enqueue("internal.noop", {}, idempotency_key=_key(), max_attempts=2)
    [c] = dq.claim("A", 1)
    assert dq.fail(c["id"], "A", "boom 1") == "queued"
    row = dq.get(j["id"])
    with db.get_cursor() as cur:
        cur.execute("SELECT EXTRACT(EPOCH FROM run_after - NOW()) AS d FROM jobs WHERE id=%s",
                    (j["id"],))
        d = float(cur.fetchone()["d"])
    assert 10 <= d <= 20, d                      # base 15s (+≤20% jitter)
    assert dq.claim("A", 1) == []                # not due yet
    with db.get_cursor() as cur:
        cur.execute("UPDATE jobs SET run_after = NOW() WHERE id=%s", (j["id"],))
    [c2] = dq.claim("A", 1)
    assert dq.fail(c2["id"], "A", "boom 2") == "dead"
    row = dq.get(j["id"])
    assert row["status"] == "dead" and "boom 2" in row["error"]
    assert dq.stats()["dead"] >= 1


def test_release_refunds_attempt_and_is_immediately_claimable():
    j = dq.enqueue("internal.noop", {}, idempotency_key=_key())
    [c] = dq.claim("A", 1)
    dq.save_checkpoint(c["id"], "A", {"done": 3})
    assert dq.release(c["id"], "A")
    row = dq.get(j["id"])
    assert row["status"] == "queued" and row["attempts"] == 0 and row["checkpoint"] == {"done": 3}
    [c2] = dq.claim("B", 1)
    assert c2["id"] == j["id"]


def test_runner_drain_then_other_runner_resumes_no_duplicate_steps():
    from job_queue import durable_handlers  # noqa: F401
    j = dq.enqueue("internal.noop", {"steps": 6, "step_s": 0.15}, idempotency_key=_key())
    reg = {"internal.noop": dr.handlers()["internal.noop"]}

    async def go():
        a = dr.Runner(owner="RA", store=dq, registry=reg, poll_s=0.05)
        await a.poll_once()
        await asyncio.sleep(0.4)
        await a.drain(timeout_s=5)
        mid = dq.get(j["id"])
        b = dr.Runner(owner="RB", store=dq, registry=reg, poll_s=0.05)
        await b.poll_once()
        await asyncio.wait([t for t, _ in b._running.values()], timeout=10)
        return mid
    mid = asyncio.run(go())
    assert mid["status"] == "queued" and 1 <= mid["checkpoint"]["done"] < 6
    row = dq.get(j["id"])
    hist = row["checkpoint"]["history"]
    assert row["status"] == "completed"
    assert [h["step"] for h in hist] == list(range(6))
    k = mid["checkpoint"]["done"]
    assert {h["owner"] for h in hist[:k]} == {"RA"} and {h["owner"] for h in hist[k:]} == {"RB"}


def test_runner_crash_resume_after_lease_expiry():
    from job_queue import durable_handlers  # noqa: F401
    j = dq.enqueue("internal.noop", {"steps": 4, "step_s": 0}, idempotency_key=_key())
    [c] = dq.claim("DEAD", 1)
    dq.save_checkpoint(c["id"], "DEAD", {"done": 2, "history": [
        {"step": 0, "owner": "DEAD"}, {"step": 1, "owner": "DEAD"}]})
    _expire(c["id"])                                # SIGKILL: no release
    reg = {"internal.noop": dr.handlers()["internal.noop"]}

    async def go():
        b = dr.Runner(owner="NEW", store=dq, registry=reg, poll_s=0.05)
        await b.poll_once()
        await asyncio.wait([t for t, _ in b._running.values()], timeout=10)
    asyncio.run(go())
    row = dq.get(j["id"])
    assert row["status"] == "completed"
    assert [(h["step"], h["owner"]) for h in row["checkpoint"]["history"]] == [
        (0, "DEAD"), (1, "DEAD"), (2, "NEW"), (3, "NEW")]


# ── item 9: active-session unique index + CAS ────────────────────────────

def _cleanup_sessions(phone):
    with db.get_cursor() as cur:
        cur.execute("DELETE FROM v2_sessions WHERE phone = %s", (phone,))


def test_create_v2_session_race_yields_one_active_session():
    phone, tenant = f"+1999{uuid.uuid4().int % 10**7:07d}", "t_race"
    _cleanup_sessions(phone)
    ids, lock, errs = [], threading.Lock(), []
    barrier = threading.Barrier(8)

    def go():
        try:
            barrier.wait()
            s = db.create_v2_session(phone, tenant_id=tenant)
            with lock:
                ids.append(s["id"])
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    try:
        assert not errs, errs
        assert len(set(ids)) == 1
        with db.get_cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM v2_sessions WHERE phone=%s AND tenant_id=%s "
                        "AND state NOT IN ('completed','expired','failed','cancelled','closed')",
                        (phone, tenant))
            assert cur.fetchone()["n"] == 1
    finally:
        _cleanup_sessions(phone)


def test_clar_session_may_coexist_with_active_session():
    phone, tenant = f"+1998{uuid.uuid4().int % 10**7:07d}", "t_clar"
    _cleanup_sessions(phone)
    try:
        db.create_v2_session(phone, tenant_id=tenant)
        with db.get_cursor() as cur:
            cur.execute("INSERT INTO v2_sessions (id, phone, tenant_id, state) "
                        "VALUES (%s, %s, %s, 'awaiting_clarification')",
                        (f"clar_{uuid.uuid4().hex[:12]}", phone, tenant))
        import psycopg2
        with pytest.raises(psycopg2.errors.UniqueViolation):
            with db.get_cursor() as cur:
                cur.execute("INSERT INTO v2_sessions (id, phone, tenant_id, state) "
                            "VALUES (%s, %s, %s, 'executing')",
                            (str(uuid.uuid4()), phone, tenant))
    finally:
        _cleanup_sessions(phone)


def test_session_cas_on_blocks_resurrection(monkeypatch):
    phone, tenant = f"+1997{uuid.uuid4().int % 10**7:07d}", "t_cas"
    _cleanup_sessions(phone)
    try:
        s = db.create_v2_session(phone, tenant_id=tenant)
        db.update_v2_session(s["id"], state="executing")
        assert sg.cas_v2_session_state(s["id"], ["executing"], "cancelled")["state"] == "cancelled"
        assert sg.cas_v2_session_state(s["id"], ["executing"], "completed") is None
        out = db.update_v2_session(s["id"], state="executing")
        assert out["state"] == "cancelled"
        assert db.get_v2_session_by_id(s["id"])["state"] == "cancelled"
        assert db.update_v2_session(s["id"], state="executing")["state"] == "executing"
    finally:
        _cleanup_sessions(phone)


# ── item 8: push lock ────────────────────────────────────────────────────

def test_push_lock_exclusive_renew_release_and_expiry():
    name = f"push:test:{uuid.uuid4().hex[:8]}"
    assert push_lock.try_acquire(name, "A", 600)
    assert not push_lock.try_acquire(name, "B", 600)
    assert push_lock.renew(name, "A")
    assert not push_lock.renew(name, "B")
    with db.get_cursor() as cur:
        cur.execute("UPDATE system_locks SET renewed_at = NOW() - INTERVAL '700 seconds' "
                    "WHERE name = %s", (name,))
    assert push_lock.try_acquire(name, "B", 600)     # dead holder's lock expired
    assert not push_lock.renew(name, "A")
    assert push_lock.release(name, "B")

# ── phase 2 SQL ──────────────────────────────────────────────────────────

def test_generation_key_dedups_while_active_then_advances():
    prefix = f"todo:{uuid.uuid4().hex[:8]}:0:1"
    k1 = dq.generation_key(prefix)
    a = dq.enqueue("spec.todo", {}, idempotency_key=k1)
    assert dq.generation_key(prefix) == k1                       # still active → same key
    assert dq.enqueue("spec.todo", {}, idempotency_key=dq.generation_key(prefix))["_dedup"]
    [c] = dq.claim("A", 1, types=["spec.todo"])
    assert c["id"] == a["id"] and dq.complete(c["id"], "A")
    k2 = dq.generation_key(prefix)
    assert k2 != k1 and k2.endswith("#1")                         # finished → fresh run allowed


def test_release_foreign_claims_sql_runs():
    from job_queue import durable_exec as dx
    out = dx.release_foreign_claims("no-such-session", "no-such-spec")
    assert out == {"kickoff_lock": 0, "milestones": 0}
