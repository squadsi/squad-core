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


def test_autorecover_off_without_same_supervisor(monkeypatch):
    # flag ON but env not set → still OFF (never SIGHUP the wrong PID 1)
    monkeypatch.delenv("SQ_WATCHDOG_SAME_SUPERVISOR", raising=False)
    import flags
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: True)
    assert cw._autorecover_on() is False


def test_autorecover_needs_both_env_and_flag(monkeypatch):
    monkeypatch.setenv("SQ_WATCHDOG_SAME_SUPERVISOR", "true")
    import flags
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: False)
    assert cw._autorecover_on() is False      # env set, flag off
    monkeypatch.setattr(flags, "is_on", lambda k, **kw: True)
    assert cw._autorecover_on() is True       # both → on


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
