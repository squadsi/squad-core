"""
DEPRECATED 2026-04-28 — write path FROZEN. Founder mandate: only
spec / todo / milestone are canonical units. Every `kind` accepted
by `create()` and `transition()` here (`feature`, `user_story`,
`bug`, `task`, plus `milestone` with parent_kind=bug|task) routes
into legacy tables. Use `v2/spec.py` instead — it writes to the
canonical specs/todos/milestones tables (where milestones carry
`todo_id` rather than `(parent_kind, parent_id)`).

Reads still work so the admin entity browser can render historical
rows for audit. `create()` and `transition()` raise
LegacyDisabledError. Reads (`get`, `list_children`, etc.) are
intentionally NOT blocked.

v2/entities.py — CRUD + state transitions for the 5-level work hierarchy.

Hierarchy (see alembic/versions/021_entities_hierarchy.py):

    feature
      └── user_story       (parent_id → features.id, optional)
            ├── bug        (parent_id → user_stories.id, optional)
            │     └── milestone  (parent_kind='bug', parent_id → bugs.id)
            └── task       (parent_id → user_stories.id, optional)
                  └── milestone  (parent_kind='task', parent_id → tasks.id)

Rules enforced by the DB:
  - Status enums per kind (CHECK constraint)
  - parent_id FKs with ON DELETE CASCADE
  - progress_pct in [0, 100]
  - Rollup triggers cascade status + progress from milestones upward
  - entity_history writes automatically on every status/progress change

This module does NOT reimplement rollup logic. It just writes the leaf
(typically milestone) state and lets Postgres triggers do the rest.

All functions return plain dicts so callers don't need to know about the
DB row shape. None of the functions raise on DB errors — they return
None or an empty list and log the error. Caller must check.
"""
from __future__ import annotations

import json
import uuid
from typing import Any, Optional

from psycopg2.extras import Json

import db  # project-level db helper with get_cursor()
from v2.legacy_guard import block_legacy_write, emit_deprecation_banner

emit_deprecation_banner(__name__, replacement="v2/spec.py")

# Valid status values per entity kind — mirrors the CHECK constraints in
# the migration. If the migration changes, update this too.
_STATUS_VALUES: dict[str, set[str]] = {
    "feature": {
        "intake", "decomposing", "decomposed",
        "in_progress", "complete", "cancelled", "failed",
    },
    "user_story": {
        "intake", "planning", "in_progress",
        "complete", "cancelled", "failed",
    },
    "bug": {
        "intake", "analyzing", "analysis_ready", "analysis_approved",
        "analysis_revised", "planning", "plan_ready", "plan_approved",
        "plan_revised", "executing", "in_progress",
        "complete", "cancelled", "failed",
    },
    "task": {
        "intake", "analyzing", "analysis_ready", "analysis_approved",
        "analysis_revised", "planning", "plan_ready", "plan_approved",
        "plan_revised", "executing", "in_progress",
        "complete", "cancelled", "failed",
    },
    "milestone": {
        "intake", "analyzing", "analysis_ready", "analysis_approved",
        "analysis_revised", "planning", "plan_ready", "plan_approved",
        "plan_revised", "executing",
        "complete", "cancelled", "skipped", "failed",
    },
}

# Map each entity kind to its table name.
_TABLE: dict[str, str] = {
    "feature":    "features",
    "user_story": "user_stories",
    "bug":        "bugs",
    "task":       "tasks",
    "milestone":  "milestones",
}

# Column set common to every entity table — shared via the migration's
# _COMMON_COLUMNS constant. If you add or remove a column in the
# migration, mirror it here so the SELECT projection stays in sync.
_COMMON_COLS = (
    "id owner_id reviewer_id project_id repo_id tenant_id workspace_id "
    "title original_text language analysis plan summary pr_url pr_branch "
    "commit_sha status progress_pct added_at updated_at solved_at "
    "reopened_at input_tokens output_tokens cost_usd session_id data"
).split()

# Tables that have a parent_id column. Features do not (they're the top
# of the hierarchy). Milestones have both parent_kind and parent_id.
_HAS_PARENT_ID = {"user_story", "bug", "task", "milestone"}


class EntityError(Exception):
    """Raised for invalid entity operations (unknown kind, bad status)."""


def _new_id(kind: str) -> str:
    """Prefixed UUID so admin panel IDs are self-documenting."""
    prefix = {
        "feature":    "feat",
        "user_story": "us",
        "bug":        "bug",
        "task":       "tsk",
        "milestone":  "ms",
    }[kind]
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _validate_status(kind: str, status: str) -> None:
    if kind not in _STATUS_VALUES:
        raise EntityError(f"unknown entity kind: {kind!r}")
    if status not in _STATUS_VALUES[kind]:
        raise EntityError(
            f"invalid status {status!r} for {kind}; "
            f"allowed: {sorted(_STATUS_VALUES[kind])}"
        )


