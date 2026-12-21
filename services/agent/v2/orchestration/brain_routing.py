"""
v2/orchestration/brain_routing.py — Shared brain-wiring helpers.

Both V1 (session_orchestrator.py, bug-report engine) and V2
(session_orchestrator_v2.py, /task+/feature spec engine) need the
same four helpers to wire the brain into their _handle_new_message
entry points:

  _fetch_recent_history_for_brain
      Pull recent messages from the phone's most recent CLOSED
      session so the brain has context for follow-up detection.

  _projects_dict_to_list
      Convert the orchestrator's {pid: project_dict} shape into the
      [{id, name, repos}] list shape brain.decide() expects.

  _classification_from_brain_hint
      Build a ClassificationResult from a brain hint, validating
      that the pinned project_id is actually in the user's project
      set (never trust a hint for a project the user can't access).

  _handle_new_message wiring (imported directly in each orchestrator):
      The call shape itself is short enough that it lives inline
      at each call site — the helpers above are the reusable parts.

Prior to this module the helpers were duplicated in both
orchestrators. Extracted as part of the PR-6 rollback fix so one
bug in the history lookup doesn't have to be fixed twice.
"""
from __future__ import annotations

import json
import os  # noqa: F401 — imported for potential future env reads
from typing import Optional

from v2 import brain_config as _cfg
from v2.orchestration.message_classifier import ClassificationResult


def _fetch_recent_history_for_brain(phone: str, tenant_id: str) -> list[dict]:
    """Pull the last N messages from this phone's most recent closed
    session within the configured window (SQ_BRAIN_HISTORY_WINDOW_MINUTES).

    Used by the brain to identify follow-ups on a just-cancelled
    conversation (the 2026-04-15 drift bug fix). Returns [] on DB
    error or no recent sessions — brain then treats the message as
    a fresh task. W1/S3: tenant_id is required — no tenant → [] (fail closed).
    """
    if not tenant_id:
        return []
    try:
        import db as _brain_db
        with _brain_db.get_cursor() as _cur:
            _cur.execute(
                """
                SELECT messages
                FROM v2_sessions
                WHERE phone = %s
                  AND tenant_id = %s
                  AND state IN ('cancelled', 'failed', 'expired', 'completed')
                  AND updated_at > NOW() - INTERVAL '%s minutes'
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (
                    phone,
                    tenant_id,
                    _cfg.BRAIN_HISTORY_WINDOW_MINUTES,
                ),
            )
            row = _cur.fetchone()
    except Exception:
        return []

    if not row:
        return []

    msgs = row.get("messages") or []
    if isinstance(msgs, str):
        try:
            msgs = json.loads(msgs)
        except Exception:
            msgs = []

    trimmed: list[dict] = []
    for m in (msgs or [])[-_cfg.BRAIN_HISTORY_MAX_MESSAGES:]:
        trimmed.append({
            "role": m.get("role", "?"),
            "text": (m.get("text") or "")[:_cfg.BRAIN_HISTORY_ENTRY_CHARS],
        })
    return trimmed


def _projects_dict_to_list(projects: dict) -> list[dict]:
    """Convert {pid: project_dict} → [{id, name, repos}] for brain input."""
    out: list[dict] = []
    for pid, p in (projects or {}).items():
        out.append({
            "id": pid,
            "name": p.get("name", pid),
            "repos": p.get("repos", {}),
        })
    return out


def _classification_from_brain_hint(
    hint: dict,
    projects: dict,
) -> Optional[ClassificationResult]:
    """Build a ClassificationResult from a brain hint, or None if invalid.

    Rejects hints whose project_id isn't in the user's current
    project set. The confidence floor comes from
    v2.brain_config.BRAIN_HINT_ACCEPT_FLOOR (env var
    brain-hint-accept-floor, default 0.5). Below that floor the
    hint is discarded and the legacy classifier runs.
    """
    if not hint:
        return None
    pid = (hint.get("project_id") or "").strip()
    if not pid or pid not in (projects or {}):
        return None
    try:
        conf = float(hint.get("confidence", 0) or 0)
    except Exception:
        conf = 0.0
    if conf < _cfg.BRAIN_HINT_ACCEPT_FLOOR:
        return None

    all_pids = [p for p in (hint.get("all_project_ids") or [pid]) if p in projects]
    if not all_pids:
        all_pids = [pid]

    # NOTE (2026-04-18 refactor): ClassificationResult.intent is no
    # longer used for scope decisions — brain owns scope_class
    # separately on session.data.brain_hint. Leave it blank here so
    # nothing downstream mistakes it for an authoritative scope
    # signal.
    return ClassificationResult(
        project_id=pid,
        project_name=(projects[pid] or {}).get("name", pid),
        is_cross_project=len(all_pids) > 1,
        all_project_ids=all_pids,
        intent="",
        confidence=conf,
        needs_clarification=False,
        clarification_question="",
        reasoning=(hint.get("reasoning") or "brain routing hint")[:500],
    )


__all__ = [
    "_fetch_recent_history_for_brain",
    "_projects_dict_to_list",
    "_classification_from_brain_hint",
]
