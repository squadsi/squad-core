"""api/admin_atlas — admin endpoints for atlas health, rebuild, links.

Phase 7. Read-only inspection + a workspace-rebuild button. Every
endpoint requires admin auth + scopes by tenant_id passed in the
query (not derived from session — admins commonly switch between
tenants for ops).

Endpoints:

  GET  /api/atlas/health/{tenant_id}/{workspace_id}
       Counts per project + kind, link totals, last_indexed_at.

  GET  /api/atlas/links/{tenant_id}/{workspace_id}
       Cross-project link inspector. Filters: ?link_type=, ?project_id=

  POST /api/atlas/rebuild/{project_id}
       Re-runs index_repo + linker for one project. Returns operation
       id for progress polling. Reuses the existing _indexing_operations
       store from admin.py.

NOTHING here ever bypasses tenant scoping — every read goes through
atlas.db.tenant_cursor() which sets the squadcode.tenant_id session
var; RLS enforces.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from .admin import verify_super_admin

router = APIRouter()


@router.get(
    "/api/atlas/health/{tenant_id}/{workspace_id}",
    dependencies=[Depends(verify_super_admin)],
)
def atlas_health(tenant_id: str, workspace_id: str):
    """Per-project + per-kind row counts for atlas in one workspace.

    Returns:
      {
        "tenant_id": "...",
        "workspace_id": "...",
        "nodes_total": N,
        "links_total": M,
        "by_project": [
          {"project_id": "p_a", "endpoint": 12, "db_table": 5, ...},
          ...
        ],
        "links_by_type": {"shares_table": 4, "endpoint_reads_table": 7},
        "last_indexed_at": "ISO8601 of newest indexed_at",
      }

    Empty (no rows) is a valid state — the workspace just hasn't been
    re-indexed since atlas was added.
    """
    if not tenant_id or not workspace_id:
        raise HTTPException(status_code=400, detail="tenant_id + workspace_id required")

    from atlas import db as adb

    with adb.tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT project_id, kind, COUNT(*) AS n
            FROM project_atlas
            WHERE workspace_id = %s
            GROUP BY project_id, kind
            ORDER BY project_id, kind
            """,
            (workspace_id,),
        )
        rows = cur.fetchall() or []

        cur.execute(
            "SELECT MAX(indexed_at) AS last_indexed FROM project_atlas "
            "WHERE workspace_id = %s",
            (workspace_id,),
        )
        last = cur.fetchone()
        last_indexed = last and last.get("last_indexed")

        cur.execute(
            """
            SELECT link_type, COUNT(*) AS n
            FROM project_atlas_links
            WHERE workspace_id = %s
            GROUP BY link_type
            """,
            (workspace_id,),
        )
        link_rows = cur.fetchall() or []

        cur.execute(
            "SELECT COUNT(*) AS n FROM project_atlas WHERE workspace_id = %s",
            (workspace_id,),
        )
        ntot = cur.fetchone()
        cur.execute(
            "SELECT COUNT(*) AS n FROM project_atlas_links WHERE workspace_id = %s",
            (workspace_id,),
        )
        ltot = cur.fetchone()

    by_project: dict[str, dict[str, int]] = {}
    for r in rows:
        by_project.setdefault(r["project_id"], {})[r["kind"]] = int(r["n"])

    return {
        "tenant_id": tenant_id,
        "workspace_id": workspace_id,
        "nodes_total": int((ntot or {}).get("n", 0)),
        "links_total": int((ltot or {}).get("n", 0)),
        "by_project": [
            {"project_id": pid, **counts}
            for pid, counts in sorted(by_project.items())
        ],
        "links_by_type": {r["link_type"]: int(r["n"]) for r in link_rows},
        "last_indexed_at": last_indexed.isoformat() if last_indexed else None,
    }


