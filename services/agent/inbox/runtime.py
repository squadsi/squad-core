"""inbox/runtime.py — boot replay + the periodic inbox loop (agent lifespan).

boot()  (main.py lifespan, every uvicorn worker; never raises):
  * Telegram v2 boot (setWebhook, commands) + its telegram_updates replay
    — what lifespan ran before;
  * loads the Slack handlers, then loops forever:
      every INBOX_LOOP_S (30 s)  Slack spool drain (api/slack_spool: requests
                                 nginx kept while the agent was down) +
                                 replay_once()  — single replayer at a time
                                 across workers (Redis NX lock; atomic row
                                 claims keep it exactly-once even without it)
                                 + Telegram replay_pending() every 2nd pass
      every 5 min                backlog / failure metrics + ops alert
      every hour                 retention prune (INBOX_RETENTION_DAYS, 7)
"""
from __future__ import annotations

import asyncio
import os
import time

from observability.logging import get_logger

from . import core

log = get_logger("inbox.runtime")

_LOCK_KEY = "sq:inbox:replay_lock"
_ALERT_KEY = "sq:inbox:alert"
_mem_alert_at = 0.0
_client = None
_retry_at = 0.0


def _redis():
    """Shared client, or None while Redis is down (re-probed every 60 s)."""
    global _client, _retry_at
    if _client is not None:
        return _client
    if time.time() < _retry_at:
        return None
    try:
        import redis  # noqa: PLC0415
        c = redis.from_url(os.getenv("REDIS_URL", "redis://redis:6379/0"),
                           socket_connect_timeout=0.5, socket_timeout=0.5)
        c.ping()
        _client = c
        return c
    except Exception as e:  # noqa: BLE001
        log.warning("inbox.redis_unavailable", error=type(e).__name__)
        _retry_at = time.time() + 60
        return None


def _try_lock(key: str, ttl: int) -> bool:
    """True = we may proceed (lock taken, or Redis down → fail-open)."""
    r = _redis()
    if r is None:
        return True
    try:
        return bool(r.set(key, str(os.getpid()), nx=True, ex=ttl))
    except Exception as e:  # noqa: BLE001
        global _client, _retry_at
        log.warning("inbox.lock_failed", error=type(e).__name__)
        _client, _retry_at = None, time.time() + 60
        return True


def _alert_allowed(ttl: int = 1800) -> bool:
    global _mem_alert_at
    if time.time() - _mem_alert_at < ttl:
        return False
    if not _try_lock(_ALERT_KEY, ttl):
        return False
    _mem_alert_at = time.time()
    return True


def _threshold(name: str, default: int) -> int:
    try:
        return max(int(os.getenv(name, str(default))), 1)
    except ValueError:
        log.warning("inbox.bad_env_int", name=name)
        return default


async def check_backlog() -> dict:
    """Metrics + alert. Backlog = unfinished rows older than 2 min (a healthy
    system finishes / hands off in seconds); failed = last hour."""
    try:
        stats = await asyncio.to_thread(core.STORE.stats, 120, 3600)
    except Exception as e:  # noqa: BLE001
        log.warning("inbox.stats_failed", error=str(e)[:160])
        return {}
    for prov, v in stats.items():
        core.set_backlog(prov, v.get("backlog", 0))
    backlog = sum(v["backlog"] for v in stats.values())
    failed = sum(v["failed"] for v in stats.values())
    if backlog >= _threshold("INBOX_ALERT_BACKLOG", 5) or failed >= _threshold("INBOX_ALERT_FAILED", 3):
        log.warning("inbox.backlog_alert", backlog=backlog, failed_1h=failed, stats=stats)
        if _alert_allowed():
            try:
                from ops_notify import notify_inbox_backlog  # noqa: PLC0415
                await notify_inbox_backlog(backlog, failed, stats)
            except Exception as e:  # noqa: BLE001
                log.warning("inbox.alert_send_failed", error=str(e)[:160])
    return stats






def load_handlers() -> None:
    """Import the modules that register replay handlers (chat add-ons register
    theirs when their adapter loads)."""
    return None


async def loop_forever(first_delay: float = 15.0) -> None:
    interval = _threshold("INBOX_LOOP_S", 30)
    await asyncio.sleep(first_delay)
    n = 0
    while True:
        try:
            if _try_lock(_LOCK_KEY, max(interval - 2, 5)):
                if core.enabled():
                    await core.replay_once()
            if n % max(300 // interval, 1) == 0:
                await check_backlog()
            if n % max(3600 // interval, 1) == 0 and _try_lock("sq:inbox:prune", 3000):
                pruned = await asyncio.to_thread(
                    core.STORE.prune, _threshold("INBOX_RETENTION_DAYS", 7))
                if pruned:
                    log.info("inbox.pruned", n=pruned)
        except Exception as e:  # noqa: BLE001 — the loop must never die
            log.warning("inbox.loop_iteration_failed", error=f"{type(e).__name__}: {str(e)[:200]}")
        n += 1
        await asyncio.sleep(interval)


async def boot() -> None:
    """Lifespan entry. Never raises."""
    load_handlers()
    await loop_forever()
