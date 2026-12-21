"""v2/loop_trace.py — persist agent retry loops (operator-only, 2026-06-13).

The chain-walker (v2/chain_walker.py) and preflight self-heal loop
(agent/ci/preflight.py) already run attempt-by-attempt cycles — "model A
failed → model B passed", "build red TS2304 → fixed → green" — but
nothing persisted them, so an operator can't see WHY a spec took the
path it did. This module records each loop episode (loop_runs) and each
attempt within it (loop_iterations) for an operator-only admin timeline.

Operator-only ⇒ NO scrubbing: model names, raw error tails, latencies
are stored verbatim. The only size caps mirror log_llm_decision (storage
hygiene, not redaction).

Two hard rules, both mirroring db.log_llm_decision:
  1. NEVER raise. Telemetry must not break the loop it observes. Every
     function swallows all exceptions and no-ops.
  2. (default off). When off,
     start_loop_run returns None and the others no-op on a None id — so
     callers never branch on the flag themselves.

Identifiers (spec_id/todo_id/project_id/tenant_id/stage) come from the
request-scoped cost.context when the caller doesn't pass them — which is
how the generic walk_chain primitive gets them without a signature
change (both its callers populate cost.context before walking).
"""
from __future__ import annotations

import uuid
from typing import Optional


def _ids_from_cost_context() -> tuple[str, str, str, str, str]:
    """Resolve (spec_id, todo_id, project_id, tenant_id, stage) from the
    request-scoped billing context, defaulting to '' for any unset
    field. Never raises."""
    try:
        from cost import context as _cc  # noqa: PLC0415
        c = _cc.get()
        return (
            c.spec_id or "",
            c.todo_id or "",
            c.project_id or "",
            c.tenant_id or "",
            c.stage or "",
        )
    except Exception:
        return ("", "", "", "", "")


def start_loop_run(
    *,
    loop_type: str,
    stage: str = "",
    spec_id: str = "",
    todo_id: str = "",
    todo_idx: Optional[int] = None,
    project_id: str = "",
    tenant_id: str = "",
    detail: Optional[dict] = None,
) -> Optional[str]:
    """Open a loop_runs row. Returns its id, or None when tracing is off
    or on any error. Identifiers default from cost.context when omitted.
    Never raises."""
    try:
        # Fill blanks from the billing context (the generic walk_chain
        # caller passes nothing; preflight passes most explicitly).
        if not (spec_id and tenant_id):
            _sid, _tid, _pid, _ten, _stage = _ids_from_cost_context()
            spec_id = spec_id or _sid
            todo_id = todo_id or _tid
            project_id = project_id or _pid
            tenant_id = tenant_id or _ten
            stage = stage or _stage

        from psycopg2.extras import Json  # noqa: PLC0415

        from db import get_cursor  # noqa: PLC0415

        run_id = "lr_" + uuid.uuid4().hex
        with get_cursor() as cur:
            cur.execute(
                "INSERT INTO loop_runs (id, spec_id, todo_id, todo_idx, "
                "project_id, tenant_id, loop_type, stage, outcome, "
                "iteration_count, detail) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'running',0,%s)",
                (
                    run_id, spec_id or "", todo_id or "",
                    (int(todo_idx) if todo_idx is not None else None),
                    project_id or "", tenant_id or "",
                    loop_type, stage or "", Json(detail or {}),
                ),
            )
        return run_id
    except Exception:
        return None


def log_loop_iteration(
    loop_run_id: Optional[str],
    *,
    iteration_number: int,
    passed: bool,
    model: str = "",
    provider: str = "",
    latency_ms: int = 0,
    summary: str = "",
    spec_id: str = "",
    tenant_id: str = "",
    detail: Optional[dict] = None,
) -> None:
    """Append one loop_iterations row + bump the parent's iteration_count.
    No-ops on a falsy id or when tracing is off. Never raises."""
    if not loop_run_id:
        return
    try:
        from psycopg2.extras import Json  # noqa: PLC0415

        from db import get_cursor  # noqa: PLC0415

        with get_cursor() as cur:
            cur.execute(
                "INSERT INTO loop_iterations (loop_run_id, iteration_number, "
                "passed, model, provider, latency_ms, summary, spec_id, "
                "tenant_id, detail) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    loop_run_id, int(iteration_number), bool(passed),
                    (model or "")[:200], (provider or "")[:100],
                    int(latency_ms or 0), (summary or "")[:2000],
                    spec_id or "", tenant_id or "", Json(detail or {}),
                ),
            )
            # Keep the parent's running count fresh for live admin polling.
            cur.execute(
                "UPDATE loop_runs SET iteration_count = %s WHERE id = %s",
                (int(iteration_number), loop_run_id),
            )
    except Exception:
        return


def finish_loop_run(
    loop_run_id: Optional[str],
    *,
    outcome: str,
    iteration_count: Optional[int] = None,
    detail_update: Optional[dict] = None,
) -> None:
    """Close a loop_runs row: set outcome + ended_at, optionally merge
    extra detail. No-ops on a falsy id or when tracing is off. Never
    raises."""
    if not loop_run_id:
        return
    try:
        from psycopg2.extras import Json  # noqa: PLC0415

        from db import get_cursor  # noqa: PLC0415

        with get_cursor() as cur:
            if detail_update:
                cur.execute(
                    "UPDATE loop_runs SET outcome=%s, ended_at=now(), "
                    "iteration_count=COALESCE(%s, iteration_count), "
                    "detail = detail || %s::jsonb WHERE id=%s",
                    (outcome, iteration_count, Json(detail_update), loop_run_id),
                )
            else:
                cur.execute(
                    "UPDATE loop_runs SET outcome=%s, ended_at=now(), "
                    "iteration_count=COALESCE(%s, iteration_count) WHERE id=%s",
                    (outcome, iteration_count, loop_run_id),
                )
    except Exception:
        return
