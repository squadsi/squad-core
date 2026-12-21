"""2026-07-12 — spec-gen must never be stranded by a dead worker.

Incident: the worker container was up + redis pinged fine, but the arq
consumer was wedged for ~6h. Every enqueued spec-gen sat unclaimed and the
customer got silence until the 24h zombie sweep cancelled it. Fix: the
worker stamps a liveness key (worker_heartbeat cron, 90s TTL) and the
enqueue side routes to the worker ONLY if that key is fresh — otherwise it
runs spec-gen inline in the always-live agent.
"""
from __future__ import annotations

import asyncio

import pytest

pytestmark = pytest.mark.unit


def _run(coro):
    return asyncio.run(coro)


class _FakePool:
    def __init__(self, alive_val):
        self._alive = alive_val
        self.enqueued = []

    async def get(self, key):
        if isinstance(self._alive, Exception):
            raise self._alive
        return self._alive

    async def enqueue_job(self, fn, **kw):
        self.enqueued.append((fn, kw))
        return type("J", (), {"job_id": kw.get("_job_id", "j")})()


def test_worker_alive_true_when_key_present():
    from job_queue import enqueue as E
    assert _run(E._worker_alive(_FakePool(b"1783850000"))) is True


def test_worker_alive_false_when_key_missing():
    from job_queue import enqueue as E
    assert _run(E._worker_alive(_FakePool(None))) is False


def test_worker_alive_false_on_redis_error():
    from job_queue import enqueue as E
    # Any doubt → treat as DOWN → caller runs inline (a live agent beats a
    # job that might never be claimed).
    assert _run(E._worker_alive(_FakePool(RuntimeError("redis boom")))) is False


def test_specgen_enqueues_when_worker_alive(monkeypatch):
    from job_queue import enqueue as E
    pool = _FakePool(b"1783850000")

    async def _fake_pool():
        return pool
    monkeypatch.setattr(E, "_get_pool", _fake_pool)

    _run(E.enqueue_spec_gen("sess-abc-123456", "do the thing", "tenant1"))
    assert len(pool.enqueued) == 1
    assert pool.enqueued[0][0] == "run_spec_gen"


def test_specgen_runs_inline_when_worker_down(monkeypatch):
    from job_queue import enqueue as E
    pool = _FakePool(None)   # no alive key → worker down

    async def _fake_pool():
        return pool
    monkeypatch.setattr(E, "_get_pool", _fake_pool)

    ran = {}

    async def _fake_run_spec_gen(ctx, sid, req, tid):
        ran["sid"] = sid

    # The inline path imports run_spec_gen from job_queue.worker.
    import job_queue.worker as W
    monkeypatch.setattr(W, "run_spec_gen", _fake_run_spec_gen)

    _run(E.enqueue_spec_gen("sess-def-999999", "do the thing", "tenant1"))
    # Nothing enqueued to the (down) worker...
    assert pool.enqueued == []
    # ...and the inline task was scheduled + ran.
    _run(asyncio.sleep(0.02))
    assert ran.get("sid") == "sess-def-999999"


def test_worker_heartbeat_sets_alive_key():
    from job_queue import worker as W

    class _R:
        def __init__(self):
            self.sets = []

        async def set(self, k, v, ex=None):
            self.sets.append((k, v, ex))

    r = _R()
    _run(W.worker_heartbeat({"redis": r}))
    assert r.sets and r.sets[0][0] == W.WORKER_ALIVE_KEY
    assert r.sets[0][2] == W.WORKER_ALIVE_TTL   # TTL applied
