"""P2.2 — per-todo CUMULATIVE planning-round budget across ALL attempts.

Measured (2026-07-15): a small tail of todos burns the bulk of planning compute
(top-5 specs = 34% of all planning rounds; one hit 181 rounds). The chain-walk
itself is capped at 3 models, so that tail is `_plan_milestone` being INVOKED
repeatedly for the SAME todo (recovery re-fires), each invocation running a fresh
chain + recovery cascade. A per-call cap can't see across invocations.

This bounds the CUMULATIVE planning rounds for a todo, persisted on
`milestone.data.planning_rounds_total` so it survives re-fires. When exhausted,
the pipeline escalates honestly (blocked → human) instead of re-planning forever.

Ops-tunable via stage_rounds('planning_total_budget'); default 400 is a
behavioural no-op on current traffic (max observed 181) — the mechanism ships
OFF-in-effect and the budget is tuned DOWN live under completion monitoring
(measure→wire→flip). Best-effort — never raises into the pipeline.
"""
from __future__ import annotations

from observability.logging import get_logger

_log = get_logger("squadcode.planning_budget")

_FIELD = "planning_rounds_total"


def budget(tenant_id: str = "") -> int:
    """The cumulative per-todo planning-round budget (ops-tunable). Never raises."""
    try:
        from v2 import stage_rounds
        v = stage_rounds.get("planning_total_budget", tenant_id or "")
        return int(v) if v else 400
    except Exception:
        return 400


def used(milestone: dict) -> int:
    """Rounds already spent planning THIS todo across prior attempts. Never raises."""
    try:
        return int(((milestone or {}).get("data") or {}).get(_FIELD) or 0)
    except Exception:
        return 0


def exhausted(milestone: dict, tenant_id: str = "") -> bool:
    """True when this todo has already consumed its cumulative planning budget."""
    return used(milestone) >= budget(tenant_id)


def persist(milestone_id: str, total_rounds: int) -> None:
    """Merge the new cumulative total onto milestone.data. Best-effort; never
    raises. Survives re-fires because the next _plan_milestone reads a fresh
    milestone row."""
    if not milestone_id:
        return
    try:
        import json

        import db
        with db.get_cursor() as cur:
            cur.execute(
                "UPDATE milestones SET data = COALESCE(data, '{}'::jsonb) || %s::jsonb "
                "WHERE id = %s",
                (json.dumps({_FIELD: int(total_rounds or 0)}), milestone_id),
            )
    except Exception as exc:  # noqa: BLE001
        _log.warning("planning_budget persist failed: %s: %s",
                     type(exc).__name__, str(exc)[:160])
