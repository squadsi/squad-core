"""observability/terminal_failure.py — the SINGLE funnel for terminal-failure
attribution (P0 of the core-reliability plan, 2026-08-14).

Root of the "~29% unknown" bucket: the self-improvement ledger reads ONLY
`pipeline_events(kind='failure_cause').detail->>'cause'` (failure_ledger.py:100),
but the terminal WRITERS scattered the real reason across `specs.generator_error`
(sweep_zombies_once), `todos.data.recovery_reason` (_recover_stuck_specs), and
`milestones.data.last_error` (orphan reaper) — none of which the ledger reads. So
real, known failures bucketed as `unknown`. This helper is the one place every
terminal writer records the cause the ledger reads; the divergent columns remain
DISPLAY copies, never the source of truth.

`cause` should be a key of `failure_ledger.CAUSE_OWNER` (so it maps to an owner +
class); an unmapped cause is logged loudly (fable's self-attack: don't trade
`unknown` for a meaningless bucket). Never raises — telemetry must not break the
recovery sweep.
"""
from __future__ import annotations

from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.terminal_failure")


def record_terminal_failure(*, spec_id: str, cause: str, stage: str,
                            tenant_id: Optional[str] = None,
                            session_id: Optional[str] = None,
                            milestone_id: Optional[str] = None,
                            human: Optional[str] = None,
                            extra: Optional[dict] = None) -> None:
    """Emit the ONE `failure_cause` event the ledger reads. No-op on missing
    spec_id/cause; never raises."""
    if not (spec_id and cause):
        return
    try:
        detail: dict[str, Any] = {"cause": cause}
        try:
            from observability.failure_ledger import CAUSE_OWNER
            owner = CAUSE_OWNER.get(cause)
        except Exception as _e:  # noqa: BLE001
            _log.debug("CAUSE_OWNER lookup skipped: %s", type(_e).__name__)
            owner = None
        if owner:
            detail["owner"], detail["klass"] = owner[0], owner[1]
        else:
            _log.warning(
                "terminal_failure: cause %r not in CAUSE_OWNER — add it or it "
                "buckets owner-less (P0 self-attack guard)", cause)
        if milestone_id:
            detail["milestone_id"] = str(milestone_id)
        if human:
            detail["human"] = str(human)[:300]
        if isinstance(extra, dict):
            for k, v in extra.items():
                detail.setdefault(k, v)
        from observability import pipeline_events
        pipeline_events.record(
            kind="failure_cause", ok=False, spec_id=str(spec_id),
            tenant_id=tenant_id, session_id=session_id, stage=stage, detail=detail)
    except Exception as e:  # noqa: BLE001 — attribution must never break recovery
        _log.debug("record_terminal_failure skipped: %s", type(e).__name__)


__all__ = ["record_terminal_failure"]
