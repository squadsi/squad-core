"""Web-side watchdog for a WEDGED arq consumer (R1 — 2026-07-16 incident).

Why this exists — the gap the alive-key heartbeat does NOT close:
  _worker_alive (enqueue.py) only guards NEW enqueues: if the consumer looks
  dead, the caller runs inline. It does NOTHING for jobs ALREADY in the queue,
  nor for jobs the worker enqueues INTERNALLY (e.g. spec_repair) right before
  it wedges. Those sit unconsumed, silently, until the 24h zombie sweep. On
  2026-07-16 a run_indexing + spec_repair sat unconsumed for 30+ min and the
  customer got only hourglass fillers — no alert, total blindness.

Why it runs in the WEB process (not an arq cron):
  a cron scheduled ON the arq worker cannot detect the worker's OWN wedge — it
  wedges with it. This runs in the always-alive web/edge process and reads the
  SHARED redis queue, so it sees the wedge from outside.

2026-12-22 (live pytest #14853 trial) — the false "not_draining" alarm:
  arq keeps a job in the queue zset WHILE it runs (it leaves only when it
  finishes), and pool.queued_jobs() returns that zset. So the watchdog read the
  RUNNING 46-min first index of pytest (and the running spec_gen next to it) as
  "queued, not draining" and alerted consumer_wedge_detected every 5 min for
  40 min on a healthy worker. Root cause of the long job itself: the atlas pass
  wrote ~2700 LLM symbol summaries one after another inside run_indexing (fixed
  in atlas/extractors: a bounded parallel pool). Now:

  * a job counts as WAITING only when it is runnable and unclaimed: jobs with an
    arq in-progress key are RUNNING (counted separately), jobs scored in the
    future are DEFERRED (Retry / _defer_by) and not late; the age runs from when
    the job became runnable, not from its first enqueue;
  * the episode kind: frozen (heartbeat stopped), saturated (alive, every
    max_jobs slot busy — backlog, alert only: a restart would kill the running
    work) or not_draining (alive, free slots, a runnable job unclaimed);
  * auto-recover is ON by default for frozen / not_draining
    (SQ_CONSUMER_WATCHDOG_AUTORECOVER=off or the consumer_watchdog_autorecover
    flag off = alert only): when the worker shares this process's supervisor
    (SQ_WATCHDOG_SAME_SUPERVISOR=true) PID 1 gets SIGHUP; otherwise a restart
    request goes through redis and the worker's heartbeat cron answers it with a
    graceful SIGTERM — arq retries the cancelled jobs (retry_jobs) and Docker's
    restart policy brings the consumer back (= a safe re-dispatch). A cooldown
    keeps it from restart-looping. Never raises into the event loop.
"""
from __future__ import annotations

import asyncio
import os
import time

from observability.logging import get_logger

_log = get_logger("squadcode.consumer_watchdog")

RESTART_REQUEST_KEY = "squadcode:worker:restart_request"
_IN_PROGRESS_PREFIX = "arq:in-progress:"   # arq.constants.in_progress_key_prefix
_OFF = {"0", "false", "no", "off", "disabled"}


def _int_env(name: str, default: int, floor: int) -> int:
    try:
        return max(floor, int(os.getenv(name, str(default)) or default))
    except Exception:
        return default


def _interval_sec() -> int:
    return _int_env("SQ_CONSUMER_WATCHDOG_INTERVAL_SEC", 60, 15)


def _wedge_sec() -> int:
    # a healthy consumer picks jobs up in seconds (concurrently up to max_jobs);
    # a runnable job still unclaimed after 5 min means the consumer is not draining.
    return _int_env("SQ_CONSUMER_WEDGE_SEC", 300, 60)


def _recover_cooldown_sec() -> int:
    return _int_env("SQ_CONSUMER_RECOVER_COOLDOWN_SEC", 300, 60)


def _max_jobs() -> int:
    return _int_env("ARQ_MAX_JOBS", 5, 1)


def _same_supervisor() -> bool:
    return (os.getenv("SQ_WATCHDOG_SAME_SUPERVISOR", "") or "").strip().lower() in {"1", "true", "yes"}


