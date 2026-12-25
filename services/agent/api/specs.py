"""api/specs.py — customer-facing read API for the spec → todos → milestones tree.

Two endpoints:

  GET /api/specs?limit=20
      List the tenant's recent specs. Compact summary per row.

  GET /api/specs/{ref_or_id}
      Full joined view: spec + todos + milestones grouped under their
      todo + last 50 session_events. Either a ref_code (S-A4F2H7)
      or a raw spec id (spec_390612b66c77457e) is accepted.

Tenant scoping
--------------
Both endpoints use `Depends(require_auth)` and scope every query to
`user["tenant_id"]`. We never serve a row from another tenant — the
SQL filters and the dataclass-level checks both enforce it. A user
who guesses someone else's ref_code gets the same 404 as a missing
ref.

Code visibility (judges' finding 25 Dec 2026)
---------------------------------------------
A person whose role lacks view_code (tech_support, the request-only role; unknown / missing role
fails closed) sees only their OWN requests, and the detail view is allow-listed: no diff, file
names, branch, commit, PR URL, code snippets or event payloads. See security/code_visibility.py.

Why this exists
---------------
Slice 6 of the entity-keyed control plane. The customer dashboard
needs one read endpoint that joins the spec→todo→milestone tree +
audit events into a single payload — three round-trips for the
dashboard would be silly when one query plan delivers the lot.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

import db
from api.auth import require_auth
from security import code_visibility as _cv
from v2 import spec as _v2_spec
from v2.orchestration import transitions as _tr

router = APIRouter(prefix="/api/specs", tags=["specs"])


# ─────────────────────────────────────────────────────────────────────
# GET /api/specs — list
# ─────────────────────────────────────────────────────────────────────


@router.get("")
async def list_specs(
    user: dict = Depends(require_auth),
    limit: int = Query(20, ge=1, le=100),
) -> list[dict]:
    tenant_id = user.get("tenant_id") or ""
    if not tenant_id:
        # Authenticated but tenantless = nothing to show.
        return []
    if _cv.session_can_view_code(user):
        rows = db.fetch_all(
            """
            SELECT id, ref_code, state, scope_hint, user_message,
                   created_at, updated_at
              FROM specs
             WHERE tenant_id = %s
             ORDER BY created_at DESC
             LIMIT %s
            """,
            (tenant_id, limit),
        )
    else:
        # Request-only: own requests only.
        keys = _cv.identity_keys(user)
        if not keys:
            return []
        rows = db.fetch_all(
            """
            SELECT id, ref_code, state, scope_hint, user_message,
                   created_at, updated_at
              FROM specs
             WHERE tenant_id = %s
               AND LOWER(phone) = ANY(%s)
             ORDER BY created_at DESC
             LIMIT %s
            """,
            (tenant_id, keys, limit),
        )
    out: list[dict] = []
    for r in rows:
        # Per-spec counts. One extra round-trip per row at N≤100 is
        # acceptable; if this ever shows up in flame graphs, fold it
        # into the parent SELECT via a LATERAL join.
        counts = db.fetch_one(
            """
            SELECT
                (SELECT COUNT(*) FROM todos WHERE spec_id = %s)             AS todos,
                (SELECT COUNT(*) FROM milestones m
                  JOIN todos t ON t.id = m.todo_id
                 WHERE t.spec_id = %s)                                       AS milestones,
                (SELECT COUNT(*) FROM milestones m
                  JOIN todos t ON t.id = m.todo_id
                 WHERE t.spec_id = %s AND m.status = 'failed')               AS failed
            """,
            (r["id"], r["id"], r["id"]),
        ) or {}
        out.append({
            "id": r["id"],
            "ref_code": r.get("ref_code") or "",
            "state": r.get("state") or "",
            "scope_hint": r.get("scope_hint") or "unknown",
            "user_message": (r.get("user_message") or "")[:200],
            "created_at": _isofmt(r.get("created_at")),
            "updated_at": _isofmt(r.get("updated_at")),
            "todo_count": int(counts.get("todos") or 0),
            "milestone_count": int(counts.get("milestones") or 0),
            "failed_milestone_count": int(counts.get("failed") or 0),
        })
    return out


# ─────────────────────────────────────────────────────────────────────
# GET /api/specs/{ref_or_id} — joined view
# ─────────────────────────────────────────────────────────────────────


@router.get("/{ref_or_id}")
async def get_spec_full(
    ref_or_id: str,
    user: dict = Depends(require_auth),
) -> dict:
    tenant_id = user.get("tenant_id") or ""
    if not tenant_id:
        raise HTTPException(status_code=403, detail="No tenant for user")

    spec_id = _resolve_spec_id(ref_or_id, tenant_id)
    if not spec_id:
        raise HTTPException(status_code=404, detail="Spec not found")

    spec_row = _v2_spec.get_spec(spec_id)
    if not spec_row or spec_row.get("tenant_id") != tenant_id:
        # Belt-and-braces: even if _resolve_spec_id returned an id, we
        # check tenant ownership again here. Defense in depth against a
        # future change that loosens the resolver.
        raise HTTPException(status_code=404, detail="Spec not found")

    can_view_code = _cv.session_can_view_code(user)
    if not can_view_code and (spec_row.get("phone") or "").strip().lower() not in set(_cv.identity_keys(user)):
        # Someone else's request: same 404 as a missing one (no existence oracle).
        raise HTTPException(status_code=404, detail="Spec not found")

    todos = _v2_spec.list_todos_for_spec(spec_id) or []
    milestones = _v2_spec.list_milestones_for_spec(spec_id) or []

    # Project name lookup — small dataset, one read.
    projects = {
        p["id"]: p.get("name") or p["id"]
        for p in (db.fetch_all("SELECT id, name FROM projects") or [])
    }

    # Bucket milestones by their parent todo, ordered by spec_seq.
    ms_by_todo: dict[str, list[dict]] = {}
    for m in sorted(milestones, key=lambda r: (r.get("spec_seq") or 9999)):
        ms_by_todo.setdefault(m.get("todo_id") or "", []).append(
            _milestone_dict(m, projects)
        )

    # Recent events from the parent session. Bounded so the payload
    # stays tractable even on long-running specs.
    events = []
    sid = spec_row.get("session_id") or ""
    if sid:
        events = db.fetch_all(
            """
            SELECT id, event_type, actor, actor_id, payload, ts
              FROM session_events
             WHERE session_id = %s
             ORDER BY ts DESC
             LIMIT 50
            """,
            (sid,),
        ) or []

    full = {
        "spec": _spec_dict(spec_row),
        "todos": [
            _todo_dict(t, ms_by_todo.get(t.get("id") or "", []))
            for t in sorted(todos, key=lambda r: (r.get("order_idx") or 0))
        ],
        "events": [_event_dict(e) for e in events],
    }
    return full if can_view_code else _cv.restricted_spec_view(full)


# ─────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────


def _resolve_spec_id(ref_or_id: str, tenant_id: str) -> Optional[str]:
    """Accept either a ref_code (S-A4F2H7 / S-A4F2H7.M3) or a raw
    spec id. Always tenant-scoped."""
    if not ref_or_id:
        return None

    # Ref-code path — covers both spec refs and milestone refs (the
    # dashboard might link to S-XXX.M3; we still render the parent
    # spec, the UI can highlight the milestone).
    parsed = _tr.parse_ref(ref_or_id)
    if parsed:
        lookup = _tr.lookup_ref(ref_or_id, tenant_id)
        return lookup.spec_id if lookup else None

    # Raw spec id — explicit tenant filter.
    row = db.fetch_one(
        "SELECT id FROM specs WHERE id = %s AND tenant_id = %s",
        (ref_or_id, tenant_id),
    )
    return row["id"] if row else None


def _spec_dict(row: dict) -> dict:
    return {
        "id": row.get("id") or "",
        "ref_code": row.get("ref_code") or "",
        "state": row.get("state") or "",
        "scope_hint": row.get("scope_hint") or "unknown",
        "user_message": row.get("user_message") or "",
        "analysis": _coerce_json(row.get("analysis")),
        "acceptance_criteria": _coerce_json(row.get("acceptance_criteria")) or [],
        "generator_model": row.get("generator_model") or "",
        "generator_provider": row.get("generator_provider") or "",
        "approved_at": _isofmt(row.get("approved_at")),
        "approved_by": row.get("approved_by") or "",
        "created_at": _isofmt(row.get("created_at")),
        "updated_at": _isofmt(row.get("updated_at")),
    }


def _todo_dict(row: dict, milestones: list[dict]) -> dict:
    return {
        "id": row.get("id") or "",
        "order_idx": int(row.get("order_idx") or 0),
        "description": row.get("description") or "",
        "acceptance": row.get("acceptance") or "",
        "state": row.get("state") or "pending",
        "project_ids": _coerce_json(row.get("project_ids")) or [],
        "depends_on_todo_id": row.get("depends_on_todo_id"),
        "created_at": _isofmt(row.get("created_at")),
        "updated_at": _isofmt(row.get("updated_at")),
        "milestones": milestones,
    }


def _milestone_dict(row: dict, projects: dict) -> dict:
    data = _coerce_json(row.get("data")) or {}
    err = ""
    if isinstance(data, dict):
        err = (
            data.get("last_error")
            or data.get("plan_error")
            or data.get("blocked_reason")
            or data.get("error")
            or ""
        )
    return {
        "id": row.get("id") or "",
        "ref_code": row.get("ref_code") or "",
        "spec_seq": row.get("spec_seq"),
        "project_id": row.get("project_id") or "",
        "project_name": projects.get(row.get("project_id") or "", ""),
        "todo_id": row.get("todo_id") or "",
        "title": row.get("title") or "",
        "status": row.get("status") or "",
        "pr_url": row.get("pr_url") or "",
        "pr_branch": row.get("pr_branch") or "",
        "error": str(err)[:300],
        "added_at": _isofmt(row.get("added_at")),
        "updated_at": _isofmt(row.get("updated_at")),
    }


def _event_dict(row: dict) -> dict:
    return {
        "id": row.get("id"),
        "event_type": row.get("event_type") or "",
        "actor": row.get("actor") or "",
        "actor_id": row.get("actor_id") or "",
        "payload": _coerce_json(row.get("payload")) or {},
        "ts": _isofmt(row.get("ts")),
    }


def _coerce_json(value: Any) -> Any:
    """JSONB columns come back as either dict/list (psycopg2 RealDict)
    or, on some paths, as raw JSON strings. Normalize so the API
    response is always parsed."""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return None
    return value


def _isofmt(value: Any) -> Optional[str]:
    """Format a datetime / timestamptz consistently for the JSON
    response. None passes through."""
    if value is None:
        return None
    s = str(value)
    return s if s else None
