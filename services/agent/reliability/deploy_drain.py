"""reliability/deploy_drain.py — no step STARTS between the deploy guard's «idle» and the restart (sq-final-msg-fix,
owner 2026-11-22).

Evidence (spec_6683ad14, Example): 090c75b6's Deploy workflow asked /api/ops/deploy_readiness ≈09:35-09:42 — nothing
ran, ok. The owner approved the request at 09:43:47; EB began the rollout 09:42:46 and sent SIGTERM to current-worker-1
at 09:44:18; the old worker kept working through its 120 s stop_grace_period and STARTED step 1 (Backend v1): pool
clone at 09:44:54, then the container died at 09:46:09 — between the clone and `git checkout -b`. Step 2 reused that
checkout on `main` and pushed to v1API main (see v2/base_branch_guard.py). The guard was right when it looked; the
window between its answer and the restart was open.

deploy-drain (env, default on; "off" = previous behaviour):
  * begin(): the readiness call that lets a deploy go (?reserve=1, only when nothing runs) marks the platform
    draining (system_locks row 'deploy:draining', TTL SQ_DEPLOY_DRAIN_TTL_S = 1200 s);
  * wait_if_draining(): a project step about to plan / clone / execute waits while the mark is fresh — a step is
    either running before the guard looked (→ the guard is busy) or starts on the NEW version, never in between;
  * end(): the new version's worker / API clears the mark on start.
Never raises; any DB error = not draining (work never blocks on the plumbing).
"""
from __future__ import annotations

import asyncio
import os
import time

from observability.logging import get_logger

log = get_logger("squadcode.deploy_drain")

NAME = "deploy:draining"
_OFF = ("0", "off", "false", "no")


def enabled() -> bool:
    return True


def ttl_s() -> int:
    try:
        return max(60, int(os.getenv("SQ_DEPLOY_DRAIN_TTL_S", "1200") or 1200))
    except ValueError as e:
        log.warning("deploy_drain.bad_ttl", error=str(e)[:80])
        return 1200


def _cursor():
    import db  # noqa: PLC0415 — late: tests monkeypatch db
    return db.get_cursor()


def begin(sha: str = "") -> bool:
    try:
        with _cursor() as cur:
            cur.execute("INSERT INTO system_locks (name, holder, acquired_at, renewed_at) "
                        "VALUES (%s, %s, NOW(), NOW()) ON CONFLICT (name) DO UPDATE "
                        "SET holder = EXCLUDED.holder, acquired_at = NOW(), renewed_at = NOW()",
                        (NAME, (sha or "deploy")[:64]))
        log.info("deploy_drain.begin", sha=(sha or "")[:12], ttl_s=ttl_s())
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("deploy_drain.begin_failed", error=type(e).__name__)
        return False


def active() -> bool:
    try:
        with _cursor() as cur:
            cur.execute("SELECT 1 FROM system_locks WHERE name = %s "
                        "AND renewed_at > NOW() - make_interval(secs => %s)", (NAME, ttl_s()))
            return cur.fetchone() is not None
    except Exception as e:  # noqa: BLE001
        log.debug("deploy_drain.read_failed", error=type(e).__name__)
        return False


def end(where: str = "") -> None:
    try:
        with _cursor() as cur:
            cur.execute("DELETE FROM system_locks WHERE name = %s", (NAME,))
        log.info("deploy_drain.end", where=where)
    except Exception as e:  # noqa: BLE001
        log.debug("deploy_drain.end_failed", error=type(e).__name__)


async def wait_if_draining(what: str = "", *, poll_s: float = 15.0, check=None, sleep=None) -> float:
    """A step about to start waits while a deploy drains. → seconds waited. Never raises."""
    check, sleep = check or active, sleep or asyncio.sleep
    t0, told = time.monotonic(), False
    try:
        while await asyncio.to_thread(check):
            if not told:
                log.info("deploy_drain.step_waits", what=what[:80])
                told = True
            if time.monotonic() - t0 > ttl_s():
                break
            await sleep(poll_s)
    except Exception as e:  # noqa: BLE001
        log.debug("deploy_drain.wait_failed", error=type(e).__name__)
    return time.monotonic() - t0


async def drained(step, **kw):
    """Run a project step (spec_pipeline_v2) once no deploy is draining."""
    await wait_if_draining(f"{(kw.get('project') or {}).get('name') or ''}:{(kw.get('milestone') or {}).get('id', '')}")
    return await step(**kw)


async def restart_hygiene() -> None:
    """New worker: clear the drain mark and make sure no pool checkout an interrupted step left on a base branch is
    reused (v2/base_branch_guard.sweep_pool_checkouts). Never raises."""
    try:
        from v2 import base_branch_guard  # noqa: PLC0415
        await asyncio.to_thread(end, "worker_start")
        res = await asyncio.to_thread(base_branch_guard.sweep_pool_checkouts)
        log.info("deploy_drain.restart_hygiene", **res)
    except Exception as e:  # noqa: BLE001
        log.warning("deploy_drain.restart_hygiene_failed", error=type(e).__name__)


__all__ = ["NAME", "active", "begin", "drained", "enabled", "end", "restart_hygiene", "ttl_s", "wait_if_draining"]
