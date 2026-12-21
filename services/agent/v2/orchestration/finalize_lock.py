"""v2/orchestration/finalize_lock.py — the finalize lock's staleness + the
retry after a bailed finalize.

Incident 2026-10-31 (es84 / spec_ed6a1fe18e404ba4): the worker was killed
mid-finalize (deadman, event loop wedged by a sync builder call); the resumed
job bailed on the lock its dead predecessor left (stale only after a hard-coded
15 min), "completed" with nothing done, and the step sat "executing" with
nothing scheduled. A live holder bumps finalize_started_at every 30s
(v2/heartbeat.py) and the deadman exits a loop wedged > 240s, so a lock
nobody bumped for 6 min is dead.
"""
from __future__ import annotations

import os
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)


def stale_s() -> int:
    """SQ_FINALIZE_LOCK_STALE_S (default 360, clamped 120..7200)."""
    try:
        return max(120, min(int(os.getenv("SQ_FINALIZE_LOCK_STALE_S", "360")), 7200))
    except ValueError as e:
        log.debug("finalize_lock_bad_stale_s", error=str(e)[:80])
        return 360


def retry_after_bail(session: dict, sid: str) -> Optional[str]:
    """The finalize lock is held: schedule ONE delayed durable spec.finalize for
    when the lock would turn stale, so a step whose finalizer died finishes
    without a watchdog or a person. A live holder keeps bumping the lock -> the
    retry bails again harmlessly (one per holder fingerprint: idempotency key).
    Never raises; returns the job id or None."""
    try:
        import db  # noqa: PLC0415
        from job_queue import durable as _dq  # noqa: PLC0415
        if _dq.mode_for((session or {}).get("tenant_id")) != "on":
            return None
        row = db.fetch_one(
            """
            SELECT data->>'finalize_in_progress' AS holder,
                   EXTRACT(EPOCH FROM (NOW() - (data->>'finalize_started_at')::timestamptz)) AS age_s
              FROM v2_sessions WHERE id = %s
            """,
            (sid,),
        ) or {}
        holder = str(row.get("holder") or "")
        if not holder:
            return None
        age = float(row.get("age_s") or 0.0)
        delay = max(30.0, stale_s() - age + 20.0)
        job = _dq.enqueue(
            "spec.finalize", {"sid": sid},
            idempotency_key=f"finalize_bail:{sid}:{holder}",
            tenant_id=(session or {}).get("tenant_id") or "",
            workspace_id=(session or {}).get("workspace_id") or "",
            project_id=(session or {}).get("project_id") or None,
            delay_s=delay,
        )
        log.info("finalize_retry_scheduled", sid=sid[:12], holder=holder[:24], age_s=int(age),
                 delay_s=int(delay), job=job.get("id"), dedup=bool(job.get("_dedup")))
        return job.get("id")
    except Exception as e:  # noqa: BLE001
        log.warning("finalize_retry_schedule_failed", sid=str(sid)[:12],
                    error=f"{type(e).__name__}: {str(e)[:160]}")
        return None
