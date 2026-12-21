"""
routers/vibe_files.py — VibeCoding file APIs.
  GET/PUT /api/projects/{pid}/vibe-files
  GET/PUT /api/workspaces/{wid}/vibe-files
  GET/PUT /api/workspaces/{wid}/vibe-files/{filename}
  POST    /api/workspaces/{wid}/regenerate-context
  GET     /api/workspaces/{wid}/vibe-file  (legacy)
Extracted from api/admin.py — logic unchanged.
"""
import asyncio
import os
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request

from api.admin import get_tenant_id_from_session, get_tenant_id_required
from identity.resolver import load_json
from routers.auth import verify_admin_token

router = APIRouter()

ALLOWED_VIBE_FILES           = {"CLAUDE.md", "AGENTS.md", "README.md", "SKILLS.md"}
ALLOWED_WORKSPACE_VIBE_FILES = {"CLAUDE.md", "SKILLS.md", "AGENTS.md", "REASONING.md", "MEMORY.md"}


def _get_workspace_path(wid: str, tenant_id: str = None) -> Path:
    """Get tenant-aware workspace path."""
    from workspace.project_init import get_workspace_path
    return get_workspace_path(wid, tenant_id)


def _get_project_path(pid: str, tenant_id: str = None) -> Path:
    """Get tenant-aware project path."""
    from workspace.project_init import get_project_path
    return get_project_path(pid, tenant_id)


# ── Skill-generator preview (measurement tool) ────────────────────────
@router.get("/api/projects/{pid}/skills-preview", dependencies=[Depends(verify_admin_token)])
def api_skills_preview(pid: str, request: Request):
    """Run the skill generator LIVE against the project's current index and return
    the SKILLS.md it WOULD produce — a measurement tool to inspect generator
    quality on demand, without waiting for a re-index. No store write."""
    from api.admin import require_project_in_tenant
    require_project_in_tenant(request, pid)  # Day-0 hotfix: tenant guard
    import db as _db
    proj = _db.get_by_id("projects", pid) or {}
    if not proj:
        raise HTTPException(status_code=404, detail="project not found")
    try:
        from indexer.skill_generator import generate_skill_md
        content = generate_skill_md(pid, proj) or ""
    except Exception as e:  # noqa: BLE001
        raise HTTPException(
            status_code=500,
            detail=f"generation failed: {type(e).__name__}: {str(e)[:200]}") from e
    return {"ok": True, "project_id": pid, "name": proj.get("name", ""),
            "length": len(content), "content": content}


# ── Project vibe files ────────────────────────────────────────────────
@router.get("/api/projects/{pid}/vibe-files", dependencies=[Depends(verify_admin_token)])
def api_list_vibe_files(pid: str, request: Request):
    """Returns list of existing VibeCoding files for the project"""
    from workspace.store import file_exists as store_exists
    from workspace.store import read_file as store_read

    tenant_id = get_tenant_id_required(request)

    files = []
    for fname in ALLOWED_VIBE_FILES:
        exists = store_exists(tenant_id, "project", pid, fname)
        content = store_read(tenant_id, "project", pid, fname) if exists else ""
        files.append({
            "name":    fname,
            "exists":  exists,
            "size":    len(content.encode("utf-8")) if content else 0,
            "content": content,
        })
    return {"files": files}


@router.put("/api/projects/{pid}/vibe-files/{filename}", dependencies=[Depends(verify_admin_token)])
async def api_save_vibe_file(pid: str, filename: str, request: Request):
    if filename not in ALLOWED_VIBE_FILES:
        raise HTTPException(400, f"File '{filename}' not allowed")

    tenant_id = get_tenant_id_required(request)
    body = await request.json()
    from security.secret_redactor import redact_text
    content = redact_text(body.get("content", ""))

    proj_dir = _get_project_path(pid, tenant_id)
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / filename).write_text(content, encoding="utf-8")
    from workspace.store import write_file as store_write
    store_write(tenant_id, "project", pid, filename, content)
    return {"ok": True, "message": f"{filename} saved ({len(content)} chars)"}


# ── Workspace vibe files ──────────────────────────────────────────────
@router.get("/api/workspaces/{wid}/vibe-files", dependencies=[Depends(verify_admin_token)])
def api_list_workspace_vibe_files(wid: str, request: Request):
    """List all workspace-level context files."""
    from workspace.store import file_exists as store_exists
    from workspace.store import read_file as store_read

    tenant_id = get_tenant_id_required(request)

    files = []
    for fname in ALLOWED_WORKSPACE_VIBE_FILES:
        exists = store_exists(tenant_id, "workspace", wid, fname)
        content = store_read(tenant_id, "workspace", wid, fname) if exists else ""
        files.append({
            "name":    fname,
            "exists":  exists,
            "size":    len(content.encode("utf-8")) if content else 0,
            "content": content,
        })
    return {"files": files}


@router.get("/api/workspaces/{wid}/vibe-files/{filename}", dependencies=[Depends(verify_admin_token)])
def api_get_workspace_vibe_file(wid: str, filename: str, request: Request):
    if filename not in ALLOWED_WORKSPACE_VIBE_FILES:
        raise HTTPException(status_code=400, detail=f"File not allowed: {filename}")

    from workspace.store import file_exists as store_exists
    from workspace.store import read_file as store_read

    tenant_id = get_tenant_id_required(request)
    exists = store_exists(tenant_id, "workspace", wid, filename)

    return {
        "name":    filename,
        "exists":  exists,
        "content": store_read(tenant_id, "workspace", wid, filename) if exists else "",
    }


