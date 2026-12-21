"""Web-side watchdog for a WEDGED arq consumer (R1 — 2026-07-16 incident).

Why this exists — the gap the alive-key heartbeat does NOT close:
  `_worker_alive` (enqueue.py) only guards NEW enqueues: if the consumer looks
  dead, the caller runs inline. It does NOTHING for jobs ALREADY in the queue,
  nor for jobs the worker enqueues INTERNALLY (e.g. `spec_repair`) right before
  it wedges. Those sit unconsumed, silently, until the 24h zombie sweep. On
  2026-07-16 a `run_indexing` + `spec_repair` sat unconsumed for 30+ min and the
  customer got only hourglass fillers — no alert, total blindness.

Why it runs in the WEB process (not an arq cron):
  a cron scheduled ON the arq worker cannot detect the worker's OWN wedge — it
  wedges with it. This runs in the always-alive web/edge process and reads the
  SHARED redis queue, so it sees the wedge from outside.

What it does (v1 = detect + ALERT; auto-recover is flag-gated, default OFF):
  every INTERVAL it reads the queue; if the OLDEST job has waited longer than
  the wedge threshold across 2 consecutive checks, the consumer is not draining
  → emit a loud structured ERROR (`consumer_wedge_detected`, CloudWatch-
  alarmable). If `consumer_watchdog_autorecover` is ON *and* the worker shares
  this process's supervisor, also SIGHUP PID 1 to reload it (with a cooldown so
  it can't restart-loop). Never raises into the event loop.
"""
from __future__ import annotations

import asyncio
import os
import time

from observability.logging import get_logger

_log = get_logger("squadcode.consumer_watchdog")


def _int_env(name: str, default: int, floor: int) -> int:
    try:
        return max(floor, int(os.getenv(name, str(default)) or default))
    except Exception:
        return default


def _interval_sec() -> int:
    return _int_env("SQ_CONSUMER_WATCHDOG_INTERVAL_SEC", 60, 15)


def _wedge_sec() -> int:
    # a healthy consumer picks jobs up in seconds (concurrently up to max_jobs);
    # a job still queued after 5 min means the consumer is not draining.
    return _int_env("SQ_CONSUMER_WEDGE_SEC", 300, 60)


def _recover_cooldown_sec() -> int:
    return _int_env("SQ_CONSUMER_RECOVER_COOLDOWN_SEC", 300, 60)


def _autorecover_on() -> bool:
    """Auto-SIGHUP the worker on a confirmed wedge. Default OFF — detect+alert
    first, trust the signal, then enable self-heal. Also requires
    SQ_WATCHDOG_SAME_SUPERVISOR=true so we never SIGHUP the wrong PID 1 when the
    worker runs in a SEPARATE container from the web process."""
    if (os.getenv("SQ_WATCHDOG_SAME_SUPERVISOR", "") or "").strip().lower() not in {"1", "true", "yes"}:
        return False
    try:
        from flags import is_on
        return is_on("consumer_watchdog_autorecover", default=False)
    except Exception:
        return False


async def _oldest_queued(pool) -> tuple[float, int, str]:
    """(age_sec_of_oldest_queued_job, queue_depth, oldest_function).
    (0, 0, "") when the queue is empty. Never raises to the caller."""
    jobs = await pool.queued_jobs()
    if not jobs:
        return 0.0, 0, ""
    now = time.time()
    best_age = 0.0
    best_fn = ""
    for j in jobs:
        et = getattr(j, "enqueue_time", None)
        ts = et.timestamp() if hasattr(et, "timestamp") else None
        if ts is None:
            continue
        age = now - ts
        if age > best_age:
            best_age, best_fn = age, getattr(j, "function", "") or ""
    return best_age, len(jobs), best_fn


def _sighup_pid1() -> str:
    import signal
    try:
        os.kill(1, signal.SIGHUP)
        return "SIGHUP→PID1"
    except Exception as exc:  # noqa: BLE001
        return f"recover_failed:{type(exc).__name__}"


