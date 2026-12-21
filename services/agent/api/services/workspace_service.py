"""
api/services/workspace_service.py — Workspace business logic.

All workspace operations live here. Route handlers call these functions.
No HTTP concepts (Request, Response) — pure business logic.
"""

from identity.resolver import load_json, save_json


def list_workspaces(tenant_id: str | None) -> list[dict]:
    """List workspaces, optionally filtered by tenant."""
    workspaces = load_json("workspaces")
    projects = load_json("projects")

    # 2026-05-11 SECURITY: strict tenant match. Live audit confirmed 0
    # untenanted workspaces, so the legacy `or not tenant_id` fallback
    # is removed (it would have leaked any future untenanted row).
    if tenant_id:
        workspaces = {
            wid: w for wid, w in workspaces.items()
            if w.get("tenant_id") == tenant_id
        }
        # Also scope project enumeration so workspace-id collisions
        # (eg multiple tenants using "default") can't bleed.
        projects = {pid: p for pid, p in projects.items()
                    if p.get("tenant_id") == tenant_id}

    result = []
    for wid, ws in workspaces.items():
        ws_projects = [p for p in projects.values() if (p.get("workspace_id") or "default") == wid]
        ws["id"] = wid
        ws["project_count"] = len(ws_projects)
        result.append(ws)

    return result


def get_workspace(wid: str) -> dict | None:
    """Get a single workspace by ID."""
    workspaces = load_json("workspaces")
    ws = workspaces.get(wid)
    if ws:
        ws["id"] = wid
    return ws


def create_workspace(name: str, tenant_id: str) -> dict:
    """Create a new workspace. Returns the created workspace."""
    import secrets
    from datetime import datetime, timezone

    wid = f"ws_{secrets.token_hex(6)}"
    workspace = {
        "id": wid,
        "name": name,
        "tenant_id": tenant_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    workspaces = load_json("workspaces")
    workspaces[wid] = workspace
    save_json("workspaces", workspaces)

    return workspace


def delete_workspace(wid: str) -> bool:
    """Delete a workspace and its projects. Returns True if deleted."""
    workspaces = load_json("workspaces")
    if wid not in workspaces:
        return False

    projects = load_json("projects")
    # Delete associated projects
    pids_to_delete = [pid for pid, p in projects.items() if p.get("workspace_id") == wid]
    for pid in pids_to_delete:
        del projects[pid]
    save_json("projects", projects)

    del workspaces[wid]
    save_json("workspaces", workspaces)
    return True


def get_workspace_projects(wid: str, tenant_id: str | None = None) -> list[dict]:
    """Get all projects in a workspace."""
    projects = load_json("projects")
    result = []
    for pid, p in projects.items():
        if (p.get("workspace_id") or "default") == wid:
            if tenant_id and p.get("tenant_id") and p.get("tenant_id") != tenant_id:
                continue
            p["id"] = pid
            result.append(p)
    return result
