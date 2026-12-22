"""R1 wedged-consumer watchdog (2026-07-16). Tests the pure detection helper +
the auto-recover gating (flag AND same-supervisor env both required).
"""
import time

import pytest

from job_queue import consumer_watchdog as cw


class _Job:
    def __init__(self, function, age_sec):
        self.function = function
        self.job_id = f"{function}:x"
        self.enqueue_time = _FakeDT(time.time() - age_sec)


class _FakeDT:
    def __init__(self, ts):
        self._ts = ts

    def timestamp(self):
        return self._ts


class _Pool:
    def __init__(self, jobs):
        self._jobs = jobs

    async def queued_jobs(self):
        return self._jobs


@pytest.mark.asyncio
async def test_empty_queue_is_zero():
    age, depth, fn = await cw._oldest_queued(_Pool([]))
    assert (age, depth, fn) == (0.0, 0, "")


@pytest.mark.asyncio
async def test_returns_oldest_job():
    pool = _Pool([_Job("run_analysis", 5), _Job("run_indexing", 600), _Job("run_spec_gen", 120)])
    age, depth, fn = await cw._oldest_queued(pool)
    assert depth == 3
    assert fn == "run_indexing"
    assert age >= 590            # ~600s, the oldest


@pytest.mark.asyncio
async def test_missing_enqueue_time_is_skipped():
    j = _Job("run_x", 10)
    j.enqueue_time = None
    age, depth, fn = await cw._oldest_queued(_Pool([j]))
    assert depth == 1 and age == 0.0   # counted in depth, no age


def test_autorecover_default_on_for_not_draining_and_frozen(monkeypatch):
    # 2026-12-22: auto-recover is the default for not_draining / frozen …
    monkeypatch.delenv("SQ_CONSUMER_WATCHDOG_AUTORECOVER", raising=False)
    import flags
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: kw.get("default"))
    assert cw._autorecover_on("not_draining") is True
    assert cw._autorecover_on("frozen") is True
    # … never for a saturated consumer (every slot busy on real work)
    assert cw._autorecover_on("saturated") is False


def test_autorecover_off_switches(monkeypatch):
    import flags
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: kw.get("default"))
    monkeypatch.setenv("SQ_CONSUMER_WATCHDOG_AUTORECOVER", "off")
    assert cw._autorecover_on("not_draining") is False      # env off
    monkeypatch.delenv("SQ_CONSUMER_WATCHDOG_AUTORECOVER")
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: False)
    assert cw._autorecover_on("not_draining") is False      # flag off


def test_wedge_threshold_floor(monkeypatch):
    monkeypatch.setenv("SQ_CONSUMER_WEDGE_SEC", "5")   # below floor
    assert cw._wedge_sec() == 60                        # clamped to floor


# ── R1.1: wedge vs backlog (2026-07-16 false-positive fix) ─────────────
def test_backlog_behind_live_consumer_is_not_wedge():
    # the exact FP: run_spec_gen queued 373s behind a healthy 751s spec_gen.
    # consumer alive (heartbeating between LLM awaits), age < 3×threshold.
    assert cw._is_wedge(age=373, depth=1, thr=300, alive=True) is False


def test_frozen_consumer_is_wedge():
    # queue stuck AND consumer not heartbeating → real wedge
    assert cw._is_wedge(age=373, depth=1, thr=300, alive=False) is True


def test_alive_but_stuck_way_too_long_is_wedge():
    # even a heartbeating loop can't explain a job stuck past 3×threshold
    assert cw._is_wedge(age=901, depth=1, thr=300, alive=True) is True


def test_empty_queue_never_wedge():
    assert cw._is_wedge(age=0, depth=0, thr=300, alive=False) is False


def test_under_threshold_never_wedge():
    assert cw._is_wedge(age=120, depth=2, thr=300, alive=False) is False


# ── 2026-12-22 live pytest #14853 trial: running jobs are not "queued" ─────

class _RJob(_Job):
    def __init__(self, function, age_sec, score_in=None):
        super().__init__(function, age_sec)
        self.job_id = f"{function}:{age_sec}"
        self.score = int((time.time() + score_in) * 1000) if score_in is not None else \
            int((time.time() - age_sec) * 1000)