@router.get(
    "/api/atlas/links/{tenant_id}/{workspace_id}",
    dependencies=[Depends(verify_super_admin)],
)
def atlas_links_list(
    tenant_id: str,
    workspace_id: str,
    link_type: str = "",
    project_id: str = "",
    limit: int = 100,
):
    """List cross-project links with both endpoints' details. Useful
    for ops to inspect what the linker actually produced after a
    reindex pass."""
    if not tenant_id or not workspace_id:
        raise HTTPException(status_code=400, detail="tenant_id + workspace_id required")
    limit = max(1, min(int(limit or 100), 500))

    from atlas import db as adb

    clauses = ["l.workspace_id = %s"]
    args: list = [workspace_id]
    if link_type:
        clauses.append("l.link_type = %s")
        args.append(link_type)
    if project_id:
        clauses.append("(s.project_id = %s OR d.project_id = %s)")
        args.append(project_id)
        args.append(project_id)
    args.append(limit)

    with adb.tenant_cursor(tenant_id) as cur:
        cur.execute(
            f"""
            SELECT l.id, l.link_type, l.confidence, l.evidence_json,
                   s.id AS src_id, s.kind AS src_kind, s.name AS src_name,
                   s.project_id AS src_project, s.repo_name AS src_repo,
                   s.file_path AS src_file, s.line_start AS src_line,
                   d.id AS dst_id, d.kind AS dst_kind, d.name AS dst_name,
                   d.project_id AS dst_project, d.repo_name AS dst_repo,
                   d.file_path AS dst_file, d.line_start AS dst_line
            FROM project_atlas_links l
            JOIN project_atlas s ON s.id = l.src_atlas_id
            JOIN project_atlas d ON d.id = l.dst_atlas_id
            WHERE {' AND '.join(clauses)}
            ORDER BY l.confidence DESC, l.id DESC
            LIMIT %s
            """,
            tuple(args),
        )
        rows = cur.fetchall() or []

    return {
        "tenant_id": tenant_id,
        "workspace_id": workspace_id,
        "count": len(rows),
        "links": [
            {
                "id": r["id"],
                "type": r["link_type"],
                "confidence": float(r["confidence"]),
                "evidence": r["evidence_json"],
                "src": {
                    "id": r["src_id"],
                    "kind": r["src_kind"],
                    "name": r["src_name"],
                    "project": r["src_project"],
                    "repo": r["src_repo"],
                    "file": r["src_file"],
                    "line": r["src_line"],
                },
                "dst": {
                    "id": r["dst_id"],
                    "kind": r["dst_kind"],
                    "name": r["dst_name"],
                    "project": r["dst_project"],
                    "repo": r["dst_repo"],
                    "file": r["dst_file"],
                    "line": r["dst_line"],
                },
            }
            for r in rows
        ],
    }


# Strong-reference holder for in-flight background relink tasks.
# Without this, asyncio.create_task() returns a task whose only reference
# is the local variable inside the route handler — Python's GC will
# collect it the moment the handler returns (documented footgun since
# Python 3.11). Keeping it in a module-level set with a done-callback to
# remove keeps the task alive until completion.
_PENDING_RELINK: set = set()


@router.post(
    "/api/atlas/relink/{tenant_id}/{workspace_id}",
    dependencies=[Depends(verify_super_admin)],
)
async def atlas_relink_workspace(tenant_id: str, workspace_id: str):
    """On-demand atlas link rebuild for one workspace.

    Same logic as the 04:15 UTC cron (`refresh_atlas_links`), but
    targets a single workspace. Returns 202 immediately and runs the
    linker in a background task — for a 24K-node workspace the full
    multi-pass run is well over the 60s ALB proxy timeout (observed
    on Acme 2026-05-17: shares_table + endpoint_reads_table +
    extends finished in ~40s; calls + imports + frontend_calls_endpoint
    got cut off). Caller polls /api/atlas/health to watch link
    counts grow.

    Use when:
      - A new linker pass shipped and you want to backfill immediately
        without waiting for the daily cron.
      - A tenant just reported low-confidence specs because the routing
        signal is sparse (links_total: 0 in /api/atlas/health).
      - You re-indexed a project and want to re-link the workspace.

    Pure DB pass — no clones, no LLM, no Git. Idempotent.
    """
    if not tenant_id or not workspace_id:
        raise HTTPException(status_code=400, detail="tenant_id + workspace_id required")

    # Enqueue via ARQ — the worker awaits the job properly (no
    # FastAPI/asyncio fire-and-forget GC bug that killed the previous
    # asyncio.create_task() version). The worker has a 24h job_timeout
    # so a 1-3 min link_workspace() run cannot be killed by container
    # rotation either.
    try:
        from job_queue.enqueue import _get_pool
        pool = await _get_pool()
        if pool is None:
            raise RuntimeError(
                "ARQ pool unavailable — Redis down? Worker would still "
                "pick this up via the daily 04:15 UTC cron."
            )
        job = await pool.enqueue_job(
            "relink_workspace_job",
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            _job_id=f"relink:{tenant_id[:8]}:{workspace_id[:8]}",
        )
        # arq dedup returns None when a relink for this workspace is already
        # queued/running (e.g. a double-click) — reading job.job_id unguarded
        # 503'd the button (same class as the enqueue_* fix, PR #443).
        # relink_workspace_job is registered keep_result=0 (worker), so None
        # strictly means "already in flight" → treat it as success, not an error.
        job_id = job.job_id if job else None
        print(
            f"[atlas.relink] {('enqueued job=' + job_id) if job_id else 'DEDUP (already queued)'} "
            f"tenant={tenant_id[:18]} workspace={workspace_id[:18]}",
            flush=True,
        )
        return JSONResponse(
            status_code=202,
            content={
                "status": "accepted" if job_id else "already_queued",
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
                "job_id": job_id,
                "message": (
                    "Linker enqueued to ARQ worker. Poll /api/atlas/health "
                    "to watch links_total grow. Typical completion: "
                    "1-3 min for a 20K-node workspace."
                ) if job_id else (
                    "A relink for this workspace is already in progress. "
                    "Poll /api/atlas/health to watch links_total grow."
                ),
            },
        )
    except Exception as e:  # noqa: BLE001
        raise HTTPException(
            status_code=503,
            detail=f"could not enqueue relink job: {e}",
        )


