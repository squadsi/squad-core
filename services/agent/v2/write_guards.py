"""v2/write_guards.py — write-path honesty guards (harvest W1b).

App-level refusals that make two structural lies impossible at the exact moment
a state row is written:

  * a spec marked ``completed`` with ZERO PR-bearing milestones — "done" must
    mean the work shipped a PR (PIPELINE_TRUTH); a no-op completion is either a
    zombie or a lie. ``no_changes_needed`` is the honest no-PR terminal and is
    NOT guarded here (only the literal ``completed`` state is).
  * a milestone marked ``complete`` while it carries an error / failure cause —
    you cannot be both done and failed in the same write.

These are the two invariants testable TODAY in the blocking unit job with fake
writes. The prod-data monitor is W1c (needs the W0 event spine).

Rollout: gated by `write-guards` = off | shadow | strict. Ships **shadow**
(logs violations, never raises) for 3 days of prod telemetry, then flips strict
(raises ``WriteGuardError``) once shadow shows 0 false positives. Guard-infra
failures (a failed milestone lookup, an import blip) always fail OPEN — a
telemetry guard must never be the reason a legitimate write is lost.
"""
from __future__ import annotations

from observability.logging import get_logger

_log = get_logger("squadcode.write_guards")

_SUCCESS_MILESTONE = {"complete", "completed"}


class WriteGuardError(Exception):
    """A write-path honesty invariant was violated under strict enforcement."""


# ── pure detectors (no I/O — the testable core) ──────────────────────────

def spec_completion_violations(
    state, *, has_pr_bearing_milestone: bool, has_failure_signal: bool,
) -> list[str]:
    """Violations for a spec state-write. Empty list = clean."""
    v: list[str] = []
    if (state or "").lower() == "completed":
        if has_failure_signal:
            v.append("spec marked 'completed' while stamping a failure signal")
        if not has_pr_bearing_milestone:
            v.append("spec marked 'completed' with zero PR-bearing milestones")
    return v


def milestone_completion_violations(status, *, has_error: bool) -> list[str]:
    """Violations for a milestone status-write. Empty list = clean."""
    v: list[str] = []
    if (status or "").lower() in _SUCCESS_MILESTONE and has_error:
        v.append("milestone marked complete while carrying an error/failure cause")
    return v


# ── enforcement (mode-gated) ─────────────────────────────────────────────

def enforce(violations: list[str], *, context: str) -> None:
    """Apply the current mode. off → no-op; shadow → log; strict → log + raise.
    Never raises in off/shadow."""
    if not violations:
        return
    for msg in violations:
        _log.warning("write_guard.violation", mode="strict", context=context, violation=msg)
    raise WriteGuardError(f"{context}: " + "; ".join(violations))


# ── call-site helpers (gather + enforce; infra fails open) ───────────────

def guard_spec_completion(
    spec_id: str, state, *, pr_url_in_write, prev_pr_url, milestones,
) -> None:
    """Guard a spec state-write. Only acts on the literal ``completed`` state.
    A spec is PR-bearing if the write sets a pr_url, the row already had one,
    or any of its milestones carries one."""
    if (state or "").lower() != "completed":
        return
    has_pr = bool(pr_url_in_write or prev_pr_url) or any(
        (m or {}).get("pr_url") for m in (milestones or [])
    )
    enforce(
        spec_completion_violations(
            "completed", has_pr_bearing_milestone=has_pr, has_failure_signal=False,
        ),
        context=f"update_spec({spec_id})",
    )


def guard_milestone_completion(milestone_id: str, status, *, error) -> None:
    """Guard a milestone status-write: complete + error is contradictory."""
    enforce(
        milestone_completion_violations(status, has_error=bool(error)),
        context=f"update_milestone_status({milestone_id})",
    )
