"""observability/execution_rounds.py — execution-stage agentic-round telemetry.

unified.py emits ONE kind='agentic_run' row per analysis/planning run so the
per-spec /rounds waste report (api/admin_spec_timeline.summarize_rounds) and the
convergence A/B endpoint can compare reasoning rounds by stage. The EXECUTION
stage (claude_runner.run_claude_code) never emitted one — "execution/discovery
loops are not yet in llm_decisions" — so execution round-waste was invisible.

This module holds the emit so claude_runner keeps only a thin call seam (the
frozen god-file/god-function must not grow the real logic). The row joins to the
spec via session_id: run_claude_code is called with task_id == the spec's
session_id, exactly the value analysis passes as session["id"], and the /rounds
query joins on `session_id = <the spec's session_id>`.

Known limitation: the waste model is not todo-aware yet, so a multi-todo spec
scores its 2nd successful execution run as "rework" (consistent with how
analysis/planning already count per-todo runs). todo_id rides in `decision` so a
later todo-aware model can tell genuine per-todo work apart from same-todo
rework. Best-effort — telemetry must never break the executor, and any failure
is logged (never a bare swallow).
"""
from __future__ import annotations

from observability.logging import get_logger

_log = get_logger("squadcode.execution_rounds")


def record_execution_run(
    *,
    ok: bool,
    error: str = "",
    model: str = "",
    rounds: int = 0,
    in_tok: int = 0,
    out_tok: int = 0,
    session_id: str = "",
    tenant_id: str = "",
    todo_id: str = "",
) -> None:
    """Persist ONE kind='agentic_run', task_type='execution' row for a todo's
    executor loop. Mirrors unified._log_unified_decision. Never raises."""
    try:
        from db import log_llm_decision
        log_llm_decision(
            kind="agentic_run",
            task_type="execution",
            model=model or "",
            input_tokens=int(in_tok or 0),
            output_tokens=int(out_tok or 0),
            session_id=session_id or "",
            tenant_id=tenant_id or "",
            error=error or "",
            decision={
                "ok": bool(ok),
                "rounds": int(rounds or 0),
                "todo_id": todo_id or "",
            },
        )
    except Exception as exc:  # noqa: BLE001
        # Telemetry must never break the executor — but log the swallow.
        _log.warning("execution_rounds emit failed: %s: %s",
                     type(exc).__name__, str(exc)[:200])
