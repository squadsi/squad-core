"""
queue/enqueue.py — Enqueue jobs to ARQ from the API process.

Usage:
    from job_queue.enqueue import enqueue_analysis, enqueue_execution, enqueue_indexing

    await enqueue_analysis(session_id, classification_dict, tenant_id)
    await enqueue_execution(session_id)
    await enqueue_indexing(project_id, project_dict, admins)

Falls back to asyncio.create_task if Redis/ARQ is unavailable.
"""

import asyncio
import os
import time

_pool = None
_pool_last_failed_at: float = 0.0
_POOL_RETRY_BACKOFF_SEC = int(os.getenv("SQ_ARQ_POOL_RETRY_SEC", "60") or 60)

# 2026-05-11 fix: hold strong references to background tasks. Python docs
# explicitly warn that asyncio.create_task() return values MUST be saved
# — the event loop keeps only a weak ref, so without a strong ref the
# task can be garbage-collected mid-execution. Symptom we saw: indexing
# completed inside scanner.py (repo.complete event fired), then the
# wrapping run_indexing coroutine got GC'd before its post-scanner
# bookkeeping (complete_repo_indexing) could run. Result: code_index +
# index_meta populated correctly but repo_status stuck at 'pending' and
# project_status row never created.
_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _retain_task(task: asyncio.Task) -> asyncio.Task:
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


async def _get_pool():
    """Get or create ARQ Redis connection pool.

    2026-05-11 refactor: stop permanently caching `_arq_available = False`
    after one failure. The old behavior meant a single Redis blip at
    process startup pinned all indexing/analysis/execution into the
    in-process fallback FOREVER — work landed in the API container,
    racy with request handling, vulnerable to asyncio task GC, and
    invisible to the ARQ-based health dashboards.

    New behavior: on failure, record the timestamp and re-attempt after
    SQ_ARQ_POOL_RETRY_SEC (default 60s). Transient Redis hiccups self-
    heal; persistent outages still fall back but recover automatically.
    """
    global _pool, _pool_last_failed_at
    if _pool is not None:
        return _pool
    # Failed recently — don't hammer Redis on every enqueue.
    if _pool_last_failed_at and (time.time() - _pool_last_failed_at) < _POOL_RETRY_BACKOFF_SEC:
        return None
    try:
        from arq import create_pool  # noqa: I001
        from job_queue.worker import WorkerSettings
        settings = WorkerSettings.get_redis_settings()
        _pool = await create_pool(settings)
        _pool_last_failed_at = 0.0
        print("[queue] ARQ pool connected", flush=True)
        return _pool
    except Exception as e:
        _pool_last_failed_at = time.time()
        print(
            f"[queue] ARQ unavailable, using in-process fallback "
            f"(will retry pool in {_POOL_RETRY_BACKOFF_SEC}s): {e}",
            flush=True,
        )
        return None


async def _worker_alive(pool) -> bool:
    """True if the ARQ worker's consumer is actually alive — i.e. it has
    refreshed WORKER_ALIVE_KEY within its TTL (worker_heartbeat cron). Guards
    against the 2026-07-12 failure mode where the worker container was up +
    redis pinged fine, but the arq consumer was wedged, so enqueued jobs sat
    unclaimed and the customer got silence. On ANY doubt (no key, redis error)
    we return False so the caller runs inline — a live agent beats a job that
    might never be picked up. A fresh worker gets a grace window: the key is
    stamped run_at_startup, so a true cold-start races the first enqueue for at
    most a few seconds (acceptable — worst case is one inline run)."""
    try:
        from job_queue.worker import WORKER_ALIVE_KEY  # noqa: PLC0415
        val = await pool.get(WORKER_ALIVE_KEY)
        return val is not None
    except Exception as _wa_err:  # noqa: BLE001
        print(f"[queue] worker-alive check failed → treat as DOWN "
              f"({type(_wa_err).__name__})", flush=True)
        return False


async def enqueue_analysis(session_id: str, classification_dict: dict, tenant_id: str):
    """Enqueue analysis job. Falls back to in-process if ARQ unavailable."""
    pool = await _get_pool()
    if pool:
        job = await pool.enqueue_job(
            "run_analysis",
            session_id=session_id,
            classification_dict=classification_dict,
            tenant_id=tenant_id,
            _job_id=f"analysis:{session_id[:12]}",
        )
        # arq dedup returns None when a job with this deterministic _job_id is
        # already queued/running — reading job.job_id unguarded was the
        # NoneType.job_id crash. keep_result=0 (WorkerSettings) guarantees None
        # means "already queued", never a stale finished-job result key. Callers
        # ignore the return; a None is a benign no-op (the queued job does it).
        print(f"[queue] analysis {session_id[:8]} → "
              f"{'enqueued job=' + job.job_id if job else 'DEDUP (already queued, no new job)'}",
              flush=True)
        return job
    # Fallback: in-process
    from job_queue.worker import run_analysis
    _retain_task(asyncio.create_task(run_analysis({}, session_id, classification_dict, tenant_id)))
    print(f"[queue] Analysis in-process (no ARQ): {session_id[:8]}", flush=True)