@router.get(
    "/api/atlas/sample-nodes/{tenant_id}/{project_id}",
    dependencies=[Depends(verify_super_admin)],
)
def atlas_sample_nodes(
    tenant_id: str,
    project_id: str,
    kind: str = "file",
    has_http_calls: bool = False,
    limit: int = 5,
):
    """Diagnostic — return sample atlas nodes for a project. Used to
    answer 'is the extractor actually populating attrs.http_calls?'
    without needing DB console access.

    Query string filters:
      kind=file|function|class|endpoint|...  (default 'file')
      has_http_calls=true                    (only nodes with non-empty
                                              attrs.http_calls)
      limit=<int>                            (default 5, max 50)
    """
    from atlas import db as adb
    limit = max(1, min(limit, 50))
    where = "project_id = %s AND kind = %s"
    params: list = [project_id, kind]
    if has_http_calls:
        where += " AND jsonb_array_length(COALESCE(attrs_json->'http_calls', '[]'::jsonb)) > 0"

    with adb.tenant_cursor(tenant_id) as cur:
        cur.execute(
            f"""
            SELECT id, name, file_path, attrs_json
            FROM project_atlas
            WHERE {where}
            ORDER BY id DESC
            LIMIT %s
            """,
            tuple(params) + (limit,),
        )
        rows = cur.fetchall() or []
        # Also count totals + how many have http_calls populated
        cur.execute(
            "SELECT COUNT(*) AS total FROM project_atlas WHERE project_id=%s AND kind=%s",
            (project_id, kind),
        )
        total = (cur.fetchone() or {}).get("total", 0)
        cur.execute(
            """
            SELECT COUNT(*) AS n FROM project_atlas
            WHERE project_id=%s AND kind=%s
              AND jsonb_array_length(COALESCE(attrs_json->'http_calls', '[]'::jsonb)) > 0
            """,
            (project_id, kind),
        )
        with_http = (cur.fetchone() or {}).get("n", 0)

    return {
        "project_id": project_id,
        "kind": kind,
        "total_nodes_of_kind": int(total),
        "nodes_with_http_calls": int(with_http),
        "samples": [
            {
                "id": r["id"],
                "name": r["name"],
                "file_path": r["file_path"],
                "attrs": r["attrs_json"],
            }
            for r in rows
        ],
    }


@router.get(
    "/api/atlas/node/{tenant_id}/{atlas_id}",
    dependencies=[Depends(verify_super_admin)],
)
def atlas_node_detail(tenant_id: str, atlas_id: int):
    """Single-node detail for the link-inspector drill-down."""
    if not tenant_id:
        raise HTTPException(status_code=400, detail="tenant_id required")

    from atlas import db as adb

    with adb.tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT id, tenant_id, workspace_id, project_id, repo_name,
                   kind, name, file_path, line_start, line_end,
                   signature, attrs_json, indexed_at
            FROM project_atlas WHERE id = %s
            """,
            (int(atlas_id),),
        )
        row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="atlas node not found")
    return {
        "id": row["id"],
        "tenant_id": row["tenant_id"],
        "workspace_id": row["workspace_id"],
        "project_id": row["project_id"],
        "repo_name": row["repo_name"],
        "kind": row["kind"],
        "name": row["name"],
        "file_path": row["file_path"],
        "line_start": row["line_start"],
        "line_end": row["line_end"],
        "signature": row["signature"],
        "attrs": row["attrs_json"],
        "indexed_at": row["indexed_at"].isoformat() if row["indexed_at"] else None,
    }
