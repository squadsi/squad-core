"""v2/orchestration/todo_disjointness.py — write-set disjointness shadow
(A+++ 3.1 Phase S).

The number that decides whether parallel-todo execution ever gets built:
what share of specs contain consecutive todos whose ACTUAL write sets
(project_id + file path, from the executed diffs) do not overlap. Below the
plan's ~30% threshold, parallel todos demotes to backlog and the speed
program leans on scouts/warm builds instead — either way the decision comes
from this measurement, not intuition.

Log-only Wave-0-style telemetry (always on, like execution_rounds): one
structured `todo_disjointness` event per spec at finalize, fail-open. Uses
actual diffs rather than planned files_to_modify — actual is the ground
truth a commit-time re-check would enforce in Phase A. Finalize can re-fire
via the recovery sweep, so consumers dedupe by spec_id.
"""
from __future__ import annotations

from itertools import combinations
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger("todo_disjointness")


def _write_set(todo_entry: dict) -> set[tuple[str, str]]:
    """A todo's actual write set: {(project_id, normalized path)} across its
    per-project milestones. Cross-project same-named files never collide."""
    out: set[tuple[str, str]] = set()
    for ms in (todo_entry.get("milestones") or []):
        pid = str(ms.get("project_id") or "")
        for f in (ms.get("files_changed") or []):
            path = str(f or "").strip().lstrip("./")
            if path:
                out.add((pid, path))
    return out


def analyze(completed_todos: list[dict]) -> Optional[dict[str, Any]]:
    """Pure pairwise disjointness over a spec's executed todos, in execution
    order. None when fewer than 2 todos produced diffs (nothing to decide)."""
    sets = [(str(t.get("todo_id") or ""), _write_set(t))
            for t in (completed_todos or [])]
    with_files = [(tid, ws) for tid, ws in sets if ws]
    if len(with_files) < 2:
        return None

    disjoint = overlap = 0
    overlap_examples: list[dict[str, Any]] = []
    for (tid_a, a), (tid_b, b) in combinations(with_files, 2):
        common = a & b
        if common:
            overlap += 1
            if len(overlap_examples) < 5:
                overlap_examples.append({
                    "todos": [tid_a, tid_b],
                    "shared_files": sorted(p for _pid, p in common)[:5],
                })
        else:
            disjoint += 1

    consecutive_disjoint = sum(
        1 for (_, a), (_, b) in zip(with_files, with_files[1:]) if not (a & b)
    )

    return {
        "todos_total": len(sets),
        "todos_with_files": len(with_files),
        "pairs_total": disjoint + overlap,
        "disjoint_pairs": disjoint,
        "overlap_pairs": overlap,
        "consecutive_pairs": len(with_files) - 1,
        "consecutive_disjoint_pairs": consecutive_disjoint,
        # The Phase-A entry ticket: at least one adjacent pair could have
        # run concurrently under the write-disjointness rule.
        "parallelizable": consecutive_disjoint > 0,
        "overlap_examples": overlap_examples,
    }


def log_for_spec(
    spec_id: str, tenant_id: str, completed_todos: list[dict]
) -> Optional[dict[str, Any]]:
    """Emit the event for a spec's completed todos. Returns the logged
    payload (for tests/ops); None for sub-2-todo specs or on any failure —
    never raises into the caller."""
    try:
        summary = analyze(completed_todos)
        if summary is None:
            return None
        payload = {"spec_id": spec_id, "tenant_id": tenant_id or "", **summary}
        log.info("todo_disjointness", **payload)
        from flags.shadow_liveness import bump
        bump("todo_disjointness")
        return payload
    except Exception as e:  # noqa: BLE001 — telemetry must never break the caller
        log.warning("todo_disjointness_failed", spec_id=spec_id, error=str(e))
        return None


def log_for_spec_id(spec_id: str) -> Optional[dict[str, Any]]:
    """Self-loading chokepoint variant (2026-07-22 fix): called from
    update_spec's terminal transition, so EVERY path that completes a spec —
    serial finalize, per-project finalize, recovery sweep — emits exactly
    here. Loads the session's completed_todos itself; never raises."""
    try:
        import db  # noqa: PLC0415 — lazy so pure-fn tests need no DB

        with db.get_cursor() as cur:
            cur.execute(
                "SELECT s.tenant_id, vs.data FROM specs s "
                "LEFT JOIN v2_sessions vs ON vs.id = s.session_id "
                "WHERE s.id = %s",
                (spec_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        sdata = row.get("data") or {}
        if isinstance(sdata, str):
            import json as _json
            sdata = _json.loads(sdata or "{}")
        completed = (sdata.get("todo_pipeline_v2") or {}).get("completed_todos") or []
        return log_for_spec(spec_id, row.get("tenant_id") or "", completed)
    except Exception as e:  # noqa: BLE001 — telemetry must never break update_spec
        log.warning("todo_disjointness_load_failed", spec_id=spec_id, error=str(e))
        return None


__all__ = ["analyze", "log_for_spec", "log_for_spec_id"]
