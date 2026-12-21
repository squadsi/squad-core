"""job_queue/durable_hooks.py — the ONLY places the live pipeline touches the
durable queue (week-3). Kept out of the frozen god-modules (code ratchet).

Phase 1 (durable-queue shadow): record SHADOW jobs — the legacy path still
executes; the worker's observer mirrors progress into the job checkpoint.
Phase 2 (durable-queue on): route_pipeline / route_todo turn the two
execution entry points into ENQUEUES when called outside a durable job (the
web, the recovery agent, preview replies, the approval resumer); inside the
worker's job the real body runs. An enqueue failure falls back to the legacy
in-process path (logged) — work is never dropped.
Every hook here is a no-op when the flag is off and NEVER raises into the
caller (they sit on the live customer path).
"""
from __future__ import annotations

import contextvars
import json
import time

from job_queue import durable as dq

_logger = dq._logger


def _v2_data(session: dict) -> dict:
    raw = session.get("data") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as e:
            _logger.warning(f"[durable] session data not JSON: {e}")
            raw = {}
    return (raw or {}).get("todo_pipeline_v2") or {}


def _scope(session: dict) -> dict:
    return {"tenant_id": session.get("tenant_id") or "",
            "workspace_id": session.get("workspace_id") or "",
            "project_id": session.get("project_id") or None}


def shadow_pipeline(session: dict, spec: dict, approved_todos: list) -> None:
    """Spec approved → per-todo pipeline starting (run_per_todo_pipeline_serial_v2)."""
    if dq.mode_for(session.get("tenant_id")) != "shadow":
        return
    try:
        sid = session.get("id") or ""
        spec_id = (spec or {}).get("id") or ""
        dq.enqueue_shadow(
            "spec.pipeline",
            {"sid": sid, "spec_id": spec_id,
             "approved_todo_ids": [t.get("id") for t in (approved_todos or [])
                                   if isinstance(t, dict)]},
            idempotency_key=f"pipeline:{sid}:{spec_id}", **_scope(session))
    except Exception as e:  # noqa: BLE001
        _logger.warning(f"[durable] shadow pipeline record failed: {e}")


def shadow_todo(session: dict, idx: int) -> None:
    """Outermost _kickoff_todo_v2 (lock acquired). Key = session + idx +
    attempt: a retry of the same todo is a NEW job, a dup kickoff a dedup."""
    if dq.mode_for(session.get("tenant_id")) != "shadow":
        return
    try:
        sid = session.get("id") or ""
        att = int((_v2_data(session).get("auto_retry_count") or {}).get(str(idx), 1) or 1)
        dq.enqueue_shadow("spec.todo", {"sid": sid, "idx": idx, "attempt": att},
                          idempotency_key=f"todo:{sid}:{idx}:{att}", **_scope(session))
    except Exception as e:  # noqa: BLE001
        _logger.warning(f"[durable] shadow todo record failed: {e}")


def shadow_spec_gen(session_id: str, tenant_id: str) -> None:
    """enqueue_spec_gen (arq still executes). Full session id in the key —
    unlike the truncated arq _job_id (audit B15)."""
    if dq.mode_for(tenant_id) != "shadow":
        return
    try:
        dq.enqueue_shadow("spec_gen", {"sid": session_id},
                          idempotency_key=f"specgen:{session_id}:{int(time.time() // 60)}",
                          tenant_id=tenant_id or "")
    except Exception as e:  # noqa: BLE001
        _logger.warning(f"[durable] shadow spec_gen record failed: {e}")


# ── phase 2: execution routing (durable-queue on) ────────────────────

def _route(job_type: str, payload: dict, prefix: str, session: dict) -> bool:
    try:
        key = dq.generation_key(prefix)
        job = dq.enqueue(job_type, payload, idempotency_key=key, **_scope(session))
        _logger.info(f"[durable] routed {job_type} sid={str(payload.get('sid'))[:12]} "
                     f"job={job.get('id')} dedup={job.get('_dedup')} key={key}")
        return True
    except Exception as e:  # noqa: BLE001 — never drop work: legacy path runs
        _logger.error(f"[durable] route {job_type} FAILED → legacy in-process: "
                      f"{type(e).__name__}: {str(e)[:200]}")
        return False


def route_pipeline(session: dict, spec: dict, approved_todos: list) -> bool:
    """run_per_todo_pipeline_serial_v2 entry. True ⇒ enqueued, caller returns."""
    m = dq.mode_for(session.get("tenant_id"))
    if m == "shadow":
        shadow_pipeline(session, spec, approved_todos)
        return False
    if m != "on" or dq.in_durable_job():
        return False
    sid = session.get("id") or ""
    spec_id = (spec or {}).get("id") or ""
    payload = {"sid": sid, "spec_id": spec_id,
               "approved_todo_ids": [t.get("id") for t in (approved_todos or [])
                                     if isinstance(t, dict)]}
    return _route("spec.pipeline", payload, f"pipeline:{sid}:{spec_id}", session)


def route_todo(session: dict, spec: dict, idx: int, feedback: str) -> bool:
    """Outermost _kickoff_todo_v2 (before the session lock). True ⇒ enqueued."""
    if dq.mode_for(session.get("tenant_id")) != "on" or dq.in_durable_job():
        return False
    sid = session.get("id") or ""
    att = int((_v2_data(session).get("auto_retry_count") or {}).get(str(idx), 1) or 1)
    payload = {"sid": sid, "spec_id": (spec or {}).get("id") or "", "idx": int(idx),
               "feedback": feedback or "", "attempt": att}
    return _route("spec.todo", payload, f"todo:{sid}:{idx}:{att}", session)


def route_finalize(session: dict) -> bool:
    """_finalize_per_todo_pipeline_v2 entry (push + PR + summary). Finalize is
    re-entrant by design (finalize lock + DB ground-truth guard), so a resumed
    job simply re-enters it. True ⇒ enqueued."""
    if dq.mode_for(session.get("tenant_id")) != "on" or dq.in_durable_job():
        return False
    sid = session.get("id") or ""
    return _route("spec.finalize", {"sid": sid}, f"finalize:{sid}", session)


def detached_context() -> contextvars.Context:
    """Context for a fire-and-forget task spawned FROM a job: not part of the
    job (it would outlive its lease/drain), so in exec mode its kickoff routes
    to the queue as its own durable job instead of running detached."""
    ctx = contextvars.copy_context()
    ctx.run(dq._IN_JOB.set, None)
    return ctx