def _is_wedge(age: float, depth: int, thr: int, alive: bool) -> bool:
    """A REAL wedge = the queue is stuck AND the consumer is not progressing:
    either its loop stopped heartbeating (frozen), OR a job is stuck past 3×
    threshold (even a busy-but-healthy consumer can't explain that — one
    spec_gen is itself capped). A job merely queued BEHIND a legit long-running
    job (alive, age < 3×thr) is BACKLOG, not a wedge (2026-07-16 false positive:
    a run_spec_gen queued 373s behind a healthy 751s spec_gen)."""
    return depth > 0 and age >= thr and (not alive or age >= 3 * thr)


async def _consumer_alive(pool) -> bool:
    """True when the arq consumer's event loop is heartbeating (worker_heartbeat
    cron refreshed WORKER_ALIVE_KEY within TTL). A consumer BUSY on a legit long
    job (e.g. a 12-min spec_gen) still heartbeats — its loop is free between LLM
    awaits — so this stays True and we do NOT cry wedge on mere backlog. A truly
    frozen/dead consumer stops heartbeating → False. Reuses the enqueue-side
    liveness check. On any doubt returns True (fail-safe: never auto-recover a
    consumer that might be alive). Never raises."""
    try:
        from job_queue.enqueue import _worker_alive
        return await _worker_alive(pool)
    except Exception:
        return True


async def run_consumer_watchdog() -> None:
    """Periodic web-side wedge detector. Detect+alert always; auto-recover is
    flag-gated with a cooldown. Runs forever; never raises out."""
    from job_queue.enqueue import _get_pool

    consecutive = 0
    wedged = False            # currently in a wedge episode (de-dupes alerts)
    last_alert = 0.0
    last_recover = 0.0

    _log.info("consumer_watchdog started (interval=%ss wedge=%ss)",
              _interval_sec(), _wedge_sec())

    while True:
        try:
            await asyncio.sleep(_interval_sec())
            pool = await _get_pool()
            if not pool:
                continue

            age, depth, fn = await _oldest_queued(pool)
            thr = _wedge_sec()
            alive = await _consumer_alive(pool)

            # A REAL wedge = the queue is stuck AND the consumer is not making
            # progress: either its loop stopped heartbeating (frozen/dead), OR a
            # job has been stuck so long (3× threshold) that even a busy-but-
            # healthy consumer can't explain it (one spec_gen is itself capped).
            # A job merely queued BEHIND a legit long-running job (alive, age <
            # 3×thr) is BACKLOG, not a wedge — do not cry wolf. 2026-07-16: this
            # exact false positive (a run_spec_gen queued 373s behind a healthy
            # 751s spec_gen) is why alert-only shipped first — an auto-restart
            # here would have KILLED the customer's running spec_gen.
            if _is_wedge(age, depth, thr, alive):
                consecutive += 1
                # 2 consecutive detections ⇒ real wedge (not a transient blip
                # where a job was just enqueued and not yet claimed).
                if consecutive >= 2:
                    now = time.time()
                    # (re-)alert on entry and at most every 5 min while wedged
                    if not wedged or (now - last_alert) >= 300:
                        action = "alert_only"
                        if _autorecover_on() and (now - last_recover) >= _recover_cooldown_sec():
                            action = _sighup_pid1()
                            last_recover = now
                        _log.error(
                            "consumer_wedge_detected",
                            oldest_age_sec=round(age),
                            queue_depth=depth,
                            oldest_function=fn,
                            threshold_sec=thr,
                            consumer_alive=alive,
                            kind=("frozen" if not alive else "not_draining"),
                            autorecover=_autorecover_on(),
                            action=action,
                        )
                        last_alert = now
                    wedged = True
            else:
                if wedged:
                    _log.info("consumer_wedge_cleared (queue draining, depth=%s)", depth)
                consecutive = 0
                wedged = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _log.warning("consumer_watchdog iteration failed: %s: %s",
                         type(exc).__name__, str(exc)[:160])
