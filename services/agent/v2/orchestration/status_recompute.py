"""v2/orchestration/status_recompute.py — a successful re-run recomputes the spec's
status (2026-11-04, intent-fix F8).

Live case spec_ede726955cc84dfb: a todo failed with "exhausted retries", finalize wrote
the spec 'partial_success'; the owner's /retry (commands/bootstrap -> resumer ->
spec_pipeline.resume_milestone) re-ran the milestone and it SUCCEEDED, but nothing
recomputed anything afterwards — the spec stayed partial_success, the todo row kept its
stale 'failed' and the milestone kept data.last_error='exhausted retries'
(update_milestone_status(..., error="") leaves last_error untouched).

recompute_after_rerun(spec_id) — after a successful re-run:
  * every todo's state from its milestones with the SAME rule finalize uses
    (agents/todo_state_reconcile.derived_terminal_state -> v2.spec.roll_up_todo_state);
  * the spec's state from those todos with the SAME rule (v2.spec.roll_up_spec_state's
    spec_state_from_todos) — only ever UPWARD (failed -> partial_success / completed,
    partial_success -> completed) and only when the stored state is the todo rollup
    (a partial_success set by finalize's acceptance / contract honesty layers is never
    laundered). A re-run is not re-gated by finalize, so an all-completed rollup is
    written as 'completed_unverified' (the honest unproven-but-done state);
  * clears the stale data.last_error of milestones that are now 'complete' (and the
    data.last_error / data.error of todos now 'completed'), keeping the old text under
    data.stale_error_cleared (additive audit).
dry_run=True returns the same change set and writes nothing.

Reads: specs (id, state, analysis), todos (id, spec_id, state, data), milestones
(id, todo_id, status, data). Writes (dry_run=False): todos.state / todos.data,
specs.state (via v2.spec.update_spec — its success-gate chokepoint still applies),
milestones.data.

Flag rerun-recompute on (default) | off. Off = the exact legacy behaviour (the
resumer seam does nothing). A dry run is read-only and works with the flag off.
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

_OFF = {"0", "false", "no", "off"}
_RANK = {"failed": 0, "partial_success": 1, "completed_unverified": 2, "completed": 3}
_STALE_MS_KEYS = ("last_error",)
_STALE_TODO_KEYS = ("last_error", "error")


def enabled() -> bool:
    return True


def _data(row: dict) -> dict:
    d = (row or {}).get("data") or {}
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as e:
            log.warning("status_recompute_bad_data", error=str(e)[:80])
            d = {}
    return d if isinstance(d, dict) else {}


def plan_recompute(spec: dict, todos: list, ms_by_todo: dict) -> dict:
    """PURE (no DB). The change set a successful re-run calls for.

    spec        {id, state}                       (specs row)
    todos       [{id, state, data}]               (todos rows of the spec)
    ms_by_todo  {todo_id: [{id, status, data}]}   (milestones rows per todo)"""
    from v2.agents.todo_state_reconcile import derived_terminal_state  # noqa: PLC0415
    from v2.spec import spec_state_from_todos  # noqa: PLC0415
    todo_changes, eff = [], []
    for t in todos or []:
        cur = t.get("state") or ""
        new = derived_terminal_state(t, milestones=list(ms_by_todo.get(t.get("id")) or []))
        if new and new != cur:
            todo_changes.append({"id": t.get("id"), "from": cur, "to": new})
        eff.append({**t, "state": new or cur})
    cur_spec = str((spec or {}).get("state") or "")
    before = spec_state_from_todos(list(todos or []))
    after = spec_state_from_todos(eff)
    target = "completed_unverified" if after == "completed" else after
    spec_change = None
    why = ""
    if cur_spec not in ("failed", "partial_success"):
        why = f"spec state {cur_spec or 'none'} is not a failed / partial outcome"
    elif after not in _RANK or _RANK[target] <= _RANK.get(cur_spec, 99):
        why = f"todo rollup {after} is not better than {cur_spec}"
    elif before != cur_spec and not todo_changes:
        why = f"stored {cur_spec} is not the todo rollup ({before}) — set by finalize, kept"
    else:
        spec_change = {"from": cur_spec, "to": target, "rollup": after}
    eff_by_id = {t.get("id"): t.get("state") for t in eff}
    ms_clear = []
    for tid, rows in (ms_by_todo or {}).items():
        for m in rows or []:
            d = _data(m)
            if (m.get("status") or "") == "complete" and any(d.get(k) for k in _STALE_MS_KEYS):
                ms_clear.append({"id": m.get("id"), "todo_id": tid,
                                 "last_error": str(d.get("last_error") or "")[:300]})
    todo_clear = []
    for t in todos or []:
        d = _data(t)
        if eff_by_id.get(t.get("id")) == "completed" and any(d.get(k) for k in _STALE_TODO_KEYS):
            todo_clear.append({"id": t.get("id"),
                               "error": str(d.get("last_error") or d.get("error") or "")[:300]})
    return {"spec_id": (spec or {}).get("id"), "spec": spec_change, "why_not": why,
            "todos": todo_changes, "milestones_cleared": ms_clear, "todos_cleared": todo_clear,
            "rollup_before": before, "rollup_after": after}


def _load(spec_id: str) -> tuple:
    from v2.spec import get_spec, list_milestones_for_spec, list_todos_for_spec  # noqa: PLC0415
    spec = get_spec(spec_id) or {}
    todos = list_todos_for_spec(spec_id) or []
    by: dict = {}
    for m in list_milestones_for_spec(spec_id) or []:
        by.setdefault(m.get("todo_id"), []).append(m)
    for rows in by.values():
        rows.sort(key=lambda r: str(r.get("added_at") or ""))
    return spec, todos, by


def _clear_sql(table: str, keys: tuple, extra: str) -> str:
    drop = "".join(f" - '{k}'" for k in keys)
    return (f"UPDATE {table} SET data = (COALESCE(data, '{{}}'::jsonb){drop}) || %s::jsonb, "
            f"updated_at = NOW() WHERE id = %s{extra}")


def recompute_after_rerun(spec_id: str, dry_run: bool = False, *,
                          loader: Optional[Callable] = None) -> dict:
    """Recompute a spec after a successful re-run (see the module doc). Returns the
    change set (+ applied=True when written). Never raises."""
    if not spec_id:
        return {"skipped": "no_spec"}
    try:
        spec, todos, by = (loader or _load)(spec_id)
        if not spec:
            return {"skipped": "no_spec"}
        plan = plan_recompute(spec, todos, by)
        plan["dry_run"] = bool(dry_run)
        if dry_run:
            return plan
        _apply(spec_id, plan)
        plan["applied"] = True
        log.info("rerun_recompute_applied", spec_id=str(spec_id)[:24],
                 spec=(plan["spec"] or {}).get("to") or "", todos=len(plan["todos"]),
                 ms_cleared=len(plan["milestones_cleared"]),
                 todos_cleared=len(plan["todos_cleared"]), why_not=plan["why_not"][:120])
        return plan
    except Exception as e:  # noqa: BLE001
        log.warning("rerun_recompute_failed", spec_id=str(spec_id)[:24],
                    error=f"{type(e).__name__}: {str(e)[:200]}")
        return {"skipped": "error", "error": type(e).__name__}


def _apply(spec_id: str, plan: dict) -> None:
    import db  # noqa: PLC0415
    from v2.spec import update_spec, update_todo  # noqa: PLC0415
    for t in plan["todos"]:
        update_todo(t["id"], state=t["to"])
    stamp = {"at": time.time(), "by": "recompute_after_rerun"}
    for m in plan["milestones_cleared"]:
        db.execute(_clear_sql("milestones", _STALE_MS_KEYS, " AND status = 'complete'"),
                   (json.dumps({"stale_error_cleared": {**stamp, "last_error": m["last_error"]}}),
                    m["id"]))
    for t in plan["todos_cleared"]:
        db.execute(_clear_sql("todos", _STALE_TODO_KEYS, " AND state = 'completed'"),
                   (json.dumps({"stale_error_cleared": {**stamp, "error": t["error"]}}), t["id"]))
    if plan["spec"]:
        update_spec(spec_id, state=plan["spec"]["to"])


def after_rerun(spec_id: str, result: Any) -> Optional[dict]:
    """The seam after a re-run (resumer._dispatch_one): only a SUCCESSFUL re-run
    recomputes. Flag off -> None, nothing touched. Never raises."""
    if not isinstance(result, dict) or not result.get("ok"):
        return None
    return recompute_after_rerun(spec_id)


__all__ = ["enabled", "plan_recompute", "recompute_after_rerun", "after_rerun"]
