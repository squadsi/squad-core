"""v2/agents/todo_state_reconcile.py — bring a spec's todo rows to their
milestone-derived terminal state at finalize.

The v2 finalize path (``spec_pipeline_v2._finalize_per_todo_pipeline_v2_body``)
writes the terminal ``spec.state`` and every ``milestone.status`` but never
touches the ``todo`` rows: the planner creates them ``pending`` and nothing in
the v2 pipeline advances them (its only ``update_todo`` call writes acceptance
data, not state). So a ``completed`` spec keeps its todos stuck ``pending`` /
``executing`` — which the zombie sweep (``recovery_agent.sweep_zombies_once``)
later flips to ``failed`` >24h on, UNCONDITIONAL on the already-resolved parent
spec. The result is a shipped, customer-facing ``completed`` spec whose todos
all read ``failed`` (prod spec_12542639ee554e9b: 5 milestones ``complete`` +
real PRs, 5 todos ``failed`` a day later; spec_d70647e5aa634d31: ``completed``
with 9 todos still ``pending``) — which violates the ``roll_up_spec_state``
invariant (v2/spec.py:1091), misleads admin/ops, and pollutes the self-backlog
failure ledger.

This reconciler derives each todo's state from its OWN milestones via
``roll_up_todo_state`` (milestone truth: all-complete → completed, any-failed →
failed) and persists the terminal result, so the rows are honest and the reaper
leaves them alone. It never fabricates success: ``roll_up_todo_state`` also
returns ``completed`` for a todo whose milestones were all cancelled/skipped
(shipped nothing), so a ``completed`` rollup is written only when at least one
milestone actually reached ``complete``; otherwise that row is left untouched.
Non-terminal rollups (executing/pending) and explicitly cancelled/skipped rows
are left as-is. It repairs only milestone-evidenced todos — a todo with no
milestone rows at all stays as it is (stamping it without evidence would lie).
It belongs at the consumer (finalize), where all milestones are already
terminal, and does NOT change how the pipeline runs — only the honesty of the
rows it leaves behind.
"""
from __future__ import annotations


def derived_terminal_state(todo: dict, milestones: list | None = None) -> str | None:
    """The honest TERMINAL state for one todo row from its milestones, or None
    (leave it as-is). Pure read: `completed` only when >=1 milestone really
    reached `complete`, `failed` when the rollup says so; cancelled/skipped
    rows and non-terminal rollups -> None. Shared by the reconciler below and by
    read-side consumers that run BEFORE it at finalize (coverage_honesty)."""
    from v2.spec import (  # noqa: PLC0415
        list_milestones_for_todo,
        roll_up_todo_state,
        todo_state_from_milestones,
    )
    if (todo.get("state") or "") in ("cancelled", "skipped"):
        return None  # explicit terminal — never overwrite
    # milestones given (2026-11-04, status_recompute dry-run / replay) -> same rule, no DB
    new = roll_up_todo_state(todo["id"]) if milestones is None else \
        todo_state_from_milestones(milestones)
    if new == "completed":
        if milestones is None:
            milestones = list_milestones_for_todo(todo["id"]) or []
        if not any((m.get("status") or "") == "complete" for m in milestones):
            return None  # all milestones cancelled/skipped — shipped nothing
        return new
    return new if new == "failed" else None


def reconcile_spec_todo_states(spec_id: str) -> int:
    """Persist each todo's milestone-derived TERMINAL state at finalize.

    Returns the number of todo rows updated. Writes only honest terminal
    states — ``completed`` (guarded by >=1 truly-complete milestone) or
    ``failed`` — and leaves non-terminal rollups and cancelled/skipped rows
    untouched. Not internally guarded: the finalize caller wraps the call in
    its existing best-effort spec-persist ``try`` (spec_pipeline_v2 ~L8115)."""
    from v2.spec import list_todos_for_spec, update_todo  # noqa: PLC0415
    updated = 0
    for todo in (list_todos_for_spec(spec_id) or []):
        cur = todo.get("state") or ""
        new = derived_terminal_state(todo)
        if new is None:
            continue  # cancelled/skipped, shipped-nothing, or non-terminal
        if new != cur:
            update_todo(todo["id"], state=new)
            updated += 1
    return updated