async def enqueue_spec_gen(session_id: str, spec_request: str, tenant_id: str):
    """Enqueue the repair-first spec-generation job (2026-06-18).

    Spec-gen + the validator↔LLM repair loop run in the worker (not the
    request thread) so the multi-attempt loop isn't killed by
    V2_DISPATCH_TIMEOUT. Mirrors enqueue_analysis.
    at the CALL site (main.py) — when off, the legacy in-request path runs
    and this is never reached."""
    from job_queue import durable_hooks as _dqh  # week-3 shadow record; never raises
    _dqh.shadow_spec_gen(session_id, tenant_id)
    pool = await _get_pool()
    # Route to the worker ONLY if its consumer is provably alive. A dead/wedged
    # worker (container up, arq loop stuck) would leave spec-gen unclaimed and
    # the customer in silence until the 24h zombie sweep — the 2026-07-12
    # incident. When the worker is down we run spec-gen INLINE in the agent
    # (detached task, so V2_DISPATCH_TIMEOUT doesn't kill the repair loop —
    # same as the no-ARQ path). The agent is always live, so the customer
    # always gets a result.
    if pool and await _worker_alive(pool):
        job = await pool.enqueue_job(
            "run_spec_gen",
            session_id=session_id,
            spec_request=spec_request,
            tenant_id=tenant_id,
            _job_id=f"specgen:{session_id[:12]}",
        )
        # Dedup → None: a spec-gen for this session is already in flight, so
        # skip (running it twice is wrong). Guard the .job_id read.
        print(f"[queue] spec_gen {session_id[:8]} → "
              f"{'enqueued job=' + job.job_id if job else 'DEDUP (already queued, no new job)'}",
              flush=True)
        return job
    # Fallback: in-process (dev / no ARQ / worker consumer DOWN).
    from job_queue.worker import run_spec_gen
    _retain_task(asyncio.create_task(
        run_spec_gen({}, session_id, spec_request, tenant_id)
    ))
    print(f"[queue] spec_gen INLINE fallback (worker down or no ARQ): "
          f"{session_id[:8]}", flush=True)


async def enqueue_execution(session_id: str):
    """Enqueue execution job."""
    pool = await _get_pool()
    if pool:
        job = await pool.enqueue_job(
            "run_execution",
            session_id=session_id,
            _job_id=f"execution:{session_id[:12]}",
        )
        # Dedup → None: execution for this session is already queued/running.
        print(f"[queue] execution {session_id[:8]} → "
              f"{'enqueued job=' + job.job_id if job else 'DEDUP (already queued, no new job)'}",
              flush=True)
        return job
    from job_queue.worker import run_execution
    _retain_task(asyncio.create_task(run_execution({}, session_id)))
    print(f"[queue] Execution in-process (no ARQ): {session_id[:8]}", flush=True)


async def enqueue_indexing(project_id: str, project_dict: dict, admins: list[str],
                           force_full: bool = False):
    """Enqueue indexing job.

    force_full=True overrides the delta-indexer's per-commit diff and
    re-processes every file. Use it when the index is suspected corrupt
    or after a schema change. Default False — delta mode whenever the
    prior SHA is available.
    """
    pool = await _get_pool()
    if pool:
        # Separate dedup namespace for force_full: a "rebuild the whole index"
        # request must NOT be collapsed into (deduped against) a queued delta
        # job — otherwise the corrupt-index rebuild is silently dropped.
        _jid = f"indexing:{project_id[:12]}" + (":full" if force_full else "")
        job = await pool.enqueue_job(
            "run_indexing",
            project_id=project_id,
            project_dict=project_dict,
            admins=admins,
            force_full=force_full,
            _job_id=_jid,
        )
        # Dedup → None: an indexing job for this project (same mode) is already
        # queued/running. This is the atlas re-index NoneType.job_id crash
        # (spec_3787efb7) — guard the .job_id read; a None re-index is fine, the
        # queued job refreshes the atlas.
        print(f"[queue] indexing {project_id[:8]} (force_full={force_full}) → "
              f"{'enqueued job=' + job.job_id if job else 'DEDUP (already queued, no new job)'}",
              flush=True)
        return job
    from job_queue.worker import run_indexing
    _retain_task(asyncio.create_task(
        run_indexing({}, project_id, project_dict, admins, force_full=force_full)
    ))
    print(f"[queue] Indexing in-process (no ARQ): {project_id[:8]} force_full={force_full}", flush=True)
