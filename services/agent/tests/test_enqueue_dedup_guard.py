"""test_enqueue_dedup_guard — arq dedup must not crash the enqueue helpers.

arq's `enqueue_job` returns **None** (not a Job) when a job with the same
deterministic `_job_id` is already queued/running. All four `enqueue_*` helpers
used to read `job.job_id` unguarded → `AttributeError: 'NoneType' object has no
attribute 'job_id'` — which in `atlas_freshness` silently failed the background
re-index (spec_3787efb7, 4 projects). The guard makes dedup a benign no-op that
returns None; the worker's keep_result=0 ensures None only ever means
"already queued/running", never a stale finished-job result key.
"""
import pytest

import job_queue.enqueue as eq

_SID = "s" * 20
_PID = "p" * 20


class _FakePool:
    def __init__(self, ret):
        self._ret = ret

    async def enqueue_job(self, *args, **kwargs):
        return self._ret


class _FakeJob:
    job_id = "job-abc"


@pytest.fixture(autouse=True)
def _worker_always_alive(monkeypatch):
    # enqueue_spec_gen routes to the worker only when it's alive; force True so
    # the enqueue path (not the inline fallback) is exercised.
    async def _alive(_pool):
        return True
    monkeypatch.setattr(eq, "_worker_alive", _alive)


def _use_pool(monkeypatch, ret):
    async def _get_pool():
        return _FakePool(ret)
    monkeypatch.setattr(eq, "_get_pool", _get_pool)


@pytest.mark.asyncio()
async def test_dedup_none_returns_none_without_crashing(monkeypatch):
    # arq dedup → enqueue_job returns None. Pre-fix each of these raised
    # AttributeError on job.job_id; now they return None cleanly.
    _use_pool(monkeypatch, None)
    assert await eq.enqueue_analysis(_SID, {}, "t") is None
    assert await eq.enqueue_spec_gen(_SID, "req", "t") is None
    assert await eq.enqueue_execution(_SID) is None
    assert await eq.enqueue_indexing(_PID, {}, [], force_full=False) is None
    assert await eq.enqueue_indexing(_PID, {}, [], force_full=True) is None


@pytest.mark.asyncio()
async def test_normal_enqueue_still_returns_the_job(monkeypatch):
    _use_pool(monkeypatch, _FakeJob())
    j = await eq.enqueue_indexing(_PID, {}, [], force_full=False)
    assert j is not None and j.job_id == "job-abc"


def test_dispatch_jobs_pinned_to_keep_result_zero():
    # Part 2 of the fix hinges on keep_result=0 staying attached to exactly the 4
    # dispatch jobs: without it, arq's default 1h result retention silently
    # revives the "enqueue_job returns None for an hour after completion" window,
    # and the None-guard above would drop real re-triggers. Source-level pin so a
    # rename / dropped kwarg fails loudly (no arq/redis needed to run).
    import pathlib
    import re
    src = (pathlib.Path(__file__).resolve().parents[1]
           / "job_queue" / "worker.py").read_text()
    # relink_workspace_job dedups on a deterministic _job_id from the admin
    # relink button (api/admin_atlas.py) — same class, same keep_result=0 need.
    for name in ("run_analysis", "run_execution", "run_indexing", "run_spec_gen",
                 "relink_workspace_job"):
        assert re.search(
            # (optionally wrapped in job_tenant_scope(...) — RLS M1 job tenant scope)
            rf'_arq_func\(\s*(?:job_tenant_scope\(\s*{name}\s*\)|{name})\s*,\s*name="{name}"\s*,\s*keep_result=0\s*\)', src
        ), f"{name} must be registered via _arq_func(..., name=\"{name}\", keep_result=0)"


@pytest.mark.asyncio()
async def test_force_full_uses_a_separate_dedup_namespace(monkeypatch):
    # A force_full rebuild must not be deduped against a queued delta job:
    # its _job_id carries a ':full' suffix so the two live in distinct buckets.
    seen = {}

    class _CapturePool:
        async def enqueue_job(self, *args, **kwargs):
            seen[kwargs.get("force_full")] = kwargs.get("_job_id")
            return _FakeJob()

    async def _get_pool():
        return _CapturePool()
    monkeypatch.setattr(eq, "_get_pool", _get_pool)

    await eq.enqueue_indexing(_PID, {}, [], force_full=False)
    await eq.enqueue_indexing(_PID, {}, [], force_full=True)
    assert seen[False] != seen[True]
    assert seen[True].endswith(":full") and not seen[False].endswith(":full")
