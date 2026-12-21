"""job_queue/deadman.py — the worker self-restart deadman (2026-08-05) + the stall
stack dump (freezefix 2026-11-09, owner 20:05).

The dead-worker class (2026-07-12 + 2026-08-05, ~8h dead): the arq consumer's
asyncio loop wedges but the PROCESS stays alive, so Docker's
`restart: unless-stopped` (fires only on EXIT) never respawns it. Fix: an
INDEPENDENT OS thread that force-exits when OUR OWN heartbeat cron stops updating,
so Docker restarts the container. Env (default on),
threshold SQ_WORKER_DEADMAN_SEC (default 240 = 8 missed 30s beats).

deadman-stack-dump (default on; off = rollback via env or feature_flags row):
the 11-09 stalls were a GIL hog — no Python thread ran, not even the deadman, so
nothing said WHERE the worker was stuck. faulthandler.dump_traceback_later runs in
a C thread that needs no GIL: armed for SQ_DEADMAN_STACK_DUMP_S (default 200 s,
below the deadman threshold) and re-armed on every heartbeat, it prints every
thread's stack to the worker log (stderr) DURING a stall, and repeats while it
lasts. The deadman also dumps all stacks right before os._exit.
"""
from __future__ import annotations

import os
import sys
import time

from observability.logging import get_logger

_log = get_logger("squadcode.worker.deadman")
_OFF = {"0", "false", "no", "off"}

_LAST_HEARTBEAT_MONO: float = 0.0
_DEADMAN_STARTED = False
_DUMP = {"on": False, "after_s": 200, "checked": float("-inf"),   # -inf: monotonic() may be < 300 s after boot
         "hard": False, "hard_after_s": 270}


def hard_exit_enabled() -> bool:
    """deadman-hard-exit (default on; off = the Python-thread deadman only, as before). Audit 2026-11-22 12:38:
    the deadman logged "exit" (stale 482 s) but the worker did NOT exit (restarts=0) — CPU-bound threads
    (lifecycle_graph regex, TS contract extraction) held the GIL / the stderr lock, so the Python thread could not
    finish its exit. faulthandler's timer is a C thread that needs no GIL: armed with exit=True it dumps every
    thread's stack and _exit(1)s the process when the heartbeat has not re-armed it in time — Docker restarts the
    worker and the durable jobs are reclaimed."""
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("deadman.hard_flag_read_failed", error=type(e).__name__)
        return True
_RECHECK_S = 300.0


def _deadman_enabled() -> bool:
    return True


def _deadman_threshold_sec() -> int:
    try:
        return max(120, int(os.getenv("SQ_WORKER_DEADMAN_SEC", "240")))
    except (TypeError, ValueError):
        _log.warning("worker.deadman.threshold_invalid")
        return 240


def _deadman_should_exit(last_mono: float, now_mono: float, thr: int) -> bool:
    """True when the heartbeat is stale past the threshold (loop wedged). Pure."""
    return (now_mono - last_mono) > thr


def stack_dump_enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — a flag read never breaks the heartbeat
        _log.debug("deadman.flag_read_failed", error=type(e).__name__)
        return True


def stack_dump_after_s(thr: int) -> int:
    """SQ_DEADMAN_STACK_DUMP_S (default 200), kept between 30 s and thr - 10 s."""
    try:
        v = int(os.getenv("SQ_DEADMAN_STACK_DUMP_S", "200") or 200)
    except ValueError:
        _log.warning("deadman.stack_dump_s_invalid")
        v = 200
    return max(30, min(v, thr - 10))