# ═══════════════════════════════════════════════════════════════════════
# Create
# ═══════════════════════════════════════════════════════════════════════


def create(
    kind: str,
    *,
    owner_id: str,
    original_text: str,
    title: str = "",
    parent_id: Optional[str] = None,
    parent_kind: Optional[str] = None,          # milestones only
    project_id: Optional[str] = None,
    repo_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    workspace_id: Optional[str] = None,
    reviewer_id: Optional[str] = None,
    language: str = "en",
    session_id: Optional[str] = None,
    status: Optional[str] = None,
    data: Optional[dict] = None,
) -> Optional[dict]:
    """DEPRECATED — raises LegacyDisabledError. See module docstring.
    Use v2.spec.create_spec / create_todo / create_milestone_for_todo.
    """
    block_legacy_write(_TABLE.get(kind, f"<unknown:{kind}>"), f"entities.create({kind})")
    if kind not in _TABLE:
        raise EntityError(f"unknown entity kind: {kind!r}")

    if status is None:
        status = "intake" if kind in ("feature", "user_story") else "analyzing"
    _validate_status(kind, status)

    if kind == "milestone":
        if parent_kind not in ("bug", "task"):
            raise EntityError(
                "milestone requires parent_kind in {'bug','task'}"
            )
        if not parent_id:
            raise EntityError("milestone requires parent_id")

    row_id = _new_id(kind)
    table = _TABLE[kind]

    cols = [
        "id", "owner_id", "original_text", "title",
        "project_id", "repo_id", "tenant_id", "workspace_id",
        "reviewer_id", "language", "session_id", "status",
    ]
    vals: list[Any] = [
        row_id, owner_id, original_text, title,
        project_id, repo_id, tenant_id, workspace_id,
        reviewer_id, language, session_id, status,
    ]

    if kind in _HAS_PARENT_ID:
        cols.append("parent_id")
        vals.append(parent_id)
    if kind == "milestone":
        cols.append("parent_kind")
        vals.append(parent_kind)
    if data is not None:
        cols.append("data")
        vals.append(Json(data))

    placeholders = ", ".join(["%s"] * len(vals))
    col_list = ", ".join(cols)
    returning = ", ".join(_return_columns(kind))

    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"INSERT INTO {table} ({col_list}) VALUES ({placeholders}) "
                f"RETURNING {returning}",
                vals,
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        print(f"[entities] create({kind}) failed: {e}", flush=True)
        return None


def _return_columns(kind: str) -> list[str]:
    """Which columns to SELECT/RETURN for this kind."""
    cols = list(_COMMON_COLS)
    if kind in _HAS_PARENT_ID:
        cols.append("parent_id")
    if kind == "milestone":
        cols.append("parent_kind")
    return cols


# ═══════════════════════════════════════════════════════════════════════
# Read
# ═══════════════════════════════════════════════════════════════════════


def get(kind: str, entity_id: str) -> Optional[dict]:
    """Fetch a single row by id. Returns None if not found."""
    if kind not in _TABLE:
        raise EntityError(f"unknown entity kind: {kind!r}")
    table = _TABLE[kind]
    cols = ", ".join(_return_columns(kind))
    try:
        with db.get_cursor() as cur:
            cur.execute(f"SELECT {cols} FROM {table} WHERE id = %s", (entity_id,))
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        print(f"[entities] get({kind}, {entity_id}) failed: {e}", flush=True)
        return None


def list_children(parent_kind: str, parent_id: str) -> list[dict]:
    """Return the direct children of a parent entity.

      feature     → user_stories rows
      user_story  → bugs + tasks rows (combined, each tagged with 'kind')
      bug/task    → milestones rows
    """
    if parent_kind == "feature":
        return _list_table("user_story", where="parent_id = %s", params=(parent_id,))

    if parent_kind == "user_story":
        bugs = _list_table("bug", where="parent_id = %s", params=(parent_id,))
        tasks = _list_table("task", where="parent_id = %s", params=(parent_id,))
        for b in bugs:
            b["_kind"] = "bug"
        for t in tasks:
            t["_kind"] = "task"
        combined = bugs + tasks
        combined.sort(key=lambda r: r.get("added_at") or "")
        return combined

    if parent_kind in ("bug", "task"):
        return _list_table(
            "milestone",
            where="parent_kind = %s AND parent_id = %s",
            params=(parent_kind, parent_id),
        )

    raise EntityError(f"unknown parent_kind: {parent_kind!r}")


