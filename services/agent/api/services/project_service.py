"""
api/services/project_service.py — Project business logic.

All project CRUD and repo management lives here.
"""

import secrets
from datetime import datetime, timezone

from identity.resolver import load_json, save_json


def list_projects(tenant_id: str | None) -> list[dict]:
    """List projects, optionally filtered by tenant."""
    projects = load_json("projects")

    # 2026-05-11 SECURITY: strict tenant match (see workspace_service).
    if tenant_id:
        projects = {
            pid: p for pid, p in projects.items()
            if p.get("tenant_id") == tenant_id
        }

    result = []
    for pid, p in projects.items():
        p["id"] = pid
        result.append(p)
    return result


def get_project(pid: str) -> dict | None:
    """Get a single project."""
    projects = load_json("projects")
    p = projects.get(pid)
    if p:
        p["id"] = pid
    return p


def create_project(
    name: str,
    workspace_id: str,
    tenant_id: str,
    repos: dict = None,
) -> dict:
    """Create a new project. Returns the created project."""
    pid = f"proj_{secrets.token_hex(6)}"

    project = {
        "id": pid,
        "name": name,
        "workspace_id": workspace_id,
        "tenant_id": tenant_id,
        "repos": repos or {},
        "allowed_tools": [
            "read_file", "list_branches", "search_codebase",
            "create_file", "edit_file", "create_branch",
            "create_pull_request", "request_approval",
        ],
        "requires_approval": ["create_pull_request", "edit_file", "create_file"],
        "default_branch": "main",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    projects = load_json("projects")
    from entitlements import check as _ent_check  # Option B: codebase cap
    _d = _ent_check(tenant_id or "", "codebases", adding=len(repos or {}))
    if repos and not _d.allowed:
        raise ValueError(_d.message)

    # Check duplicate name in same workspace
    for existing_pid, existing in projects.items():
        if existing.get("tenant_id") != tenant_id:
            continue
        if existing.get("workspace_id") != workspace_id:
            continue
        if existing.get("name", "").lower() == name.lower():
            raise ValueError(f"Project '{name}' already exists in this workspace (ID: {existing_pid})")

    projects[pid] = project
    save_json("projects", projects)

    # Create project workspace folder
    try:
        from workspace.project_init import init_project_workspace
        init_project_workspace(pid, name, tenant_id)
    except Exception:
        pass

    return project


def delete_project(pid: str) -> bool:
    """Delete a project. Returns True if deleted."""
    projects = load_json("projects")
    if pid not in projects:
        return False
    del projects[pid]
    save_json("projects", projects)
    return True


def add_repo(pid: str, repo_name: str, full_repo: str) -> dict:
    """Add a repo to a project. Normalizes the URL automatically."""
    from shared_utils import normalize_repo_url
    full_repo = normalize_repo_url(full_repo)

    projects = load_json("projects")
    if pid not in projects:
        raise ValueError(f"Project {pid} not found")

    project = projects[pid]
    if "repos" not in project:
        project["repos"] = {}

    if repo_name in project["repos"]:
        raise ValueError(f"Repo '{repo_name}' already exists in this project")
    from entitlements import check as _ent_check  # Option B: codebase cap
    _d = _ent_check(project.get("tenant_id") or "", "codebases", adding=1)
    if not _d.allowed:
        raise ValueError(_d.message)

    project["repos"][repo_name] = full_repo
    save_json("projects", projects)

    return {"repo_name": repo_name, "full_repo": full_repo}


def remove_repo(pid: str, repo_name: str) -> bool:
    """Remove a repo from a project."""
    projects = load_json("projects")
    if pid not in projects:
        return False
    repos = projects[pid].get("repos", {})
    if repo_name not in repos:
        return False
    del repos[repo_name]
    save_json("projects", projects)
    return True


def check_repo_duplicate(full_repo: str, current_pid: str, tenant_id: str) -> str | None:
    """Check if repo already exists in another project. Returns error message or None."""
    projects = load_json("projects")
    for pid, proj in projects.items():
        if pid == current_pid:
            continue
        if proj.get("tenant_id") != tenant_id:
            continue
        repos = proj.get("repos", {})
        existing_urls = set()
        for v in repos.values():
            if isinstance(v, dict):
                existing_urls.add(v.get("url", "").replace("https://github.com/", "").replace(".git", ""))
            else:
                existing_urls.add(str(v).replace("https://github.com/", "").replace(".git", ""))
        if full_repo in existing_urls:
            return f"Repo already exists in project '{proj.get('name', pid)}'"
    return None
