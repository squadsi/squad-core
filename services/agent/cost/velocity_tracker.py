"""cost/velocity_tracker.py — sliding-window LLM-call counter + monitor hook.

Bridges the pure detector (cost/velocity.assess) to the live pipeline. It:
  1. Records each LLM call per spec in a process-local sliding window
     (deque of timestamps + lifetime/retry counters). No DB write in the
     hot path — metering must never slow down or fail on the monitor.
  2. Builds a VelocitySnapshot and runs the detector.
  3. On `armed`/`runaway`, fires an alert + arms the session ONCE
     (de-duped). On `runaway` AND SQ_VELOCITY_AUTO_KILL, requests
     cooperative cancellation via the EXISTING v2/cancellation path.

Everything here is best-effort and exception-swallowed: a monitor failure
must never block a real LLM call (same contract as cost/meter.charge).

Gated by cost.velocity.is_enabled —
when off, observe() is a no-op so the wiring ships completely dark.

Process-local note: Squad runs multiple workers; each tracks the calls
IT serves. A spec is normally pinned to one worker for its run, so a runaway
concentrates there and is seen. The DB-backed cross-worker counter is a
follow-up (recorded in the design) — process-local is the correct, cheap
first slice and matches the approved "ship dark, prove, then deepen" rollout.
"""
from __future__ import annotations

import threading
from collections import deque
from typing import Callable, Optional

from cost import velocity as V
from cost.velocity import VelocitySnapshot, VelocityVerdict

# spec_id → deque[call_ts_seconds]   (timestamps within the window)
_windows: dict[str, deque] = {}
# spec_id → (total_calls, retry_calls)
_totals: dict[str, list] = {}
# spec_ids already alerted/armed, so we alert ONCE per spec until reset
_armed: set[str] = set()
_lock = threading.Lock()

# Injected by the orchestrator at startup so this module stays import-light
# and decoupled (no top-level import of the async send / cancellation stack).
#   _alert_fn(spec_id, verdict)  -> fire an operator alert (Slack/admin)
#   _kill_fn(spec_id, reason)    -> request cooperative cancellation
_alert_fn: Optional[Callable[[str, VelocityVerdict], None]] = None
_kill_fn: Optional[Callable[[str, str], None]] = None


def configure(*, alert_fn=None, kill_fn=None) -> None:
    """Wire the side-effecting callbacks. Called once at orchestrator boot.
    Kept injectable so tests can capture alerts/kills without the async
    send + DB stack."""
    global _alert_fn, _kill_fn
    if alert_fn is not None:
        _alert_fn = alert_fn
    if kill_fn is not None:
        _kill_fn = kill_fn


def reset(spec_id: Optional[str] = None) -> None:
    """Drop tracking for one spec (on terminalization) or all (tests)."""
    with _lock:
        if spec_id is None:
            _windows.clear()
            _totals.clear()
            _armed.clear()
        else:
            _windows.pop(spec_id, None)
            _totals.pop(spec_id, None)
            _armed.discard(spec_id)


def _snapshot(spec_id: str, now_ts: float) -> VelocitySnapshot:
    win = V.window_seconds()
    dq = _windows.setdefault(spec_id, deque())
    # Evict timestamps older than the window.
    cutoff = now_ts - win
    while dq and dq[0] < cutoff:
        dq.popleft()
    tot = _totals.setdefault(spec_id, [0, 0])
    return VelocitySnapshot(
        spec_id=spec_id,
        calls_in_window=len(dq),
        total_calls=tot[0],
        retry_calls=tot[1],
    )


def observe(spec_id: str, *, now_ts: float, is_retry: bool = False) -> Optional[VelocityVerdict]:
    """Record one LLM call for `spec_id` and assess. Returns the verdict
    (or None when the monitor is disabled / spec_id missing). Best-effort:
    never raises.

    `now_ts` is passed in (not read from a clock) so the detector stays
    deterministic and this function stays unit-testable.
    """
    if not spec_id:
        return None
    try:
        with _lock:
            _windows.setdefault(spec_id, deque()).append(now_ts)
            tot = _totals.setdefault(spec_id, [0, 0])
            tot[0] += 1
            if is_retry:
                tot[1] += 1
            snap = _snapshot(spec_id, now_ts)
            already_armed = spec_id in _armed

        verdict = V.assess(snap)

        if verdict.should_alert:
            # Alert ONCE per spec (until reset). A later runaway after an
            # earlier arm still triggers the kill path below.
            if not already_armed:
                with _lock:
                    _armed.add(spec_id)
                _safe(_alert_fn, spec_id, verdict)

            if verdict.recommend_kill and V.auto_kill_enabled():
                _safe(_kill_fn, spec_id,
                      f"velocity_exceeded:{verdict.metric}="
                      f"{verdict.observed}/{verdict.threshold}")
        return verdict
    except Exception:
        # The monitor must never break an LLM call.
        return None


def _safe(fn, *args) -> None:
    if fn is None:
        return
    try:
        fn(*args)
    except Exception:
        pass
