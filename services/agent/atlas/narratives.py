"""atlas/narratives.py — project + workspace narrative generation.

Phase 5B (2026-05-14). For each project (and each workspace) we
generate a 3-5 sentence flowing-prose description of what it does,
based on a summary of its atlas content + recently-discovered topics.

The narrative is stored as a special atlas node with `kind` set to
`project_summary` or `workspace_summary`. It gets the standard
embedding (when embeddings are on) so atlas_search can match against "what does this project
do" queries. Admin endpoints expose these for the customer-visible
project + workspace pages.

Cost (per AWS pricing):
  - Haiku 4.5 narrative: ~$0.001 per project, ~$0.002 per workspace.
  - Embedding: free.
  - Per workspace (4 projects + 1 workspace summary): ~$0.006 one-time.
  - Daily cron (only when atlas has changed): ~$0.20/month.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

_log = logging.getLogger(__name__)


def regenerate_project_narrative(
    tenant_id: str,
    workspace_id: str,
    project_id: str,
) -> dict[str, Any]:
    """Build a fresh project_summary node for one project.

    Pulls a sample of the project's atlas content (counts by kind +
    representative endpoints, classes, tables + topic labels), runs it
    through Haiku, stores result + embedding.
    """
    from . import db as adb
    from . import summaries as asum

    ctx = _gather_project_context(tenant_id, workspace_id, project_id)
    if not ctx:
        return {"ok": False, "error": "no atlas content for project"}

    description = asum.summarize_node(
        kind="project_summary",
        name=f"project:{project_id}",
        file_path=f"<project {project_id}>",
        signature=None,
        attrs=ctx,
        tenant_id=tenant_id, project_id=project_id,
    )
    if not description:
        return {"ok": False, "error": "summarizer returned empty"}

    embedding = asum.embed_summary(
        description, tenant_id=tenant_id, project_id=project_id,
    )

    # Upsert as a special atlas node. file_path acts as a stable
    # identifier; line_start is unused (set to 0 to match the conflict
    # key's COALESCE(line_start, 0)).
    node = adb.upsert_node(
        tenant_id,
        workspace_id=workspace_id,
        project_id=project_id,
        repo_name="<project>",
        kind="project_summary",
        name=f"project:{project_id}",
        file_path=f"__atlas__/project_summary/{project_id}",
        line_start=0,
        line_end=0,
        signature=None,
        attrs={"source_counts": ctx.get("counts", {})},
        embedding=embedding,
        description=description,
        description_embedding=embedding,  # reuse — narrative IS the description
        auto_embed=False,
        auto_summarize=False,
    )
    return {
        "ok": True,
        "project_id": project_id,
        "description": description,
        "node_id": getattr(node, "id", None),
    }


def regenerate_workspace_narrative(
    tenant_id: str,
    workspace_id: str,
) -> dict[str, Any]:
    """Build a fresh workspace_summary node spanning all projects
    + workspace-wide topics."""
    from . import db as adb
    from . import summaries as asum

    ctx = _gather_workspace_context(tenant_id, workspace_id)
    if not ctx:
        return {"ok": False, "error": "no atlas content for workspace"}

    description = asum.summarize_node(
        kind="workspace_summary",
        name=f"workspace:{workspace_id}",
        file_path=f"<workspace {workspace_id}>",
        signature=None,
        attrs=ctx,
        tenant_id=tenant_id,
    )
    if not description:
        return {"ok": False, "error": "summarizer returned empty"}

    embedding = asum.embed_summary(description, tenant_id=tenant_id)

    # Workspace summary needs to belong SOMEWHERE per the upsert
    # constraint — pick the first project as the parent. The summary
    # represents the workspace, not the project; the project_id is
    # bookkeeping. A future migration could relax this constraint, but
    # the cost of doing so now isn't worth it.
    project_id = (ctx.get("project_ids") or ["<workspace>"])[0]
    node = adb.upsert_node(
        tenant_id,
        workspace_id=workspace_id,
        project_id=project_id,
        repo_name="<workspace>",
        kind="workspace_summary",
        name=f"workspace:{workspace_id}",
        file_path=f"__atlas__/workspace_summary/{workspace_id}",
        line_start=0,
        line_end=0,
        signature=None,
        attrs={"project_ids": ctx.get("project_ids", []),
               "topics": ctx.get("topics", [])},
        embedding=embedding,
        description=description,
        description_embedding=embedding,
        auto_embed=False,
        auto_summarize=False,
    )
    return {
        "ok": True,
        "workspace_id": workspace_id,
        "description": description,
        "node_id": getattr(node, "id", None),
    }


# ── Context gatherers ────────────────────────────────────────────────────


def _gather_project_context(
    tenant_id: str, workspace_id: str, project_id: str,
) -> Optional[dict[str, Any]]:
    """Compact summary of a project's atlas — enough to write a narrative."""
    from . import db as adb
    with adb.tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT kind, COUNT(*) AS n
            FROM project_atlas
            WHERE tenant_id = %s AND workspace_id = %s AND project_id = %s
              AND kind NOT IN ('project_summary', 'workspace_summary', 'topic')
            GROUP BY kind
            ORDER BY n DESC
            """,
            (tenant_id, workspace_id, project_id),
        )
        counts = {r["kind"]: r["n"] for r in (cur.fetchall() or [])}
        if not counts:
            return None

        # Project name + repos.
        cur.execute(
            "SELECT DISTINCT repo_name FROM project_atlas "
            "WHERE tenant_id = %s AND project_id = %s LIMIT 5",
            (tenant_id, project_id),
        )
        repos = [r["repo_name"] for r in (cur.fetchall() or [])]

        # Representative endpoints (with paths).
        cur.execute(
            """
            SELECT name, attrs_json
            FROM project_atlas
            WHERE tenant_id = %s AND workspace_id = %s AND project_id = %s
              AND kind = 'endpoint'
            ORDER BY length(signature) DESC
            LIMIT 15
            """,
            (tenant_id, workspace_id, project_id),
        )
        endpoints = [r["name"] for r in (cur.fetchall() or [])]

        # Top classes (cap to 15 high-value names).
        cur.execute(
            """
            SELECT name FROM project_atlas
            WHERE tenant_id = %s AND workspace_id = %s AND project_id = %s
              AND kind = 'class'
            LIMIT 15
            """,
            (tenant_id, workspace_id, project_id),
        )
        classes = [r["name"] for r in (cur.fetchall() or [])]

        # Top tables.
        cur.execute(
            """
            SELECT name FROM project_atlas
            WHERE tenant_id = %s AND workspace_id = %s AND project_id = %s
              AND kind = 'db_table'
            LIMIT 15
            """,
            (tenant_id, workspace_id, project_id),
        )
        tables = [r["name"] for r in (cur.fetchall() or [])]

        # Topic membership from atlas_topics — the labels associated
        # with this project's nodes give us the domain map.
        cur.execute(
            """
            SELECT t.label, COUNT(*) AS n
            FROM project_atlas pa
            JOIN atlas_topics t ON t.id = pa.topic_id
            WHERE pa.tenant_id = %s AND pa.workspace_id = %s AND pa.project_id = %s
              AND t.label IS NOT NULL
            GROUP BY t.label
            ORDER BY n DESC LIMIT 10
            """,
            (tenant_id, workspace_id, project_id),
        )
        topics = [{"label": r["label"], "count": r["n"]} for r in (cur.fetchall() or [])]

    return {
        "project_id": project_id,
        "repos":      repos,
        "counts":     counts,
        "endpoints":  endpoints[:15],
        "classes":    classes[:15],
        "tables":     tables[:15],
        "topics":     topics,
    }


def _gather_workspace_context(
    tenant_id: str, workspace_id: str,
) -> Optional[dict[str, Any]]:
    """Workspace-level summary: which projects exist, what topics span them."""
    from . import db as adb
    with adb.tenant_cursor(tenant_id) as cur:
        cur.execute(
            """
            SELECT project_id, repo_name, COUNT(*) AS n
            FROM project_atlas
            WHERE tenant_id = %s AND workspace_id = %s
              AND kind NOT IN ('project_summary', 'workspace_summary', 'topic')
            GROUP BY project_id, repo_name
            ORDER BY n DESC
            """,
            (tenant_id, workspace_id),
        )
        per_project = [dict(r) for r in (cur.fetchall() or [])]
        if not per_project:
            return None

        cur.execute(
            "SELECT label, member_count FROM atlas_topics "
            "WHERE tenant_id = %s AND workspace_id = %s "
            "ORDER BY member_count DESC LIMIT 12",
            (tenant_id, workspace_id),
        )
        topics = [dict(r) for r in (cur.fetchall() or [])]

    project_ids = [p["project_id"] for p in per_project]
    return {
        "workspace_id":  workspace_id,
        "projects":      per_project,
        "project_ids":   project_ids,
        "project_count": len(per_project),
        "topics":        topics,
    }
