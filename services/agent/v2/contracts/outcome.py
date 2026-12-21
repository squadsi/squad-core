"""v2/contracts/outcome.py — ONE structured per-todo enforcement outcome event.

2026-09-06 per-todo-gates audit: every contract gate (route_lock,
producer_completeness, feedforward, lock_semantics) early-outs through a
different ad-hoc log line — or none at all (`feedforward.enabled()==False`
returned silently). Reconstructing "why did enforcement not fire on this
todo" meant grepping four vocabularies. Every gate now emits exactly one
`contract_enforcement_outcome` event per pass with a fixed `layer` and a
fixed `outcome` vocabulary, so a single query answers the question.

    outcome ∈ {no_contracts, no_parties, no_diff, no_adapter, disabled,
               todo_not_ok, no_todo_idx, no_facts, budget_exhausted,
               ok, redo, reconciled, locked, error}

Pure logging; never raises.
"""
from __future__ import annotations

from observability.logging import get_logger

_log = get_logger("squadcode.contract_enforcement")

EVENT = "contract_enforcement_outcome"

LAYERS = frozenset({"route_lock", "producer_completeness", "feedforward", "lock_semantics"})
OUTCOMES = frozenset({
    "no_contracts", "no_parties", "no_diff", "no_adapter", "disabled",
    "todo_not_ok", "no_todo_idx", "no_facts", "budget_exhausted",
    "ok", "redo", "reconciled", "locked", "error",
})


def record(layer: str, outcome: str, **ctx) -> None:
    """Emit the one structured outcome event for `layer`. A `redo`/`error`
    is a warning (someone should look); everything else is info."""
    try:
        emit = _log.warning if outcome in ("redo", "error") else _log.info
        emit(EVENT, layer=str(layer), outcome=str(outcome), **ctx)
    except Exception as e:  # noqa: BLE001 — observability must never break a gate
        _log.debug("contract_enforcement_outcome_log_failed", err=type(e).__name__)


__all__ = ["record", "EVENT", "LAYERS", "OUTCOMES"]