class _RedisPool:
    """queued_jobs (the arq zset, running jobs included) + in-progress keys + alive key."""

    def __init__(self, jobs, running=(), alive=True):
        self._jobs, self.kv = jobs, {}
        for j in running:
            self.kv["arq:in-progress:" + j.job_id] = b"1"
        if alive:
            from job_queue.worker import WORKER_ALIVE_KEY
            self.kv[WORKER_ALIVE_KEY] = b"1"

    async def queued_jobs(self):
        return self._jobs

    async def exists(self, key):
        return int(key in self.kv)

    async def get(self, key):
        return self.kv.get(key)

    async def set(self, key, val, ex=None):
        self.kv[key] = val

    async def delete(self, key):
        self.kv.pop(key, None)


@pytest.mark.asyncio
async def test_running_jobs_are_not_waiting_trial_reproduction(monkeypatch):
    """The trial: a 2506 s RUNNING first index + a running spec_gen were read as
    'queued, not draining' → consumer_wedge_detected every 5 min for 40 min."""
    idx, spec = _RJob("run_indexing", 2506), _RJob("run_spec_gen", 300)
    pool = _RedisPool([idx, spec], running=[idx, spec])
    snap = await cw._queue_snapshot(pool)
    assert snap["depth"] == 0 and snap["running"] == 2
    state = {}
    for _ in range(4):
        assert await cw.check_once(pool, state) == ""
    assert not state.get("wedged") and cw.RESTART_REQUEST_KEY not in pool.kv


@pytest.mark.asyncio
async def test_deferred_job_is_not_late():
    j = _RJob("run_spec_gen", 2000, score_in=600)      # enqueued long ago, Retry-deferred
    snap = await cw._queue_snapshot(_RedisPool([j]))
    assert snap["deferred"] == 1 and snap["depth"] == 0


@pytest.mark.asyncio
async def test_not_draining_with_free_slots_autorecovers_via_restart_request(monkeypatch):
    import flags
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: kw.get("default"))
    monkeypatch.delenv("SQ_WATCHDOG_SAME_SUPERVISOR", raising=False)
    monkeypatch.delenv("SQ_CONSUMER_WATCHDOG_AUTORECOVER", raising=False)
    stuck = _RJob("run_indexing", 1000)                 # runnable, unclaimed, > 3×300 s
    pool = _RedisPool([stuck])
    state = {}
    assert await cw.check_once(pool, state) == ""       # 1st detection: could be a blip
    assert await cw.check_once(pool, state) == "restart_requested"
    assert cw.RESTART_REQUEST_KEY in pool.kv
    assert await cw.check_once(pool, state) == ""       # same episode: no re-alert / no loop


@pytest.mark.asyncio
async def test_saturated_consumer_is_alert_only(monkeypatch):
    import flags
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: kw.get("default"))
    monkeypatch.setenv("ARQ_MAX_JOBS", "2")
    busy = [_RJob("run_execution", 1200), _RJob("run_spec_gen", 1100)]
    waiting = _RJob("run_indexing", 1000)
    pool = _RedisPool(busy + [waiting], running=busy)
    state = {}
    await cw.check_once(pool, state)
    assert await cw.check_once(pool, state) == "alert_only"
    assert cw.RESTART_REQUEST_KEY not in pool.kv


@pytest.mark.asyncio
async def test_same_supervisor_sighups_pid1(monkeypatch):
    import flags
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: kw.get("default"))
    monkeypatch.setenv("SQ_WATCHDOG_SAME_SUPERVISOR", "true")
    sent = []
    monkeypatch.setattr(cw.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    pool = _RedisPool([_RJob("run_indexing", 400)], alive=False)   # frozen consumer
    state = {}
    await cw.check_once(pool, state)
    assert await cw.check_once(pool, state) == "SIGHUP→PID1"
    import signal
    assert sent == [(1, signal.SIGHUP)]


@pytest.mark.asyncio
async def test_worker_answers_restart_request_gracefully(monkeypatch):
    sent = []
    monkeypatch.setattr(cw.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    pool = _RedisPool([], alive=False)
    assert await cw.consume_restart_request(pool) is False and sent == []
    pool.kv[cw.RESTART_REQUEST_KEY] = b"123"
    assert await cw.consume_restart_request(pool) is True
    import signal
    assert sent == [(cw.os.getpid(), signal.SIGTERM)] and cw.RESTART_REQUEST_KEY not in pool.kv
    assert await cw.consume_restart_request(None) is False


def test_worker_heartbeat_consumes_restart_request():
    import inspect

    from job_queue import worker
    assert "consume_restart_request(_redis)" in inspect.getsource(worker.worker_heartbeat)