@router.put("/api/workspaces/{wid}/vibe-files/{filename}", dependencies=[Depends(verify_admin_token)])
async def api_save_workspace_vibe_file(wid: str, filename: str, request: Request):
    if filename not in ALLOWED_WORKSPACE_VIBE_FILES:
        raise HTTPException(status_code=400, detail=f"File not allowed: {filename}")

    tenant_id = get_tenant_id_required(request)
    body = await request.json()
    from security.secret_redactor import redact_text
    content = redact_text(body.get("content", ""))

    ws_dir = _get_workspace_path(wid, tenant_id)
    ws_dir.mkdir(parents=True, exist_ok=True)
    fp = ws_dir / filename
    fp.write_text(content, encoding="utf-8")
    from workspace.store import write_file as store_write
    store_write(tenant_id, "workspace", wid, filename, content)
    return {"ok": True, "message": f"{filename} saved ({len(content)} chars)"}


@router.post("/api/workspaces/{wid}/regenerate-context", dependencies=[Depends(verify_admin_token)])
async def api_regenerate_workspace_context(wid: str, request: Request):
    """
    Re-generates all workspace vibe files (CLAUDE.md, AGENTS.md, SKILLS.md, REASONING.md)
    from latest indexed data.
    Uses workspace_updater.regenerate_workspace_files — the single source of truth.
    """
    from workspace.workspace_updater import regenerate_workspace_files

    tenant_id = get_tenant_id_required(request)

    # 2026-05-11 SECURITY: tenant-scope the workspace-project lookup.
    # Pre-fix `workspace_id == wid` alone matched cross-tenant projects
    # (eg multiple tenants both using wid="default"), so a caller could
    # regenerate ANY workspace's vibe files by guessing the id.
    all_projects = load_json("projects")
    ws_projects  = {pid: p for pid, p in all_projects.items()
                    if (p.get("workspace_id") or "default") == wid
                       and p.get("tenant_id") == tenant_id}
    if not ws_projects:
        raise HTTPException(status_code=404, detail=f"No projects found for workspace: {wid}")

    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(
        None, regenerate_workspace_files, wid, tenant_id
    )

    # Return updated files with content
    from workspace.store import file_exists as store_exists
    from workspace.store import read_file as store_read

    files = []
    for fname in ALLOWED_WORKSPACE_VIBE_FILES:
        exists = store_exists(tenant_id, "workspace", wid, fname)
        content = store_read(tenant_id, "workspace", wid, fname) if exists else ""
        files.append({
            "name":    fname,
            "exists":  exists,
            "size":    len(content.encode("utf-8")) if content else 0,
            "content": content,
        })

    return {"ok": True, "updated": result.get("files_updated", []), "files": files}


# ── Project context regeneration ──────────────────────────────────────
@router.post("/api/projects/{pid}/regenerate-context", dependencies=[Depends(verify_admin_token)])
async def api_regenerate_project_context(pid: str, request: Request):
    """
    Re-generates project context files (CLAUDE.md, README.md, AGENTS.md)
    from latest indexed data using AI.
    """
    from identity.resolver import load_json
    from indexer.context_builder import update_project_context_files

    tenant_id = get_tenant_id_required(request)

    all_projects = load_json("projects")
    project = all_projects.get(pid)
    if not project:
        raise HTTPException(status_code=404, detail=f"Project not found: {pid}")

    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(
            None, update_project_context_files, pid, project
        )

        # Refresh the vibe files to return updated content
        from workspace.store import file_exists as store_exists
        from workspace.store import read_file as store_read

        files = []
        for fname in ALLOWED_VIBE_FILES:
            exists = store_exists(tenant_id, "project", pid, fname)
            content = store_read(tenant_id, "project", pid, fname) if exists else ""
            files.append({
                "name":    fname,
                "exists":  exists,
                "size":    len(content.encode("utf-8")) if content else 0,
                "content": content,
            })

        return {
            "ok": True,
            "updated": result.get("updated", []),
            "files": files
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Context generation failed: {str(e)}")


# ── Legacy ────────────────────────────────────────────────────────────
@router.get("/api/workspaces/{wid}/vibe-file", dependencies=[Depends(verify_admin_token)])
def api_get_workspace_vibe(wid: str, request: Request):
    """Workspace-level auto-generated routing CLAUDE.md (legacy).

    2026-05-11 SECURITY: pre-fix this endpoint read any workspace's file
    from disk by id without ANY tenant ownership check — a logged-in
    user could enumerate workspace_ids and read foreign tenants' files.
    Now requires the caller's tenant to own at least one project in
    workspace `wid`.
    """
    tenant_id = get_tenant_id_required(request)
    all_projects = load_json("projects") or {}
    owns_workspace = any(
        (p.get("workspace_id") or "default") == wid and p.get("tenant_id") == tenant_id
        for p in all_projects.values()
    )
    if not owns_workspace:
        raise HTTPException(status_code=404, detail=f"Workspace not found: {wid}")
    data_dir = Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data"))
    fp = data_dir / f"workspace_{wid}_claude.md"
    return {
        "name":    f"workspace_{wid}_claude.md",
        "exists":  fp.exists(),
        "content": fp.read_text(encoding="utf-8") if fp.exists() else "",
    }