def _autorecover_on(kind: str = "not_draining") -> bool:
    """Auto-recover a confirmed wedge. Default ON for frozen / not_draining
    (2026-12-22); never for 'saturated' (every slot busy on real work — a restart
    would kill it). Off: SQ_CONSUMER_WATCHDOG_AUTORECOVER=off or the
    consumer_watchdog_autorecover flag off."""
    if kind == "saturated":
        return False
    if (os.getenv("SQ_CONSUMER_WATCHDOG_AUTORECOVER", "on") or "on").strip().lower() in _OFF:
        return False
    try:
        from flags import is_on
        return bool(is_on("consumer_watchdog_autorecover", default=True))
    except Exception as e:  # noqa: BLE001
        _log.debug("consumer_watchdog.flag_read_failed", error=type(e).__name__)
        return True


async def _in_progress(pool, job_id) -> bool:
    """The job has an arq in-progress key = a worker is running it."""
    if not job_id or not hasattr(pool, "exists"):
        return False
    try:
        return bool(await pool.exists(_IN_PROGRESS_PREFIX + str(job_id)))
    except Exception as e:  # noqa: BLE001
        _log.debug("consumer_watchdog.in_progress_check_failed", error=type(e).__name__)
        return False


async def _queue_snapshot(pool) -> dict:
    """{age, depth, fn, running, deferred}: age/fn of the oldest RUNNABLE UNCLAIMED
    job, depth = how many are waiting, running = claimed (in-progress) jobs,
    deferred = scored in the future. Never raises to the caller."""
    snap = {"age": 0.0, "depth": 0, "fn": "", "running": 0, "deferred": 0}
    jobs = await pool.queued_jobs()
    if not jobs:
        return snap
    now = time.time()
    flags = await asyncio.gather(*[_in_progress(pool, getattr(j, "job_id", None)) for j in jobs])
    for j, running in zip(jobs, flags):
        if running:
            snap["running"] += 1
            continue
        score = getattr(j, "score", None)
        runnable_at = (score / 1000.0) if isinstance(score, (int, float)) and score else None
        if runnable_at is not None and runnable_at > now + 1:
            snap["deferred"] += 1
            continue
        snap["depth"] += 1
        et = getattr(j, "enqueue_time", None)
        ts = et.timestamp() if hasattr(et, "timestamp") else None
        if ts is None:
            continue
        age = now - max(ts, runnable_at or 0.0)
        if age > snap["age"]:
            snap["age"], snap["fn"] = age, getattr(j, "function", "") or ""
    return snap


async def _oldest_queued(pool) -> tuple[float, int, str]:
    """(age_sec_of_oldest_waiting_job, waiting_depth, oldest_function); running and
    deferred jobs are not waiting. (0, 0, "") when nothing waits."""
    s = await _queue_snapshot(pool)
    return s["age"], s["depth"], s["fn"]


def _sighup_pid1() -> str:
    import signal
    try:
        os.kill(1, signal.SIGHUP)
        return "SIGHUP→PID1"
    except Exception as exc:  # noqa: BLE001
        return f"recover_failed:{type(exc).__name__}"


async def _request_worker_restart(pool) -> str:
    """The worker runs in its own container: ask it (via redis) to restart itself."""
    try:
        await pool.set(RESTART_REQUEST_KEY, str(int(time.time())), ex=_recover_cooldown_sec() * 2)
        return "restart_requested"
    except Exception as exc:  # noqa: BLE001
        return f"recover_failed:{type(exc).__name__}"


async def _recover(pool) -> str:
    return _sighup_pid1() if _same_supervisor() else await _request_worker_restart(pool)


async def consume_restart_request(redis) -> bool:
    """Worker side (worker_heartbeat cron): answer a watchdog restart request with a
    graceful SIGTERM — arq cancels + retries the running jobs and Docker restarts the
    container. Returns True when a restart was triggered. Never raises."""
    try:
        if redis is None:
            return False
        val = await redis.get(RESTART_REQUEST_KEY)
        if not val:
            return False
        await redis.delete(RESTART_REQUEST_KEY)
        _log.error("worker_restart_requested_by_watchdog", requested_at=str(val)[:20])
        import signal  # noqa: PLC0415
        os.kill(os.getpid(), signal.SIGTERM)
        return True
    except Exception as exc:  # noqa: BLE001
        _log.warning("worker_restart_request_failed", error=f"{type(exc).__name__}: {str(exc)[:120]}")
        return False


