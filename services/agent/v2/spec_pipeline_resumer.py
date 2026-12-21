"""v2/spec_pipeline_resumer.py — resume the todo pipeline after an
approval decision lands.

The approval-reply handler (v2/approval_reply_handler.py) flips the
session state from `awaiting_approval` back to `executing` and writes
the decision onto session.approval_request. This module is the
follow-up: it re-kicks the todo pipeline so the parked milestone
either runs (approved) or fails-fast and advances (denied).

Resume strategy:
  - approved: just re-fire `_kickoff_todo_v2` at the parked idx. The
    plan-arm gate sees the approval_request with status='approved'
    for the same milestone_id and skips the scan; the executor runs
    the already-written plan.
  - denied: the reply handler already wrote `milestones.status='failed'`
    with the denial reason in milestones.data. We re-fire kickoff at
    the SAME idx; the pipeline sees the failed milestone, the
    after-todo handler records it as todo failure, and advances to
    the next todo.

This module imports spec_pipeline_v2 lazily because of the import-cycle
risk (spec_pipeline_v2 → approval_gate is a one-way edge we don't want
to flip).
"""
from __future__ import annotations

import logging
from typing import Optional

from v2.approval_gate import ApprovalRequest

_log = logging.getLogger(__name__)


async def resume_after_approval_decision(
    *,
    session: dict,
    spec: dict,
    request: ApprovalRequest,
) -> None:
    """Re-kick the todo pipeline at the parked todo. The plan-arm gate
    inside the pipeline reads session.approval_request to decide
    whether to re-scan or skip.
    """
    try:
        from shared import wa_send
        from v2.orchestration.spec_pipeline_v2 import (
            _finalize_per_todo_pipeline_v2,
            _kickoff_todo_v2,
        )
    except Exception as e:
        _log.error("resumer: pipeline import failed: %s", e)
        return

    # ── 2026-06-26: finalize "build round" review gate ──
    # A finalize_build gate parks the session at finalize (after every
    # todo is done), NOT inside a todo. Resuming via _kickoff_todo_v2
    # would re-run a completed todo. Instead re-enter finalize, which is
    # idempotent + re-entrant by design (finalize-lock + DB ground-truth
    # guard); it re-reads session.approval_request and honors the
    # recorded build/skip decision. gate_kind=None (legacy rows) falls
    # through to the original per-todo resume below.
    if (request.gate_kind or "sensitive_scope") == "finalize_build":
        try:
            await _finalize_per_todo_pipeline_v2(session=session, wa_send=wa_send)
        except Exception as e:
            _log.warning(
                "resumer: finalize re-entry raised for sid=%s: %s",
                session.get("id", "")[:14], e,
            )
            raise
        return

    todo_idx = _find_parked_todo_idx(session, request)
    if todo_idx is None:
        _log.warning(
            "resumer: couldn't find parked todo idx for spec=%s milestone=%s",
            request.spec_id, request.milestone_id,
        )
        return

    try:
        await _kickoff_todo_v2(
            session=session,
            spec=spec,
            idx=todo_idx,
            feedback="",
            wa_send=wa_send,
        )
    except Exception as e:
        # ── 2026-05-18 (Phase G: G1) ──
        # Pre-fix: log + return. Approval reply succeeded, customer
        # was told "resuming now", but execution didn't resume — the
        # recovery agent's next tick (30s) was the only safety net.
        # Now: flip session state to 'executing' (so the recovery
        # sweep picks it up faster) and re-raise so the approval-
        # reply handler returns a non-OK response to the approver.
        _log.warning(
            "resumer: _kickoff_todo_v2 raised for sid=%s: %s — flipping "
            "session state so recovery picks it up",
            session.get("id", "")[:14], e,
        )
        try:
            import db as _db_rs
            with _db_rs.get_cursor() as _cur_rs:
                _cur_rs.execute(
                    "UPDATE v2_sessions SET state='executing', "
                    "updated_at=NOW() WHERE id=%s "
                    "AND state NOT IN ('completed','failed','cancelled','expired')",
                    (session.get("id", ""),),
                )
        except Exception as _flip_err:
            _log.warning("resumer: state flip ALSO failed: %s", _flip_err)
        raise


def _find_parked_todo_idx(session: dict, request: ApprovalRequest) -> Optional[int]:
    """Locate the todo index whose milestone matches request.milestone_id.

    Reads the todo_pipeline_v2 state from session.data.
    """
    data = session.get("data") or {}
    if isinstance(data, str):
        import json
        try:
            data = json.loads(data)
        except Exception:
            return None
    v2 = (data or {}).get("todo_pipeline_v2") or {}
    todo_ids = v2.get("todo_ids") or []
    target = (request.todo_id or "").strip()
    if not target:
        return None
    for i, tid in enumerate(todo_ids):
        if tid == target:
            return i
    return None