def _list_table(kind: str, where: str, params: tuple) -> list[dict]:
    table = _TABLE[kind]
    cols = ", ".join(_return_columns(kind))
    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"SELECT {cols} FROM {table} WHERE {where} ORDER BY added_at",
                params,
            )
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        print(f"[entities] _list_table({kind}) failed: {e}", flush=True)
        return []


def list_by_owner(kind: str, owner_id: str, limit: int = 50) -> list[dict]:
    return _list_table(
        kind,
        where="owner_id = %s",
        params=(owner_id,),
    )[:limit]


def list_by_reviewer(kind: str, reviewer_id: str, limit: int = 50) -> list[dict]:
    return _list_table(
        kind,
        where="reviewer_id = %s",
        params=(reviewer_id,),
    )[:limit]


def list_pending_review(kind: str, limit: int = 50) -> list[dict]:
    """Entities currently waiting on reviewer action."""
    return _list_table(
        kind,
        where="status IN ('analysis_ready', 'plan_ready')",
        params=(),
    )[:limit]


# ═══════════════════════════════════════════════════════════════════════
# Update — status transition
# ═══════════════════════════════════════════════════════════════════════


def transition(
    kind: str,
    entity_id: str,
    new_status: str,
    *,
    changed_by: str = "system",
    reason: str = "",
    analysis: Optional[str] = None,
    plan: Optional[str] = None,
    summary: Optional[str] = None,
    pr_url: Optional[str] = None,
    pr_branch: Optional[str] = None,
    commit_sha: Optional[str] = None,
    input_tokens: Optional[int] = None,
    output_tokens: Optional[int] = None,
    cost_usd: Optional[float] = None,
    reviewer_id: Optional[str] = None,
    progress_pct: Optional[float] = None,
) -> Optional[dict]:
    """DEPRECATED — raises LegacyDisabledError. Use v2.spec for the
    canonical hierarchy. See module docstring.
    """
    block_legacy_write(_TABLE.get(kind, f"<unknown:{kind}>"), f"entities.transition({kind})")
    if kind not in _TABLE:
        raise EntityError(f"unknown entity kind: {kind!r}")
    _validate_status(kind, new_status)

    table = _TABLE[kind]

    # Build the SET clause dynamically — only update fields the caller passed.
    set_parts = ["status = %s", "updated_at = NOW()"]
    vals: list[Any] = [new_status]

    # Stash changed_by + reason in data JSONB so the history trigger
    # can read them. We merge with existing data instead of overwriting.
    set_parts.append(
        "data = data || jsonb_build_object('_changed_by', %s, '_change_reason', %s)"
    )
    vals.extend([changed_by, reason])

    # Progress — milestones typically go 0 → 100 on complete; parents
    # are set by triggers.
    if progress_pct is not None:
        set_parts.append("progress_pct = %s")
        vals.append(progress_pct)
    elif kind == "milestone":
        # Auto-set milestone progress based on status
        if new_status == "complete":
            set_parts.append("progress_pct = 100")
        elif new_status in ("cancelled", "skipped", "failed"):
            set_parts.append("progress_pct = 0")

    # Content fields — only update if the caller provided them
    for field, value in [
        ("analysis", analysis),
        ("plan", plan),
        ("summary", summary),
        ("pr_url", pr_url),
        ("pr_branch", pr_branch),
        ("commit_sha", commit_sha),
        ("reviewer_id", reviewer_id),
    ]:
        if value is not None:
            set_parts.append(f"{field} = %s")
            vals.append(value)

    # Token / cost deltas are ADDED to the current value so history can
    # capture them per transition.
    if input_tokens is not None:
        set_parts.append("input_tokens = input_tokens + %s")
        vals.append(int(input_tokens))
    if output_tokens is not None:
        set_parts.append("output_tokens = output_tokens + %s")
        vals.append(int(output_tokens))
    if cost_usd is not None:
        set_parts.append("cost_usd = cost_usd + %s")
        vals.append(float(cost_usd))

    # Timestamps for terminal states
    if new_status == "complete":
        set_parts.append("solved_at = COALESCE(solved_at, NOW())")
    elif new_status == "analyzing":
        # Only set reopened_at if we were already past intake (real reopen)
        set_parts.append(
            "reopened_at = CASE WHEN solved_at IS NOT NULL THEN NOW() ELSE reopened_at END"
        )

    set_clause = ", ".join(set_parts)
    vals.append(entity_id)
    returning = ", ".join(_return_columns(kind))

    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"UPDATE {table} SET {set_clause} WHERE id = %s RETURNING {returning}",
                vals,
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        print(f"[entities] transition({kind}, {entity_id}, {new_status}) failed: {e}", flush=True)
        return None


# ═══════════════════════════════════════════════════════════════════════
# History
# ═══════════════════════════════════════════════════════════════════════


