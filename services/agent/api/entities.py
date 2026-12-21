"""
api/entities.py — Read-only REST endpoints over the entities hierarchy.

Exposes feature/user_story/bug/task/milestone rows and entity_history
for the admin panel. All routes require the X-Admin-Token header
(same auth as the rest of admin.py).

Endpoints:

  GET /api/admin/entities/features
  GET /api/admin/entities/features/{id}
  GET /api/admin/entities/user_stories
  GET /api/admin/entities/user_stories/{id}
  GET /api/admin/entities/bugs
  GET /api/admin/entities/bugs/{id}
  GET /api/admin/entities/tasks
  GET /api/admin/entities/tasks/{id}
  GET /api/admin/entities/milestones
  GET /api/admin/entities/milestones/{id}
  GET /api/admin/entities/{kind}/{id}/children
  GET /api/admin/entities/{kind}/{id}/history
  GET /api/admin/entities/dashboard            (rollup counts + cost)

Filtering on list endpoints (query params):
  ?owner_id=phone        — show only entities owned by this phone
  ?reviewer_id=phone     — show only entities assigned to this reviewer
  ?status=in_progress    — filter by status
  ?project_id=proj_xxx   — filter by target project
  ?tenant_id=tenant_xxx  — scope to a tenant
  ?since=ISO8601         — only entities updated after this timestamp
  ?limit=50              — page size, default 50, max 500

All responses are JSON. Timestamps are ISO 8601 strings. NUMERIC
values are returned as floats. JSONB columns are returned as nested
objects.

Read-only — no POST/PUT/DELETE here. Mutations go through the
session orchestrator and v2.entities.transition() — see f987cbc /
4de1960 for the wiring.
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

import db
from api.admin import verify_super_admin
from v2 import entities as ent

router = APIRouter()

# Hard cap on list responses so the admin UI can't accidentally pull
# 100k rows. If the caller needs more they should paginate via
# `?since=` cursors (newest_at descending).
_LIST_HARD_LIMIT = 500
_LIST_DEFAULT_LIMIT = 50

# Allowed kinds for the polymorphic /{kind}/... routes
_KIND_TO_TABLE = {
    "feature":     "features",
    "user_story":  "user_stories",
    "bug":         "bugs",
    "task":        "tasks",
    "milestone":   "milestones",
}


def _row_to_dict(row) -> dict:
    """Convert a DB row to a JSON-serializable dict.

    NUMERIC columns come back as Decimal which FastAPI's JSONResponse
    rejects — convert to float. Datetimes get .isoformat().
    """
    if row is None:
        return None  # type: ignore[return-value]
    out = dict(row)
    for k, v in list(out.items()):
        if v is None:
            continue
        # Decimal → float
        if hasattr(v, "as_tuple") and hasattr(v, "is_finite"):
            try:
                out[k] = float(v)
            except Exception:
                out[k] = str(v)
        elif isinstance(v, datetime):
            out[k] = v.isoformat()
    return out


def _build_list_query(
    table: str,
    owner_id: Optional[str],
    reviewer_id: Optional[str],
    status: Optional[str],
    project_id: Optional[str],
    tenant_id: Optional[str],
    since: Optional[str],
    limit: int,
) -> tuple[str, list]:
    """Build a parameterized SELECT for the list endpoints.

    Returns (sql, params). The caller passes both to cur.execute.
    Filters are AND-combined; missing filters are skipped entirely.
    """
    where_parts: list[str] = []
    params: list = []

    if owner_id:
        where_parts.append("owner_id = %s")
        params.append(owner_id)
    if reviewer_id:
        where_parts.append("reviewer_id = %s")
        params.append(reviewer_id)
    if status:
        where_parts.append("status = %s")
        params.append(status)
    if project_id:
        where_parts.append("project_id = %s")
        params.append(project_id)
    if tenant_id:
        where_parts.append("tenant_id = %s")
        params.append(tenant_id)
    if since:
        # Tolerate both date-only and full ISO8601
        where_parts.append("updated_at >= %s")
        params.append(since)

    where = " WHERE " + " AND ".join(where_parts) if where_parts else ""
    safe_limit = min(max(1, limit), _LIST_HARD_LIMIT)
    sql = (
        f"SELECT * FROM {table}{where} "
        f"ORDER BY updated_at DESC LIMIT {safe_limit}"
    )
    return sql, params


def _list_entities(
    table: str, kind: str,
    owner_id: Optional[str], reviewer_id: Optional[str],
    status: Optional[str], project_id: Optional[str],
    tenant_id: Optional[str], since: Optional[str], limit: int,
) -> list[dict]:
    sql, params = _build_list_query(
        table, owner_id, reviewer_id, status, project_id, tenant_id, since, limit,
    )
    try:
        with db.get_cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
            return [_row_to_dict(r) for r in rows]
    except Exception as e:
        # Don't leak SQL errors to the client; log and return empty
        print(f"[api/entities] list({kind}) failed: {e}", flush=True)
        raise HTTPException(status_code=500, detail=f"list_failed: {type(e).__name__}")


# ─────────────────────────────────────────────────────────────────
# Feature endpoints
# ─────────────────────────────────────────────────────────────────


@router.get(
    "/api/admin/entities/features",
    dependencies=[Depends(verify_super_admin)],
)
def list_features(
    owner_id: Optional[str] = None,
    reviewer_id: Optional[str] = None,
    status: Optional[str] = None,
    tenant_id: Optional[str] = None,
    since: Optional[str] = None,
    limit: int = Query(_LIST_DEFAULT_LIMIT, ge=1, le=_LIST_HARD_LIMIT),
):
    return {
        "kind": "feature",
        "rows": _list_entities(
            "features", "feature",
            owner_id, reviewer_id, status, None, tenant_id, since, limit,
        ),
    }


@router.get(
    "/api/admin/entities/features/{entity_id}",
    dependencies=[Depends(verify_super_admin)],
)
def get_feature(entity_id: str):
    row = ent.get("feature", entity_id)
    if not row:
        raise HTTPException(status_code=404, detail="feature_not_found")
    return _row_to_dict(row)


# ─────────────────────────────────────────────────────────────────
# User story endpoints
# ─────────────────────────────────────────────────────────────────


@router.get(
    "/api/admin/entities/user_stories",
    dependencies=[Depends(verify_super_admin)],
)
def list_user_stories(
    owner_id: Optional[str] = None,
    reviewer_id: Optional[str] = None,
    status: Optional[str] = None,
    tenant_id: Optional[str] = None,
    since: Optional[str] = None,
    limit: int = Query(_LIST_DEFAULT_LIMIT, ge=1, le=_LIST_HARD_LIMIT),
):
    return {
        "kind": "user_story",
        "rows": _list_entities(
            "user_stories", "user_story",
            owner_id, reviewer_id, status, None, tenant_id, since, limit,
        ),
    }


@router.get(
    "/api/admin/entities/user_stories/{entity_id}",
    dependencies=[Depends(verify_super_admin)],
)
def get_user_story(entity_id: str):
    row = ent.get("user_story", entity_id)
    if not row:
        raise HTTPException(status_code=404, detail="user_story_not_found")
    return _row_to_dict(row)


# ─────────────────────────────────────────────────────────────────
# Bug + task endpoints (sibling shape)
# ─────────────────────────────────────────────────────────────────


@router.get(
    "/api/admin/entities/bugs",
    dependencies=[Depends(verify_super_admin)],
)
def list_bugs(
    owner_id: Optional[str] = None,
    reviewer_id: Optional[str] = None,
    status: Optional[str] = None,
    project_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    since: Optional[str] = None,
    limit: int = Query(_LIST_DEFAULT_LIMIT, ge=1, le=_LIST_HARD_LIMIT),
):
    return {
        "kind": "bug",
        "rows": _list_entities(
            "bugs", "bug",
            owner_id, reviewer_id, status, project_id, tenant_id, since, limit,
        ),
    }


@router.get(
    "/api/admin/entities/bugs/{entity_id}",
    dependencies=[Depends(verify_super_admin)],
)
def get_bug(entity_id: str):
    row = ent.get("bug", entity_id)
    if not row:
        raise HTTPException(status_code=404, detail="bug_not_found")
    return _row_to_dict(row)


@router.get(
    "/api/admin/entities/tasks",
    dependencies=[Depends(verify_super_admin)],
)
def list_tasks(
    owner_id: Optional[str] = None,
    reviewer_id: Optional[str] = None,
    status: Optional[str] = None,
    project_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    since: Optional[str] = None,
    limit: int = Query(_LIST_DEFAULT_LIMIT, ge=1, le=_LIST_HARD_LIMIT),
):
    return {
        "kind": "task",
        "rows": _list_entities(
            "tasks", "task",
            owner_id, reviewer_id, status, project_id, tenant_id, since, limit,
        ),
    }


@router.get(
    "/api/admin/entities/tasks/{entity_id}",
    dependencies=[Depends(verify_super_admin)],
)
def get_task(entity_id: str):
    row = ent.get("task", entity_id)
    if not row:
        raise HTTPException(status_code=404, detail="task_not_found")
    return _row_to_dict(row)


# ─────────────────────────────────────────────────────────────────
# Milestone endpoints
# ─────────────────────────────────────────────────────────────────


@router.get(
    "/api/admin/entities/milestones",
    dependencies=[Depends(verify_super_admin)],
)
def list_milestones(
    owner_id: Optional[str] = None,
    reviewer_id: Optional[str] = None,
    status: Optional[str] = None,
    project_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    since: Optional[str] = None,
    parent_kind: Optional[str] = None,
    parent_id: Optional[str] = None,
    limit: int = Query(_LIST_DEFAULT_LIMIT, ge=1, le=_LIST_HARD_LIMIT),
):
    sql, params = _build_list_query(
        "milestones", owner_id, reviewer_id, status, project_id, tenant_id, since, limit,
    )
    # Inject parent_kind / parent_id filters if provided
    if parent_kind or parent_id:
        extra: list[str] = []
        if parent_kind:
            extra.append("parent_kind = %s")
            params.append(parent_kind)
        if parent_id:
            extra.append("parent_id = %s")
            params.append(parent_id)
        if " WHERE " in sql:
            sql = sql.replace(
                " WHERE ", " WHERE " + " AND ".join(extra) + " AND ", 1,
            )
        else:
            insert_at = sql.find(" ORDER BY")
            sql = sql[:insert_at] + " WHERE " + " AND ".join(extra) + sql[insert_at:]

    try:
        with db.get_cursor() as cur:
            cur.execute(sql, params)
            return {
                "kind": "milestone",
                "rows": [_row_to_dict(r) for r in cur.fetchall()],
            }
    except Exception as e:
        print(f"[api/entities] list(milestones) failed: {e}", flush=True)
        raise HTTPException(status_code=500, detail=f"list_failed: {type(e).__name__}")


@router.get(
    "/api/admin/entities/milestones/{entity_id}",
    dependencies=[Depends(verify_super_admin)],
)
def get_milestone(entity_id: str):
    row = ent.get("milestone", entity_id)
    if not row:
        raise HTTPException(status_code=404, detail="milestone_not_found")
    return _row_to_dict(row)


# ─────────────────────────────────────────────────────────────────
# Children + history (polymorphic by {kind})
# ─────────────────────────────────────────────────────────────────


@router.get(
    "/api/admin/entities/{kind}/{entity_id}/children",
    dependencies=[Depends(verify_super_admin)],
)
def get_children(kind: str, entity_id: str):
    if kind not in _KIND_TO_TABLE:
        raise HTTPException(status_code=400, detail=f"unknown_kind: {kind}")
    if kind == "milestone":
        return {"children": []}  # leaves have no children
    try:
        rows = ent.list_children(kind, entity_id)
        return {
            "parent_kind": kind,
            "parent_id": entity_id,
            "children": [_row_to_dict(r) for r in rows],
        }
    except Exception as e:
        print(f"[api/entities] children({kind}, {entity_id}) failed: {e}", flush=True)
        raise HTTPException(status_code=500, detail=f"children_failed: {type(e).__name__}")


@router.get(
    "/api/admin/entities/{kind}/{entity_id}/history",
    dependencies=[Depends(verify_super_admin)],
)
def get_history(kind: str, entity_id: str, limit: int = Query(50, ge=1, le=500)):
    if kind not in _KIND_TO_TABLE:
        raise HTTPException(status_code=400, detail=f"unknown_kind: {kind}")
    rows = ent.get_history(kind, entity_id, limit=limit)
    return {
        "entity_kind": kind,
        "entity_id": entity_id,
        "history": [_row_to_dict(r) for r in rows],
    }


# ─────────────────────────────────────────────────────────────────
# Dashboard rollup — counts + cost across all 5 tables
# ─────────────────────────────────────────────────────────────────


@router.get(
    "/api/admin/entities/dashboard",
    dependencies=[Depends(verify_super_admin)],
)
def dashboard(tenant_id: Optional[str] = None):
    """High-level counts for the admin landing page.

    Returns per-kind:
      - total rows
      - count by status
      - sum cost_usd
      - sum input_tokens / output_tokens

    Optional ?tenant_id=xxx scopes everything to one tenant. Without
    it the counts are global.
    """
    out: dict = {"per_kind": {}, "tenant_id": tenant_id or "*"}
    try:
        with db.get_cursor() as cur:
            for kind, table in _KIND_TO_TABLE.items():
                where = ""
                params: list = []
                if tenant_id:
                    where = " WHERE tenant_id = %s"
                    params.append(tenant_id)

                cur.execute(
                    f"SELECT COUNT(*) AS total, "
                    f"SUM(cost_usd) AS total_cost, "
                    f"SUM(input_tokens) AS total_in, "
                    f"SUM(output_tokens) AS total_out "
                    f"FROM {table}{where}",
                    params,
                )
                row = cur.fetchone() or {}

                cur.execute(
                    f"SELECT status, COUNT(*) AS cnt FROM {table}{where} "
                    f"GROUP BY status ORDER BY cnt DESC",
                    params,
                )
                by_status = {r["status"]: r["cnt"] for r in cur.fetchall()}

                out["per_kind"][kind] = {
                    "total": row.get("total", 0) or 0,
                    "by_status": by_status,
                    "total_cost_usd": float(row.get("total_cost") or 0),
                    "total_input_tokens": int(row.get("total_in") or 0),
                    "total_output_tokens": int(row.get("total_out") or 0),
                }
    except Exception as e:
        print(f"[api/entities] dashboard failed: {e}", flush=True)
        raise HTTPException(status_code=500, detail=f"dashboard_failed: {type(e).__name__}")
    return out
