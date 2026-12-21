"""initiatives/capacity_valve.py — automatic 2 → 1 drop of parallel project steps.

2026-11-01 (Alex-approved 13:26 UTC): SQ_PROJECTS_MAX_PARALLEL=2 — two project
steps may run at once (2026-11-10: 4, also on the same repo — v2/same_repo.py). The
8 GB host thrashed with two parallel steps on 10-29, so this valve drops the
tick's capacity back to 1 when:

  * host MemAvailable (/proc/meminfo — containers see the host's) is below
    SQ_PROJECTS_VALVE_MIN_MEM_MB (default 1229 MB = 1.2 GB), or
  * the builder container's cgroup reported NEW memory.events (max / oom /
    oom_kill counters rose since the last tick — read from builder /healthz).

Once tripped it stays at 1 for SQ_PROJECTS_VALVE_HOLD_S (default 1800 s) so it
does not flap, logs `project_parallel_valve` and raises ONE Ops Attention item
(log_incidents, fingerprint projects_parallel_valve; re-trips bump its count).
Running steps are never stopped — the valve only stops a SECOND step starting.
Unreadable signals fail open (no drop).

2026-11-10 same-repo parallel (v2/same_repo.py, Alex 13:11): the configured cap
is now 4 (ceiling 8), so between "trip → 1" and "configured" the valve is
GRADUATED: when the caller passes in_flight, the cap is
in_flight + floor((MemAvailable − SQ_PROJECTS_VALVE_MIN_MEM_MB) /
SQ_PROJECTS_VALVE_STEP_MB) (≥ 1, ≤ configured) — running steps are already in
MemAvailable, each NEW step needs its own headroom (default 1200 MB of worker
RSS; builds are admitted separately by the builder's /run memory gate). Logged
as capacity_valve "headroom …" without an Ops item (not a trip).
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

FINGERPRINT = "projects_parallel_valve"
_EVENT_KEYS = ("max", "oom", "oom_kill")

_lock = threading.Lock()
_state: dict[str, Any] = {"until": 0.0, "reason": "", "events": None, "reported": 0.0}


def enabled() -> bool:
    return True


def _num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        log.warning("project_valve_env_invalid", name=name)
        return default


def min_mem_mb() -> float:
    return _num("SQ_PROJECTS_VALVE_MIN_MEM_MB", 1229)


def step_mb() -> float:
    return max(256.0, _num("SQ_PROJECTS_VALVE_STEP_MB", 1200))


def headroom_cap(configured: int, in_flight: int, mem: Optional[float]) -> tuple[int, str]:
    """PURE. (cap, reason) from host memory headroom; reason '' = configured stands."""
    if mem is None or configured <= 1:
        return configured, ""
    room = max(0, int((mem - min_mem_mb()) // step_mb()))
    cap = max(1, min(configured, max(0, in_flight) + room))
    if cap >= configured:
        return configured, ""
    return cap, f"headroom {int(mem)} MB: {room} more step(s)"


def hold_s() -> float:
    return max(60.0, _num("SQ_PROJECTS_VALVE_HOLD_S", 1800))


def host_mem_available_mb() -> Optional[float]:
    try:
        from v2.parallel_governor import read_proc_meminfo  # noqa: PLC0415
        return read_proc_meminfo()
    except Exception as e:  # noqa: BLE001 — fail open
        log.debug("project_valve_meminfo_failed", error=repr(e)[:120])
        return None


def builder_memory_events() -> Optional[dict]:
    """{'max': n, 'oom': n, 'oom_kill': n} from builder /healthz, or None."""
    url = (os.getenv("BUILDER_URL", "") or "").strip().rstrip("/")
    if not url:
        return None
    try:
        import httpx  # noqa: PLC0415
        r = httpx.get(f"{url}/healthz", timeout=3.0)
        ev = (r.json() or {}).get("memory_events")
        if not isinstance(ev, dict):
            return None
        return {k: int(ev.get(k) or 0) for k in _EVENT_KEYS}
    except Exception as e:  # noqa: BLE001 — fail open
        log.debug("project_valve_builder_read_failed", error=repr(e)[:120])
        return None


def _new_events(prev: Optional[dict], cur: Optional[dict]) -> dict:
    if not prev or not cur:
        return {}
    # a counter going DOWN = builder restarted (new cgroup) → new baseline, no trip
    return {k: cur[k] - prev.get(k, 0) for k in _EVENT_KEYS if cur.get(k, 0) > prev.get(k, 0)}


def _report(reason: str, detail: dict, upsert: Optional[Callable] = None) -> None:
    try:
        if upsert is None:
            from v2.live_logs.incidents import upsert_incident as upsert  # noqa: PLC0415
        sample = (f"Project scheduler dropped to ONE parallel step: {reason}. "
                  f"detail={detail}. Holds {int(hold_s())} s, then returns to "
                  f"SQ_PROJECTS_MAX_PARALLEL. Running steps were not touched. "
                  f"Check host memory / builder memory.events; off switch ")
        upsert("", "_platform", {"pattern": FINGERPRINT, "sample": sample[:2000],
                                 "level": "warning", "count": 1},
               source="host", fingerprint=FINGERPRINT,
               title="Projects: parallel steps dropped 2 → 1 (memory pressure)")
    except Exception as e:  # noqa: BLE001
        log.warning("project_valve_report_failed", error=repr(e)[:200])


def effective_cap(configured: int, *, now: Optional[float] = None,
                  mem_reader: Callable[[], Optional[float]] = host_mem_available_mb,
                  events_reader: Callable[[], Optional[dict]] = builder_memory_events,
                  upsert: Optional[Callable] = None,
                  in_flight: Optional[int] = None) -> tuple[int, str]:
    """(cap, valve_reason). valve_reason '' when the configured cap stands.
    in_flight given → graduated headroom cap between a trip (1) and configured."""
    if configured <= 1:
        return configured, ""
    now = time.time() if now is None else now
    mem = mem_reader()
    events = events_reader()
    with _lock:
        new = _new_events(_state["events"], events)
        if events is not None:
            _state["events"] = events
        reason = ""
        if mem is not None and mem < min_mem_mb():
            reason = f"host MemAvailable {int(mem)} MB < {int(min_mem_mb())} MB"
        elif new:
            reason = "builder memory events " + ", ".join(f"{k}+{v}" for k, v in sorted(new.items()))
        if reason:
            first = now >= _state["until"]
            _state["until"] = now + hold_s()
            _state["reason"] = reason
            report = first or now - _state["reported"] >= hold_s()
            if report:
                _state["reported"] = now
        elif now < _state["until"]:
            return 1, f"holding: {_state['reason']}"
        else:
            if _state["reason"]:
                log.info("project_parallel_valve_released", cap=configured,
                         after=_state["reason"])
                _state["reason"] = ""
            if in_flight is None:
                return configured, ""
            return headroom_cap(configured, in_flight, mem)
    log.warning("project_parallel_valve", cap=1, configured=configured, reason=reason,
                mem_available_mb=None if mem is None else int(mem), builder_events=events)
    if report:
        _report(reason, {"mem_available_mb": None if mem is None else int(mem),
                         "builder_memory_events": events, "new": new}, upsert)
    return 1, reason


def _reset_for_tests() -> None:
    with _lock:
        _state.update(until=0.0, reason="", events=None, reported=0.0)