def _rearm_dump() -> None:
    """(Re)start the GIL-free stall timer; cancel it when the flag is off."""
    import faulthandler  # noqa: PLC0415
    try:
        if _DUMP.get("hard"):      # GIL-free: dumps all stacks, then _exit(1), unless the next heartbeat re-arms it
            faulthandler.dump_traceback_later(_DUMP.get("hard_after_s", 270), repeat=False, file=sys.stderr, exit=True)
        elif _DUMP["on"]:
            faulthandler.dump_traceback_later(_DUMP["after_s"], repeat=True, file=sys.stderr)
        else:
            faulthandler.cancel_dump_traceback_later()
    except (OSError, ValueError, RuntimeError) as e:
        _log.warning("deadman.stack_dump_arm_failed", error=type(e).__name__)


def _arm_worker_deadman() -> None:
    """Start the heartbeat-staleness watchdog (idempotent) and the stall stack dump.
    A plain daemon thread keeps ticking when the asyncio loop is wedged, so it can
    `os._exit(1)` and let Docker respawn the container. Never raises."""
    global _DEADMAN_STARTED, _LAST_HEARTBEAT_MONO
    if _DEADMAN_STARTED:
        return
    import faulthandler  # noqa: PLC0415
    import threading  # noqa: PLC0415
    _DEADMAN_STARTED = True
    _LAST_HEARTBEAT_MONO = time.monotonic()  # startup grace begins now
    thr = _deadman_threshold_sec()

    def _watch() -> None:
        while True:
            time.sleep(30)
            try:
                _now = time.monotonic()
                gap = _now - _LAST_HEARTBEAT_MONO
                if _deadman_should_exit(_LAST_HEARTBEAT_MONO, _now, thr):
                    # raw fd writes only: a wedged thread may hold the logging / sys.stderr locks
                    # (2026-11-22 12:38 the deadman logged "exit" and the process never exited)
                    os.write(2, (f"[worker][deadman] heartbeat stale {gap:.0f}s > {thr}s — event loop wedged; "
                                 "stacks follow; force-exiting for restart\n").encode())
                    if _DUMP.get("on") or _DUMP.get("hard"):
                        faulthandler.dump_traceback(file=2, all_threads=True)
                    os._exit(1)
            except Exception as _dm_err:  # noqa: BLE001
                _log.warning("worker.deadman.check_error", error=str(_dm_err)[:200])

    threading.Thread(target=_watch, name="worker-deadman", daemon=True).start()
    _DUMP["after_s"] = stack_dump_after_s(thr)
    _DUMP["on"] = stack_dump_enabled()
    _DUMP["hard"] = hard_exit_enabled()
    _DUMP["hard_after_s"] = thr + 30
    _DUMP["checked"] = time.monotonic()
    _rearm_dump()
    _log.info("worker.deadman.armed", threshold_s=thr, stack_dump=_DUMP["on"],
              stack_dump_after_s=_DUMP["after_s"], hard_exit=_DUMP.get("hard"), hard_exit_after_s=_DUMP.get("hard_after_s"))
    sys.stderr.write(f"[worker][deadman] armed (threshold={thr}s, stack dump "
                     f"{'after ' + str(_DUMP['after_s']) + 's' if _DUMP['on'] else 'off'})\n")


def feed() -> None:
    """The heartbeat ran: the loop is live. Reset the deadman and the stall timer."""
    global _LAST_HEARTBEAT_MONO
    _LAST_HEARTBEAT_MONO = time.monotonic()
    if _DEADMAN_STARTED:
        _rearm_dump()


async def afeed() -> None:
    """feed() + re-read the rollback flag every 5 min (off the loop: it may hit the DB)."""
    feed()
    if not _DEADMAN_STARTED or time.monotonic() - _DUMP["checked"] < _RECHECK_S:
        return
    import asyncio  # noqa: PLC0415
    _DUMP["checked"] = time.monotonic()
    on = await asyncio.to_thread(stack_dump_enabled)
    hard = await asyncio.to_thread(hard_exit_enabled)
    if on != _DUMP["on"] or hard != bool(_DUMP.get("hard")):
        _DUMP["on"], _DUMP["hard"] = on, hard
        _log.info("worker.deadman.stack_dump_toggled", on=on, hard_exit=hard)
        _rearm_dump()