def get_history(kind: str, entity_id: str, limit: int = 50) -> list[dict]:
    """Return the audit trail for one entity, newest first."""
    try:
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT id, entity_kind, entity_id,
                       from_status, to_status,
                       from_progress, to_progress,
                       changed_at, changed_by, reason,
                       tokens_in, tokens_out, cost_usd, data
                FROM entity_history
                WHERE entity_kind = %s AND entity_id = %s
                ORDER BY changed_at DESC
                LIMIT %s
                """,
                (kind, entity_id, limit),
            )
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        print(f"[entities] get_history({kind}, {entity_id}) failed: {e}", flush=True)
        return []


def decompose_milestones_from_analysis(
    analysis_text: str,
    *,
    parent_kind: str,
    parent_id: str,
    owner_id: str,
    project_id: str,
    tenant_id: str = "",
    workspace_id: str = "",
    session_id: str = "",
    existing_milestone_ids: list[str] | None = None,
) -> list[str]:
    """Parse analysis text for distinct work streams and create one
    milestone per stream. Returns list of milestone IDs.

    Detection: looks for markdown headers like "### Backend Changes",
    "### Frontend Changes", "### Database Migration", etc. Each distinct
    header becomes a milestone with a descriptive title.

    If only one stream is found, keeps the existing single milestone
    (no-op). If multiple streams are found, repurposes the first existing
    milestone and creates additional ones.

    Called AFTER analysis completes, BEFORE showing to user.
    """
    import re

    # Extract the LAYER name (Backend/Frontend/etc.) from ### headers.
    # Handles many formats the LLM produces:
    #   ### Backend Changes
    #   ### 1. Backend — Add service method
    #   ### Frontend
    #   ### 5. Frontend — Create component
    _KNOWN_LAYERS = {
        "backend", "frontend", "panel", "api", "database", "migration",
        "ui", "server", "client", "infrastructure", "config",
    }

    _HEADER_RE = re.compile(r'^###\s+(.+)$', re.MULTILINE)

    # Collect unique layers from all ### headers
    seen_layers: list[str] = []
    for m in _HEADER_RE.finditer(analysis_text):
        header = m.group(1).strip()
        # Extract the layer keyword — strip leading numbers, dots, etc.
        # "1. Backend — Add service method" → "Backend"
        _cleaned = re.sub(r'^[\d.)\s]+', '', header)
        _first_word = _cleaned.split()[0].rstrip("—:-").lower() if _cleaned.split() else ""
        if _first_word in _KNOWN_LAYERS and _first_word not in [l.lower() for l in seen_layers]:
            seen_layers.append(_first_word.capitalize())

    streams = seen_layers

    if len(streams) < 2:
        # Single stream or no clear decomposition — keep existing milestone
        return list(existing_milestone_ids or [])

    # Multiple streams detected — create milestones
    existing = list(existing_milestone_ids or [])
    result_ids: list[str] = []

    for i, stream_name in enumerate(streams):
        if i == 0 and existing:
            # Repurpose first existing milestone — update its title
            ms_id = existing[0]
            try:
                transition(
                    "milestone", ms_id,
                    new_status="analyzing",
                    changed_by="decomposer",
                    reason=f"Decomposed: {stream_name}",
                )
                # Update title via direct SQL (transition doesn't change title)
                with db.get_cursor() as cur:
                    cur.execute(
                        "UPDATE milestones SET title = %s WHERE id = %s",
                        (f"{stream_name} — {session_id[:8]}", ms_id),
                    )
                result_ids.append(ms_id)
                print(
                    f"[entities] Milestone {ms_id[:12]} repurposed: {stream_name}",
                    flush=True,
                )
            except Exception as e:
                print(f"[entities] Repurpose failed: {e}", flush=True)
                result_ids.append(ms_id)
            continue

        # Create new milestone for this stream
        ms = create(
            "milestone",
            owner_id=owner_id,
            original_text=stream_name,
            title=f"{stream_name} — {session_id[:8]}",
            parent_kind=parent_kind,
            parent_id=parent_id,
            project_id=project_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            session_id=session_id,
            status="analyzing",
        )
        if ms:
            result_ids.append(ms["id"])
            print(
                f"[entities] Created milestone {ms['id'][:12]}: {stream_name}",
                flush=True,
            )

    # Delete leftover existing milestones that weren't repurposed
    for old_id in existing[1:]:
        try:
            transition(
                "milestone", old_id,
                new_status="cancelled",
                changed_by="decomposer",
                reason="Replaced by decomposed milestones",
            )
        except Exception:
            pass

    return result_ids


__all__ = [
    "EntityError",
    "create",
    "get",
    "list_children",
    "list_by_owner",
    "list_by_reviewer",
    "list_pending_review",
    "transition",
    "get_history",
    "decompose_milestones_from_analysis",
]