def _kind(alive: bool, running: int) -> str:
    if not alive:
        return "frozen"
    return "saturated" if running >= _max_jobs() else "not_draining"


def _is_wedge(age: float, depth: int, thr: int, alive: bool) -> bool:
    """A REAL wedge = a runnable job waits AND the consumer is not progressing:
    either its loop stopped heartbeating (frozen), OR the job waited past 3×
    threshold (even a busy-but-healthy consumer can't explain that). A job merely
    queued BEHIND a legit long-running job (alive, age < 3×thr) is BACKLOG, not a
    wedge (2026-07-16 false positive: a run_spec_gen queued 373s behind a healthy
    751s spec_gen). Running jobs never count (see _queue_snapshot)."""
    return depth > 0 and age >= thr and (not alive or age >= 3 * thr)


async def _consumer_alive(pool) -> bool:
    """True when the arq consumer's event loop is heartbeating (worker_heartbeat
    cron refreshed WORKER_ALIVE_KEY within TTL). On any doubt returns True
    (fail-safe: never auto-recover a consumer that might be alive). Never raises."""
    try:
        from job_queue.enqueue import _worker_alive
        return await _worker_alive(pool)
    except Exception:
        return True


async def check_once(pool, state: dict) -> str:
    """One watchdog tick on the shared queue; state carries the episode across ticks
    ({consecutive, wedged, last_alert, last_recover}). Returns the action taken
    ('' = healthy, 'alert_only', 'SIGHUP→PID1', 'restart_requested', …)."""
    s = await _queue_snapshot(pool)
    thr = _wedge_sec()
    alive = await _consumer_alive(pool)
    if not _is_wedge(s["age"], s["depth"], thr, alive):
        if state.get("wedged"):
            _log.info("consumer_wedge_cleared (queue draining, depth=%s)", s["depth"])
        state.update(consecutive=0, wedged=False)
        return ""
    state["consecutive"] = state.get("consecutive", 0) + 1
    # 2 consecutive detections ⇒ real wedge (not a transient blip where a job was
    # just enqueued and not yet claimed).
    if state["consecutive"] < 2:
        return ""
    now = time.time()
    action = ""
    # (re-)alert on entry and at most every 5 min while wedged
    if not state.get("wedged") or (now - state.get("last_alert", 0.0)) >= 300:
        kind = _kind(alive, s["running"])
        auto = _autorecover_on(kind)
        action = "alert_only"
        if auto and (now - state.get("last_recover", 0.0)) >= _recover_cooldown_sec():
            action = await _recover(pool)
            state["last_recover"] = now
        _log.error(
            "consumer_wedge_detected",
            oldest_age_sec=round(s["age"]), queue_depth=s["depth"], oldest_function=s["fn"],
            running=s["running"], deferred=s["deferred"], max_jobs=_max_jobs(),
            threshold_sec=thr, consumer_alive=alive, kind=kind, autorecover=auto, action=action,
        )
        state["last_alert"] = now
    state["wedged"] = True
    return action


async def run_consumer_watchdog() -> None:
    """Periodic web-side wedge detector. Detect+alert always; auto-recover (default
    on, not for a saturated consumer) with a cooldown. Runs forever; never raises out."""
    from job_queue.enqueue import _get_pool

    state: dict = {"consecutive": 0, "wedged": False, "last_alert": 0.0, "last_recover": 0.0}
    _log.info("consumer_watchdog started (interval=%ss wedge=%ss)", _interval_sec(), _wedge_sec())
    while True:
        try:
            await asyncio.sleep(_interval_sec())
            pool = await _get_pool()
            if not pool:
                continue
            await check_once(pool, state)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _log.warning("consumer_watchdog iteration failed: %s: %s",
                         type(exc).__name__, str(exc)[:160])
