"""job_queue/orphan_indexing.py — clear ARQ in-progress markers of indexing jobs
left by a dead worker (2026-10-29 outage guard; called from worker.startup).
"""
from __future__ import annotations

from observability.logging import get_logger

_slog = get_logger("job_queue.orphan_indexing")

ORPHAN_INDEXING_PATTERN = "arq:in-progress:indexing:*"


async def clear_orphan_indexing_inprogress(redis) -> list[str]:
    """Drop ARQ in-progress markers of INDEXING jobs left by a dead worker.

    2026-10-29 outage follow-up: the worker deadman (os._exit) and a container
    OOM kill (docker-compose.yml mem_limit) end the process without ARQ
    clearing `arq:in-progress:<job_id>` — its TTL is job_timeout (24 h). Until
    it expires, the job is neither re-run nor re-enqueueable (same job id →
    DEDUP) and the idle gate reads it as BUSY: the two zombie indexing jobs
    from 21:50 blocked deploys for hours. There is ONE worker per instance
    (Redis is per-instance, in this compose project), so at worker start every
    in-progress marker is an orphan. Only INDEXING ids are cleared: a re-index
    is idempotent (delta / no-op), so ARQ simply re-runs it (retry_jobs) —
    queued, not dropped. Other job types are left to their own recovery paths.
    Never raises; returns the cleared job ids."""
    cleared: list[str] = []
    if redis is None:
        return cleared
    try:
        keys = [k async for k in redis.scan_iter(match=ORPHAN_INDEXING_PATTERN, count=200)]
        for k in keys:
            key = k.decode() if isinstance(k, (bytes, bytearray)) else str(k)
            await redis.delete(key)
            cleared.append(key[len("arq:in-progress:"):])
        if cleared:
            _slog.warning("orphan_indexing_cleared", count=len(cleared), job_ids=cleared,
                          note="left by a dead worker — ARQ will re-run them")
    except Exception as e:  # noqa: BLE001 — startup must never fail on this
        _slog.warning("orphan_indexing_cleanup_skipped", error=f"{type(e).__name__}: {str(e)[:120]}")
    return cleared
