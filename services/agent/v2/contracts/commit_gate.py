"""v2/contracts/commit_gate.py — inputs for the executor's commit-time
contract gate (`claude_runner`, Phase 5).

2026-09-06 audit: the gate read its contracts from `pr_meta["spec"]`, which
no caller ever set, so `verify_contracts_locked`, `verify_todo_against_contracts`,
the graft guard and the realign loop NEVER ran in production (0 occurrences in
7 days of logs). The gate stays non-blocking (I1); this module just gives it
the durable contracts and the todo's stable identity.
"""
from __future__ import annotations

from observability.logging import get_logger

_log = get_logger("squadcode.contracts.commit_gate")


def todo_order_idx(todo_id: str):
    """The persisted 0-based `order_idx` of a todo row, or None."""
    if not todo_id:
        return None
    try:
        import db  # noqa: PLC0415
        row = db.fetch_one("SELECT order_idx FROM todos WHERE id = %s", (todo_id,)) or {}
        idx = row.get("order_idx")
        return int(idx) if idx is not None else None
    except Exception as e:  # noqa: BLE001
        # LOUD: the executor LAW / commit gate scope rests on this lookup
        # (2026-09-06 refutation) — a silent None used to fall back to project
        # scope or the caller's (sometimes wrong) todo_index.
        _log.warning("todo_order_idx_failed", todo_id=str(todo_id)[:14], error=str(e)[:120])
        return None


def load_gate_inputs(pr_meta: dict | None) -> tuple[list, int | None, str]:
    """(contracts, todo_idx_0based, todo_id) for the commit gate: from
    `pr_meta["spec"]` + the todo's DURABLE `order_idx` (when `todo_id` is
    present), else `todo_index` (1-based) from the caller, else the durable
    spec row. The durable idx wins (2026-09-06 refutation): the reproduce-
    verify repair re-run sends todo_index=1 for EVERY todo, so a repair
    commit for todo N was verified against todo 0's contracts. Never raises."""
    meta = pr_meta or {}
    contracts = list(((meta.get("spec") or {}).get("contracts")) or [])
    todo_id = str(meta.get("todo_id") or "").strip()
    todo_idx = None
    try:
        if meta.get("todo_index") is not None:
            todo_idx = int(meta["todo_index"]) - 1
    except Exception as e:  # noqa: BLE001
        _log.debug("gate_todo_index_unparseable", value=str(meta.get("todo_index"))[:20], error=str(e)[:80])
        todo_idx = None
    if todo_id:
        durable = todo_order_idx(todo_id)
        if durable is not None:
            if todo_idx is not None and todo_idx != durable:
                _log.warning("gate_todo_index_disagrees_with_order_idx", todo_id=todo_id[:14],
                             caller_idx=todo_idx, order_idx=durable)
            todo_idx = durable
    if not contracts:
        spec_id = str(meta.get("spec_id") or "").strip()
        if spec_id:
            try:
                from v2.spec import get_spec  # noqa: PLC0415
                contracts = list((get_spec(spec_id) or {}).get("contracts") or [])
            except Exception as e:  # noqa: BLE001
                _log.debug("gate_contracts_load_failed", spec_id=spec_id[:14], error=str(e)[:120])
                contracts = []
    if todo_idx is None and todo_id:
        todo_idx = todo_order_idx(todo_id)
    try:
        from v2.contracts.schema import binding_contracts  # noqa: PLC0415
        contracts = binding_contracts(contracts)
    except Exception as e:  # noqa: BLE001
        _log.debug("gate_binding_filter_failed", error=str(e)[:120])
    return contracts, todo_idx, todo_id
