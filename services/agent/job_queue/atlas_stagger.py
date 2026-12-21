"""job_queue/atlas_stagger.py — the 03:30 atlas refresh no longer fires every stale
project at once (freezefix 2026-11-09, owner 20:05).

refresh_stale_atlas_projects enqueued all stale projects (18 on 11-09) in one go;
ARQ_MAX_JOBS=5 ran five re-indexes side by side, Example Studyportal among them:
the 03:34 deadman restart, then the 04:00:57 memory-cgroup OOM kill (4.7 GB anon
vs 4.5 GiB) during the re-run storm.

atlas-refresh-stagger on (default) | off = old behaviour (enqueue everything).
On: the cron writes the stale projects SMALLEST FIRST (index_meta file_count; the
big repos last) to a Redis list, and the pump (atlas_refresh_pump cron, every
minute, plus right after planning) keeps at most SQ_ATLAS_REFRESH_CONCURRENCY
(default 2) of those re-index jobs queued/running. A lane frees itself when its
arq job is no longer queued/in progress (done, failed, or lost to a restart), so
a crashed lane never blocks the rest. Webhook / manual re-indexes are not
throttled here.
"""
from __future__ import annotations

import os
from typing import Any, Awaitable, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.atlas_stagger")

_OFF = {"0", "false", "no", "off"}
QUEUE_KEY = "squadcode:atlas_refresh:queue"
ACTIVE_KEY = "squadcode:atlas_refresh:active"
_TTL_S = 6 * 3600
_LIVE = {"queued", "deferred", "in_progress"}


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — a flag read never breaks the cron
        _log.debug("atlas_stagger.flag_read_failed", error=type(e).__name__)
        return True


def concurrency() -> int:
    try:
        return max(1, int(os.getenv("SQ_ATLAS_REFRESH_CONCURRENCY", "2") or 2))
    except ValueError:
        _log.warning("atlas_stagger.concurrency_invalid")
        return 2


def order(stale_rows: list) -> list:
    """Project ids smallest first (file count), oldest first among equals. Pure."""
    def _k(ix_row):
        ix, row = ix_row
        try:
            files = int(row.get("files") or 0)
        except (TypeError, ValueError) as e:
            _log.debug("atlas_stagger.files_invalid", error=type(e).__name__)
            files = 0
        return (files, ix)
    return [row["project_id"] for _, row in sorted(enumerate(stale_rows), key=_k)]


def _s(v: Any) -> str:
    return v.decode() if isinstance(v, (bytes, bytearray)) else str(v)


async def _status(redis, job_id: str) -> str:
    try:
        from arq.jobs import Job  # noqa: PLC0415
        st = await Job(job_id, redis).status()
        return getattr(st, "value", str(st))
    except Exception as e:  # noqa: BLE001 — unknown status frees the lane (never wedge)
        _log.warning("atlas_stagger.status_failed", error=type(e).__name__)
        return "not_found"


async def _default_enqueue(pid: str, proj: dict) -> Optional[str]:
    from job_queue import bg_guard  # noqa: PLC0415 — breaker / tenant budget (loopfix 2026-11-10)
    if not bg_guard.background_index_allowed(pid, proj.get("tenant_id") or "")[0]:
        return None
    from job_queue.enqueue import enqueue_indexing  # noqa: PLC0415
    admins = list(proj.get("admins") or []) or ["atlas-cron"]
    job = await enqueue_indexing(pid, proj, admins, force_full=False)
    return getattr(job, "job_id", None) if job else None


async def pump(redis, *, projects: Optional[dict] = None,
               enqueue: Optional[Callable[[str, dict], Awaitable[Optional[str]]]] = None,
               status: Optional[Callable[[Any, str], Awaitable[str]]] = None) -> dict:
    """Free finished lanes, then start queued projects until the lanes are full."""
    status = status or _status
    enqueue = enqueue or _default_enqueue
    active = [_s(j) for j in (await redis.smembers(ACTIVE_KEY) or [])]
    live = []
    for jid in active:
        if await status(redis, jid) in _LIVE:
            live.append(jid)
        else:
            await redis.srem(ACTIVE_KEY, jid)
    started, cap = [], concurrency()
    while len(live) < cap:
        raw = await redis.lpop(QUEUE_KEY)
        if raw is None:
            break
        pid = _s(raw)
        if projects is None:
            from identity.resolver import load_json  # noqa: PLC0415
            projects = load_json("projects") or {}
        proj = projects.get(pid)
        if not proj:
            continue                      # project deleted since planning
        try:
            jid = await enqueue(pid, proj)
        except Exception as e:  # noqa: BLE001 — one bad project never stops the pump
            _log.warning("atlas_stagger.enqueue_failed", project=pid[:14], error=str(e)[:160])
            continue
        if not jid:
            continue                      # already queued elsewhere (dedup) — no lane taken
        await redis.sadd(ACTIVE_KEY, jid)
        await redis.expire(ACTIVE_KEY, _TTL_S)
        live.append(jid)
        started.append(pid[:14])
    left = await redis.llen(QUEUE_KEY)
    if started or active:
        _log.info("atlas_stagger.pump", started=started, running=len(live), queued=int(left or 0))
    return {"started": len(started), "running": len(live), "queued": int(left or 0)}


async def plan(redis, stale_rows: list, projects: dict, **kw) -> dict:
    """Replace tonight's queue with the stale projects (small first) and pump."""
    ids = [p for p in order(stale_rows) if p in projects]
    await redis.delete(QUEUE_KEY)
    if ids:
        await redis.rpush(QUEUE_KEY, *ids)
        await redis.expire(QUEUE_KEY, _TTL_S)
    _log.info("atlas_stagger.plan", projects=len(ids), lanes=concurrency())
    res = await pump(redis, projects=projects, **kw)
    return {"checked": len(stale_rows), "planned": len(ids), "enqueued": res["started"]}


async def atlas_refresh_pump(ctx):
    """Cron (every minute): keep the staggered 03:30 refresh moving. Cheap no-op
    when nothing is queued. Leader-locked."""
    redis = (ctx or {}).get("redis")
    if redis is None or not await redis.llen(QUEUE_KEY) and not await redis.scard(ACTIVE_KEY):
        return {"skipped": "idle"}
    from job_queue.cron_lock import try_acquire_cron_lock  # noqa: PLC0415
    if not try_acquire_cron_lock("atlas_refresh_pump", ttl_seconds=50):
        return {"skipped": "leader_lock"}
    try:
        return await pump(redis)
    except Exception as e:  # noqa: BLE001 — a cron never raises
        _log.warning("atlas_stagger.pump_failed", error=str(e)[:200])
        return {"error": str(e)[:200]}
