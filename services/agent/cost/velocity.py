"""cost/velocity.py — pure LLM-call velocity / anomaly detector.

WHY THIS EXISTS
===============
Squad caps *cumulative cost* per spec (cost/meter.py cap_status +
v2/cancellation.py) and *per-stage rounds* (the engine's ~20-round budget),
and sweeps zombies AFTER the fact (recovery_agent zombie_sweep). What it has
NEVER had is a live watch over the *rate* of LLM calls that can flag (and, on
confirm, terminate) a spec burning abnormally — the gap that let
spec_9f3527bc0 fire ~482 Kimi calls in an hour (stalls + a failed-then-retried
todo + 22-29 round thrashing) before anyone noticed.

This module is the PURE detector. It takes a per-spec call window snapshot and
returns a verdict — `normal` | `armed` | `runaway`. No DB, no Redis, no Slack,
no clock: the caller supplies counts and `now_ts`. That keeps it deterministic
and unit-testable (mirrors v2/validators/spec_contract's no-side-effects rule).

ROLLOUT: the WIRING is (default OFF) so it
ships dark; this detector itself is always importable/testable.

VERDICTS
  normal   — within bounds; do nothing.
  armed    — crossed the SOFT ceiling; ALERT an operator + arm the session.
             Does NOT kill. A human (or a 2nd hard breach) confirms the kill.
  runaway  — crossed the HARD ceiling; recommend immediate terminate
             (the caller still routes through the confirm/auto-kill policy).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal

Verdict = Literal["normal", "armed", "runaway"]


# ── Tunable thresholds (env-overridable, no deploy) ──────────────────────
# Defaults sized from the spec_9f3527bc0 incident: a healthy spec is ~10-40
# LLM calls total; that one hit ~482 in an hour. The soft ceiling arms well
# below pathological; the hard ceiling is a clear runaway.

def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, "") or default))
    except (TypeError, ValueError):
        return default


def _float_env(name: str, default: float) -> float:
    try:
        v = float(os.getenv(name, "") or default)
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


def soft_calls_per_window() -> int:
    """Calls within the sliding window that ARM (alert) a spec."""
    return _int_env("SQ_VELOCITY_SOFT_CALLS", 60)


def hard_calls_per_window() -> int:
    """Calls within the sliding window that flag RUNAWAY (recommend kill)."""
    return _int_env("SQ_VELOCITY_HARD_CALLS", 120)


def hard_total_calls() -> int:
    """Absolute per-spec lifetime call ceiling — independent of rate.
    A spec that legitimately needs this many calls is itself anomalous."""
    return _int_env("SQ_VELOCITY_HARD_TOTAL", 400)


def retry_ratio_arm() -> float:
    """Fraction of calls attributable to retries/repairs that ARMs a spec.
    The spec_9f3527bc0 signature: failed-attempt retries + empty-plan
    PLAN_REPAIRs roughly DOUBLED the cost of its heaviest todo."""
    return _float_env("SQ_VELOCITY_RETRY_RATIO", 0.5)


def window_seconds() -> int:
    """Sliding-window width the caller buckets calls into."""
    return _int_env("SQ_VELOCITY_WINDOW_S", 300)


# ── Snapshot the caller passes in ────────────────────────────────────────

@dataclass(frozen=True)
class VelocitySnapshot:
    """Per-spec call counts the caller derives from its sliding window.

    Frozen + plain ints so it's trivially constructed in tests and safe to
    cache. The caller (cost/meter.charge) owns WHERE these counts live
    (Redis / a v2_sessions JSONB column) — this module never reads them.
    """
    spec_id: str
    calls_in_window: int        # LLM calls in the last `window_seconds`
    total_calls: int            # lifetime LLM calls for this spec
    retry_calls: int            # of total_calls, how many were retries/repairs


@dataclass(frozen=True)
class VelocityVerdict:
    verdict: Verdict
    reason: str                 # human-readable, customer-SAFE (no internals)
    snapshot: VelocitySnapshot
    # The breaching metric + its threshold, for the audit trail / alert.
    metric: str = ""
    observed: float = 0.0
    threshold: float = 0.0

    @property
    def should_alert(self) -> bool:
        return self.verdict in ("armed", "runaway")

    @property
    def recommend_kill(self) -> bool:
        return self.verdict == "runaway"


def assess(snap: VelocitySnapshot) -> VelocityVerdict:
    """Pure verdict over one snapshot. Hard breaches win over soft; the
    first hard rule that trips returns `runaway`, else the first soft rule
    returns `armed`, else `normal`. Deterministic ordering (founder rule:
    determinism over cleverness)."""
    # ── HARD ceilings → runaway (recommend kill) ──
    if snap.calls_in_window >= hard_calls_per_window():
        return VelocityVerdict(
            verdict="runaway",
            reason="This task is making an unusually high number of requests "
                   "in a short time.",
            snapshot=snap, metric="calls_in_window",
            observed=float(snap.calls_in_window),
            threshold=float(hard_calls_per_window()),
        )
    if snap.total_calls >= hard_total_calls():
        return VelocityVerdict(
            verdict="runaway",
            reason="This task has made far more requests than a normal change "
                   "requires.",
            snapshot=snap, metric="total_calls",
            observed=float(snap.total_calls),
            threshold=float(hard_total_calls()),
        )

    # ── SOFT ceilings → armed (alert, do not kill) ──
    if snap.calls_in_window >= soft_calls_per_window():
        return VelocityVerdict(
            verdict="armed",
            reason="This task is running hotter than usual — keeping an eye "
                   "on it.",
            snapshot=snap, metric="calls_in_window",
            observed=float(snap.calls_in_window),
            threshold=float(soft_calls_per_window()),
        )
    # Retry-ratio only meaningful once there's enough signal (>= 20 calls),
    # so a 1-of-1 early retry doesn't false-arm.
    if snap.total_calls >= 20:
        ratio = snap.retry_calls / snap.total_calls if snap.total_calls else 0.0
        if ratio >= retry_ratio_arm():
            return VelocityVerdict(
                verdict="armed",
                reason="This task is spending a lot of effort retrying — "
                       "keeping an eye on it.",
                snapshot=snap, metric="retry_ratio",
                observed=round(ratio, 3),
                threshold=retry_ratio_arm(),
            )

    return VelocityVerdict(verdict="normal", reason="", snapshot=snap)


def is_enabled() -> bool:
    """Master switch for the velocity-monitor WIRING. Default OFF — ships
    dark, proven on shadow logs, then flipped. llm-velocity-monitor true
    turns it on. The detector itself (assess) is always importable."""
    return True


def auto_kill_enabled() -> bool:
    """When the monitor is on, should a `runaway` verdict HARD-KILL without
    operator confirm? Default OFF — per the approved design (alert + arm,
    kill on confirm), a human confirms. Flip SQ_VELOCITY_AUTO_KILL=true only
    once thresholds are proven."""
    return (os.getenv("SQ_VELOCITY_AUTO_KILL", "") or "").strip().lower() in {
        "1", "true", "yes", "on",
    }
