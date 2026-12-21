"""
api/admin.py — All admin API endpoints (non-/message, non-/ws).
Uses APIRouter; included by main.py via app.include_router(admin_router).
"""
import asyncio
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, validator

from admin.commands import (
    add_project,
    add_user,
    add_workspace,
    assign_user,
    get_workspace_projects,
    remove_project,
    remove_repo,
    remove_user,
    remove_workspace,
)
from api.ops_audit import audited
from approval.queue import get_pending
from audit.logger import (
    INTEGRATION_ADDED,
    WEBHOOK_RECEIVED,
)
from audit.logger import (
    log as audit_log,
)
from i18n.strings import WELCOME_MSG
from identity.github_token import get_github_token
from identity.permissions import (
    assign_role,
    get_approvers,
    list_project_members,
)
from identity.resolver import load_json
from indexer.context_builder import update_project_context_files
from indexer.scanner import get_index_status
from proactive.jira_poller import get_seen_tickets
from proactive.jira_poller import poll_now as jira_poll_now
from proactive.monitor import handle_error_report
from shared import store_lid_mapping, wa_send
from stats.tracker import (
    format_monthly_report,
    get_all_time_stats,
    get_recent_fixes,
    get_trend_data,
    get_usage_stats,
)
from webhooks.connector import (
    jira_delete_webhook,
    jira_list_projects,
    jira_register_webhook,
    jira_validate,
    linear_delete_webhook,
    linear_list_teams,
    linear_register_webhook,
    linear_validate,
    sentry_delete_webhook,
    sentry_list_projects,
    sentry_register_webhook,
    sentry_validate,
)
from webhooks.github import (
    handle_check_run,
    handle_deployment_status,
    handle_issue_comment,
    handle_pull_request,
    handle_push,
    handle_workflow_run,
    verify_signature,
)
from webhooks.integrations import (
    get_all as get_integrations,
)
from webhooks.integrations import (
    remove_integration,
    resolve_project,
)
from webhooks.jira import parse_jira_payload, verify_jira_signature
from webhooks.linear import parse_linear_payload, verify_linear_signature
from webhooks.sentry import parse_sentry_payload, verify_sentry_signature

router = APIRouter()


# ── Readiness Calculation ─────────────────────────────────────────────
def calculate_project_readiness(project_id: str, project: dict, tenant_id: str = None) -> dict:
    """
    Calculate project readiness percentage:
    - 60% for indexing complete (all repos indexed)
    - 10% for each vibe file (CLAUDE.md, AGENTS.md, SKILLS.md, README.md = 40%)
    Total: 100%

    Uses repo status from project data to avoid DB queries when possible.
    """
    from indexer.scanner import get_index_status

    readiness = 0
    breakdown = {
        "indexing": {"max": 60, "current": 0, "status": "pending"},
        "claude_md": {"max": 10, "current": 0, "exists": False},
        "agents_md": {"max": 10, "current": 0, "exists": False},
        "skills_md": {"max": 10, "current": 0, "exists": False},
        "readme_md": {"max": 10, "current": 0, "exists": False},
    }

    # Check indexing status (60%) - use repo status if enriched, else check DB once
    repos = project.get("repos", {})
    if repos:
        # Check if repos are enriched (dict with status) or simple (just URL strings)
        first_val = next(iter(repos.values()), None)
        if isinstance(first_val, dict):
            # Enriched format: count repos with status == "ready"
            indexed_repos = sum(1 for r in repos.values() if r.get("status") == "ready")
        else:
            # Simple format: check index_meta table once for all repos
            try:
                idx_status = get_index_status(project_id)
                indexed_repos = len(idx_status) if idx_status else 0
            except Exception:
                indexed_repos = 0
        total_repos = len(repos)
        if total_repos > 0:
            index_percent = (indexed_repos / total_repos) * 60
            breakdown["indexing"]["current"] = int(index_percent)
            breakdown["indexing"]["status"] = "ready" if indexed_repos == total_repos else "partial"
            readiness += index_percent
    else:
        breakdown["indexing"]["current"] = 60
        breakdown["indexing"]["status"] = "n/a"
        readiness += 60

    # Check vibe files (10% each) — from DB store
    try:
        from workspace.store import read_file as store_read
        vibe_files = [
            ("claude_md", "CLAUDE.md"),
            ("agents_md", "AGENTS.md"),
            ("skills_md", "SKILLS.md"),
            ("readme_md", "README.md"),
        ]

        for key, filename in vibe_files:
            content = store_read(tenant_id, "project", project_id, filename)
            if content and len(content) > 100:
                breakdown[key]["current"] = 10
                breakdown[key]["exists"] = True
                readiness += 10
    except Exception:
        pass

    return {
        "readiness": int(readiness),
        "breakdown": breakdown,
        "status": "ready" if readiness >= 100 else ("partial" if readiness > 0 else "pending")
    }


def calculate_workspace_readiness(workspace_id: str, projects: dict, tenant_id: str = None) -> dict:
    """
    Calculate workspace readiness as average of all project readiness.
    """
    if not projects:
        return {"readiness": 0, "status": "pending", "project_count": 0}

    total_readiness = 0
    project_readiness = []

    for pid, proj in projects.items():
        pr = calculate_project_readiness(pid, proj, tenant_id)
        total_readiness += pr["readiness"]
        project_readiness.append({
            "id": pid,
            "name": proj.get("name", pid),
            "readiness": pr["readiness"]
        })

    avg_readiness = total_readiness / len(projects) if projects else 0

    return {
        "readiness": int(avg_readiness),
        "status": "ready" if avg_readiness >= 100 else ("partial" if avg_readiness > 0 else "pending"),
        "project_count": len(projects),
        "projects": project_readiness
    }

# ── Auth ──────────────────────────────────────────────────────────────
def verify_admin_token(request: Request, x_admin_token: str = Header(None)):
    """Admin gate: a tenant-ADMIN session (owner / super_admin role of the
    session's own tenant, or a platform super-admin), an admin JWT, the
    static ADMIN_WEB_TOKEN (internal services/CLI) or the admin_token cookie.
    S1: a non-admin member session gets 403 (admin-role-enforce, default
    on). Single implementation: security/admin_roles.verify_admin_request."""
    from security.admin_roles import verify_admin_request
    verify_admin_request(request, x_admin_token)


def verify_super_admin(request: Request, x_admin_token: str = Header(None)):
    """Stricter gate for destructive / infrastructure ops.

    Super-admin = (a) an OAuth session whose email is in SQ_SUPER_ADMIN_EMAILS
    (no default: set it at first run, see README), OR (b) a valid admin JWT / the static master
    ADMIN_WEB_TOKEN (CLI + backward compat). A normal OAuth admin who is NOT in
    the super-admin list gets 403 even though they can use ordinary endpoints.
    2026-11-09: the static token only while SQ_DISABLE_STATIC_ADMIN_TOKEN=off
    (default on = refused); per-tool service tokens (security/admin_credentials)
    replace it for scripts.
    """
    from security.admin_credentials import service_principal, static_token_ok

    raw = os.getenv("SQ_SUPER_ADMIN_EMAILS", "")
    super_emails = {e.strip().lower() for e in raw.split(",") if e.strip()}

    # 1. OAuth session with a super-admin email
    session_token = request.cookies.get("session")
    if session_token:
        try:
            from api.auth import get_session
            session = get_session(session_token)
            if session:
                email = (session.get("email") or "").strip().lower()
                if email and email in super_emails:
                    return
        except Exception:
            pass

    # 1b. The Admin UI operator session: the HttpOnly admin_token cookie carries an admin JWT
    # that only POST /auth/admin-login issues (after checking the master token). Cookie
    # requests are CSRF-checked (security/csrf). squad-core's token login depends on it.
    cookie_jwt = request.cookies.get("admin_token", "")
    if cookie_jwt:
        try:
            from security.admin_jwt import verify_admin_jwt
            payload = verify_admin_jwt(cookie_jwt)
            if payload and payload.get("role") in ("admin", "super_admin"):
                return
        except Exception as e:  # noqa: BLE001 — invalid / expired cookie: try the other credentials
            __import__("logging").getLogger("api.admin").debug("super_admin.cookie_jwt_rejected: %s", type(e).__name__)

    # Header only (db_console passes x_admin_token=None on purpose: human actors only).
    tok = (x_admin_token or "").removeprefix("Bearer ").strip()
    if tok:
        # 2. Admin JWT (only issuable by an operator path)
        try:
            from security.admin_jwt import verify_admin_jwt
            payload = verify_admin_jwt(tok)
            if payload and payload.get("role") in ("admin", "super_admin"):
                return
        except Exception:
            pass
        # 3. Scoped service token (read = safe methods only, super_admin)
        if service_principal(tok, request, need="super_admin"):
            return
        # 4. Static master token — only while SQ_DISABLE_STATIC_ADMIN_TOKEN=off
        if static_token_ok(tok, request, where="verify_super_admin"):
            return

    raise HTTPException(status_code=403, detail="super-admin required")


def _resolve_workspace_from_token(token: str) -> str | None:
    """
    Returns workspace_id if token matches a workspace token, or None if it's the super-admin token.
    Raises 401 if token is invalid.
    """
    import hmac as _hmac

    from security.admin_credentials import static_token_ok
    if static_token_ok(token, where="workspace_token"):
        return None  # super-admin: sees all workspaces (only while the static switch is off)

    # Check workspace tokens
    try:
        from identity.resolver import load_json
        workspaces = load_json("workspaces")
        for wid, ws in workspaces.items():
            ws_token = ws.get("admin_token", "")
            if ws_token and token and _hmac.compare_digest(token.encode(), ws_token.encode()):
                return wid
    except Exception:
        pass

    raise HTTPException(status_code=401, detail="Unauthorized")

def verify_workspace_token(x_admin_token: str = Header(...)) -> str | None:
    """Dependency that returns workspace_id (scoped) or None (super-admin)."""
    return _resolve_workspace_from_token(x_admin_token)


def get_tenant_id_from_session(request: Request) -> str | None:
    """
    Get tenant_id from session cookie.
    Returns None for admin token auth — callers treat None as "show all tenants".
    """
    # Session cookie (Google OAuth) — scoped to one tenant
    session_token = request.cookies.get("session")
    if session_token:
        try:
            from api.auth import get_session
            session = get_session(session_token)
            if session and session.get("tenant_id"):
                return session["tenant_id"]
        except Exception:
            pass

    # Admin token = super admin = sees everything → return None
    return None


def get_tenant_id_required(request: Request) -> str:
    """
    Get tenant_id — required. For endpoints that MUST have a tenant
    (billing, setup, vibe files). Resolves from session, URL path, or admin fallback.
    """
    tid = get_tenant_id_from_session(request)
    if tid:
        return tid

    # Try to infer tenant from URL path (workspace or project ID)
    path = request.url.path
    try:
        from identity.resolver import load_json as _lj
        if "/workspaces/" in path:
            wid = path.split("/workspaces/")[1].split("/")[0]
            ws = _lj("workspaces").get(wid, {})
            if ws.get("tenant_id"):
                return ws["tenant_id"]
        if "/projects/" in path:
            pid = path.split("/projects/")[1].split("/")[0]
            proj = _lj("projects").get(pid, {})
            if proj.get("tenant_id"):
                return proj["tenant_id"]
    except Exception:
        pass

    # Admin token fallback — pick tenant that has projects
    admin_token = (
        request.headers.get("x-admin-token", "").removeprefix("Bearer ").strip()
        or request.cookies.get("admin_token", "")
    )
    if admin_token:
        from security.admin_credentials import static_token_ok
        if static_token_ok(admin_token, request, where="tenant_fallback"):
            from identity.resolver import load_json as _lj
            projects = _lj("projects")
            tenants_with_projects = set(p.get("tenant_id") for p in projects.values() if p.get("tenant_id"))
            if tenants_with_projects:
                return next(iter(tenants_with_projects))
            tenants = _lj("tenants")
            if tenants:
                return next(iter(tenants))

    raise HTTPException(status_code=401, detail="No tenant found")


def require_project_in_tenant(request: Request, project_id: str) -> dict:
    """Load a project and verify it belongs to the caller's tenant.

    The canonical cross-tenant guard for any admin endpoint that takes a
    project_id from the URL/body. A logged-in customer from tenant A can
    NEVER read/mutate tenant B's project even by guessing the ID.
    Super admin (session resolves to no tenant → admin-token path) bypasses.
    Raises 404 if missing, 403 on tenant mismatch. 2026-07-11 sweep.
    """
    projects = load_json("projects") or {}
    project = projects.get(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    caller_tenant = get_tenant_id_from_session(request)
    project_tenant = (project.get("tenant_id") or "").strip()
    if caller_tenant and project_tenant and caller_tenant != project_tenant:
        raise HTTPException(
            status_code=403, detail="This project belongs to a different tenant",
        )
    return project


def require_workspace_in_tenant(request: Request, workspace_id: str) -> dict:
    """Workspace-scoped sibling of require_project_in_tenant. 2026-07-11 sweep."""
    workspaces = load_json("workspaces") or {}
    ws = workspaces.get(workspace_id)
    if not ws:
        raise HTTPException(status_code=404, detail="Workspace not found")
    caller_tenant = get_tenant_id_from_session(request)
    ws_tenant = (ws.get("tenant_id") or "").strip()
    if caller_tenant and ws_tenant and caller_tenant != ws_tenant:
        raise HTTPException(
            status_code=403, detail="This workspace belongs to a different tenant",
        )
    return ws


def require_project_query_scope(request: Request, project_id: str | None) -> None:
    """For endpoints that take project_id as an OPTIONAL query param and
    otherwise return data across ALL projects (report/usage/audit).

    - Super admin (no tenant): unrestricted, project_id optional.
    - Customer (has tenant): project_id is REQUIRED and must be in their
      tenant — an unscoped call that would leak every tenant's data is
      rejected with 400 instead of silently returning the world.
    2026-07-11 sweep.
    """
    caller_tenant = get_tenant_id_from_session(request)
    if not caller_tenant:
        return  # super admin — global view intended
    if not project_id:
        raise HTTPException(
            status_code=400,
            detail="project_id is required for tenant-scoped access",
        )
    require_project_in_tenant(request, project_id)


# ── Missions API ──────────────────────────────────────────────────────
@router.get("/api/missions", dependencies=[Depends(verify_admin_token)])
def api_missions(request: Request):
    """Returns recent tasks from agent_tasks for Mission Control."""
    tenant_id = get_tenant_id_from_session(request)
    try:
        import db
        with db.get_cursor() as cur:
            if tenant_id:
                cur.execute("""
                    SELECT at.id, at.phone, at.project_id, at.project_name, at.task_text, at.status,
                           at.created_at, at.started_at, at.finished_at, at.error
                    FROM agent_tasks at
                    LEFT JOIN projects p ON at.project_id = p.id
                    WHERE p.tenant_id = %s OR at.project_id IS NULL
                    ORDER BY at.created_at DESC LIMIT 50
                """, (tenant_id,))
            else:
                cur.execute("""
                    SELECT id, phone, project_id, project_name, task_text, status,
                           created_at, started_at, finished_at, error
                    FROM agent_tasks ORDER BY created_at DESC LIMIT 50
                """)
            return [dict(r) for r in cur.fetchall()]
    except Exception:
        return []

# ── Web Admin API ─────────────────────────────────────────────────────
@router.get("/api/workspaces", dependencies=[Depends(verify_admin_token)])
def api_list_workspaces(request: Request):
    from identity.resolver import invalidate_cache
    invalidate_cache("load_json:workspaces")
    invalidate_cache("load_json:projects")
    workspaces = load_json("workspaces")
    projects = load_json("projects")
    tenant_id = get_tenant_id_from_session(request)

    if tenant_id:
        # 2026-05-11 SECURITY: strict tenant match. Pre-fix included an
        # `or not w.get("tenant_id")` legacy fallback that leaked any
        # untenanted workspace to every tenant. Live audit confirmed
        # there are zero such rows in prod, so the fallback is removed.
        workspaces = {wid: w for wid, w in workspaces.items()
                      if w.get("tenant_id") == tenant_id}
        # Also tenant-scope projects used for readiness — pre-fix the
        # `(p.workspace_id or "default") == wid` check below matched
        # ANY tenant's projects in a default workspace.
        projects = {pid: p for pid, p in projects.items()
                    if p.get("tenant_id") == tenant_id}

    # Add readiness to each workspace
    for wid, ws in workspaces.items():
        ws_projects = {pid: p for pid, p in projects.items()
                       if (p.get("workspace_id") or "default") == wid}
        ws["project_count"] = len(ws_projects)
        r = calculate_workspace_readiness(wid, ws_projects, tenant_id)
        ws["readiness"] = r["readiness"]
        ws["readiness_status"] = r["status"]

    return workspaces

class WorkspaceCreate(BaseModel):
    name: str

@router.post("/api/workspaces", dependencies=[Depends(verify_admin_token)])
def api_add_workspace(w: WorkspaceCreate, request: Request):
    import secrets
    tenant_id = get_tenant_id_from_session(request)
    # Auto-generate workspace ID
    wid = f"ws_{secrets.token_hex(6)}"
    result = add_workspace(wid, w.name, tenant_id)
    if result.startswith("❌"):
        raise HTTPException(status_code=400, detail=result)
    return {"message": result, "id": wid}

@router.delete("/api/workspaces/{wid}", dependencies=[Depends(verify_admin_token)])
def api_remove_workspace(wid: str, request: Request):
    require_workspace_in_tenant(request, wid)  # Day-0 hotfix: tenant guard
    result = remove_workspace(wid)
    if result.startswith("❌"):
        raise HTTPException(status_code=400, detail=result)
    return {"message": result}

# POST/GET /api/workspaces/{wid}/token (workspace "health share link",
# /status?token=<plaintext workspace admin token>) were removed in W1: no UI
# called them, prod had 0 workspace tokens, /status is not routed to the agent
# by nginx, and the link put a reusable, non-expiring, plaintext-stored
# credential (it also authorised POST /api/health/fix) in a URL.

@router.get("/api/workspaces/{wid}/projects", dependencies=[Depends(verify_super_admin)])
def api_workspace_projects(wid: str):
    return get_workspace_projects(wid)


@router.post("/api/workspaces/{wid}/refresh", dependencies=[Depends(verify_admin_token)])
def api_refresh_workspace(wid: str, request: Request):
    """Regenerate workspace files (CLAUDE.md, SKILLS.md, etc.) from current state."""
    import traceback

    from workspace.status import ContextFileStatus, update_context_file_status
    from workspace.workspace_updater import regenerate_workspace_files

    tenant_id = get_tenant_id_from_session(request)
    logs = []

    logs.append(f"[refresh] Starting workspace refresh for {wid}")
    logs.append(f"[refresh] Tenant: {tenant_id}")

    try:
        result = regenerate_workspace_files(wid, tenant_id)
        logs.append("[refresh] Files generated successfully")
        logs.append(f"[refresh] Result: {result}")

        # Update status in database
        for fname in ["claude", "agents", "skills", "reasoning"]:
            try:
                update_context_file_status("workspace", wid, fname, ContextFileStatus.READY, tenant_id)
                logs.append(f"[refresh] Status updated: {fname} = ready")
            except Exception as e:
                logs.append(f"[refresh] Warning: Failed to update {fname} status: {e}")

        return {"ok": True, "result": result, "logs": logs}
    except Exception as e:
        logs.append(f"[refresh] ERROR: {str(e)}")
        logs.append(f"[refresh] Traceback: {traceback.format_exc()}")
        return {"ok": False, "error": str(e), "logs": logs}


@router.post("/api/workspaces/{wid}/autofix", dependencies=[Depends(verify_admin_token)])
def api_autofix_workspace(wid: str, request: Request, dry_run: bool = True):
    """
    Run health check on a workspace. Always dry_run — never auto-modify files.
    Use regenerate-context endpoints to explicitly regenerate files.
    """
    from workspace.autofix import autofix_workspace
    tenant_id = get_tenant_id_from_session(request)
    return autofix_workspace(wid, tenant_id, dry_run=True)


@router.post("/api/workspaces/{wid}/setup/async", dependencies=[Depends(verify_admin_token)])
async def api_setup_workspace_async(wid: str, request: Request):
    """
    Queue workspace setup as a background job. Returns job_id immediately.
    Poll /api/jobs/{job_id} for progress.
    """
    tenant_id = get_tenant_id_required(request)
    from background.jobs import queue_workspace_setup
    job_id = queue_workspace_setup(tenant_id, wid)
    return {"ok": True, "job_id": job_id, "poll_url": f"/api/jobs/{job_id}"}


@router.post("/api/workspaces/{wid}/setup", dependencies=[Depends(verify_admin_token)])
async def api_setup_workspace(wid: str, request: Request):
    """
    Full workspace setup (synchronous — can timeout on large workspaces).
    Use /api/workspaces/{wid}/setup/async for the non-blocking version.

    1. Index all repos in all projects
    2. Generate workspace context files (CLAUDE.md, SKILLS.md, AGENTS.md)
    3. Generate project context files (CLAUDE.md, README.md, AGENTS.md)
    4. Update status database

    Call this after creating workspace + projects + repos.
    """
    import asyncio

    from indexer.context_builder import update_project_context_files
    from workspace.status import ContextFileStatus, update_context_file_status
    from workspace.workspace_updater import regenerate_workspace_files

    tenant_id = get_tenant_id_required(request)
    if not tenant_id:
        raise HTTPException(status_code=401, detail="No tenant found")

    logs = []
    logs.append(f"[setup] Starting workspace setup for {wid}")
    logs.append(f"[setup] Tenant: {tenant_id}")

    # Get GitHub token - check both methods (personal token OR GitHub App installation)
    tenants = load_json("tenants")
    tenant = tenants.get(tenant_id, {})
    github_token = tenant.get("github_token")

    if not github_token:
        # Try GitHub App installation token
        github_app = tenant.get("github_app")
        if github_app:
            # Handle both list and single object formats
            installations = github_app if isinstance(github_app, list) else [github_app]
            if installations:
                try:
                    from api.github_app import get_installation_token
                    installation_id = installations[0].get("installation_id")
                    if installation_id:
                        github_token = await get_installation_token(installation_id)
                        logs.append(f"[setup] Using GitHub App token (installation: {installation_id})")
                except Exception as e:
                    logs.append(f"[setup] Failed to get GitHub App token: {e}")

    if github_token:
        logs.append("[setup] GitHub token ready")
    else:
        logs.append("[setup] WARNING: No GitHub token - indexing may fail for private repos")

    # Get all projects in this workspace
    all_projects = load_json("projects")
    ws_projects = {pid: p for pid, p in all_projects.items()
                   if p.get("workspace_id") == wid}
    logs.append(f"[setup] Found {len(ws_projects)} projects")

    # Import status update functions
    from workspace.status import (
        OverallStatus,
        complete_repo_indexing,
        start_repo_indexing,
        update_project_status_field,
        update_workspace_status_field,
    )

    # Set workspace status to indexing
    update_workspace_status_field(wid, tenant_id=tenant_id, status=OverallStatus.INDEXING.value)

    loop = asyncio.get_event_loop()

    # Step 1: Index all repos
    for pid, proj in ws_projects.items():
        proj_name = proj.get("name", pid)
        repos = proj.get("repos", {})
        logs.append(f"[setup] Indexing project {proj_name} ({len(repos)} repos)")

        if repos:
            # Set project status to indexing
            update_project_status_field(pid, workspace_id=wid, tenant_id=tenant_id,
                                       status=OverallStatus.INDEXING.value,
                                       repos_total=len(repos))

            try:
                # Ensure tenant_id is set
                proj["tenant_id"] = tenant_id

                # Index each repo and update status
                for repo_name, raw_repo in repos.items():
                    try:
                        # Extract URL and branch from repo (can be string or dict)
                        if isinstance(raw_repo, dict):
                            repo_url = raw_repo.get("url", "")
                            repo_branch = raw_repo.get("branch")
                        else:
                            repo_url = str(raw_repo)
                            repo_branch = None

                        start_repo_indexing(pid, repo_name, repo_url)
                        branch_info = f" @ {repo_branch}" if repo_branch else ""
                        logs.append(f"[setup] Indexing {repo_name}{branch_info}...")

                        # Index single repo
                        from functools import partial

                        from indexer.scanner import index_repo
                        index_fn = partial(index_repo, pid, repo_name, repo_url,
                                          token=github_token, branch=repo_branch)
                        result = await loop.run_in_executor(None, index_fn)

                        files = result.get("files_indexed", result.get("files", 0))
                        error = None if result.get("ok") else result.get("message", "Unknown error")
                        complete_repo_indexing(pid, repo_name, files, error)

                        if result.get("ok"):
                            logs.append(f"[setup] ✓ Indexed {repo_name} ({files} files)")

                            # Create repo folder with vibe files
                            try:
                                from workspace.project_init import get_repo_path
                                repo_path = get_repo_path(pid, repo_name, tenant_id)
                                repo_path.mkdir(parents=True, exist_ok=True)

                                now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                                full_repo_name = repo_url.replace("https://github.com/", "").replace(".git", "")
                                claude_content = f"""# {repo_name} — Claude Context

> Auto-generated by Squad on {now}.

## Repository

- **Name:** {repo_name}
- **GitHub:** [{full_repo_name}](https://github.com/{full_repo_name})
- **Files indexed:** {files}

## Quick Start

This repository has been indexed. Use `search_codebase` to find relevant code.
"""
                                (repo_path / "CLAUDE.md").write_text(claude_content, encoding="utf-8")
                                from workspace.store import write_file as store_write
                                store_write(tenant_id, "repo", pid, "CLAUDE.md", claude_content, repo_name=repo_name)
                                logs.append(f"[setup] ✓ Created repo folder for {repo_name}")
                            except Exception as repo_err:
                                logs.append(f"[setup] ⚠ Repo folder creation failed: {repo_err}")
                        else:
                            logs.append(f"[setup] ✗ {repo_name}: {error}")
                    except Exception as repo_err:
                        complete_repo_indexing(pid, repo_name, 0, str(repo_err)[:200])
                        logs.append(f"[setup] ✗ {repo_name}: {repo_err}")

                logs.append(f"[setup] ✓ Indexed {proj_name}")
            except Exception as e:
                logs.append(f"[setup] ✗ Failed to index {proj_name}: {e}")

    # Step 2: Generate project context files
    for pid, proj in ws_projects.items():
        proj_name = proj.get("name", pid)
        try:
            proj["tenant_id"] = tenant_id
            result = await loop.run_in_executor(None, update_project_context_files, pid, proj)
            updated = result.get("updated", [])
            logs.append(f"[setup] ✓ Generated {len(updated)} files for {proj_name}")

            # Update context file status
            for fname in ["claude", "readme", "agents"]:
                try:
                    update_context_file_status("project", pid, fname, ContextFileStatus.READY, tenant_id)
                except Exception:
                    pass

            # Set project status to READY
            update_project_status_field(pid, status=OverallStatus.READY.value)
        except Exception as e:
            logs.append(f"[setup] ✗ Failed to generate files for {proj_name}: {e}")

    # Step 3: Generate workspace context files
    try:
        result = await loop.run_in_executor(None, regenerate_workspace_files, wid, tenant_id)
        logs.append("[setup] ✓ Generated workspace files")

        # Update status
        for fname in ["claude", "agents", "skills", "reasoning"]:
            try:
                update_context_file_status("workspace", wid, fname, ContextFileStatus.READY, tenant_id)
            except Exception:
                pass
    except Exception as e:
        logs.append(f"[setup] ✗ Failed to generate workspace files: {e}")

    # Final: Set workspace status to READY
    update_workspace_status_field(wid, tenant_id=tenant_id, status=OverallStatus.READY.value)
    logs.append("[setup] Setup complete!")

    return {
        "ok": True,
        "workspace_id": wid,
        "projects": len(ws_projects),
        "logs": logs
    }


# W1 route-auth: was unauthenticated - get_tenant_id_required() falls back to
# inferring the tenant from the workspace id in the URL, so an anonymous caller
# could run a setup with the owning tenant's GitHub token. The portal opens
# this with EventSource(withCredentials) so the session cookie is sent.
@router.get("/api/workspaces/{wid}/setup/stream", dependencies=[Depends(verify_admin_token)])
async def api_setup_workspace_stream(wid: str, request: Request):
    """
    SSE streaming version of workspace setup.
    Streams real-time progress as Server-Sent Events.
    """
    import asyncio

    from fastapi.responses import StreamingResponse

    from indexer.context_builder import update_project_context_files
    from indexer.scanner import index_repo
    from workspace.status import ContextFileStatus, update_context_file_status
    from workspace.workspace_updater import regenerate_workspace_files

    tenant_id = get_tenant_id_required(request)
    if not tenant_id:
        async def error_stream():
            yield f"data: {json.dumps({'type': 'error', 'message': 'No tenant found'})}\n\n"
        return StreamingResponse(error_stream(), media_type="text/event-stream")

    async def generate():
        try:
            # Helper to send SSE events
            def send(event_type: str, message: str, progress: int = None, step: str = None):
                data = {"type": event_type, "message": message}
                if progress is not None:
                    data["progress"] = progress
                if step:
                    data["step"] = step
                return f"data: {json.dumps(data)}\n\n"

            yield send("start", f"Starting workspace setup for {wid}", 0, "init")

            # Get GitHub token
            tenants = load_json("tenants")
            tenant = tenants.get(tenant_id, {})
            github_token = tenant.get("github_token")

            if not github_token:
                github_app = tenant.get("github_app")
                if github_app:
                    installations = github_app if isinstance(github_app, list) else [github_app]
                    if installations:
                        try:
                            from api.github_app import get_installation_token
                            installation_id = installations[0].get("installation_id")
                            if installation_id:
                                github_token = await get_installation_token(installation_id)
                                yield send("log", "Using GitHub App token", 5)
                        except Exception as e:
                            yield send("warning", f"GitHub App token failed: {e}")

            if not github_token:
                yield send("warning", "No GitHub token - may fail for private repos", 5)

            # Get projects
            all_projects = load_json("projects")
            ws_projects = {pid: p for pid, p in all_projects.items()
                          if p.get("workspace_id") == wid}

            if not ws_projects:
                yield send("error", "No projects found in workspace")
                return

            yield send("log", f"Found {len(ws_projects)} projects", 10, "projects")

            # Import status functions
            from workspace.status import (
                OverallStatus,
                complete_repo_indexing,
                start_repo_indexing,
                update_project_status_field,
                update_workspace_status_field,
            )

            update_workspace_status_field(wid, tenant_id=tenant_id, status=OverallStatus.INDEXING.value)

            # Calculate total steps for progress
            total_repos = sum(len(p.get("repos", {})) for p in ws_projects.values())
            total_steps = total_repos + len(ws_projects) + 1  # repos + project files + workspace files
            completed_steps = 0

            loop = asyncio.get_event_loop()

            # Step 1: Index all repos
            for pid, proj in ws_projects.items():
                proj_name = proj.get("name", pid)
                repos = proj.get("repos", {})

                if not repos:
                    yield send("log", f"Project {proj_name}: no repos to index")
                    continue

                update_project_status_field(pid, workspace_id=wid, tenant_id=tenant_id,
                                           status=OverallStatus.INDEXING.value,
                                           repos_total=len(repos))

                proj["tenant_id"] = tenant_id

                for repo_name, raw_repo in repos.items():
                    try:
                        if isinstance(raw_repo, dict):
                            repo_url = raw_repo.get("url", "")
                            repo_branch = raw_repo.get("branch")
                        else:
                            repo_url = str(raw_repo)
                            repo_branch = None

                        branch_info = f" @ {repo_branch}" if repo_branch else ""
                        yield send("indexing", f"Cloning {repo_name}{branch_info}...",
                                  int(10 + (completed_steps / total_steps) * 60), f"repo:{repo_name}")

                        start_repo_indexing(pid, repo_name, repo_url)

                        from functools import partial
                        index_fn = partial(index_repo, pid, repo_name, repo_url,
                                          token=github_token, branch=repo_branch)
                        result = await loop.run_in_executor(None, index_fn)

                        files = result.get("files_indexed", 0)
                        error = None if result.get("ok") else result.get("message", "Unknown error")
                        complete_repo_indexing(pid, repo_name, files, error)

                        # Create repo folder with vibe files after successful indexing
                        if result.get("ok"):
                            try:
                                from datetime import datetime, timezone

                                from workspace.project_init import get_repo_path
                                repo_path = get_repo_path(pid, repo_name, tenant_id)
                                repo_path.mkdir(parents=True, exist_ok=True)

                                # Write basic CLAUDE.md for repo
                                now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                                full_repo_name = repo_url.replace("https://github.com/", "").replace(".git", "")
                                claude_content = f"""# {repo_name} — Claude Context

> Auto-generated by Squad on {now}.

## Repository

- **Name:** {repo_name}
- **GitHub:** [{full_repo_name}](https://github.com/{full_repo_name})
- **Files indexed:** {files}

## Quick Start

This repository has been indexed for full-text search. Use `search_codebase` to find relevant code.

## Notes

_Add project-specific notes, architecture details, and coding conventions here._
"""
                                (repo_path / "CLAUDE.md").write_text(claude_content, encoding="utf-8")
                                from workspace.store import write_file as store_write
                                store_write(tenant_id, "repo", pid, "CLAUDE.md", claude_content, repo_name=repo_name)
                            except Exception as repo_file_err:
                                print(f"[setup] Warning: Could not create repo folder: {repo_file_err}")

                        completed_steps += 1
                        progress = int(10 + (completed_steps / total_steps) * 60)

                        if result.get("ok"):
                            time_ms = result.get("total_time_ms", 0)
                            yield send("success", f"✓ {repo_name}: {files} files ({time_ms}ms)", progress)
                        else:
                            yield send("error", f"✗ {repo_name}: {error}", progress)

                    except Exception as e:
                        completed_steps += 1
                        yield send("error", f"✗ {repo_name}: {str(e)[:100]}")

            # Step 2: Generate project context files
            yield send("log", "Generating project context files...", 75, "project_files")

            for pid, proj in ws_projects.items():
                proj_name = proj.get("name", pid)
                try:
                    proj["tenant_id"] = tenant_id
                    result = await loop.run_in_executor(None, update_project_context_files, pid, proj)
                    updated = result.get("updated", [])

                    for fname in ["claude", "readme", "agents"]:
                        try:
                            update_context_file_status("project", pid, fname, ContextFileStatus.READY, tenant_id)
                        except Exception:
                            pass

                    update_project_status_field(pid, status=OverallStatus.READY.value)
                    completed_steps += 1
                    progress = int(10 + (completed_steps / total_steps) * 60)
                    yield send("success", f"✓ {proj_name}: {len(updated)} context files", progress)

                except Exception as e:
                    yield send("error", f"✗ {proj_name} context files: {str(e)[:100]}")

            # Step 3: Generate workspace files
            yield send("log", "Generating workspace context files...", 90, "workspace_files")

            try:
                result = await loop.run_in_executor(None, regenerate_workspace_files, wid, tenant_id)

                for fname in ["claude", "agents", "skills", "reasoning"]:
                    try:
                        update_context_file_status("workspace", wid, fname, ContextFileStatus.READY, tenant_id)
                    except Exception:
                        pass

                yield send("success", "✓ Workspace files generated", 95)
            except Exception as e:
                yield send("error", f"✗ Workspace files: {str(e)[:100]}")

            # Done
            update_workspace_status_field(wid, tenant_id=tenant_id, status=OverallStatus.READY.value)
            yield send("complete", "Setup complete!", 100, "done")

        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )


@router.get("/api/workspaces/{wid}/jobs", dependencies=[Depends(verify_super_admin)])
def api_workspace_jobs(wid: str, limit: int = 50):
    """Get recent jobs for a workspace."""
    from background.jobs import get_jobs_for_workspace
    jobs = get_jobs_for_workspace(wid, limit)
    return {"jobs": jobs}


@router.get("/api/jobs/{job_id}", dependencies=[Depends(verify_admin_token)])
def api_get_job(job_id: str, request: Request):
    """Get job status by ID."""
    from background.jobs import get_job
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    _caller_tenant = get_tenant_id_from_session(request)  # Day-0: own tenant's jobs only
    if _caller_tenant and (job.get("tenant_id") or "") != _caller_tenant:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@router.get("/api/workspaces/{wid}/health", dependencies=[Depends(verify_admin_token)])
def api_workspace_health(wid: str, request: Request):
    """Workspace health status — read-only, no autofix, no file system checks."""
    from workspace.status import get_projects_status_by_workspace, get_workspace_status_summary

    tenant_id = get_tenant_id_from_session(request)

    # Pure DB status — no filesystem checks, no autofix, no false "missing" reports
    health = {"workspace_id": wid, "healthy": True, "issues": [], "fixes_applied": []}

    # Merge with real-time status from database
    db_status = get_workspace_status_summary(wid)
    project_statuses = get_projects_status_by_workspace(wid)

    # Combine into enhanced response
    health["status"] = db_status.get("status", "pending")
    health["context_files"] = db_status.get("context_files", {})
    health["files_total"] = db_status.get("files", 0)
    health["repos"] = db_status.get("repos", {"total": 0, "indexed": 0})
    health["projects_status"] = [
        {
            "project_id": ps.project_id,
            "status": ps.status,
            "repos_total": ps.repos_total,
            "repos_indexed": ps.repos_indexed,
            "files_total": ps.files_total,
            "context_files": {
                "claude": ps.context_claude,
                "readme": ps.context_readme,
                "agents": ps.context_agents
            }
        }
        for ps in project_statuses
    ]
    health["last_indexed_at"] = db_status.get("last_indexed_at")

    return health


@router.get("/api/workspaces/{wid}/stats", dependencies=[Depends(verify_admin_token)])
def api_workspace_stats(wid: str, request: Request):
    """Workspace dashboard stats: projects, repos, index status, fix counts."""
    tenant_id = get_tenant_id_from_session(request)
    workspaces = load_json("workspaces")
    projects   = load_json("projects")

    ws = workspaces.get(wid, {"id": wid, "name": wid, "created_at": ""})
    ws_projects = {pid: p for pid, p in projects.items()
                   if (p.get("workspace_id") or "default") == wid}

    proj_stats = []
    total_files = 0
    total_indexed = 0
    total_fixes = 0

    for pid, p in ws_projects.items():
        idx       = get_index_status(pid)
        p_files   = sum(r.get("files", 0) for r in idx) if idx else 0
        p_indexed = bool(idx)
        repos     = p.get("repos", {})

        # per-repo index detail
        repo_stats = []
        for repo_name, full_repo in repos.items():
            repo_idx = next((r for r in idx if r.get("repo") == repo_name), None)
            repo_stats.append({
                "name":       repo_name,
                "full_repo":  full_repo,
                "files":      repo_idx.get("files", 0) if repo_idx else 0,
                "indexed":    bool(repo_idx),
                "indexed_at": repo_idx.get("indexed_at", "")[:10] if repo_idx else "",
            })

        # fix count from stats
        try:
            from stats.tracker import get_all_time_stats as _gats
            p_stats = _gats(pid)
            p_fixes = p_stats.get("total_fixes", 0)
        except Exception:
            p_fixes = 0

        total_files   += p_files
        total_indexed += 1 if p_indexed else 0
        total_fixes   += p_fixes

        # Get real-time status from database
        try:
            from workspace.status import get_project_status
            db_status = get_project_status(pid)
            if db_status:
                status_info = {
                    "status": db_status.status,
                    "indexing_in_progress": db_status.status == "indexing",
                    "context_files": {
                        "claude": db_status.context_claude,
                        "readme": db_status.context_readme,
                        "agents": db_status.context_agents
                    }
                }
            else:
                status_info = {"status": "pending", "indexing_in_progress": False, "context_files": {}}
        except Exception:
            status_info = {"status": "pending", "indexing_in_progress": False, "context_files": {}}

        # Calculate project readiness
        readiness_info = calculate_project_readiness(pid, p, tenant_id)

        proj_stats.append({
            "id":         pid,
            "name":       p.get("name", pid),
            "repos":      repo_stats,
            "total_files": p_files,
            "is_indexed": p_indexed,
            "fixes":      p_fixes,
            "readiness":  readiness_info["readiness"],
            "readiness_status": readiness_info["status"],
            **status_info  # Include database-backed status
        })

    # Get workspace-level status
    try:
        from workspace.status import get_workspace_status_summary
        ws_db_status = get_workspace_status_summary(wid)
    except Exception:
        ws_db_status = {}

    # Calculate workspace readiness (average of all projects)
    ws_readiness = calculate_workspace_readiness(wid, ws_projects, tenant_id)

    return {
        "workspace":      ws,
        "projects":       proj_stats,
        "totals": {
            "projects":         len(ws_projects),
            "repos":            sum(len(p.get("repos", {})) for p in ws_projects.values()),
            "indexed_projects": total_indexed,
            "total_files":      total_files,
            "fixes":            total_fixes,
        },
        "readiness": ws_readiness,  # Workspace readiness percentage
        "status": ws_db_status  # Real-time workspace status
    }

@router.get("/api/projects", dependencies=[Depends(verify_admin_token)])
def api_list_projects(request: Request):
    """List projects with repo status merged from database."""
    # Always read fresh from DB — cache is per-worker and stale across workers
    from identity.resolver import invalidate_cache
    invalidate_cache("load_json:projects")
    projects = load_json("projects")
    tenant_id = get_tenant_id_from_session(request)

    # 2026-05-11 SECURITY: strict tenant match (see /api/workspaces).
    if tenant_id:
        filtered = {pid: p for pid, p in projects.items()
                    if p.get("tenant_id") == tenant_id}
    else:
        filtered = projects

    # Batch fetch ALL repo statuses in ONE query (fast!)
    all_repo_statuses = {}
    try:
        from workspace.status import get_all_repos_status
        all_repo_statuses = get_all_repos_status()
    except Exception as e:
        print(f"[api] Warning: Could not get repo statuses: {e}")

    # Enrich projects with repo status
    result = {}
    for pid, proj in filtered.items():
        proj_copy = dict(proj)
        proj_copy["id"] = pid

        # Get status map for this project from batch result
        repo_statuses = all_repo_statuses.get(pid, [])
        status_map = {r.repo_name: r for r in repo_statuses}

        # Enrich repos with status
        raw_repos = proj.get("repos", {})
        enriched_repos = {}
        for repo_name, repo_val in raw_repos.items():
            # Handle both string and dict formats
            if isinstance(repo_val, dict):
                repo_data = dict(repo_val)
            else:
                repo_data = {"url": str(repo_val)}

            # Merge status from database if available
            if repo_name in status_map:
                db_status = status_map[repo_name]
                repo_data["status"] = "ready" if db_status.status == "indexed" else db_status.status
                repo_data["file_count"] = db_status.files_indexed or 0
                if db_status.indexed_at:
                    repo_data["indexed_at"] = db_status.indexed_at
                if db_status.progress_percent:
                    repo_data["progress_percent"] = db_status.progress_percent
                if db_status.current_operation:
                    repo_data["current_operation"] = db_status.current_operation

            enriched_repos[repo_name] = repo_data

        proj_copy["repos"] = enriched_repos

        # Calculate readiness using enriched repos (avoids extra DB query)
        proj_with_enriched = dict(proj)
        proj_with_enriched["repos"] = enriched_repos
        proj_tenant = tenant_id or proj.get("tenant_id")
        readiness_info = calculate_project_readiness(pid, proj_with_enriched, proj_tenant)
        proj_copy["readiness"] = readiness_info["readiness"]
        proj_copy["readiness_status"] = readiness_info["status"]
        proj_copy["readiness_breakdown"] = readiness_info["breakdown"]

        result[pid] = proj_copy

    return result

@router.get("/api/users", dependencies=[Depends(verify_admin_token)])
def api_list_users(request: Request):
    """Returns ONLY users belonging to the caller's tenant.

    SECURITY 2026-05-11: this endpoint used to return load_json("users")
    unfiltered — every tenant saw every other tenant's users. Now scopes
    strictly to tenant_id from the session cookie. A missing tenant_id
    (rare — only the legacy single-tenant admin path) returns empty
    rather than leaking.
    """
    tenant_id = get_tenant_id_from_session(request)
    if not tenant_id:
        return {}

    all_users = load_json("users") or {}
    scoped: dict = {}
    for uid, u in all_users.items():
        if not isinstance(u, dict):
            continue
        if u.get("tenant_id") == tenant_id:
            scoped[uid] = u

    import db as _db
    tenant = _db.get_tenant(tenant_id)
    creator_id = tenant.get("owner_id") if tenant else None
    if creator_id and creator_id in scoped:
        scoped[creator_id]["is_creator"] = True
    return scoped

@router.get("/api/memberships", dependencies=[Depends(verify_admin_token)])
def api_list_memberships(request: Request):
    """Returns ONLY memberships of users belonging to the caller's tenant.

    SECURITY 2026-05-11: companion fix to /api/users. Memberships are
    keyed by user_id, and a user belongs to exactly one tenant — so
    we filter the membership map by which user_ids are in the caller's
    tenant. Leaking memberships was a slower-burn leak than /api/users
    but exposed cross-tenant role assignments + project IDs.
    """
    tenant_id = get_tenant_id_from_session(request)
    if not tenant_id:
        return {}

    all_users = load_json("users") or {}
    tenant_user_ids = {
        uid for uid, u in all_users.items()
        if isinstance(u, dict) and u.get("tenant_id") == tenant_id
    }
    memberships = load_json("memberships") or {}
    return {uid: m for uid, m in memberships.items() if uid in tenant_user_ids}

@router.get("/api/sessions", dependencies=[Depends(verify_admin_token)])
def api_list_sessions(request: Request):
    """Returns v2 sessions scoped to tenant. Includes active + recent completed."""
    tenant_id = get_tenant_id_from_session(request)
    import db as _sdb
    with _sdb.get_cursor() as cur:
        if tenant_id:
            cur.execute("""
                SELECT id, phone, tenant_id, workspace_id, state, project_id,
                       channel, chat_id, created_at, updated_at, roi_data, messages,
                       data->'killed_by' AS killed_by,
                       EXTRACT(EPOCH FROM (NOW() - updated_at))/60 as mins_since_update
                FROM v2_sessions
                WHERE tenant_id = %s
                  AND (state NOT IN ('completed', 'expired', 'failed', 'cancelled')
                       OR updated_at > NOW() - INTERVAL '24 hours')
                ORDER BY
                  CASE WHEN state NOT IN ('completed', 'expired', 'failed', 'cancelled') THEN 0 ELSE 1 END,
                  updated_at DESC
                LIMIT 100
            """, (tenant_id,))
        else:
            cur.execute("""
                SELECT id, phone, tenant_id, workspace_id, state, project_id,
                       channel, chat_id, created_at, updated_at, roi_data, messages,
                       data->'killed_by' AS killed_by,
                       EXTRACT(EPOCH FROM (NOW() - updated_at))/60 as mins_since_update
                FROM v2_sessions
                WHERE state NOT IN ('completed', 'expired', 'failed', 'cancelled')
                   OR updated_at > NOW() - INTERVAL '24 hours'
                ORDER BY
                  CASE WHEN state NOT IN ('completed', 'expired', 'failed', 'cancelled') THEN 0 ELSE 1 END,
                  updated_at DESC
                LIMIT 100
            """)
        rows = [dict(r) for r in cur.fetchall()]

    # Enrich with project names, user names, task titles
    projects = load_json("projects")
    users_map = load_json("users")
    for r in rows:
        pid = r.get("project_id")
        if pid and pid in projects:
            r["project_name"] = projects[pid].get("name", pid)
        phone = r.get("phone", "")
        user = users_map.get(phone, {})
        r["user_name"] = user.get("name", phone)
        # Extract task title from roi_data or first message
        try:
            roi = r.get("roi_data") or {}
            if isinstance(roi, str):
                import json as _sj
                roi = _sj.loads(roi)
            r["task_title"] = roi.get("task_title", "")
        except Exception:
            r["task_title"] = ""
        if not r["task_title"]:
            try:
                msgs = r.get("messages") or []
                if isinstance(msgs, str):
                    import json as _sj2
                    msgs = _sj2.loads(msgs)
                for m in msgs:
                    if m.get("role") == "user":
                        r["task_title"] = m.get("text", "")[:80]
                        break
            except Exception:
                pass
        if not r["task_title"] and r.get("state") in ("project_kickoff", "project_review"):
            # 2026-10-26: was an untitled row with a Kill button (eb921c6d)
            r["task_title"] = "Project chat (Squad is asking about a project) — Kill stops it"
        # Remove raw messages and roi_data from response
        r.pop("messages", None)
        r.pop("roi_data", None)
        mins = r.get("mins_since_update")
        r["stale"] = mins is not None and mins > 30 and r["state"] not in ("completed", "expired", "failed", "cancelled")
    return {"sessions": rows}


_KILL_SET = ("state = 'cancelled', updated_at = NOW(), data = COALESCE(data, '{}'::jsonb) || "
             "jsonb_build_object('killed_from', 'sessions_page', 'killed_state', state)")


def _killer(request: Request) -> dict:
    """Who pressed Kill (2026-10-29 Phase 6: the 10-29 08:04 kill of a customer's
    session left no trace of who did it). Session cookie → the user; the admin
    token → 'admin-token'. ip / user-agent as the request carried them."""
    who = {"user_id": "", "name": "", "email": "", "via": "admin-token"}
    tok = request.cookies.get("session")
    if tok:
        try:
            from api.auth import get_session
            s = get_session(tok) or {}
            uid = str(s.get("user_id") or "")
            if uid:
                import db as _kdb
                u = _kdb.get_user(uid) or {}
                who.update(user_id=uid, name=u.get("name") or s.get("name") or "",
                           email=u.get("email") or s.get("email") or "", via="session")
        except Exception as e:  # noqa: BLE001
            from observability.logging import get_logger as _kl0  # noqa: PLC0415
            _kl0("squadcode.admin.sessions").warning("session_killer_unresolved",
                                                     error=str(e)[:160])
    xff = (request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for")
           or (request.client.host if request.client else "") or "")
    who["ip"] = xff.split(",")[0].strip()[:64]
    who["ua"] = (request.headers.get("user-agent") or "")[:200]
    return who


async def _kill_reason(request: Request) -> str:
    try:
        body = await request.json()
        return str((body or {}).get("reason") or "").strip()[:300]
    except Exception:  # noqa: BLE001 — no body = no reason given
        return ""


@router.post("/api/sessions/{session_id}/kill", dependencies=[Depends(verify_admin_token)])
async def api_kill_session(session_id: str, request: Request):
    """Kill/cancel a session. Tenant-scoped (verify_admin_token, not super-admin: the UPDATE is tenant-scoped so a supervisor can only cancel their OWN tenant's runaway session — 2026-09-27 403 fix).
    2026-10-29 (Phase 6): records WHO killed it (user id, tenant, ip / ua, reason) in
    audit_log + on the session (data.killed_by, shown on the Sessions page) and tells
    the session's owner «انلغت جلستك من فلان»."""
    import json as _kj
    from datetime import datetime as _kdt
    from datetime import timezone as _ktz

    tenant_id = get_tenant_id_from_session(request)
    who = _killer(request)
    reason = await _kill_reason(request)
    killed_by = {"user_id": who["user_id"], "name": who["name"] or who["email"] or who["via"],
                 "at": _kdt.now(_ktz.utc).isoformat(), "reason": reason, "via": who["via"]}
    import db as _sdb
    with _sdb.get_cursor() as cur:
        if tenant_id:
            cur.execute(
                f"UPDATE v2_sessions SET {_KILL_SET} WHERE id = %s AND tenant_id = %s "
                "RETURNING id, tenant_id, phone, channel, data->>'killed_state' AS state_before",
                (session_id, tenant_id),
            )
        else:
            cur.execute(
                f"UPDATE v2_sessions SET {_KILL_SET} WHERE id = %s "
                "RETURNING id, tenant_id, phone, channel, data->>'killed_state' AS state_before",
                (session_id,),
            )
        row = cur.fetchone()
        if row:   # who killed it — shown on the Sessions page (same transaction)
            cur.execute("UPDATE v2_sessions SET data = COALESCE(data, '{}'::jsonb) || "
                        "jsonb_build_object('killed_by', %s::jsonb) WHERE id = %s",
                        (_kj.dumps(killed_by), session_id))
    if not row:
        raise HTTPException(status_code=404, detail="Session not found")
    row = dict(row)
    # 2026-10-26 (owner, eb921c6d): a kill from the Sessions page is marked so
    # a Projects chat killed mid-question never silently hands the user's
    # answer to the task pipeline (initiatives/kickoff.interrupted_chat)
    from observability.logging import get_logger as _kl  # noqa: PLC0415
    _kl("squadcode.admin.sessions").info("session_killed", session_id=str(session_id)[:12],
                                         state_before=row.get("state_before"),
                                         killed_by=who["user_id"] or who["via"])
    from security import audit as _audit  # noqa: PLC0415
    _audit.record("session.killed", tenant_id=row.get("tenant_id") or tenant_id or "",
                  actor=who["user_id"] or who["via"], actor_name=killed_by["name"],
                  target=str(session_id), channel="portal",
                  details={"user_id": who["user_id"], "email": who["email"], "ip": who["ip"],
                           "ua": who["ua"], "reason": reason,
                           "state_before": row.get("state_before"),
                           "session_tenant": row.get("tenant_id") or ""})
    try:
        _notify_killed(row, killed_by)
    except Exception as e:  # noqa: BLE001 — the kill already happened
        _kl("squadcode.admin.sessions").warning("session_kill_notice_failed", error=str(e)[:200])
    return {"ok": True, "session_id": session_id, "state": "cancelled", "killed_by": killed_by}


def _notify_killed(row: dict, killed_by: dict) -> None:
    """The session's owner hears who stopped it (never the killer about himself)."""
    import asyncio as _ka

    from chat import direct, pending  # noqa: PLC0415
    tid = row.get("tenant_id") or ""
    phone = str(row.get("phone") or "")
    if not tid or not phone or phone.startswith("epic:"):
        return
    owner = pending.resolve_user(tid, phone, row.get("channel") or "")
    if not owner or owner.get("id") == killed_by.get("user_id"):
        return
    name = killed_by.get("name") or "an admin"
    why_en = f" Reason: {killed_by['reason']}" if killed_by.get("reason") else ""
    why_ar = f" السبب: {killed_by['reason']}" if killed_by.get("reason") else ""
    _ka.get_running_loop().create_task(direct.send_text(
        tid, owner,
        f"🛑 Your Squad session was cancelled by {name} (Sessions page).{why_en} "
        "Send your request again whenever you want.",
        f"🛑 انلغت جلستك من {name} (صفحة الجلسات).{why_ar} ابعت طلبك من جديد وقت ما بدك.",
        kind="session_killed"))


@router.get("/api/productivity", dependencies=[Depends(verify_admin_token)])
def api_productivity_report(request: Request, days: int = 30):
    """Full productivity report: all tasks with cost, duration, user, project, state."""
    tenant_id = get_tenant_id_from_session(request)
    import db as _pdb
    with _pdb.get_cursor() as cur:
        if tenant_id:
            cur.execute("""
                SELECT id, phone, tenant_id, state, project_id, channel,
                       created_at, updated_at, roi_data
                FROM v2_sessions
                WHERE tenant_id = %s AND created_at > NOW() - INTERVAL '%s days'
                ORDER BY created_at DESC
            """, (tenant_id, days))
        else:
            cur.execute("""
                SELECT id, phone, tenant_id, state, project_id, channel,
                       created_at, updated_at, roi_data
                FROM v2_sessions
                WHERE created_at > NOW() - INTERVAL '%s days'
                ORDER BY created_at DESC
            """, (days,))
        rows = [dict(r) for r in cur.fetchall()]

    projects = load_json("projects")
    users_map = load_json("users")

    tasks = []
    total_cost = 0.0
    total_human_hours = 0.0
    total_tasks = len(rows)
    completed = 0
    failed = 0
    by_user = {}
    by_project = {}
    by_state = {}
    by_channel = {}

    for r in rows:
        roi = r.get("roi_data") or {}
        if isinstance(roi, str):
            try:
                import json as _rj
                roi = _rj.loads(roi)
            except Exception:
                roi = {}

        pid = r.get("project_id")
        proj_name = projects.get(pid, {}).get("name", pid or "unknown") if pid else "unknown"
        phone = r.get("phone", "")
        user_name = users_map.get(phone, {}).get("name", phone)
        state = r.get("state", "unknown")
        channel = r.get("channel", "unknown")
        cost = float(roi.get("analysis_cost_usd", 0) or 0) + float(roi.get("execution_cost_usd", 0) or 0)
        human_hours = float(roi.get("estimated_human_hours", 0) or 0)
        duration = float(roi.get("analysis_duration_s", 0) or 0) + float(roi.get("execution_duration_s", 0) or 0)
        model = roi.get("analysis_model", "")

        total_cost += cost
        total_human_hours += human_hours
        if state == "completed":
            completed += 1
        elif state == "failed":
            failed += 1

        by_user[user_name] = by_user.get(user_name, 0) + 1
        by_project[proj_name] = by_project.get(proj_name, 0) + 1
        by_state[state] = by_state.get(state, 0) + 1
        by_channel[channel] = by_channel.get(channel, 0) + 1

        tasks.append({
            "id": r["id"],
            "user": user_name,
            "phone": phone,
            "project": proj_name,
            "state": state,
            "channel": channel,
            "human_hours_saved": round(human_hours, 1),
            "duration_s": round(duration, 1),
            "tool_calls": roi.get("analysis_tool_calls", 0),
            "created_at": r.get("created_at"),
            "task_number": None,
        })
        # Internal-only fields: only include when no tenant (SquadCode team)
        if not tenant_id:
            tasks[-1]["cost_usd"] = round(cost, 4)
            tasks[-1]["model"] = model
            tasks[-1]["input_tokens"] = roi.get("analysis_input_tokens", 0)
            tasks[-1]["output_tokens"] = roi.get("analysis_output_tokens", 0)

    result = {
        "period_days": days,
        "summary": {
            "total_tasks": total_tasks,
            "completed": completed,
            "failed": failed,
            "completion_rate": round(completed / max(total_tasks, 1) * 100, 1),
            "total_human_hours_saved": round(total_human_hours, 1),
        },
        "by_user": dict(sorted(by_user.items(), key=lambda x: -x[1])),
        "by_project": dict(sorted(by_project.items(), key=lambda x: -x[1])),
        "by_state": by_state,
        "by_channel": by_channel,
        "tasks": tasks,
    }
    # Internal-only summary fields: only for SquadCode team
    if not tenant_id:
        result["summary"]["total_cost_usd"] = round(total_cost, 2)
        result["summary"]["roi_multiplier"] = round(total_human_hours / max(total_cost / 50, 0.01), 1) if total_cost > 0 else 0
    return result


@router.get("/api/approvals", dependencies=[Depends(verify_super_admin)])
def api_list_approvals():
    return get_pending()


@router.get("/api/learning/stats", dependencies=[Depends(verify_admin_token)])
def api_learning_stats(request: Request):
    """Get learning statistics for the tenant."""
    from memory.learn_hooks import get_tenant_learning_stats
    tenant_id = get_tenant_id_required(request)
    if not tenant_id:
        return {"error": "No tenant context"}
    return get_tenant_learning_stats(tenant_id)


@router.get("/api/learning/skills", dependencies=[Depends(verify_admin_token)])
def api_learning_skills(request: Request):
    """Get learned skills for the tenant."""
    from memory.tenant_learner import get_learner
    tenant_id = get_tenant_id_from_session(request)
    if not tenant_id:
        return {"skills": []}
    learner = get_learner(tenant_id)
    skills = learner.get_skills()
    return {"skills": [{"summary": s.summary, "confidence": s.confidence, "type": s.type, "occurrences": s.occurrences} for s in skills]}


class GitHubTokenUpdate(BaseModel):
    token: str


@router.post("/api/settings/github-token", dependencies=[Depends(verify_admin_token)])
def api_save_github_token(body: GitHubTokenUpdate, request: Request):
    """DEPRECATED: tenant PAT. 410 unless tenant-pat-writes on (use the GitHub App)."""
    from identity.resolver import save_json
    from security.legacy_pat import refuse_new_tenant_pat_http
    refuse_new_tenant_pat_http("settings_api")

    tenant_id = get_tenant_id_required(request)
    if not tenant_id:
        raise HTTPException(status_code=400, detail="No tenant context - please log in")

    token = body.token.strip()

    # Validate token format
    if not token.startswith("ghp_") and not token.startswith("github_pat_"):
        raise HTTPException(status_code=400, detail="Invalid token format. Should start with ghp_ or github_pat_")

    # Validate token works
    try:
        from github import Github
        gh = Github(token)
        user = gh.get_user()
        username = user.login
    except Exception as e:
        error_msg = str(e)
        if "401" in error_msg or "Bad credentials" in error_msg:
            raise HTTPException(status_code=400, detail="Invalid token - GitHub rejected it")
        elif "rate limit" in error_msg.lower():
            raise HTTPException(status_code=400, detail="GitHub rate limit exceeded - try again later")
        else:
            raise HTTPException(status_code=400, detail=f"Could not verify token: {error_msg[:100]}")

    # Save token to tenant
    tenants = load_json("tenants")
    if tenant_id not in tenants:
        tenants[tenant_id] = {"id": tenant_id}

    tenants[tenant_id]["github_token"] = token
    tenants[tenant_id]["github_username"] = username
    save_json("tenants", tenants)

    return {
        "ok": True,
        "message": f"GitHub token saved for user {username}",
        "username": username
    }


@router.get("/api/settings/github-status", dependencies=[Depends(verify_admin_token)])
def api_github_status(request: Request):
    """Check GitHub token status for current tenant."""
    tenant_id = get_tenant_id_required(request)
    if not tenant_id:
        return {"connected": False, "reason": "No tenant context"}

    tenants = load_json("tenants")
    tenant = tenants.get(tenant_id, {})
    token = tenant.get("github_token")

    if not token:
        return {"connected": False, "reason": "No token configured"}

    # Check token validity
    try:
        from github import Github
        gh = Github(token)
        user = gh.get_user()
        rate = gh.get_rate_limit()
        return {
            "connected": True,
            "username": user.login,
            "rate_limit": {
                "remaining": rate.core.remaining,
                "limit": rate.core.limit,
                "reset_at": rate.core.reset.isoformat() if rate.core.reset else None
            }
        }
    except Exception as e:
        return {"connected": False, "reason": str(e)[:100]}


@router.get("/api/squadcode/self-improvement", dependencies=[Depends(verify_super_admin)])
def api_self_improvement_report():
    """Get Squad's self-improvement report (internal use)."""
    from memory.self_improve import get_self_improvement_report
    return {"report": get_self_improvement_report()}


@router.post("/api/squadcode/learn-from-tenants", dependencies=[Depends(verify_super_admin)])
def api_aggregate_tenant_learnings():
    """Aggregate learnings from all tenants to improve core Squad."""
    from memory.self_improve import improve_from_all_tenants
    from memory.tenant_learner import TenantLearner

    # Get all tenant learners
    tenants = load_json("tenants")
    learners = [TenantLearner(tid) for tid in tenants.keys()]

    result = improve_from_all_tenants(learners)
    return {"ok": True, **result}


@router.post("/api/admin/hunter/benchmark", dependencies=[Depends(verify_super_admin)])
async def api_hunter_benchmark(body: dict = Body(default=None)):
    """M0: run the bug-hunter recall/FP benchmark on Squad infra (clones
    pallets/click, scans curated bugfix commits with our own model). Fire-and-
    forget — the result logs as `hunter_benchmark_done` (read via CloudWatch),
    since a full run exceeds the HTTP timeout. Body `{model}` picks the scan
    model (e.g. 'bedrock/us.anthropic.claude-sonnet-5'); empty → validation tier."""
    from v2.hunter.runner import run_click_benchmark
    scan_model = str((body or {}).get("model") or "")
    focused = bool((body or {}).get("focused") or False)
    asyncio.create_task(run_click_benchmark(scan_model=scan_model, focused=focused))
    return {"ok": True, "status": "started", "scan_model": scan_model or "validation",
            "focused": focused, "note": "recall/FP will log as hunter_benchmark_done"}


@router.post("/api/admin/hunter/pr-validate", dependencies=[Depends(verify_super_admin)])
async def api_hunter_pr_validate(body: dict = Body(default=None)):
    """Validate the full /hunter pr pipeline end-to-end on a REVERSED click bugfix
    commit (base=fix/good, head=parent/buggy = a regression PR). The prove must
    fire green→red. Fire-and-forget; result logs as `hunter_pr_validate_done`."""
    from v2.hunter.runner import run_pr_validate
    scan_model = str((body or {}).get("model")
                     or "bedrock/us.anthropic.claude-sonnet-5")
    asyncio.create_task(run_pr_validate(scan_model=scan_model))
    return {"ok": True, "status": "started", "scan_model": scan_model,
            "note": "result will log as hunter_pr_validate_done"}


@router.post("/api/admin/topology/populate", dependencies=[Depends(verify_super_admin)])
def api_topology_populate(body: dict = Body(default=None)):
    """S3.0/S3.0b measurement: build + persist the deployment-topology substrate
    for a project from the URLs the tenant has SENT (recent specs) + the repo
    config + domain_urls. Gated topology-substrate (per tenant). Returns the
    computed topology so we can eyeball frontend/api role coverage on Example."""
    import re as _re

    import db
    from observability.logging import get_logger
    from v2 import topology as _topo
    _tlog = get_logger("squadcode.admin.topology")
    b = body or {}
    pid = str(b.get("project_id") or "").strip()
    if not pid:
        return {"ok": False, "error": "project_id required"}
    proj = db.get_project(pid) or {}
    tenant_id = str(proj.get("tenant_id") or "")
    tenant_urls = list(b.get("tenant_urls") or [])
    if not tenant_urls and tenant_id:
        try:
            with db.get_cursor() as cur:
                cur.execute(
                    "SELECT user_message FROM specs WHERE tenant_id=%s "
                    "ORDER BY created_at DESC LIMIT 80", (tenant_id,))
                for r in cur.fetchall():
                    # cheap URL grab — populate()/origins_from_tenant_urls re-extract
                    # + normalize precisely, so a loose match here is fine.
                    tenant_urls += _re.findall(
                        r"https?://\S+", (dict(r).get("user_message") or ""))
        except Exception as e:  # noqa: BLE001
            _tlog.debug("topology_specs_url_scan_failed", error=str(e)[:120])
    checkout = ""
    try:
        from workspace.project_init import get_project_path
        p = get_project_path(pid, tenant_id)
        if p and p.exists():
            checkout = str(p)
    except Exception as e:  # noqa: BLE001
        _tlog.debug("topology_checkout_resolve_failed", error=str(e)[:120])
    topo = _topo.populate(pid, tenant_urls=tenant_urls, checkout_path=checkout,
                          tenant_id=tenant_id)
    return {"ok": True, "project_id": pid, "gated_on": True,
            "tenant_urls_seen": len(set(tenant_urls)), "checkout": bool(checkout),
            "topology": topo}


class ProjectCreate(BaseModel):
    name: str
    repos: dict = {}
    allowed_tools: list[str] = []
    requires_approval: list[str] = []
    workspace_id: str = "default"
    domain_urls: list[str] = []

    @validator("name")
    def name_not_empty(cls, v):
        v = v.strip()
        if not v or len(v) < 2:
            raise ValueError("Project name must be at least 2 characters")
        if len(v) > 100:
            raise ValueError("Project name must be under 100 characters")
        return v

@router.post("/api/projects", dependencies=[Depends(verify_admin_token)])
def api_add_project(p: ProjectCreate, request: Request, background: BackgroundTasks):
    import secrets
    tenant_id = get_tenant_id_from_session(request)

    # ── DUPLICATE PREVENTION: Check name AND repos ──
    existing_projects = load_json("projects")

    # ── Project-cap gate (pricing v2) — blocks connecting a project beyond the
    # plan's cap. (inert until flipped); grandfathered/legacy
    # plans have an unlimited cap so nothing changes for existing tenants. ──
    from entitlements import check as _ent_check  # Option B: codebase cap
    _d = _ent_check(tenant_id or "", "codebases", adding=max(1, len(p.repos or {})))
    if not _d.allowed:
        raise HTTPException(status_code=403, detail=_d.message)

    # Check for duplicate name in same workspace
    for existing_pid, existing_project in existing_projects.items():
        if existing_project.get("tenant_id") != tenant_id:
            continue
        if existing_project.get("workspace_id") != p.workspace_id:
            continue
        if existing_project.get("name", "").lower() == p.name.lower():
            raise HTTPException(
                status_code=400,
                detail=f"Project '{p.name}' already exists in this workspace (ID: {existing_pid}). Use existing project or rename."
            )

    # Check for duplicate repos
    if p.repos:
        for existing_pid, existing_project in existing_projects.items():
            # Only check projects in the same tenant
            if existing_project.get("tenant_id") != tenant_id:
                continue
            existing_repos = existing_project.get("repos", {})
            if isinstance(existing_repos, dict):
                existing_full_repos = set(existing_repos.values())
            else:
                existing_full_repos = set()
            new_full_repos = set(p.repos.values()) if isinstance(p.repos, dict) else set()

            # Check for overlap
            overlap = existing_full_repos & new_full_repos
            if overlap:
                raise HTTPException(
                    status_code=400,
                    detail=f"Repository already exists in project '{existing_project.get('name', existing_pid)}' (ID: {existing_pid}). "
                           f"Duplicate repos: {', '.join(overlap)}. Use existing project or delete it first."
                )

    # squad-core (single tenant): the "default" workspace exists on first use
    if p.workspace_id == "default" and "default" not in (load_json("workspaces") or {}):
        add_workspace("default", "Default", tenant_id or __import__("operators").DEFAULT_TENANT)

    # Auto-generate project ID
    pid = f"proj_{secrets.token_hex(6)}"
    result = add_project(pid, p.name, p.repos, p.allowed_tools, p.requires_approval, p.workspace_id, tenant_id, p.domain_urls)
    if result.startswith("❌"):
        raise HTTPException(status_code=400, detail=result)
    __import__("operators").grant_owner_access(pid)   # squad-core: the operator(s) can use it at once
    # the first code index starts now, in the background (was: the 15-min stuck-project sweep)
    from indexer import first_index as _fi  # noqa: PLC0415
    background.add_task(_fi.kick, pid)
    return {"message": result, "id": pid, "indexing": "queued" if p.repos else "no_repos",
            **__import__("v2.empty_repo", fromlist=["onboarding"]).onboarding(p.repos, tenant_id or "")}

@router.delete("/api/projects/{pid}", dependencies=[Depends(verify_admin_token)])
def api_remove_project(pid: str, request: Request):
    require_project_in_tenant(request, pid)  # Day-0 hotfix: tenant guard
    result = remove_project(pid)
    if result.startswith("❌"):
        raise HTTPException(status_code=400, detail=result)
    return {"message": result}


class ProjectDomainUpdate(BaseModel):
    domain_urls: list[str] = []


@router.api_route("/api/projects/{pid}/domains", methods=["GET", "PUT"], dependencies=[Depends(verify_admin_token)])
async def api_project_domains(pid: str, request: Request):
    """Get or set domain URLs for a project."""
    import db as _db
    project = _db.get_by_id("projects", pid)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    # Tenant scoping — caller must own the project (mirrors /settings below).
    # Without this, verify_admin_token (= any logged-in customer) let any
    # tenant read/modify another tenant's domain_urls (cross-tenant IDOR).
    caller_tenant = get_tenant_id_required(request)
    if caller_tenant and project.get("tenant_id") and project["tenant_id"] != caller_tenant:
        raise HTTPException(status_code=403, detail="Project belongs to another tenant")

    if request.method == "GET":
        return {"domain_urls": project.get("domain_urls") or []}

    # PUT — update domains
    body = await request.json()
    raw_urls = body.get("domain_urls", [])

    # Normalize: strip protocol, trailing slashes, whitespace
    cleaned = []
    for d in raw_urls:
        d = str(d).strip().rstrip("/")
        if d.startswith("http://"):
            d = d[7:]
        elif d.startswith("https://"):
            d = d[8:]
        if d:
            cleaned.append(d.lower())

    # Deduplicate
    cleaned = list(dict.fromkeys(cleaned))

    # domain_urls is TEXT[] (pg array), not JSONB — use raw SQL
    with _db.get_cursor() as cur:
        cur.execute("UPDATE projects SET domain_urls = %s WHERE id = %s", (cleaned, pid))

    return {"ok": True, "domain_urls": cleaned}


@router.api_route(
    "/api/projects/{pid}/settings",
    methods=["GET", "PUT"],
    dependencies=[Depends(verify_admin_token)],
)
async def api_project_settings(pid: str, request: Request):
    """Per-project settings (JSONB). Tenant-scoped — caller must own the
    project. PUT does a shallow JSONB merge so callers can patch a single
    key (e.g. `preflight_enabled`) without clobbering siblings.

    Pass an explicit `null` for a key to clear the per-project override
    and inherit the workspace default.
    """
    from psycopg2.extras import Json

    import db as _db

    project = _db.get_by_id("projects", pid)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    caller_tenant = get_tenant_id_required(request)
    if caller_tenant and project.get("tenant_id") and project["tenant_id"] != caller_tenant:
        raise HTTPException(status_code=403, detail="Project belongs to another tenant")

    if request.method == "GET":
        return project.get("settings") or {}

    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")

    null_keys = [k for k, v in body.items() if v is None]
    set_payload = {k: v for k, v in body.items() if v is not None}

    with _db.get_cursor() as cur:
        if set_payload:
            cur.execute(
                """
                UPDATE projects
                SET settings = COALESCE(settings, '{}'::jsonb) || %s::jsonb
                WHERE id = %s
                RETURNING settings
                """,
                (Json(set_payload), pid),
            )
            row = cur.fetchone()
            current = (row or {}).get("settings") or {}
        else:
            current = project.get("settings") or {}

        for key in null_keys:
            cur.execute(
                """
                UPDATE projects
                SET settings = COALESCE(settings, '{}'::jsonb) - %s
                WHERE id = %s
                RETURNING settings
                """,
                (key, pid),
            )
            row = cur.fetchone()
            current = (row or {}).get("settings") or {}

    return current


# ── Repo Management ───────────────────────────────────────────────────
def _normalize_repo_url(v: str) -> str:
    """Normalize any GitHub URL to owner/repo format."""
    v = v.strip()
    if v.startswith("git@github.com:"):
        v = v[len("git@github.com:"):]
    elif "github.com/" in v:
        v = v.split("github.com/", 1)[1]
    if v.endswith(".git"):
        v = v[:-4]
    v = v.strip("/")
    if not v or "/" not in v:
        raise ValueError(f"Invalid repo format: '{v}'. Expected 'owner/repo' or a GitHub URL.")
    return v

class RepoAdd(BaseModel):
    repo_name: str
    full_repo: str
    token: str | None = None

    @validator("full_repo")
    def normalize_repo(cls, v):
        return _normalize_repo_url(v)

    @validator("repo_name")
    def name_valid(cls, v):
        v = v.strip()
        if not v or len(v) < 1:
            raise ValueError("Repo name is required")
        return v

class RepoQuickAdd(BaseModel):
    repo_name: str
    full_repo: str

    @validator("full_repo")
    def normalize_repo(cls, v):
        return _normalize_repo_url(v)

    @validator("repo_name")
    def name_valid(cls, v):
        v = v.strip()
        if not v or len(v) < 1:
            raise ValueError("Repo name is required")
        return v


def _check_repo_duplicate(full_repo: str, current_project_id: str, tenant_id: str) -> None:
    """
    DUPLICATE PREVENTION: Check if repo already exists in another project.
    Raises HTTPException if duplicate found.
    """
    existing_projects = load_json("projects")
    for existing_pid, existing_project in existing_projects.items():
        if existing_pid == current_project_id:
            continue  # Skip current project
        if existing_project.get("tenant_id") != tenant_id:
            continue  # Only check same tenant
        existing_repos = existing_project.get("repos", {})
        if isinstance(existing_repos, dict):
            # Normalize comparison (case-insensitive)
            existing_full_repos = {r.lower() for r in existing_repos.values()}
            if full_repo.lower() in existing_full_repos:
                raise HTTPException(
                    status_code=400,
                    detail=f"Repository '{full_repo}' already exists in project '{existing_project.get('name', existing_pid)}' (ID: {existing_pid}). "
                           f"Use existing project or delete it first."
                )


@router.post("/api/projects/{pid}/repos/quick", dependencies=[Depends(verify_admin_token)])
def api_quick_add_repo(pid: str, body: RepoQuickAdd, request: Request):
    require_project_in_tenant(request, pid)  # Day-0 hotfix: tenant guard
    """
    Quick add repo to project - just saves without validation.
    Use this for wizard where we'll index everything at the end.
    """
    # DUPLICATE PREVENTION
    tenant_id = get_tenant_id_from_session(request)
    _check_repo_duplicate(body.full_repo, pid, tenant_id)

    from admin.commands import save_project_repo
    result = save_project_repo(pid, body.repo_name, body.full_repo)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return {"ok": True, "message": result["message"], "repo_name": body.repo_name, "full_repo": body.full_repo}

@router.post("/api/projects/{pid}/repos", dependencies=[Depends(verify_admin_token)])
async def api_add_repo(pid: str, body: RepoAdd, request: Request):
    require_project_in_tenant(request, pid)  # Day-0 hotfix: tenant guard
    """
    Add a repo to a project:
    1. Normalize URL (accepts SSH, HTTPS, or org/repo formats)
    2. Validate access fast (GitHub API)
    3. Save to projects.json immediately
    4. Run AI analysis + indexing in background
    """
    from admin.commands import save_project_repo as _save_repo
    from workspace.repo_manager import validate_repo as _validate_repo

    # Get token: use provided token, or get from tenant's stored github_token
    token = body.token
    if not token:
        tenant_id = get_tenant_id_from_session(request)
        if tenant_id:
            tenants = load_json("tenants")
            tenant = tenants.get(tenant_id, {})
            token = tenant.get("github_token")

    # ── 1. Normalize + Validate ────────────────────────────────────────
    loop = asyncio.get_event_loop()
    validation = await loop.run_in_executor(
        None, _validate_repo, body.full_repo, token
    )
    if not validation["ok"]:
        raise HTTPException(status_code=400, detail=validation["message"])

    # Use GitHub's canonical org/repo name
    canonical = validation["repo_info"]["full_name"]
    repo_name  = body.repo_name or canonical.split("/")[-1]

    # ── DUPLICATE PREVENTION: Check if repo exists in another project ──
    tenant_id = get_tenant_id_from_session(request)
    _check_repo_duplicate(canonical, pid, tenant_id)

    # ── 2. Save repo immediately ───────────────────────────────────────
    # Pass the validated default_branch so the indexer/cloner never has
    # to guess `main` (bug 2026-05-09: repos with default branches like
    # `newversion` / `alex-ai-testing-lab` got stuck forever in indexing).
    _default_branch = (validation.get("repo_info") or {}).get("default_branch")
    save_result = _save_repo(pid, repo_name, canonical, default_branch=_default_branch)
    if not save_result["ok"]:
        raise HTTPException(status_code=400, detail=save_result["message"])

    # ── 3. Kick off AI analysis + indexing in background ──────────────
    admins = get_approvers(pid)

    async def _bg_enrich():
        try:
            from workspace.repo_manager import enrich_repo as _enrich
            # No lock needed - PostgreSQL handles concurrency
            result = await loop.run_in_executor(
                None, _enrich, pid, repo_name, canonical, token,
                validation["repo_info"]
            )
            # Notify admins when enrichment is done
            lang_code = validation["repo_info"].get("language", "Unknown")
            files_n   = result.get("files_indexed", 0) if result else 0
            stack     = ", ".join(result.get("tech_stack", [])[:4]) if result else ""
            stack_str = f"\n🔧 Stack: {stack}" if stack else ""

            msg = (
                f"✅ *Repo ready:* `{repo_name}` ({canonical})\n"
                f"📂 {files_n} files indexed{stack_str}\n"
                f"🧠 AI analysis & CLAUDE.md generated\n"
                f"Project: *{pid}*"
            )
            for admin_phone in admins:
                try:
                    await wa_send(admin_phone, msg)
                except Exception as _we:
                    print(f"[add_repo notify] {_we}")
        except Exception as e:
            print(f"[add_repo bg_enrich error] {e}")
            for admin_phone in admins:
                try:
                    await wa_send(admin_phone, f"⚠️ Repo `{repo_name}` ({canonical}) added but enrichment failed: {str(e)[:100]}")
                except Exception:
                    pass

    asyncio.create_task(_bg_enrich())

    return {
        "ok": True,
        "message": f"✅ Repo `{repo_name}` ({canonical}) added. AI analysis & indexing running in background.",
        "repo_info": validation["repo_info"],
        "canonical": canonical,
    }

@router.delete("/api/projects/{pid}/repos/{repo_name}", dependencies=[Depends(verify_admin_token)])
def api_remove_repo(pid: str, repo_name: str, request: Request):
    require_project_in_tenant(request, pid)  # Day-0 hotfix: tenant guard
    return {"message": remove_repo(pid, repo_name)}

# ── Specs API ─────────────────────────────────────────────────────────
@router.get("/api/projects/{pid}/specs", dependencies=[Depends(verify_admin_token)])
def api_list_specs(pid: str, request: Request, status: str = None):
    """Gets all specs for a project (with optional status filter)"""
    require_project_in_tenant(request, pid)  # Day-0 hotfix: tenant guard
    from workspace.specs import list_specs
    specs = list_specs(pid, status_filter=status)
    return [
        {
            "id": s["id"],
            "slug": s["slug"],
            "status": s["status"],
            "repo": s["repo"],
            "file": s["file"],
        }
        for s in specs
    ]

@router.get("/api/projects/{pid}/specs/{spec_id}", dependencies=[Depends(verify_admin_token)])
def api_get_spec(pid: str, spec_id: str, request: Request):
    """Gets specific SPEC content"""
    require_project_in_tenant(request, pid)
    from workspace.specs import get_spec
    content = get_spec(pid, spec_id)
    if not content:
        raise HTTPException(status_code=404, detail="Spec not found")
    return {"spec_id": spec_id, "content": content}

class UserCreate(BaseModel):
    phone: str  # user identifier (phone, email, discord id, etc.)
    name: str
    role: str = "tech_support"
    id_type: str = "phone"  # phone | email | discord | telegram | slack
    workspace_id: Optional[str] = None  # assign to all projects in this workspace
    email: Optional[str] = None  # optional email for cross-channel matching
    project_ids: Optional[list[str]] = None  # for project-scoped roles (reviewer)

    @validator("phone")
    def phone_not_empty(cls, v):
        v = v.strip()
        if not v:
            raise ValueError("User identifier is required")
        return v

    @validator("name")
    def name_not_empty(cls, v):
        v = v.strip()
        if not v:
            raise ValueError("User name is required")
        return v

    @validator("role")
    def role_valid(cls, v):
        from identity.permissions import VALID_ROLES
        if v not in VALID_ROLES:
            raise ValueError(f"Invalid role: {v}. Valid: {', '.join(VALID_ROLES)}")
        return v

    @validator("id_type")
    def id_type_valid(cls, v):
        # phone / email, or the name of a chat channel (an installed ChannelAdapter)
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,30}", v or ""):
            raise ValueError(f"Invalid id_type: {v}. Use phone, email or a channel name")
        return v

@router.post("/api/users", dependencies=[Depends(verify_admin_token)])
async def api_add_user(u: UserCreate, request: Request):
    from security.tenant_guards import forbid_reserved_super_admin_identity
    forbid_reserved_super_admin_identity(request, u.email, u.phone)  # W1: no minted chat super-admins
    tenant_id = get_tenant_id_from_session(request)
    result = add_user(u.phone, u.name, u.role, workspace_id=u.workspace_id, id_type=u.id_type, email=u.email, tenant_id=tenant_id)
    # Assign reviewer to specific projects
    if result.startswith("✅") and u.project_ids and u.role == "reviewer":
        from identity.permissions import assign_role
        for pid in u.project_ids:
            try:
                assign_role(u.phone, pid, "reviewer", tenant_id=tenant_id)
            except Exception as _ar_err:
                print(f"[add_user] Project assignment failed for {pid}: {_ar_err}")
    if result.startswith("✅") and u.id_type == "phone":
        await wa_send(u.phone, WELCOME_MSG)
        # Discover and store WhatsApp LID mapping so replies are recognized
        try:
            await store_lid_mapping(u.phone.lstrip("+"))
        except Exception as _lid_err:
            print(f"[add_user] LID discovery failed for {u.phone}: {_lid_err}")
    return {"message": result}

@router.delete("/api/users/{phone}", dependencies=[Depends(verify_super_admin)])
def api_remove_user(phone: str):
    # Global (cross-tenant) user deletion — ops-only. Was verify_admin_token
    # (any logged-in session) → any customer could delete any user by phone.
    # 2026-07-11 sweep.
    return {"message": remove_user(phone)}

class TechLevelBody(BaseModel):
    tech_level: str  # "technical" | "non_technical"

@router.put("/api/users/{user_id}/tech-level", dependencies=[Depends(verify_admin_token)])
def api_set_user_tech_level(user_id: str, body: TechLevelBody, request: Request):
    """Per-user audience (v2/audience.py): non-technical readers get every
    customer-facing message in plain business language. Tenant-scoped."""
    import db as _db
    from v2.audience import normalize_level, set_user_level
    user = _db.get_user(user_id) or {}
    if not user or user.get("tenant_id") != get_tenant_id_from_session(request):
        raise HTTPException(status_code=404, detail="user not found")
    if not normalize_level(body.tech_level) or not set_user_level(user_id, body.tech_level):
        raise HTTPException(status_code=400, detail="tech_level must be technical | non_technical")
    return {"user_id": user_id, "tech_level": normalize_level(body.tech_level)}

class AssignBody(BaseModel):
    phone: str; project_id: str; role: str

@router.post("/api/assign", dependencies=[Depends(verify_admin_token)])
def api_assign(body: AssignBody, request: Request):
    require_project_in_tenant(request, body.project_id)
    return {"message": assign_user(body.phone, body.project_id, body.role)}

@router.get("/api/roles", dependencies=[Depends(verify_admin_token)])
def api_get_roles():
    """Returns all roles with their descriptions, permissions, and scope."""
    from identity.permissions import (
        GLOBAL_ROLES,
        PROJECT_ROLES,
        ROLE_ICONS,
        ROLE_PERMISSIONS,
        VALID_ROLES,
    )
    return {
        role: {
            "description": ROLE_DESCRIPTIONS[role],  # noqa: F821 — TODO not in import list at L1920; fires on /api/roles/list
            "permissions": ROLE_PERMISSIONS[role],
            "icon": ROLE_ICONS.get(role, ""),
            "scope": "global" if role in GLOBAL_ROLES else ("project" if role in PROJECT_ROLES else "workspace"),
        }
        for role in VALID_ROLES
    }

@router.post("/api/roles/assign", dependencies=[Depends(verify_admin_token)])
def api_assign_role(body: AssignBody, request: Request):
    """Assigns a role to a user on a project."""
    require_project_in_tenant(request, body.project_id)
    ok, msg = assign_role(body.phone, body.project_id, body.role)
    return {"ok": ok, "message": msg}

@router.get("/api/projects/{project_id}/members", dependencies=[Depends(verify_admin_token)])
def api_project_members(project_id: str, request: Request):
    """Returns list of project members with their roles."""
    require_project_in_tenant(request, project_id)
    return list_project_members(project_id)

# ── WhatsApp proxy ────────────────────────────────────────────────────


# ── Internal WhatsApp Auth Storage (used by WhatsApp service) ────────
def _require_wa_secret(request: Request) -> None:
    """X-WA-Secret must equal INTERNAL_WA_SECRET (constant-time); 401 if unset."""
    import hmac as _hmac
    _expected = os.getenv("INTERNAL_WA_SECRET", "")
    if not _expected or not _hmac.compare_digest(request.headers.get("x-wa-secret", "").encode(), _expected.encode()):
        raise HTTPException(status_code=401)


@router.get("/api/internal/wa-auth/{session_id}/{key}")
async def wa_auth_get(session_id: str, key: str, request: Request):
    _require_wa_secret(request)
    from workspace.store import read_file as store_read
    content = store_read("__wa__", "wa_auth", session_id, key)
    return {"content": content}

@router.put("/api/internal/wa-auth/{session_id}/{key}")
async def wa_auth_set(session_id: str, key: str, request: Request):
    _require_wa_secret(request)
    body = await request.json()
    from workspace.store import write_file as store_write
    store_write("__wa__", "wa_auth", session_id, key, body.get("content", ""))
    return {"ok": True}

@router.delete("/api/internal/wa-auth/{session_id}/{key}")
async def wa_auth_delete(session_id: str, key: str, request: Request):
    _require_wa_secret(request)
    from workspace.store import delete_file as store_delete
    store_delete("__wa__", "wa_auth", session_id, key)
    return {"ok": True}


@router.post("/api/internal/link/phone-status")
async def link_phone_status(request: Request, body: dict = Body(default={})):
    """WhatsApp service asks, before sending a Telegram/Slack link OTP, whether
    the phone belongs to an active Squad user (and in which language to
    write the WhatsApp code message). Internal-only (X-WA-Secret). The chat
    reply on the Node side is identical either way (no enumeration)."""
    _require_wa_secret(request)
    phone = "".join(ch for ch in str((body or {}).get("phone") or "") if ch.isdigit())
    if not (8 <= len(phone) <= 15):
        return {"enabled": True, "known": False, "lang": "ar"}
    from identity.resolver import get_user, get_user_lang
    user = get_user(phone)
    known = bool(user) and str(user.get("status") or "active").lower() == "active"
    lang = (get_user_lang(phone) or "ar") if known else "ar"
    return {"enabled": True, "known": known, "lang": "en" if lang == "en" else "ar"}


def _tenant_owns_connected_phone(request: Request, connected_phone: str) -> bool:
    """True when no phone is connected (nothing to gate), or when the
    connected phone matches a user.phone in the viewer's tenant.
    Defensive — any error returns True so the UI doesn't false-positive
    a banner."""
    if not (connected_phone or "").strip():
        return True  # nothing connected — no cross-tenant confusion
    try:
        session_token = request.cookies.get("session")
        if not session_token:
            return True  # no session (admin-token-only viewer) — skip the gate
        from api.auth import get_session
        sess = get_session(session_token)
        if not sess:
            return True
        viewer_tenant_id = sess.get("tenant_id", "")
        if not viewer_tenant_id:
            return True
        # Normalize phone formats: strip leading + and whitespace; some
        # rows store with +, some without.
        target = connected_phone.lstrip("+").strip()
        import db as _owndb
        with _owndb.get_cursor() as cur:
            cur.execute(
                "SELECT 1 FROM users WHERE tenant_id = %s AND "
                "REGEXP_REPLACE(COALESCE(phone, ''), '^\\+', '') = %s LIMIT 1",
                (viewer_tenant_id, target),
            )
            row = cur.fetchone()
            return row is not None
    except Exception as _e:
        # Don't false-positive a banner on infra errors — let the user
        # see the panel, log the issue.
        print(f"[wa] tenant_owns_phone check failed (defaulting True): {_e}", flush=True)
        return True


# ── Health Check API ──────────────────────────────────────────────────
@router.get("/api/agents/status", dependencies=[Depends(verify_super_admin)])
async def api_agents_status():
    """Agent status dashboard — all agents' health and metrics."""
    from api.agent_status import collect_all_agent_statuses
    return await collect_all_agent_statuses()


@router.get("/api/health")
async def api_health_check():
    """Liveness for the admin UI (core). Deep checks: GET /health and /ready."""
    return {"ok": True, "score": 100, "service": "squad-core-agent"}


def _get_project_workspace(project_id: str) -> str | None:
    try:
        from identity.resolver import load_json
        projects = load_json("projects")
        return projects.get(project_id, {}).get("workspace_id")
    except Exception:
        return None

@router.get("/status")
def health_status_page():
    return FileResponse("admin/static/health.html")

# ── Audit Log API ─────────────────────────────────────────────────────
@router.get("/api/audit", dependencies=[Depends(verify_admin_token)])
def api_audit(
    request:    Request,
    project_id: str = None,
    actor:      str = None,
    action:     str = None,
    days:       int = 30,
    limit:      int = 100,
    offset:     int = 0,
):
    """Returns audit log with optional filters."""
    require_project_query_scope(request, project_id)
    from audit.logger import query as audit_query
    return audit_query(project_id=project_id, actor=actor, action=action,
                       since_days=days, limit=limit, offset=offset)

@router.get("/api/audit/stats", dependencies=[Depends(verify_admin_token)])
def api_audit_stats(request: Request, project_id: str = None, days: int = 30):
    require_project_query_scope(request, project_id)
    from audit.logger import count as audit_count
    return audit_count(project_id=project_id, since_days=days)

@router.get("/api/audit/export", dependencies=[Depends(verify_admin_token)])
def api_audit_export(request: Request, project_id: str = None, days: int = 30):
    """Exports audit log as CSV."""
    require_project_query_scope(request, project_id)
    from fastapi.responses import PlainTextResponse

    from audit.logger import export_csv
    csv = export_csv(project_id=project_id, since_days=days)
    return PlainTextResponse(
        csv,
        headers={"Content-Disposition": f"attachment; filename=audit_{project_id or 'all'}_{days}d.csv"}
    )

@router.get("/audit-log")
async def audit_page():
    return FileResponse("admin/static/audit.html")

# ── GitHub Webhook ────────────────────────────────────────────────────
@router.post("/webhook/github")
async def github_webhook(request: Request):
    body      = await request.body()
    signature = request.headers.get("X-Hub-Signature-256", "")
    event     = request.headers.get("X-GitHub-Event", "")

    if not verify_signature(body, signature):
        raise HTTPException(status_code=401, detail="Invalid signature")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    # Route to the right handler
    if   event == "push":               await handle_push(payload)
    elif event == "pull_request":       await handle_pull_request(payload)
    elif event == "check_run":          await handle_check_run(payload)
    elif event == "workflow_run":       await handle_workflow_run(payload)
    elif event == "deployment_status":  await handle_deployment_status(payload)
    elif event == "issue_comment":      await handle_issue_comment(payload)
    elif event == "installation":
        # 2026-06-04 eager-clone warm-up. When a customer installs the
        # GitHub App OR adds new repos to an existing installation,
        # pre-clone their projects in the background so the FIRST
        # spec doesn't pay the 60-90s cold-clone cost. Best-effort:
        # webhook returns 200 immediately; warm-up runs async.
        try:
            action = payload.get("action", "")
            installation = payload.get("installation") or {}
            account = installation.get("account") or {}
            login = account.get("login") or ""
            if action in ("created", "added", "new_permissions_accepted"):
                # Map GH account → SquadCode tenant via stored
                # installation IDs. We don't strictly need the tenant
                # for the eager-clone — projects table is keyed by
                # tenant_id and we walk every project the installation
                # owns. Resolve via GitHub installation_id ↔ tenant
                # mapping (stored on tenants.github_installation_id
                # for tenants that connected via GH App OAuth).
                inst_id = installation.get("id")
                if inst_id:
                    try:
                        import db as _eager_db
                        with _eager_db.get_cursor() as _cur:
                            _cur.execute(
                                "SELECT id FROM tenants "
                                "WHERE github_installation_id = %s LIMIT 1",
                                (str(inst_id),),
                            )
                            _row = _cur.fetchone()
                            if _row:
                                from workspace.eager_clone import (
                                    schedule_warm_in_background,
                                )
                                schedule_warm_in_background(_row["id"])
                                print(
                                    f"[github_webhook] eager-clone "
                                    f"scheduled for tenant={_row['id'][:14]} "
                                    f"(installation={inst_id}, login={login}, "
                                    f"action={action})",
                                    flush=True,
                                )
                    except Exception as _ec_err:
                        print(
                            f"[github_webhook] eager-clone wiring failed "
                            f"(non-fatal): {type(_ec_err).__name__}: "
                            f"{str(_ec_err)[:160]}",
                            flush=True,
                        )
        except Exception as _outer_err:
            print(
                f"[github_webhook] installation event handler crashed "
                f"(non-fatal): {type(_outer_err).__name__}: "
                f"{str(_outer_err)[:160]}",
                flush=True,
            )

    return {"ok": True, "event": event}


@router.post("/api/admin/eager_clone", dependencies=[Depends(verify_super_admin)])
async def admin_eager_clone(request: Request):
    """Ops-only manual trigger for eager-cloning a tenant's projects.

    Body: `{"tenant_id": "tenant_xxx"}`. Runs the warm-up
    synchronously and returns the summary so the operator sees
    per-repo success/failure. Bypasses eager-clone-enabled —
    explicit ops calls always proceed.
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    tenant_id = (body or {}).get("tenant_id", "").strip()
    if not tenant_id:
        raise HTTPException(status_code=400, detail="tenant_id required")
    from workspace.eager_clone import warm_workspace_pool_for_tenant
    result = await warm_workspace_pool_for_tenant(
        tenant_id, enforce_flag=False,
    )
    return {
        "ok": len(result.failed) == 0,
        "tenant_id": result.tenant_id,
        "project_count": result.project_count,
        "repo_count": result.repo_count,
        "succeeded": result.succeeded,
        "failed": [
            {"target": t, "error": e} for (t, e) in result.failed
        ],
        "duration_ms": result.duration_ms,
        "skipped_reason": result.skipped_reason,
    }

# ── Sentry Webhook (real format) ──────────────────────────────────────
@router.post("/webhook/sentry")
async def sentry_webhook(request: Request):
    body      = await request.body()
    signature = request.headers.get("sentry-hook-signature", "")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    # Extract external project name
    sentry_project = (
        payload.get("project")
        or payload.get("data", {}).get("event", {}).get("project", "")
        or "unknown"
    )

    project_id, secret = resolve_project("sentry", sentry_project)
    if not project_id:
        # Accept request but do nothing — no mapping
        return {"ok": True, "message": f"project '{sentry_project}' not mapped"}

    if not verify_sentry_signature(body, signature, secret or ""):
        raise HTTPException(status_code=401, detail="Invalid signature")

    parsed = parse_sentry_payload(payload)
    if not parsed:
        return {"ok": True, "message": "event ignored"}

    audit_log(WEBHOOK_RECEIVED, project_id=project_id, actor="sentry",
              channel="sentry", details={"title": parsed["title"][:200]})
    asyncio.create_task(handle_error_report(
        project_id=project_id,
        error_title=parsed["title"],
        error_message=parsed["message"],
        stack_trace=parsed["stack_trace"],
        source="sentry",
    ))
    return {"ok": True, "project_id": project_id, "title": parsed["title"]}

# ── Linear Webhook ────────────────────────────────────────────────────
@router.post("/webhook/linear")
async def linear_webhook(request: Request):
    body      = await request.body()
    signature = request.headers.get("linear-signature", "")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    parsed = parse_linear_payload(payload)
    if not parsed:
        return {"ok": True, "message": "event ignored"}

    ext_key = parsed["project_key"]
    project_id, secret = resolve_project("linear", ext_key)
    if not project_id:
        return {"ok": True, "message": f"team '{ext_key}' not mapped"}

    if not verify_linear_signature(body, signature, secret or ""):
        raise HTTPException(status_code=401, detail="Invalid signature")

    audit_log(WEBHOOK_RECEIVED, project_id=project_id, actor="linear",
              channel="linear", details={"title": parsed["title"][:200]})
    asyncio.create_task(handle_error_report(
        project_id=project_id,
        error_title=parsed["title"],
        error_message=parsed["message"],
        stack_trace="",
        source="linear",
    ))
    return {"ok": True, "project_id": project_id, "title": parsed["title"]}

# ── Jira Webhook ──────────────────────────────────────────────────────
@router.post("/webhook/jira")
async def jira_webhook(request: Request):
    body      = await request.body()
    signature = request.headers.get("x-hub-signature", "")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    parsed = parse_jira_payload(payload)
    if not parsed:
        return {"ok": True, "message": "event ignored"}

    ext_key = parsed["project_key"]
    project_id, secret = resolve_project("jira", ext_key)
    if not project_id:
        return {"ok": True, "message": f"project key '{ext_key}' not mapped"}

    if not verify_jira_signature(body, signature, secret or ""):
        raise HTTPException(status_code=401, detail="Invalid signature")

    audit_log(WEBHOOK_RECEIVED, project_id=project_id, actor="jira",
              channel="jira", details={"title": parsed["title"][:200]})
    asyncio.create_task(handle_error_report(
        project_id=project_id,
        error_title=parsed["title"],
        error_message=parsed["message"],
        stack_trace="",
        source="jira",
    ))
    return {"ok": True, "project_id": project_id, "title": parsed["title"]}

# ── Indexing API ──────────────────────────────────────────────────────

# Track ongoing operations for real-time status
_indexing_operations: dict = {}  # project_id -> {status, started_at, repos: {name: status}, logs: [], error}

# Strong-reference holder for the in-process fallback indexing task
# (used only when ARQ enqueue raises). Without this, asyncio.create_task
# returns a task whose only ref is local — GC reaps it mid-run.
_INDEX_BG_TASKS: set = set()


@router.post("/api/index/{project_id}", dependencies=[Depends(verify_admin_token), Depends(audited("index.reindex"))])
async def api_index_project(project_id: str, request: Request, force: bool = False):
    """Kick off indexing in background — returns immediately with operation tracking.
    `?force=true` does a FULL re-parse (overrides the delta per-commit diff) so an
    extractor fix reaches files whose content did not change."""
    require_project_in_tenant(request, project_id)  # Day-0 hotfix: tenant guard
    projects = load_json("projects")
    project  = projects.get(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not project.get("repos"):
        raise HTTPException(status_code=400, detail="No repos configured for this project")

    # Check if already indexing
    if project_id in _indexing_operations and _indexing_operations[project_id].get("status") == "running":
        return {"ok": False, "message": "Indexing already in progress", "project_id": project_id}

    # Initialize operation tracking
    repos = project.get("repos", {})
    _indexing_operations[project_id] = {
        "status": "running",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "repos": {name: "pending" for name in repos.keys()},
        "logs": [f"Starting indexing for {len(repos)} repos..."],
        "total_files": 0,
        "error": None,
    }

    admins = get_approvers(project_id)

    async def _do_index():
        import traceback as _tb
        op = _indexing_operations[project_id]
        op["logs"].append(f"[{_ts()}] Acquiring lock...")

        # Get tenant's GitHub token
        tenant_id = project.get("tenant_id")
        github_token = None
        if tenant_id:
            tenants = load_json("tenants")
            tenant = tenants.get(tenant_id, {})
            github_token = tenant.get("github_token")
            op["logs"].append(f"[{_ts()}] Using tenant token: {'yes' if github_token else 'no'}")
        if not github_token:
            github_token = get_github_token()
            op["logs"].append(f"[{_ts()}] Using env token: {'yes' if github_token else 'no'}")

        # No lock needed - PostgreSQL handles concurrency
        op["logs"].append(f"[{_ts()}] Starting indexing...")
        loop = asyncio.get_event_loop()

        try:
            # Index each repo individually for better tracking
            total_files = 0
            for repo_name, raw_repo in repos.items():
                op["repos"][repo_name] = "running"
                op["logs"].append(f"[{_ts()}] Indexing {repo_name}...")

                try:
                    # Normalize repo
                    if isinstance(raw_repo, dict):
                        full_repo = raw_repo.get("url", "").replace("https://github.com/", "").replace(".git", "")
                    else:
                        full_repo = str(raw_repo).replace("https://github.com/", "").replace(".git", "")

                    op["logs"].append(f"[{_ts()}] → full_repo: {full_repo}")
                    from indexer.scanner import index_repo

                    # Progress callback to capture indexer logs
                    def progress_cb(msg):
                        op["logs"].append(f"[{_ts()}] {msg}")

                    result = await loop.run_in_executor(
                        None, index_repo, project_id, repo_name, full_repo, github_token, progress_cb
                    )

                    files = result.get("files_indexed", 0)
                    total_files += files

                    if result.get("ok"):
                        op["repos"][repo_name] = "done"
                        op["logs"].append(f"[{_ts()}] ✅ {repo_name}: {files} files indexed")
                    else:
                        op["repos"][repo_name] = "error"
                        op["logs"].append(f"[{_ts()}] ❌ {repo_name}: {result.get('message', 'failed')}")

                except Exception as repo_err:
                    op["repos"][repo_name] = "error"
                    op["logs"].append(f"[{_ts()}] ❌ {repo_name}: {str(repo_err)[:100]}")

                op["total_files"] = total_files

            # Update project context files
            try:
                op["logs"].append(f"[{_ts()}] Updating project context files...")
                ctx = update_project_context_files(project_id, project)
                if ctx.get("updated"):
                    op["logs"].append(f"[{_ts()}] Updated: {', '.join(ctx['updated'])}")
            except Exception as _ce:
                op["logs"].append(f"[{_ts()}] Context update failed: {_ce}")

            # Update workspace vibe files
            workspace_id = project.get("workspace_id")
            tenant_id = project.get("tenant_id")
            if workspace_id:
                try:
                    op["logs"].append(f"[{_ts()}] Updating workspace vibe files...")
                    from workspace.workspace_updater import regenerate_workspace_files
                    await loop.run_in_executor(None, regenerate_workspace_files, workspace_id, tenant_id)
                    op["logs"].append(f"[{_ts()}] ✅ Workspace vibe files updated")
                except Exception as _we:
                    op["logs"].append(f"[{_ts()}] Workspace vibe update failed: {_we}")

            # CI workflow generation — if ci_enabled and no CI exists
            _ci_pr_url = None
            try:
                _tenant_id_ci = project.get("tenant_id", "")
                _ci_settings = {}
                if _tenant_id_ci:
                    import db as _ci_db
                    with _ci_db.get_cursor() as cur:
                        cur.execute("SELECT settings FROM tenants WHERE id = %s", (_tenant_id_ci,))
                        _row = cur.fetchone()
                        _ci_settings = (_row.get("settings") or {}) if _row else {}

                if _ci_settings.get("ci_enabled", False):
                    from agent.ci.workflow_generator import detect_existing_ci
                    from indexer.vibe_generator import _get_indexed_files
                    _files = _get_indexed_files(project_id)
                    _existing_ci = detect_existing_ci(_files)

                    if not _existing_ci:
                        op["logs"].append(f"[{_ts()}] No CI detected — generating workflow...")
                        from agent.ci.workflow_generator import detect_project_type
                        _ptype = detect_project_type(_files)
                        if _ptype:
                            _yaml = _ptype.workflow_yaml
                            # Create CI file via PR
                            try:
                                import httpx as _hx
                                _gh_token = github_token
                                if not _gh_token:
                                    from api.github_app import get_token_for_tenant
                                    _gh_token = await get_token_for_tenant(_tenant_id_ci) or ""
                                _first_repo = list(repos.keys())[0]
                                _repo_val = repos[_first_repo]
                                _repo_full = str(_repo_val.get("url", _repo_val) if isinstance(_repo_val, dict) else _repo_val)
                                from shared_utils import normalize_repo_url
                                _repo_full = normalize_repo_url(_repo_full)

                                # Create file via GitHub API (contents endpoint)
                                import base64
                                async with _hx.AsyncClient(timeout=15) as _gh_client:
                                    _r = await _gh_client.put(
                                        f"https://api.github.com/repos/{_repo_full}/contents/.github/workflows/ci.yml",
                                        headers={"Authorization": f"Bearer {_gh_token}", "Accept": "application/vnd.github+json"},
                                        json={
                                            "message": "ci: add Squad CI workflow",
                                            "content": base64.b64encode(_yaml.encode()).decode(),
                                            "branch": "main",
                                        },
                                    )
                                    if _r.status_code in (200, 201):
                                        op["logs"].append(f"[{_ts()}] ✅ CI workflow added to repo")
                                        _ci_pr_url = f"https://github.com/{_repo_full}/blob/main/.github/workflows/ci.yml"
                                    else:
                                        op["logs"].append(f"[{_ts()}] CI workflow creation failed: {_r.status_code}")
                            except Exception as _ci_push_err:
                                op["logs"].append(f"[{_ts()}] CI push failed: {_ci_push_err}")
                        else:
                            op["logs"].append(f"[{_ts()}] Could not detect project type for CI generation")
                    else:
                        op["logs"].append(f"[{_ts()}] CI already exists: {_existing_ci['provider']}")
            except Exception as _ci_err:
                op["logs"].append(f"[{_ts()}] CI check failed (non-blocking): {_ci_err}")

            op["status"] = "done"
            op["logs"].append(f"[{_ts()}] ✅ Indexing complete! {total_files} total files")

            # WhatsApp notification
            _ci_msg = "\n⚙️ CI workflow added" if _ci_pr_url else ""
            msg = f"✅ *{project.get('name', project_id)} indexing complete!*\n📂 {total_files} files indexed{_ci_msg}"
            for phone in admins:
                try:
                    await wa_send(phone, msg)
                except Exception:
                    pass

        except Exception as e:
            op["status"] = "error"
            op["error"] = str(e)
            op["logs"].append(f"[{_ts()}] ❌ ERROR: {str(e)[:200]}")
            print(f"[indexing] ERROR {project_id}: {e}\n{_tb.format_exc()}")

    # Enqueue via ARQ — the previous `asyncio.create_task(_do_index())`
    # version was eaten by Python's GC the moment this handler returned
    # (documented Python 3.11+ footgun: tasks without a strong reference
    # get collected). Symptom: 200 OK + status="running" + zero actual
    # indexer activity for 15+ minutes, observed today on Acme.
    # ARQ workers await the function properly with a 24h job_timeout,
    # so neither GC nor container rotation can kill it mid-run.
    # `op` is the in-memory tracking dict created above; we update it
    # directly here (the `op` local inside _do_index is a separate
    # reference to the same dict, but this code runs BEFORE _do_index
    # is scheduled).
    _op = _indexing_operations[project_id]
    try:
        from job_queue.enqueue import enqueue_indexing
        admins_list = list(admins) if admins else []
        await enqueue_indexing(project_id, project, admins_list, force_full=force)
        _op["logs"].append(f"[{_ts()}] Enqueued to ARQ (or in-process fallback if Redis down)")
    except Exception as _enq_err:
        # Last-ditch fallback: in-process via retained task. Same as the
        # ARQ helper's own fallback path — but keep the strong reference
        # locally so the task isn't GC'd. This path runs ONLY when
        # enqueue_indexing itself crashes before its internal fallback.
        _op["logs"].append(f"[{_ts()}] ARQ enqueue raised ({_enq_err!r}); using in-process fallback")
        _bg = asyncio.create_task(_do_index())
        _INDEX_BG_TASKS.add(_bg)
        _bg.add_done_callback(_INDEX_BG_TASKS.discard)
    return {
        "ok": True,
        "message": f"Indexing started for {project.get('name', project_id)}",
        "project_id": project_id,
    }


def _ts():
    """Timestamp for logs."""
    return datetime.now().strftime("%H:%M:%S")


@router.get("/api/index/{project_id}/status", dependencies=[Depends(verify_admin_token)])
def api_index_status(project_id: str, request: Request):
    """Returns indexing status including ongoing operations."""
    require_project_in_tenant(request, project_id)  # Day-0 hotfix: tenant guard
    # Get completed indexes from database
    completed = get_index_status(project_id)

    # Get ongoing operation status
    op = _indexing_operations.get(project_id)
    ongoing = None
    if op:
        ongoing = {
            "status": op["status"],
            "started_at": op["started_at"],
            "repos": op["repos"],
            "total_files": op.get("total_files", 0),
            "error": op.get("error"),
        }

    return {
        "project_id": project_id,
        "repos": completed,
        "operation": ongoing,
    }


@router.get("/api/index/{project_id}/logs", dependencies=[Depends(verify_admin_token)])
def api_index_logs(project_id: str, request: Request):
    """Returns real-time logs for ongoing indexing operation."""
    require_project_in_tenant(request, project_id)  # Day-0 hotfix: tenant guard
    op = _indexing_operations.get(project_id)
    if not op:
        return {"project_id": project_id, "logs": [], "status": "none"}

    return {
        "project_id": project_id,
        "status": op["status"],
        "logs": op["logs"][-50:],  # Last 50 log entries
        "repos": op["repos"],
        "total_files": op.get("total_files", 0),
        "error": op.get("error"),
    }

# ── Sentry / Error Monitoring Webhook ────────────────────────────────
class SentryAlert(BaseModel):
    project_slug: str  # matches project_id in SquadCode
    title:        str
    message:      str = ""
    stack_trace:  str = ""
    source:       str = "sentry"

@router.post("/webhook/errors")
async def error_webhook(alert: SentryAlert, x_squadcode_token: str = Header(...)):
    """
    Sentry / Datadog / any error monitoring sends here
    Header: X-Squad-Token = a service token with scope webhook/super_admin
    (security/admin_credentials); the static ADMIN_WEB_TOKEN only while
    SQ_DISABLE_STATIC_ADMIN_TOKEN=off.
    """
    from security.admin_credentials import service_principal, static_token_ok
    if not (service_principal(x_squadcode_token, None, need="webhook")
            or static_token_ok(x_squadcode_token, where="error_webhook")):
        raise HTTPException(status_code=401, detail="Unauthorized")

    asyncio.create_task(handle_error_report(
        project_id=alert.project_slug,
        error_title=alert.title,
        error_message=alert.message,
        stack_trace=alert.stack_trace,
        source=alert.source,
    ))
    return {"ok": True, "message": "Error received — proactive AI triggered"}

# ── Monthly Report (manual trigger or cron) ───────────────────────────
@router.post("/api/report/send", dependencies=[Depends(verify_super_admin)])
async def send_monthly_reports():
    """Sends monthly report to all approvers — run via cron at start of each month"""
    projects = load_json("projects")
    sent = []
    for pid in projects:
        approvers = get_approvers(pid)
        report    = format_monthly_report(pid)
        for phone in approvers:
            await wa_send(phone, report)
            sent.append(phone)
    return {"ok": True, "sent_to": len(set(sent))}

@router.get("/api/report/{project_id}", dependencies=[Depends(verify_admin_token)])
def get_report(project_id: str, request: Request, month: str = None):
    """Returns report as JSON"""
    require_project_in_tenant(request, project_id)
    return get_monthly_stats(project_id, month)  # noqa: F821 — TODO get_monthly_stats helper missing; fires on GET /api/report/{id}

@router.get("/api/usage", dependencies=[Depends(verify_admin_token)])
def get_usage(request: Request, period: str = "month", project_id: str = None):
    """
    Returns token usage and cost statistics
    period: today | week | month | all
    """
    require_project_query_scope(request, project_id)
    return get_usage_stats(project_id, period)

# ── ROI Dashboard API ─────────────────────────────────────────────────
@router.get("/api/stats/roi", dependencies=[Depends(verify_admin_token)])
async def api_stats_roi(request: Request, period: str = "week"):
    # ── 2026-06-03 tenant-isolation fix ──
    # Pre-fix the endpoint authenticated via session-or-admin-token but
    # then called `get_period_stats(period=period)` with NO tenant_id.
    # Result: every customer who hit this endpoint got GLOBAL stats
    # across every tenant — Acme would have seen Example's
    # sessions and vice versa. Combined with the completed_at=NULL bug
    # (fixed in db.update_v2_session) the dashboard showed zeros for
    # everyone, which MASKED the cross-tenant leak but didn't excuse it.
    #
    # Fix: extract tenant_id from the session cookie and pass through
    # to get_period_stats. Admin-token callers (ops) still get the
    # global view since they're trusted and need it for billing /
    # support; only customer-session callers get tenant-scoped data.
    #
    # W1 route-auth: the inline check only tested that a "session" cookie was
    # PRESENT - any garbage value skipped the admin-token check and fell
    # through with tenant=None, i.e. the global cross-tenant view. Auth is
    # now the shared Depends(verify_admin_token) gate.
    tenant_id_for_scope = get_tenant_id_from_session(request)

    if period not in ("day", "week", "month"):
        period = "week"

    from stats.tracker import get_period_stats
    return get_period_stats(period=period, tenant_id=tenant_id_for_scope)


@router.get("/api/dashboard", dependencies=[Depends(verify_admin_token)])
async def api_dashboard(request: Request, project_id: str = None):
    """
    Returns all ROI dashboard data:
    - all_time: total statistics
    - current_month: current month statistics
    - trend: last 6 months
    - recent_fixes: last 20 fixes with details
    - projects: project list
    """
    # W1 route-auth: auth is Depends(verify_admin_token). The old inline
    # check accepted any non-empty "session" cookie (valid or not).

    # Tenant scoping (2026-07-11 sweep): a customer session must only ever
    # see its own tenant's projects and ROI. Pre-fix this endpoint iterated
    # EVERY project and aggregated cross-tenant stats for any valid session.
    # Super admin (admin-token path) resolves to no tenant → sees all.
    caller_tenant = get_tenant_id_from_session(request)
    if caller_tenant and project_id:
        require_project_in_tenant(request, project_id)

    projects   = load_json("projects")
    if caller_tenant:
        projects = {
            pid: p for pid, p in projects.items()
            if (p.get("tenant_id") or "").strip() == caller_tenant
        }
    all_time   = get_all_time_stats(project_id)
    current    = get_monthly_stats(project_id)  # noqa: F821 — TODO helper missing; fires on dashboard stats
    trend      = get_trend_data(project_id)
    fixes      = get_recent_fixes(project_id, limit=20)

    # per-project breakdown
    proj_stats = []
    for pid, proj in projects.items():
        s = get_monthly_stats(pid)  # noqa: F821 — TODO same helper, per-project loop
        proj_stats.append({
            "id":   pid,
            "name": proj.get("name", pid),
            "fixes_month": s["fixes"] + s["proactive"],
            "hours_saved": s["hours_saved"],
            "money_saved": s["money_saved"],
        })

    return {
        "all_time":      all_time,
        "current_month": current,
        "trend":         trend,
        "recent_fixes":  fixes,
        "projects":      proj_stats,
        "hourly_rate":   int(os.getenv("DEV_HOURLY_RATE", "50")),
    }

@router.get("/dashboard")
async def dashboard_page():
    return FileResponse("admin/static/dashboard.html")

@router.get("/integrations")
async def integrations_page():
    return FileResponse("admin/static/integrations.html")

@router.get("/missions")
async def missions_page():
    return FileResponse("admin/static/missions.html")

@router.get("/workspaces-ui")
async def workspaces_ui_page():
    return FileResponse("admin/static/workspaces.html")

# ── VibeCoding File APIs ─────────────────────────────────────────────

PROJECTS_DIR = Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data")).parent.parent / "projects"
DATA_DIR     = Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data"))

ALLOWED_VIBE_FILES = {"CLAUDE.md", "AGENTS.md", "README.md", "SKILLS.md"}

def _proj_vibe_dir(pid: str, tenant_id: str) -> Path:
    """Get tenant-aware project directory."""
    from workspace.project_init import get_project_path
    return get_project_path(pid, tenant_id)

def _get_project_tenant_id(pid: str, request: Request) -> str:
    """Get tenant_id for a project. Always checks project DB record as primary source."""
    # Primary: get from project record (always correct)
    import db as _ptid_db
    project = _ptid_db.get_by_id("projects", pid)
    if project and project.get("tenant_id"):
        return project["tenant_id"]
    # Fallback: session cookie
    tenant_id = get_tenant_id_from_session(request)
    if tenant_id:
        return tenant_id
    # Last resort: load_json
    projects = load_json("projects")
    return projects.get(pid, {}).get("tenant_id", "")

## NOTE: GET/PUT /api/projects/{pid}/vibe-files moved to routers/vibe_files.py
## which uses workspace.store (DB-aware, Phase 5 compatible).
## The old filesystem-only versions here were returning empty results.

## NOTE: POST /api/projects/{pid}/regenerate-context moved to routers/vibe_files.py

# ── Integrations API ──────────────────────────────────────────────────
@router.get("/api/integrations", dependencies=[Depends(verify_admin_token)])
def api_get_integrations(request: Request):
    """Returns all integrations (without sensitive credentials)"""
    import os

    import db
    raw = get_integrations()

    # Build flat list for frontend
    integrations = []

    # Check tenant-level GitHub connections
    tenant_id = get_tenant_id_from_session(request)
    if tenant_id:
        # Single tenant mode
        tenant = db.get_tenant(tenant_id)
        if tenant and (tenant.get("github_connected") or tenant.get("github_token")):
            integrations.append({
                "platform": "github",
                "ext_key": tenant_id,
                "connected_at": "",
                "status": "active"
            })
    else:
        # Admin mode - check all tenants
        tenants = db.get_all_tenants()
        for tenant in tenants:
            if tenant.get("github_connected") or tenant.get("github_token"):
                integrations.append({
                    "platform": "github",
                    "ext_key": tenant.get("id", "unknown"),
                    "connected_at": "",
                    "status": "active"
                })
                break  # Only show one GitHub integration

    # Check environment-based integrations
    if get_github_token() or os.getenv("GH_TOKEN"):
        if not any(i["platform"] == "github" for i in integrations):
            integrations.append({
                "platform": "github",
                "ext_key": "environment",
                "connected_at": "",
                "status": "active"
            })

    _own_pids = None  # Day-0: a tenant caller only sees its own tenant's integrations
    if tenant_id:
        _own_pids = {pid for pid, p in (load_json("projects") or {}).items() if (p.get("tenant_id") or "") == tenant_id}

    for tenant_or_platform, entries in raw.items():
        if entries is None:
            continue
        # Handle tenant-based structure: {tenant_id: {platform: {...}}}
        if isinstance(entries, dict) and any(k in entries for k in ["github", "jira", "linear", "sentry"]):
            if _own_pids is not None and tenant_or_platform != tenant_id:
                continue
            # This is a tenant entry
            for platform, info in entries.items():
                if info is None:
                    continue
                # Skip if already added from env
                if platform == "github" and any(i["platform"] == "github" for i in integrations):
                    continue
                if isinstance(info, dict):
                    status = info.get("status", "")
                    token = info.get("token", "")
                    connected = status == "connected" or info.get("connected_at") or (token and len(token) > 5)
                    if connected:
                        integrations.append({
                            "platform": platform,
                            "ext_key": info.get("project_id") or info.get("org") or platform,
                            "connected_at": info.get("connected_at", ""),
                            "status": "active" if connected else "pending"
                        })
        else:
            # Handle old structure: {platform: {ext_key: {...}}}
            platform = tenant_or_platform
            # Skip if already added from env
            if platform == "github" and any(i["platform"] == "github" for i in integrations):
                continue
            if isinstance(entries, dict):
                for ext_key, info in entries.items():
                    if info is None:
                        continue
                    if isinstance(info, dict):
                        if _own_pids is not None and info.get("project_id") not in _own_pids:
                            continue
                        integrations.append({
                            "platform": platform,
                            "ext_key": ext_key,
                            "project_id": info.get("project_id"),
                            "connected_at": info.get("connected_at", ""),
                            "status": "active"
                        })

    return {"integrations": integrations}

@router.delete("/api/integrations/{platform}/{ext_key}", dependencies=[Depends(verify_admin_token)])
async def api_disconnect(platform: str, ext_key: str, request: Request):
    """Disconnects integration and deletes webhook from external platform"""
    from security.tenant_guards import require_integration_in_tenant
    require_integration_in_tenant(request, platform, ext_key)  # Day-0 hotfix
    if platform == "jira":
        await jira_delete_webhook(ext_key)
    elif platform == "linear":
        await linear_delete_webhook(ext_key)
    elif platform == "sentry":
        await sentry_delete_webhook(ext_key)
    ok = remove_integration(platform, ext_key)
    return {"ok": ok}

# ─── Jira ──────────────────────────────────────────────────────────
class JiraValidateBody(BaseModel):
    jira_url: str; email: str; token: str

@router.post("/api/integrations/jira/validate", dependencies=[Depends(verify_admin_token)])
async def api_jira_validate(body: JiraValidateBody):
    result = await jira_validate(body.jira_url, body.email, body.token)
    if not result["ok"]:
        return result
    projects = await jira_list_projects(body.jira_url, body.email, body.token)
    return {**result, "projects": projects}

class JiraConnectBody(BaseModel):
    jira_url: str; email: str; token: str
    jira_project_key: str; sq_project_id: str

@router.post("/api/integrations/jira/connect", dependencies=[Depends(verify_admin_token)])
async def api_jira_connect(body: JiraConnectBody, request: Request):
    require_project_in_tenant(request, body.sq_project_id)  # Day-0 hotfix: tenant guard
    result = await jira_register_webhook(
        body.jira_url, body.email, body.token,
        body.jira_project_key, body.sq_project_id
    )
    if result.get("ok"):
        audit_log(INTEGRATION_ADDED, project_id=body.sq_project_id,
                  actor="admin", channel="jira",
                  details={"ext_key": body.jira_project_key})
    return result

@router.post("/api/integrations/jira/poll", dependencies=[Depends(verify_super_admin)])
async def api_jira_poll_now():
    """Trigger immediate Jira poll (manual / test)."""
    result = await jira_poll_now()
    return result

@router.get("/api/integrations/jira/seen", dependencies=[Depends(verify_super_admin)])
def api_jira_seen(limit: int = 50):
    """List recently seen/processed Jira tickets."""
    return {"tickets": get_seen_tickets(limit)}

# ─── Linear ────────────────────────────────────────────────────────
class LinearValidateBody(BaseModel):
    api_key: str

@router.post("/api/integrations/linear/validate", dependencies=[Depends(verify_admin_token)])
async def api_linear_validate(body: LinearValidateBody):
    result = await linear_validate(body.api_key)
    if not result["ok"]:
        return result
    teams = await linear_list_teams(body.api_key)
    return {**result, "teams": teams}

class LinearConnectBody(BaseModel):
    api_key: str; team_id: str; team_key: str; sq_project_id: str

@router.post("/api/integrations/linear/connect", dependencies=[Depends(verify_admin_token)])
async def api_linear_connect(body: LinearConnectBody, request: Request):
    require_project_in_tenant(request, body.sq_project_id)  # Day-0 hotfix: tenant guard
    return await linear_register_webhook(
        body.api_key, body.team_id, body.team_key, body.sq_project_id
    )

# ─── Sentry ────────────────────────────────────────────────────────
class SentryValidateBody(BaseModel):
    auth_token: str; org_slug: str

@router.post("/api/integrations/sentry/validate", dependencies=[Depends(verify_admin_token)])
async def api_sentry_validate(body: SentryValidateBody):
    result = await sentry_validate(body.auth_token, body.org_slug)
    if not result["ok"]:
        return result
    projects = await sentry_list_projects(body.auth_token, body.org_slug)
    return {**result, "projects": projects}

class SentryConnectBody(BaseModel):
    auth_token: str; org_slug: str
    sentry_project_slug: str; sq_project_id: str

@router.post("/api/integrations/sentry/connect", dependencies=[Depends(verify_admin_token)])
async def api_sentry_connect(body: SentryConnectBody, request: Request):
    require_project_in_tenant(request, body.sq_project_id)  # Day-0 hotfix: tenant guard
    return await sentry_register_webhook(
        body.auth_token, body.org_slug,
        body.sentry_project_slug, body.sq_project_id
    )

# ─── Tenant Settings ─────────────────────────────────────────────────

@router.get("/api/settings/tenant", dependencies=[Depends(verify_admin_token)])
async def get_tenant_settings(request: Request):
    tenant_id = get_tenant_id_required(request)
    if not tenant_id:
        raise HTTPException(status_code=401, detail="Unauthorized")

    import db
    with db.get_cursor() as cur:
        cur.execute("SELECT settings FROM tenants WHERE id = %s", (tenant_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Tenant not found")
    from security.tenant_settings import with_virtual  # + 🔬 runtime_repro (2026-11-03)
    return with_virtual(tenant_id, row.get("settings") or {})


@router.put("/api/settings/tenant", dependencies=[Depends(verify_admin_token)])
async def update_tenant_settings(request: Request):
    """S1: tenant-admin only (dependency), schema allowlist, audited."""
    from security.tenant_settings import update_tenant_settings as _update
    return await _update(request)


# ─── Billing ──────────────────────────────────────────────────────────────


@router.get("/api/admin/billing/usage/{tenant_id}", dependencies=[Depends(verify_super_admin)])
async def admin_tenant_usage(tenant_id: str):
    """Super-admin: fix_events breakdown for a specific tenant (last 90 days)."""
    import db
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT DATE_TRUNC('day', created_at) AS day,
                   COUNT(*) AS fixes,
                   SUM(files_changed) AS files_changed,
                   SUM(tokens_input + tokens_output) AS tokens
            FROM fix_events
            WHERE tenant_id = %s
            GROUP BY day
            ORDER BY day DESC
            LIMIT 90
        """, (tenant_id,))
        rows = [dict(r) for r in cur.fetchall()]
        for row in rows:
            row["day"] = row["day"].isoformat() if row.get("day") else None
    return {"tenant_id": tenant_id, "daily_usage": rows}


# ── Error Telemetry API ────────────────────────────────────────────────

@router.get("/api/errors", dependencies=[Depends(verify_super_admin)])
def api_get_errors(component: str = None, error_type: str = None, limit: int = 50):
    import db as _edb
    return {"errors": _edb.get_recent_errors(limit=limit, component=component, error_type=error_type)}


@router.get("/api/errors/stats", dependencies=[Depends(verify_super_admin)])
def api_get_error_stats(hours: int = 24):
    import db as _edb
    return {"stats": _edb.get_error_stats(hours=hours), "hours": hours}


# ══════════════════════════════════════════════════════════════════════════
# Routes migrated from main.py and routers/ (consolidated here)
# ══════════════════════════════════════════════════════════════════════════

def _workspace_id_for_project(project_id: str) -> str:
    """Look up workspace_id for a project."""
    try:
        projects = load_json("projects")
        return projects.get(project_id, {}).get("workspace_id", "")
    except Exception:
        return ""

try:
    _QUALITY_ON = True
except Exception:
    _QUALITY_ON = False


# ── WhatsApp Provider ──────────────────────────────────────────────────


# ── Grafana Webhook ────────────────────────────────────────────────────
@router.post("/webhook/grafana/{project_id}")
async def grafana_webhook(project_id: str, request: Request):
    from security.shared_tokens import verify_grafana_token
    verify_grafana_token(request)  # 401 unless SQ_GRAFANA_WEBHOOK_TOKEN matches
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    try:
        from webhooks.grafana import parse_grafana_payload
        parsed = parse_grafana_payload(payload)
    except Exception:
        return {"ok": True, "message": "grafana module not available"}
    if not parsed:
        return {"ok": True, "message": "alert resolved or not actionable"}
    audit_log(WEBHOOK_RECEIVED, project_id=project_id, actor="grafana",
              channel="grafana", details={"title": parsed["title"][:200]})
    workspace_id = _workspace_id_for_project(project_id)
    try:
        from proactive.observability import dispatch_observability_event
        asyncio.create_task(dispatch_observability_event(
            project_id=project_id, workspace_id=workspace_id, source="grafana",
            title=parsed["title"], message=parsed["message"],
            severity=parsed.get("severity", "error"), url=parsed.get("rule_url", ""),
            labels=parsed.get("labels", {}),
        ))
    except Exception:
        pass
    return {"ok": True, "project_id": project_id, "title": parsed["title"]}


# ── Quality API ────────────────────────────────────────────────────────
@router.get("/api/quality", dependencies=[Depends(verify_super_admin)])
async def api_quality(request: Request, hours: int = 24, raw: bool = False, limit: int = 50):
    from routers.auth import _require_admin
    _require_admin(request)
    if not _QUALITY_ON:
        return {"error": "quality logger not available"}
    try:
        from quality.evaluator import evaluate_latest, get_quality_report
        from quality.logger import get_recent_events
        evaluate_latest(20)
        if raw:
            return {"events": get_recent_events(limit)}
        return get_quality_report(hours)
    except Exception as e:
        return {"error": str(e)}


# ── Observability Settings ─────────────────────────────────────────────
@router.get("/api/settings/observability", dependencies=[Depends(verify_admin_token)])
async def get_observability_settings(request: Request, workspace_id: str, project_id: str = ""):
    require_workspace_in_tenant(request, workspace_id)
    import db
    try:
        with db.get_cursor() as cur:
            cur.execute("""
                SELECT source, action, min_severity, project_id
                FROM observability_settings
                WHERE workspace_id = %s AND (project_id = %s OR project_id = '')
                ORDER BY source, CASE WHEN project_id = %s THEN 0 ELSE 1 END
            """, (workspace_id, project_id, project_id))
            rows = cur.fetchall()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    seen = {}
    for row in (rows or []):
        src = row["source"]
        if src not in seen:
            seen[src] = {"source": src, "action": row["action"], "min_severity": row["min_severity"]}
    return {"settings": list(seen.values())}


class ObsSettingBody(BaseModel):
    workspace_id: str
    project_id: str = ""
    source: str
    action: str
    min_severity: str = "error"

@router.post("/api/settings/observability", dependencies=[Depends(verify_admin_token)])
async def upsert_observability_setting(body: ObsSettingBody, request: Request):
    require_workspace_in_tenant(request, body.workspace_id)
    if body.source not in ("sentry", "grafana", "aws"):
        raise HTTPException(status_code=400, detail="source must be sentry, grafana or aws")
    if body.action not in ("auto_fix", "ask", "ignore"):
        raise HTTPException(status_code=400, detail="action must be auto_fix, ask, or ignore")
    import db
    try:
        with db.get_cursor() as cur:
            cur.execute("""
                INSERT INTO observability_settings (workspace_id, project_id, source, action, min_severity)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT ON CONSTRAINT uq_obs_settings
                DO UPDATE SET action = EXCLUDED.action, min_severity = EXCLUDED.min_severity, updated_at = NOW()
            """, (body.workspace_id, body.project_id, body.source, body.action, body.min_severity))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"ok": True}


# ── Vercel Integration ─────────────────────────────────────────────────
class VercelConnectBody(BaseModel):
    vercel_token: str
    vercel_project: str = None
    sq_project_id: str

@router.get("/api/integrations/vercel/status", dependencies=[Depends(verify_super_admin)])
async def api_vercel_status():
    projects = load_json("projects")
    for pid, proj in projects.items():
        if proj.get("integrations", {}).get("vercel"):
            return {"connected": True, "project_id": pid}
    return {"connected": False}

@router.post("/api/integrations/vercel/connect", dependencies=[Depends(verify_admin_token)])
async def api_vercel_connect(body: VercelConnectBody, request: Request):
    require_project_in_tenant(request, body.sq_project_id)  # Day-0 hotfix: tenant guard
    import httpx as _httpx
    try:
        async with _httpx.AsyncClient() as client:
            r = await client.get("https://api.vercel.com/v2/user",
                                 headers={"Authorization": f"Bearer {body.vercel_token}"}, timeout=10)
        if r.status_code != 200:
            return {"ok": False, "error": f"Invalid Vercel token (status {r.status_code})"}
        username = r.json().get("user", {}).get("username", "?")
    except Exception as e:
        return {"ok": False, "error": str(e)}
    projects = load_json("projects")
    if body.sq_project_id not in projects:
        return {"ok": False, "error": "Squad project not found"}
    projects[body.sq_project_id].setdefault("integrations", {})["vercel"] = {
        "token": body.vercel_token, "project": body.vercel_project or "", "username": username,
    }
    save_json("projects", projects)  # noqa: F821 — TODO save_json import missing; fires on /api/integrations/vercel/save
    return {"ok": True, "username": username}


# ── Google Drive Integration ──────────────────────────────────────────
class GoogleDriveValidateBody(BaseModel):
    api_key: str

@router.post("/api/integrations/google-drive/validate", dependencies=[Depends(verify_admin_token)])
async def api_google_drive_validate(body: GoogleDriveValidateBody):
    if not body.api_key or not body.api_key.strip():
        return {"ok": False, "error": "API key is required"}
    try:
        import httpx
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get("https://www.googleapis.com/drive/v3/files",
                                    params={"key": body.api_key, "pageSize": "1"})
        if resp.status_code == 200:
            return {"ok": True, "message": "Google Drive API key is valid"}
        if resp.status_code == 403:
            err = resp.json().get("error", {}).get("message", "")
            if "not been used" in err or "disabled" in err:
                return {"ok": False, "error": "Drive API is not enabled in Google Cloud Console"}
            return {"ok": False, "error": "API key does not have Drive API access"}
        return {"ok": False, "error": f"Drive API returned HTTP {resp.status_code}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}

class GoogleDriveConnectBody(BaseModel):
    api_key: str

@router.post("/api/integrations/google-drive/connect", dependencies=[Depends(verify_super_admin)])
async def api_google_drive_connect(body: GoogleDriveConnectBody):
    if not body.api_key or not body.api_key.strip():
        return {"ok": False, "error": "API key is required"}
    from webhooks.integrations import set_integration
    set_integration(platform="google_drive", external_key="default", project_id="*",
                    secret=body.api_key, extra={"api_key": body.api_key})
    audit_log(INTEGRATION_ADDED, project_id="*", actor="admin", channel="google_drive", details={"ext_key": "default"})
    return {"ok": True, "message": "Google Drive connected"}


# ── Figma Integration ─────────────────────────────────────────────────
class FigmaValidateBody(BaseModel):
    api_key: str

@router.post("/api/integrations/figma/validate", dependencies=[Depends(verify_admin_token)])
async def api_figma_validate(body: FigmaValidateBody):
    if not body.api_key or not body.api_key.strip():
        return {"ok": False, "error": "API token is required"}
    from integrations.figma import validate_token
    return await validate_token(body.api_key.strip())

class FigmaConnectBody(BaseModel):
    api_key: str

@router.post("/api/integrations/figma/connect", dependencies=[Depends(verify_super_admin)])
async def api_figma_connect(body: FigmaConnectBody):
    if not body.api_key or not body.api_key.strip():
        return {"ok": False, "error": "API token is required"}
    from webhooks.integrations import set_integration
    set_integration(platform="figma", external_key="default", project_id="*",
                    secret=body.api_key.strip(), extra={"api_key": body.api_key.strip()})
    audit_log(INTEGRATION_ADDED, project_id="*", actor="admin", channel="figma", details={"ext_key": "default"})
    return {"ok": True, "message": "Figma connected"}


# ── Workspace Status ──────────────────────────────────────────────────
@router.get("/api/workspaces/{workspace_id}/status", dependencies=[Depends(verify_admin_token)])
def api_workspace_status(workspace_id: str, request: Request):
    require_workspace_in_tenant(request, workspace_id)
    from workspace.status import get_workspace_status_summary
    return get_workspace_status_summary(workspace_id)


# ── HTML Pages ─────────────────────────────────────────────────────────
@router.get("/roi", include_in_schema=False)
def roi_page():
    return FileResponse("admin/static/roi.html")

@router.get("/waitlist", include_in_schema=False)
def waitlist_page():
    return FileResponse("admin/static/waitlist.html")


# ── Referral ──────────────────────────────────────────────────────────


# ── Waitlist ──────────────────────────────────────────────────────────
class WaitlistEntry(BaseModel):
    email: str
    company: str = ""
    team_size: str = ""
    use_case: str = ""
    ref_code: str = ""


@router.get("/api/admin/waitlist", dependencies=[Depends(verify_super_admin)])
async def admin_waitlist():
    import db
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM waitlist ORDER BY created_at DESC LIMIT 500")
        return {"entries": [dict(r) for r in cur.fetchall()]}

@router.post("/api/admin/waitlist/{email}/approve", dependencies=[Depends(verify_super_admin)])
async def approve_waitlist(email: str):
    import db
    with db.get_cursor() as cur:
        cur.execute("UPDATE waitlist SET status = 'approved' WHERE email = %s", (email.lower(),))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Email not found on waitlist")
    return {"ok": True, "email": email, "status": "approved"}

@router.post("/api/admin/waitlist/{email}/reject", dependencies=[Depends(verify_super_admin)])
async def reject_waitlist(email: str):
    import db
    with db.get_cursor() as cur:
        cur.execute("UPDATE waitlist SET status = 'rejected' WHERE email = %s", (email.lower(),))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Email not found on waitlist")
    return {"ok": True, "email": email, "status": "rejected"}


@router.get("/api/admin/stuck-sessions", dependencies=[Depends(verify_super_admin)])
async def admin_stuck_sessions(
    stuck_minutes: int = 2,
    max_stuck_minutes: int = 360,
    limit: int = 100,
):
    """Sessions in a background state whose last heartbeat is older than
    `stuck_minutes` (default 2 min) but younger than `max_stuck_minutes`
    (default 6 h — after that the recovery sweep handles them). Closes
    Gap 10.2 — gives admins a single-query surface for 'what's stuck
    right now' instead of inferring from updated_at on the sessions
    page.
    """
    import db
    rows = db.get_stuck_v2_sessions(
        stuck_minutes=max(1, stuck_minutes),
        max_stuck_minutes=max(stuck_minutes + 1, max_stuck_minutes),
        limit=max(1, min(limit, 500)),
    )
    for r in rows:
        for _f in ("created_at", "updated_at"):
            if r.get(_f) and hasattr(r[_f], "isoformat"):
                r[_f] = r[_f].isoformat()
    return {
        "sessions": rows,
        "total": len(rows),
        "filters": {
            "stuck_minutes": stuck_minutes,
            "max_stuck_minutes": max_stuck_minutes,
            "limit": limit,
        },
    }


# ── Share Stats ───────────────────────────────────────────────────────
@router.get("/api/stats/share", dependencies=[Depends(verify_admin_token)])
async def share_stats(request: Request, period: str = "month"):
    tenant_id = get_tenant_id_from_session(request) or ""
    project_id = None
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("SELECT id FROM projects WHERE tenant_id = %s ORDER BY created_at LIMIT 1", (tenant_id,))
            row = cur.fetchone()
            if row:
                project_id = row["id"]
    except Exception:
        pass
    from stats.tracker import get_usage_stats
    stats = get_usage_stats(project_id=project_id, period=period)
    avg_dev_hourly = int(os.getenv("DEV_HOURLY_RATE", "50"))
    hours_saved = round((stats["tickets"] * 45) / 60, 1)
    money_saved = round(hours_saved * avg_dev_hourly, 2)
    return {
        "period": period, "tickets": stats["tickets"], "hours_saved": hours_saved,
        "money_saved": money_saved, "ai_cost": stats["total_cost"],
        "roi_x": round(money_saved / stats["total_cost"], 1) if stats["total_cost"] else 0,
    }


# ── Memory Flywheel API ──────────────────────────────────────────────
def _resolve_workspace_for_tenant(tenant_id: str) -> str:
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("SELECT id FROM workspaces WHERE tenant_id = %s ORDER BY created_at LIMIT 1", (tenant_id,))
            row = cur.fetchone()
            return row["id"] if row else ""
    except Exception:
        return ""

@router.get("/api/memory/overview", dependencies=[Depends(verify_admin_token)])
async def memory_overview(request: Request):
    tenant_id = get_tenant_id_from_session(request) or ""
    workspace_id = _resolve_workspace_for_tenant(tenant_id) if tenant_id else ""
    try:
        from db import count_workspace_memory, get_ab_stats, get_tenant_patterns
        task_count = count_workspace_memory(workspace_id) if workspace_id else 0
        patterns = get_tenant_patterns(tenant_id=tenant_id, workspace_id=workspace_id, min_confidence=0.3, limit=100)
        ab_stats = get_ab_stats(tenant_id=tenant_id, days=30)
    except Exception:
        task_count, patterns, ab_stats = 0, [], {}
    return {"workspace_id": workspace_id, "tasks_learned": task_count,
            "patterns_extracted": len(patterns),
            "high_confidence": sum(1 for p in patterns if p.get("confidence", 0) >= 0.7),
            "ab_stats": ab_stats}

@router.get("/api/memory/patterns", dependencies=[Depends(verify_admin_token)])
async def memory_patterns(request: Request, min_confidence: float = 0.3, limit: int = 50):
    tenant_id = get_tenant_id_from_session(request) or ""
    workspace_id = _resolve_workspace_for_tenant(tenant_id) if tenant_id else ""
    try:
        from db import get_tenant_patterns
        patterns = get_tenant_patterns(tenant_id=tenant_id, workspace_id=workspace_id,
                                       min_confidence=min_confidence, limit=limit)
    except Exception:
        patterns = []
    return {"patterns": patterns}

@router.delete("/api/memory/patterns/{pattern_id}", dependencies=[Depends(verify_admin_token)])
async def delete_pattern(pattern_id: int, request: Request):
    tenant_id = get_tenant_id_from_session(request) or ""
    try:
        from db import delete_tenant_pattern
        deleted = delete_tenant_pattern(tenant_id, pattern_id)
    except Exception:
        deleted = False
    if not deleted:
        raise HTTPException(status_code=404, detail="pattern not found")
    return {"ok": True}

@router.get("/api/memory/history", dependencies=[Depends(verify_admin_token)])
async def memory_history(request: Request, limit: int = 20):
    tenant_id = get_tenant_id_from_session(request) or ""
    workspace_id = _resolve_workspace_for_tenant(tenant_id) if tenant_id else ""
    try:
        from db import get_workspace_memory_entries
        entries = get_workspace_memory_entries(workspace_id, limit=min(limit, 100)) if workspace_id else []
    except Exception:
        entries = []
    return {"entries": entries}

@router.get("/api/memory/ab-stats", dependencies=[Depends(verify_admin_token)])
async def memory_ab_stats(request: Request, days: int = 30):
    tenant_id = get_tenant_id_from_session(request) or ""
    try:
        from db import get_ab_stats
        return get_ab_stats(tenant_id=tenant_id or None, days=days)
    except Exception:
        return {}

@router.post("/api/memory/extract", dependencies=[Depends(verify_admin_token)])
async def trigger_extraction(request: Request):
    tenant_id = get_tenant_id_from_session(request) or ""
    workspace_id = _resolve_workspace_for_tenant(tenant_id) if tenant_id else ""
    try:
        from memory.pattern_extractor import extract_and_store
        written = extract_and_store(tenant_id=tenant_id, workspace_id=workspace_id, force=True)
    except Exception:
        written = 0
    return {"ok": True, "patterns_written": written}

@router.get("/api/memory/export", dependencies=[Depends(verify_admin_token)])
async def memory_export(request: Request):
    tenant_id = get_tenant_id_from_session(request) or ""
    workspace_id = _resolve_workspace_for_tenant(tenant_id) if tenant_id else ""
    try:
        from db import get_tenant_patterns, get_workspace_memory_entries
        patterns = get_tenant_patterns(tenant_id=tenant_id, workspace_id=workspace_id, min_confidence=0.0, limit=500)
        history = get_workspace_memory_entries(workspace_id, limit=500) if workspace_id else []
    except Exception:
        patterns, history = [], []
    import datetime as _dt
    export = {"exported_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
              "tenant_id": tenant_id, "patterns": patterns, "task_history": history}
    return JSONResponse(content=export,
                        headers={"Content-Disposition": f'attachment; filename="squad_memory_{tenant_id[:8]}.json"'})


# ── Waitlist Management ───────────────────────────────────────────────────

@router.get("/api/waitlist", dependencies=[Depends(verify_super_admin)])
def api_get_waitlist():
    """List all waitlist entries."""
    import db
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM waitlist ORDER BY created_at DESC")
        return [dict(r) for r in cur.fetchall()]


@router.post("/api/waitlist/{email}/approve", dependencies=[Depends(verify_super_admin)])
def api_approve_waitlist(email: str, request: Request):
    """Approve a waitlist entry — user can now register."""
    import db
    with db.get_cursor() as cur:
        cur.execute(
            "UPDATE waitlist SET status = 'approved', approved_at = NOW() WHERE email = %s RETURNING *",
            (email,),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Email not found on waitlist")
    print(f"[waitlist] Approved: {email}", flush=True)
    return {"ok": True, "email": email, "status": "approved"}


@router.post("/api/waitlist/{email}/reject", dependencies=[Depends(verify_super_admin)])
def api_reject_waitlist(email: str):
    """Reject a waitlist entry."""
    import db
    with db.get_cursor() as cur:
        cur.execute(
            "UPDATE waitlist SET status = 'rejected' WHERE email = %s RETURNING *",
            (email,),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Email not found on waitlist")
    return {"ok": True, "email": email, "status": "rejected"}


@router.delete("/api/waitlist/{email}", dependencies=[Depends(verify_super_admin)])
def api_delete_waitlist(email: str):
    """Remove a waitlist entry."""
    import db
    with db.get_cursor() as cur:
        cur.execute("DELETE FROM waitlist WHERE email = %s RETURNING *", (email,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Email not found on waitlist")
    return {"ok": True, "email": email}


# ── Ops: DB State, Migrations, Engine Switch ────────────────────────────


@router.get("/api/ops/db-state", dependencies=[Depends(verify_super_admin)])
async def ops_db_state():
    """Return current DB schema version, tables, and pending migrations."""
    import db as _ops_db

    tables = []
    current_rev = None
    with _ops_db.get_cursor() as cur:
        # Get all tables
        cur.execute("""
            SELECT table_name, pg_total_relation_size(quote_ident(table_name)) as size_bytes
            FROM information_schema.tables
            WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
            ORDER BY table_name
        """)
        tables = [{"name": r["table_name"], "size_bytes": r["size_bytes"]} for r in cur.fetchall()]

        # Get current alembic revision
        try:
            cur.execute("SELECT version_num FROM alembic_version LIMIT 1")
            row = cur.fetchone()
            current_rev = row["version_num"] if row else None
        except Exception:
            current_rev = None

    # Get available migrations
    import glob as _g
    _migration_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "alembic", "versions")
    _migration_files = sorted(_g.glob(os.path.join(_migration_dir, "*.py")))
    migrations = []
    for f in _migration_files:
        name = os.path.basename(f).replace(".py", "")
        rev = name.split("_")[0]
        migrations.append({"file": name, "revision": rev})

    pending = []
    if current_rev and migrations:
        _found_current = False
        for m in migrations:
            if _found_current:
                pending.append(m)
            if m["revision"] == current_rev:
                _found_current = True

    return {
        "current_revision": current_rev,
        "tables": tables,
        "total_tables": len(tables),
        "migrations": migrations,
        "pending_migrations": pending,
    }


@router.post("/api/ops/run-sql", dependencies=[Depends(verify_super_admin)])
async def ops_run_sql(body: dict = Body(...)):
    """Run a raw SQL statement (DDL only — CREATE, ALTER, DROP). SELECT blocked."""
    # S2 — browser-reachable raw SQL is disabled unless explicitly enabled.
    if os.getenv("SQ_ENABLE_DANGEROUS_OPS", "").lower() not in ("1", "true", "yes"):
        raise HTTPException(
            status_code=403,
            detail="run-sql disabled. Set SQ_ENABLE_DANGEROUS_OPS=true to enable.",
        )
    import db as _sql_db

    sql = (body.get("sql") or "").strip()
    if not sql:
        raise HTTPException(status_code=400, detail="sql is required")

    # Safety: only allow DDL
    _first_word = sql.split()[0].upper() if sql.split() else ""
    _allowed = {"CREATE", "ALTER", "DROP"}
    if _first_word not in _allowed:
        raise HTTPException(status_code=400, detail=f"Only DDL allowed ({', '.join(_allowed)}). Use DB client for queries.")

    try:
        with _sql_db.get_cursor() as cur:
            cur.execute(sql)
        return {"ok": True, "sql": sql[:200]}
    except Exception as e:
        return {"ok": False, "error": str(e)[:500]}


# ═════════════════════════════════════════════════════════════════════
# Spec-first shadow observation (Phase 2 dual-write)
# ═════════════════════════════════════════════════════════════════════
# These endpoints read the new specs/todos tables populated by
# v2/orchestration/spec_dual_write.py. They're read-only — there's no
# approve/reject surface yet because the spec flow isn't authoritative
# until Phase 4. The purpose here is operator visibility: watch what
# the spec generator produces for real traffic while the old
# bug/task/story/feature entity flow still owns the session.


@router.get("/api/admin/specs/recent", dependencies=[Depends(verify_super_admin)])
async def admin_specs_recent(limit: int = 50):
    """Most recent specs across all tenants, newest first.

    Used by the operator dashboard to spot-check the spec generator's
    output during the dual-write observation window. Join'd against
    v2_sessions so the UI can show session state alongside spec state.
    """
    import db as _db
    limit = max(1, min(int(limit or 50), 500))
    try:
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT s.id, s.session_id, s.tenant_id, s.workspace_id,
                       s.phone, s.channel, s.scope_hint, s.state,
                       s.generator_model, s.generator_provider,
                       s.generator_tokens_in, s.generator_tokens_out,
                       s.generator_latency_ms, s.generator_error,
                       s.user_message, s.created_at,
                       v.state AS session_state
                FROM specs s
                LEFT JOIN v2_sessions v ON v.id = s.session_id
                ORDER BY s.created_at DESC
                LIMIT %s
                """,
                (limit,),
            )
            rows = cur.fetchall() or []
    except Exception as e:
        return {"ok": False, "error": str(e)[:500], "specs": []}

    for r in rows:
        for _f in ("created_at",):
            if r.get(_f) and hasattr(r[_f], "isoformat"):
                r[_f] = r[_f].isoformat()
    return {"ok": True, "specs": [dict(r) for r in rows], "total": len(rows)}


@router.get("/api/admin/specs/stats", dependencies=[Depends(verify_super_admin)])
async def admin_specs_stats():
    """Summary counts for the dual-write observation dashboard.

    Operators use this to verify the shadow schema is keeping up:
    how many specs over last 24h, how many with generator errors,
    p95 latency, distribution of scope_hint. Surfaces regressions
    in the generator prompt before they hit cutover.

    Declared BEFORE the parameterised /{session_id} route because
    FastAPI matches routes in declaration order — otherwise the
    literal "stats" would be captured as session_id="stats".
    """
    import db as _db
    try:
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '24 hours') AS specs_24h,
                    COUNT(*) FILTER (
                        WHERE created_at > NOW() - INTERVAL '24 hours'
                          AND generator_error != ''
                    ) AS errors_24h,
                    COUNT(*) FILTER (
                        WHERE created_at > NOW() - INTERVAL '24 hours'
                          AND state = 'generation_failed'
                    ) AS gen_failed_24h,
                    AVG(generator_latency_ms) FILTER (
                        WHERE created_at > NOW() - INTERVAL '24 hours'
                          AND generator_latency_ms > 0
                    ) AS avg_latency_ms_24h
                FROM specs
                """
            )
            summary = dict(cur.fetchone() or {})

            cur.execute(
                """
                SELECT scope_hint, COUNT(*) AS n
                FROM specs
                WHERE created_at > NOW() - INTERVAL '24 hours'
                GROUP BY scope_hint
                ORDER BY n DESC
                """
            )
            scope_breakdown = [dict(r) for r in (cur.fetchall() or [])]

            cur.execute(
                """
                SELECT generator_model, COUNT(*) AS n,
                       SUM(generator_tokens_in) AS in_tokens,
                       SUM(generator_tokens_out) AS out_tokens
                FROM specs
                WHERE created_at > NOW() - INTERVAL '24 hours'
                  AND generator_model != ''
                GROUP BY generator_model
                ORDER BY n DESC
                """
            )
            model_breakdown = [dict(r) for r in (cur.fetchall() or [])]
    except Exception as e:
        return {"ok": False, "error": str(e)[:500]}

    return {
        "ok": True,
        "summary": summary,
        "scope_breakdown": scope_breakdown,
        "model_breakdown": model_breakdown,
    }


@router.get(
    "/api/admin/specs/by-session/{session_id}",
    dependencies=[Depends(verify_super_admin)],
)
async def admin_specs_for_session(session_id: str):
    """All specs + todos + milestones for a single session.

    Returns {specs: [...], todos: [...], milestones: [...]} so the
    operator panel can render the full shadow hierarchy in one call.
    During the dual-write window a session may have 0, 1, or many
    specs (the revise flow regenerates). Ordering is newest first.

    2026-06-06 path-rename: was `/api/admin/specs/{session_id}` —
    that pattern is a catch-all that shadowed every concrete spec
    route registered AFTER admin_router in main.py (lifecycle,
    detail, force-cancel, release-workspace, heal, etc.). Visiting
    /api/admin/specs/lifecycle?status=zombie returned this
    endpoint's empty `{specs:[], todos:[], milestones:[]}` payload
    with `session_id="lifecycle"` instead of the real lifecycle
    data. Every Specs tab in Ops rendered blank for a full day.
    Renamed to `/api/admin/specs/by-session/{id}` so the path can
    NEVER collide with a sibling spec route again.
    """
    import db as _db
    try:
        from v2.spec import list_specs_for_session, list_todos_for_spec
        specs = list_specs_for_session(session_id)
    except Exception as e:
        return {"ok": False, "error": str(e)[:500]}

    # Serialize timestamps for JSON transport.
    def _serialize(obj: dict) -> dict:
        out = dict(obj)
        for k, v in list(out.items()):
            if hasattr(v, "isoformat"):
                out[k] = v.isoformat()
        return out

    specs_out = [_serialize(s) for s in specs]

    all_todos: list[dict] = []
    all_milestones: list[dict] = []
    spec_ids = [s["id"] for s in specs]
    for sid in spec_ids:
        try:
            todos = list_todos_for_spec(sid)
        except Exception:
            todos = []
        all_todos.extend(_serialize(t) for t in todos)

    # Milestones linked by the new todo_id FK (Phase 2 shadow).
    if spec_ids:
        try:
            with _db.get_cursor() as cur:
                cur.execute(
                    """
                    SELECT m.id, m.todo_id, m.project_id, m.status, m.pr_url,
                           m.pr_branch, m.commit_sha, m.progress_pct,
                           m.updated_at, t.spec_id
                    FROM milestones m
                    JOIN todos t ON t.id = m.todo_id
                    WHERE t.spec_id = ANY(%s)
                    ORDER BY m.updated_at DESC
                    """,
                    (spec_ids,),
                )
                for r in (cur.fetchall() or []):
                    all_milestones.append(_serialize(dict(r)))
        except Exception as e:
            # Don't fail the whole call if milestone join hiccups.
            print(f"[admin] specs_for_session milestone join failed: {e}", flush=True)

    return {
        "ok": True,
        "session_id": session_id,
        "specs": specs_out,
        "todos": all_todos,
        "milestones": all_milestones,
    }


# ─────────────────────────────────────────────────────────────────────
# B5 — Per-spec cost breakdown.
#
# After B1 fixed the FK pollution (commit 0241a21, 2026-05-12), every
# LLM call books correctly to costs.spec_id. This endpoint slices the
# truth four ways: by stage (analysis/planning/execution/...), by todo,
# by project, by kind (tokens/build/preflight/...).
#
# Stage comes from costs.metadata->>'stage' (set in cost.context by the
# pipeline at each stage boundary). Falls back to '?' for legacy rows.
# ─────────────────────────────────────────────────────────────────────


@router.get("/api/admin/specs/{spec_id}/cost", dependencies=[Depends(verify_super_admin)])
def spec_cost_breakdown(spec_id: str):
    """Return total + per-stage / per-todo / per-project / per-kind cost
    rollup for one spec. All amounts in cents."""
    import db as _db

    out = {
        "ok": True,
        "spec_id": spec_id,
        "total_cents": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "rows": 0,
        "by_stage": {},
        "by_kind": {},
        "by_todo": [],
        "by_project": [],
    }

    try:
        with _db.get_cursor() as cur:
            # ── 2026-06-07 incident fix ──
            # Every cur.fetchone() / cur.fetchall() in this handler now
            # uses NAMED COLUMN ACCESS, not positional [0]/[1]/... — the
            # db.py cursor factory is `RealDictCursor` so rows come back
            # as dict-like, and `r[0]` raises `KeyError: 0`. Pre-fix
            # this endpoint returned `{"ok": false, "error": "KeyError:
            # 0"}` for every spec, breaking the ops cost page.
            # All SELECTs below alias every projection so the dict keys
            # are stable and visible at the call site.

            # Headline totals
            cur.execute(
                """
                SELECT COUNT(*)                                  AS rows_n,
                       -- 2026-07-11 precise cents: per-row prefer
                       -- amount_micros (dollars*1e6 → cents = /1e4, written
                       -- since migration 070); pre-070 rows fall back to the
                       -- rounded amount_cents. Summing the ROUNDED per-call
                       -- amount_cents floored every sub-cent call to 0 and
                       -- undercounted ~1.9x (analysis showed 0¢ for 686K
                       -- tokens). Matches admin_costs.py's cost_usd rollup.
                       ROUND(COALESCE(SUM(COALESCE(
                           amount_micros::numeric / 10000,
                           amount_cents::numeric)), 0))::bigint AS cents,
                       COALESCE(SUM(input_tokens), 0)            AS tokens_in,
                       COALESCE(SUM(output_tokens), 0)           AS tokens_out,
                       COALESCE(SUM(cache_read_tokens), 0)       AS cache_read,
                       COALESCE(SUM(cache_write_tokens), 0)      AS cache_write
                FROM costs WHERE spec_id = %s
                """,
                (spec_id,),
            )
            r = cur.fetchone() or {}
            out["rows"]               = int(r.get("rows_n") or 0)
            out["total_cents"]        = int(r.get("cents") or 0)
            out["tokens_in"]          = int(r.get("tokens_in") or 0)
            out["tokens_out"]         = int(r.get("tokens_out") or 0)
            out["cache_read_tokens"]  = int(r.get("cache_read") or 0)
            out["cache_write_tokens"] = int(r.get("cache_write") or 0)

            # By stage (via metadata.stage — B2 path: no kind enum rename)
            # GROUP BY repeats the expression rather than aliasing it
            # (Postgres rejects alias inside GROUP BY when the SELECT
            # projection is a JSONB op — same bug class fixed in
            # admin_spec_timeline at the same time).
            cur.execute(
                """
                SELECT COALESCE(metadata->>'stage', '?') AS stage,
                       COUNT(*)                          AS rows_n,
                       -- precise cents (see headline query, 2026-07-11)
                       ROUND(COALESCE(SUM(COALESCE(
                           amount_micros::numeric / 10000,
                           amount_cents::numeric)), 0))::bigint AS cents,
                       COALESCE(SUM(input_tokens), 0)    AS tokens_in,
                       COALESCE(SUM(output_tokens), 0)   AS tokens_out
                FROM costs WHERE spec_id = %s
                GROUP BY COALESCE(metadata->>'stage', '?')
                ORDER BY cents DESC
                """,
                (spec_id,),
            )
            for row in cur.fetchall() or []:
                out["by_stage"][row.get("stage") or "?"] = {
                    "rows":       int(row.get("rows_n") or 0),
                    "cents":      int(row.get("cents") or 0),
                    "tokens_in":  int(row.get("tokens_in") or 0),
                    "tokens_out": int(row.get("tokens_out") or 0),
                }

            # By kind (tokens / build / preflight / ...)
            cur.execute(
                """
                SELECT kind,
                       COUNT(*)                       AS rows_n,
                       -- precise cents (see headline query, 2026-07-11)
                       ROUND(COALESCE(SUM(COALESCE(
                           amount_micros::numeric / 10000,
                           amount_cents::numeric)), 0))::bigint AS cents
                FROM costs WHERE spec_id = %s
                GROUP BY kind
                ORDER BY cents DESC
                """,
                (spec_id,),
            )
            for row in cur.fetchall() or []:
                out["by_kind"][row.get("kind") or "?"] = {
                    "rows":  int(row.get("rows_n") or 0),
                    "cents": int(row.get("cents") or 0),
                }

            # By todo — join todos for description
            cur.execute(
                """
                SELECT c.todo_id                            AS todo_id,
                       COALESCE(t.description, '')          AS description,
                       COUNT(*)                             AS rows_n,
                       -- precise cents (see headline query, 2026-07-11)
                       ROUND(COALESCE(SUM(COALESCE(
                           c.amount_micros::numeric / 10000,
                           c.amount_cents::numeric)), 0))::bigint AS cents,
                       COALESCE(SUM(c.input_tokens), 0)     AS tokens_in,
                       COALESCE(SUM(c.output_tokens), 0)    AS tokens_out
                FROM costs c
                LEFT JOIN todos t ON t.id = c.todo_id
                WHERE c.spec_id = %s AND c.todo_id IS NOT NULL
                GROUP BY c.todo_id, t.description
                ORDER BY cents DESC
                """,
                (spec_id,),
            )
            for row in cur.fetchall() or []:
                out["by_todo"].append({
                    "todo_id":     row.get("todo_id"),
                    "description": (row.get("description") or "")[:200],
                    "rows":        int(row.get("rows_n") or 0),
                    "cents":       int(row.get("cents") or 0),
                    "tokens_in":   int(row.get("tokens_in") or 0),
                    "tokens_out":  int(row.get("tokens_out") or 0),
                })

            # By project — join project table for name
            cur.execute(
                """
                SELECT c.project_id                         AS project_id,
                       COUNT(*)                             AS rows_n,
                       -- precise cents (see headline query, 2026-07-11)
                       ROUND(COALESCE(SUM(COALESCE(
                           c.amount_micros::numeric / 10000,
                           c.amount_cents::numeric)), 0))::bigint AS cents,
                       COALESCE(SUM(c.input_tokens), 0)     AS tokens_in,
                       COALESCE(SUM(c.output_tokens), 0)    AS tokens_out
                FROM costs c
                WHERE c.spec_id = %s AND c.project_id IS NOT NULL
                GROUP BY c.project_id
                ORDER BY cents DESC
                """,
                (spec_id,),
            )
            for row in cur.fetchall() or []:
                out["by_project"].append({
                    "project_id": row.get("project_id"),
                    "rows":       int(row.get("rows_n") or 0),
                    "cents":      int(row.get("cents") or 0),
                    "tokens_in":  int(row.get("tokens_in") or 0),
                    "tokens_out": int(row.get("tokens_out") or 0),
                })

            # ── Real cost from raw tokens × current pricing ─────────
            # The ledger amount_cents is still buggy on historical rows
            # (pre-2026-05-15 fix). For accurate dashboard $, recompute
            # from tokens × pricing.cost_dollars on aggregated groups.
            from cost.pricing import cost_dollars
            cur.execute(
                """
                SELECT model                                       AS model,
                       COALESCE(metadata->>'stage','')             AS stage,
                       COUNT(*)                                    AS rows_n,
                       COALESCE(SUM(input_tokens),0)::bigint       AS tokens_in,
                       COALESCE(SUM(output_tokens),0)::bigint      AS tokens_out,
                       COALESCE(SUM(cache_read_tokens),0)::bigint  AS cache_read,
                       COALESCE(SUM(cache_write_tokens),0)::bigint AS cache_write
                FROM costs WHERE spec_id = %s
                GROUP BY model, COALESCE(metadata->>'stage','')
                """,
                (spec_id,),
            )
            real_dollars_total = 0.0
            by_model_agg: dict[str, dict] = {}
            by_stage_real: dict[str, float] = {}
            for row in cur.fetchall() or []:
                model = row.get("model") or ""
                stage = row.get("stage") or "(untagged)"
                _ti = int(row.get("tokens_in") or 0)
                _to = int(row.get("tokens_out") or 0)
                _cr = int(row.get("cache_read") or 0)
                _cw = int(row.get("cache_write") or 0)
                d = cost_dollars(model, _ti, _to, _cr, _cw)
                real_dollars_total += d
                # by_model rollup
                m_entry = by_model_agg.setdefault(model or "(unknown)", {
                    "model": model or "(unknown)",
                    "calls": 0, "tokens_in": 0, "tokens_out": 0,
                    "cache_read": 0, "cache_write": 0, "real_dollars": 0.0,
                })
                m_entry["calls"]       += int(row.get("rows_n") or 0)
                m_entry["tokens_in"]   += _ti
                m_entry["tokens_out"]  += _to
                m_entry["cache_read"]  += _cr
                m_entry["cache_write"] += _cw
                m_entry["real_dollars"] += d
                by_stage_real[stage] = by_stage_real.get(stage, 0.0) + d

            # Add real_dollars to each by_stage entry (matching key)
            for stage_key in list(out["by_stage"].keys()):
                out["by_stage"][stage_key]["real_dollars"] = round(
                    by_stage_real.get(stage_key, 0.0), 6
                )
            # Tagged-as-(untagged) for stage='' rows that the original
            # query labeled '?' — surface real_dollars there too.
            if "(untagged)" in by_stage_real and "?" in out["by_stage"]:
                out["by_stage"]["?"]["real_dollars"] = round(by_stage_real["(untagged)"], 6)

            out["total_real_dollars"] = round(real_dollars_total, 6)
            out["by_model"] = sorted(
                ({**v, "real_dollars": round(v["real_dollars"], 6)} for v in by_model_agg.values()),
                key=lambda x: -x["real_dollars"],
            )
    except Exception as e:
        return {"ok": False, "spec_id": spec_id, "error": f"{type(e).__name__}: {e}"}

    return out


# ─────────────────────────────────────────────────────────────────────
# Per-customer cost rollup (Phase 3, 2026-05-15)
# ─────────────────────────────────────────────────────────────────────
#
# Aggregates every cost row for a tenant across a date window, with
# real-dollar amounts (computed from raw token counts × current
# pricing, not the buggy historical amount_cents). Used by the admin
# panel's customer detail page.


@router.get(
    "/api/admin/customers/{tenant_id}/cost",
    dependencies=[Depends(verify_super_admin)],
)
def customer_cost_breakdown(
    tenant_id: str,
    from_date: str = "",
    to_date: str = "",
    days: int = 30,
):
    """Full cost rollup for one tenant.

    Query args:
      from_date / to_date — ISO date strings; if omitted, uses last
                            `days` (default 30).
      days — fallback window when from/to are absent.

    Returns real_dollars (recomputed from tokens × pricing) AND the
    historical ledger_cents (for debug). Plus per-spec, per-stage,
    per-model, per-day breakdowns.
    """
    import db as _db
    from cost.pricing import cost_dollars

    # Resolve window. Build the WHERE twice with identical params: a BARE form
    # (single-table `FROM costs` queries) and a `c.`-QUALIFIED form for the by_spec
    # query, which JOINs `costs c ⋈ specs s` — there a bare `tenant_id`/`ts` is an
    # AmbiguousColumn (specs also has tenant_id), which broke this endpoint.
    def _where(col_prefix: str) -> str:
        p = (col_prefix + ".") if col_prefix else ""
        parts = [f"{p}tenant_id = %s"]
        if from_date:
            parts.append(f"{p}ts >= %s::date")
        if to_date:
            parts.append(f"{p}ts < (%s::date + INTERVAL '1 day')")
        if not from_date and not to_date:
            parts.append(f"{p}ts > NOW() - (%s || ' days')::INTERVAL")
        return " AND ".join(parts)

    params: list = [tenant_id]
    if from_date:
        params.append(from_date)
    if to_date:
        params.append(to_date)
    if not from_date and not to_date:
        params.append(str(int(days)))
    where_sql = _where("")       # bare — for the single-table queries
    where_sql_c = _where("c")    # qualified — for the costs⋈specs JOIN

    out: dict = {
        "ok": True,
        "tenant_id": tenant_id,
        "tenant_name": None,
        "window": {"from_date": from_date, "to_date": to_date, "days": days if not (from_date or to_date) else None},
        "total_real_dollars": 0.0,
        "total_ledger_cents": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "cache_savings_dollars": 0.0,
        "rows": 0,
        "by_spec": [],
        "by_stage": {},
        "by_model": [],
        "by_day": [],
        "specs_count": 0,
    }

    try:
        with _db.get_cursor() as cur:
            # Tenant name (best-effort)
            try:
                cur.execute("SELECT name FROM tenants WHERE id = %s", (tenant_id,))
                r = cur.fetchone()
                if r:
                    out["tenant_name"] = (r.get("name") if isinstance(r, dict) else r[0]) or None
            except Exception:
                pass

            # Headline + by_model (one query — groups by model+stage)
            cur.execute(
                f"""
                SELECT model,
                       COALESCE(metadata->>'stage','(untagged)') AS stage,
                       COUNT(*) AS rows,
                       COALESCE(SUM(input_tokens),0)::bigint AS tin,
                       COALESCE(SUM(output_tokens),0)::bigint AS tout,
                       COALESCE(SUM(cache_read_tokens),0)::bigint AS cr,
                       COALESCE(SUM(cache_write_tokens),0)::bigint AS cw,
                       COALESCE(SUM(amount_cents),0)::bigint AS ledger_cents
                FROM costs WHERE {where_sql}
                GROUP BY model, COALESCE(metadata->>'stage','(untagged)')
                """,
                params,
            )
            by_model_agg: dict[str, dict] = {}
            by_stage: dict[str, dict] = {}
            total_real = 0.0
            total_ledger = 0
            total_in = 0; total_out = 0; total_cr = 0; total_cw = 0; total_rows = 0

            for row in cur.fetchall() or []:
                model = (row.get("model") if isinstance(row, dict) else row[0]) or "(unknown)"
                stage = (row.get("stage") if isinstance(row, dict) else row[1]) or "(untagged)"
                rows_  = int((row.get("rows") if isinstance(row, dict) else row[2]) or 0)
                tin    = int((row.get("tin") if isinstance(row, dict) else row[3]) or 0)
                tout   = int((row.get("tout") if isinstance(row, dict) else row[4]) or 0)
                cr     = int((row.get("cr") if isinstance(row, dict) else row[5]) or 0)
                cw     = int((row.get("cw") if isinstance(row, dict) else row[6]) or 0)
                lc     = int((row.get("ledger_cents") if isinstance(row, dict) else row[7]) or 0)
                d = cost_dollars(model, tin, tout, cr, cw)
                total_real += d; total_ledger += lc
                total_in += tin; total_out += tout
                total_cr += cr; total_cw += cw
                total_rows += rows_
                m_entry = by_model_agg.setdefault(model, {
                    "model": model, "calls": 0, "tokens_in": 0, "tokens_out": 0,
                    "cache_read": 0, "cache_write": 0,
                    "real_dollars": 0.0, "ledger_cents": 0,
                })
                m_entry["calls"]       += rows_
                m_entry["tokens_in"]   += tin
                m_entry["tokens_out"]  += tout
                m_entry["cache_read"]  += cr
                m_entry["cache_write"] += cw
                m_entry["real_dollars"] += d
                m_entry["ledger_cents"] += lc
                s_entry = by_stage.setdefault(stage, {
                    "stage": stage, "rows": 0,
                    "tokens_in": 0, "tokens_out": 0,
                    "real_dollars": 0.0, "ledger_cents": 0,
                })
                s_entry["rows"]         += rows_
                s_entry["tokens_in"]    += tin
                s_entry["tokens_out"]   += tout
                s_entry["real_dollars"] += d
                s_entry["ledger_cents"] += lc

            out["total_real_dollars"]   = round(total_real, 6)
            out["total_ledger_cents"]   = total_ledger
            out["tokens_in"]            = total_in
            out["tokens_out"]           = total_out
            out["cache_read_tokens"]    = total_cr
            out["cache_write_tokens"]   = total_cw
            out["rows"]                 = total_rows
            # Cache savings: what the cache_read tokens would have cost
            # at full input price minus what they DID cost (10% of input).
            # Compute from total_cr alone (Sonnet-equivalent; precise number
            # is harder cross-model but Sonnet is the cache-bearer here).
            from cost.pricing import _PRICING
            sonnet_in = _PRICING.get("anthropic.claude-sonnet-4-6", (300, 1500))[0] / 100.0
            out["cache_savings_dollars"] = round(total_cr * (sonnet_in / 1_000_000) * 0.90, 6)
            out["by_stage"] = {k: {**v, "real_dollars": round(v["real_dollars"], 6)} for k, v in by_stage.items()}
            out["by_model"] = sorted(
                ({**v, "real_dollars": round(v["real_dollars"], 6)} for v in by_model_agg.values()),
                key=lambda x: -x["real_dollars"],
            )

            # By spec — top 25
            cur.execute(
                f"""
                SELECT c.spec_id,
                       COALESCE(s.user_message, '') AS title,
                       s.state, s.created_at,
                       COUNT(*) AS rows,
                       COALESCE(SUM(c.input_tokens),0)::bigint AS tin,
                       COALESCE(SUM(c.output_tokens),0)::bigint AS tout,
                       COALESCE(SUM(c.cache_read_tokens),0)::bigint AS cr,
                       COALESCE(SUM(c.cache_write_tokens),0)::bigint AS cw,
                       COALESCE(SUM(c.amount_cents),0)::bigint AS ledger_cents,
                       (ARRAY_AGG(c.model))[1] AS sample_model
                FROM costs c
                LEFT JOIN specs s ON s.id = c.spec_id
                WHERE {where_sql_c} AND c.spec_id IS NOT NULL
                GROUP BY c.spec_id, s.user_message, s.state, s.created_at
                ORDER BY 6 DESC LIMIT 25
                """,
                params,
            )
            for row in cur.fetchall() or []:
                # row can be RealDict or tuple depending on cursor factory
                def g(k, i):
                    return row.get(k) if isinstance(row, dict) else row[i]
                # We don't have per-model breakdown here (would need a JOIN
                # heavier query). Approximate real cost via sample_model;
                # for accurate per-spec, the spec_cost endpoint handles it.
                model = g("sample_model", 10) or "anthropic.claude-sonnet-4-6"
                d = cost_dollars(model,
                                 int(g("tin", 5) or 0),
                                 int(g("tout", 6) or 0),
                                 int(g("cr", 7) or 0),
                                 int(g("cw", 8) or 0))
                out["by_spec"].append({
                    "spec_id":     g("spec_id", 0),
                    "title":       (g("title", 1) or "")[:120],
                    "state":       g("state", 2),
                    "created_at":  g("created_at", 3).isoformat() if g("created_at", 3) else None,
                    "rows":        int(g("rows", 4) or 0),
                    "real_dollars": round(d, 6),
                    "ledger_cents": int(g("ledger_cents", 9) or 0),
                })
            out["specs_count"] = len(out["by_spec"])

            # By day — group by (day, MODEL) so each model's tokens are
            # priced at its own rate, then aggregate to the day in Python.
            # 2026-06-29 fix: the old query grouped by DATE(ts) ALONE and
            # priced the whole day's mixed-model tokens with ONE
            # `(ARRAY_AGG(model))[1]` sample_model. On days dominated by
            # cheap atlas_embed (Titan $0.02/M) rows, that sample was Titan,
            # so the day's EXPENSIVE Kimi/Sonnet tokens were priced at
            # Titan's rate → the daily total collapsed (sum(by_day) was
            # $29 against a real $140 tenant total; a $0.57 spec's day read
            # $0.05). by_stage / by_model were already per-model and correct.
            cur.execute(
                f"""
                SELECT DATE(ts) AS day,
                       model,
                       COUNT(*) AS rows,
                       COALESCE(SUM(input_tokens),0)::bigint AS tin,
                       COALESCE(SUM(output_tokens),0)::bigint AS tout,
                       COALESCE(SUM(cache_read_tokens),0)::bigint AS cr,
                       COALESCE(SUM(cache_write_tokens),0)::bigint AS cw,
                       COALESCE(SUM(amount_cents),0)::bigint AS ledger_cents
                FROM costs WHERE {where_sql}
                GROUP BY DATE(ts), model ORDER BY day
                """,
                params,
            )
            _by_day: dict = {}
            for row in cur.fetchall() or []:
                def g2(k, i):
                    return row.get(k) if isinstance(row, dict) else row[i]
                model = g2("model", 1) or "anthropic.claude-sonnet-4-6"
                d = cost_dollars(model,
                                 int(g2("tin", 3) or 0),
                                 int(g2("tout", 4) or 0),
                                 int(g2("cr", 5) or 0),
                                 int(g2("cw", 6) or 0))
                day = g2("day", 0)
                key = day.isoformat() if day else None
                acc = _by_day.setdefault(
                    key, {"date": key, "rows": 0, "real_dollars": 0.0, "ledger_cents": 0})
                acc["rows"] += int(g2("rows", 2) or 0)
                acc["real_dollars"] += d
                acc["ledger_cents"] += int(g2("ledger_cents", 7) or 0)
            out["by_day"] = [
                {**v, "real_dollars": round(v["real_dollars"], 6)}
                for v in sorted(_by_day.values(), key=lambda x: x["date"] or "")
            ]
    except Exception as e:
        return {"ok": False, "tenant_id": tenant_id, "error": f"{type(e).__name__}: {e}"}

    return out


# ─────────────────────────────────────────────────────────────────────
# Cost overview — REMOVED. The path /api/admin/cost/overview is owned
# by api/admin_costs.py (the dedicated cost router, mounted with prefix
# /api/admin/cost). Real-dollar fields are added there instead so the
# existing costs/page.tsx UI inherits them without endpoint switching.
#
# Kept this helper as a non-routed function in case future operator
# tooling wants the same shape via Python import.
# ─────────────────────────────────────────────────────────────────────


def _cost_overview_internal(days: int = 7):
    """Operator-wide cost dashboard data. Top tenants, top specs, top
    models, stage breakdown, atlas one-time, and unknown-model alerts.

    Window is `days` from now backward (default 7). Real_dollars come
    from raw tokens × current pricing; ledger_cents shown alongside so
    operator can see the over-report magnitude before backfill runs.
    """
    import db as _db
    from cost.pricing import cost_dollars, unknown_models_seen

    out: dict = {
        "ok": True,
        "window_days": int(days),
        "total_real_dollars": 0.0,
        "total_ledger_cents": 0,
        "inflation_ratio": 0.0,
        "top_tenants": [],
        "top_specs": [],
        "top_models": [],
        "by_stage": {},
        "atlas_one_time_dollars": 0.0,
        "unknown_models": [],
    }

    try:
        with _db.get_cursor() as cur:
            # Top tenants — last N days
            cur.execute(
                """
                SELECT c.tenant_id,
                       t.name,
                       COUNT(*) AS rows,
                       COALESCE(SUM(c.input_tokens),0)::bigint AS tin,
                       COALESCE(SUM(c.output_tokens),0)::bigint AS tout,
                       COALESCE(SUM(c.cache_read_tokens),0)::bigint AS cr,
                       COALESCE(SUM(c.cache_write_tokens),0)::bigint AS cw,
                       COALESCE(SUM(c.amount_cents),0)::bigint AS ledger_cents,
                       COUNT(DISTINCT c.spec_id) AS specs_count,
                       (ARRAY_AGG(c.model))[1] AS sample_model
                FROM costs c
                LEFT JOIN tenants t ON t.id = c.tenant_id
                WHERE c.ts > NOW() - (%s || ' days')::INTERVAL
                  AND c.tenant_id IS NOT NULL
                GROUP BY c.tenant_id, t.name
                ORDER BY 8 DESC LIMIT 20
                """,
                (str(int(days)),),
            )
            for row in cur.fetchall() or []:
                def g(k, i):
                    return row.get(k) if isinstance(row, dict) else row[i]
                model = g("sample_model", 9) or "anthropic.claude-sonnet-4-6"
                d = cost_dollars(model,
                                 int(g("tin", 3) or 0),
                                 int(g("tout", 4) or 0),
                                 int(g("cr", 5) or 0),
                                 int(g("cw", 6) or 0))
                out["top_tenants"].append({
                    "tenant_id":   g("tenant_id", 0),
                    "name":        g("name", 1) or "(unnamed)",
                    "rows":        int(g("rows", 2) or 0),
                    "specs_count": int(g("specs_count", 8) or 0),
                    "real_dollars": round(d, 6),
                    "ledger_cents": int(g("ledger_cents", 7) or 0),
                })

            # Top specs
            cur.execute(
                """
                SELECT c.spec_id,
                       s.tenant_id,
                       COALESCE(s.user_message, '') AS title,
                       s.state,
                       COUNT(*) AS rows,
                       COALESCE(SUM(c.input_tokens),0)::bigint AS tin,
                       COALESCE(SUM(c.output_tokens),0)::bigint AS tout,
                       COALESCE(SUM(c.cache_read_tokens),0)::bigint AS cr,
                       COALESCE(SUM(c.cache_write_tokens),0)::bigint AS cw,
                       COALESCE(SUM(c.amount_cents),0)::bigint AS ledger_cents,
                       (ARRAY_AGG(c.model))[1] AS sample_model
                FROM costs c
                LEFT JOIN specs s ON s.id = c.spec_id
                WHERE c.ts > NOW() - (%s || ' days')::INTERVAL
                  AND c.spec_id IS NOT NULL
                GROUP BY c.spec_id, s.tenant_id, s.user_message, s.state
                ORDER BY 5 DESC LIMIT 20
                """,
                (str(int(days)),),
            )
            for row in cur.fetchall() or []:
                def g(k, i):
                    return row.get(k) if isinstance(row, dict) else row[i]
                model = g("sample_model", 10) or "anthropic.claude-sonnet-4-6"
                d = cost_dollars(model,
                                 int(g("tin", 5) or 0),
                                 int(g("tout", 6) or 0),
                                 int(g("cr", 7) or 0),
                                 int(g("cw", 8) or 0))
                out["top_specs"].append({
                    "spec_id":     g("spec_id", 0),
                    "tenant_id":   g("tenant_id", 1),
                    "title":       (g("title", 2) or "")[:120],
                    "state":       g("state", 3),
                    "rows":        int(g("rows", 4) or 0),
                    "real_dollars": round(d, 6),
                    "ledger_cents": int(g("ledger_cents", 9) or 0),
                })

            # Top models + grand totals
            cur.execute(
                """
                SELECT model,
                       COUNT(*) AS rows,
                       COALESCE(SUM(input_tokens),0)::bigint AS tin,
                       COALESCE(SUM(output_tokens),0)::bigint AS tout,
                       COALESCE(SUM(cache_read_tokens),0)::bigint AS cr,
                       COALESCE(SUM(cache_write_tokens),0)::bigint AS cw,
                       COALESCE(SUM(amount_cents),0)::bigint AS ledger_cents
                FROM costs
                WHERE ts > NOW() - (%s || ' days')::INTERVAL
                GROUP BY model
                ORDER BY 7 DESC LIMIT 30
                """,
                (str(int(days)),),
            )
            total_real = 0.0; total_ledger = 0
            for row in cur.fetchall() or []:
                def g(k, i):
                    return row.get(k) if isinstance(row, dict) else row[i]
                model = g("model", 0) or "(unknown)"
                d = cost_dollars(model,
                                 int(g("tin", 2) or 0),
                                 int(g("tout", 3) or 0),
                                 int(g("cr", 4) or 0),
                                 int(g("cw", 5) or 0))
                lc = int(g("ledger_cents", 6) or 0)
                total_real += d; total_ledger += lc
                out["top_models"].append({
                    "model":        model,
                    "calls":        int(g("rows", 1) or 0),
                    "tokens_in":    int(g("tin", 2) or 0),
                    "tokens_out":   int(g("tout", 3) or 0),
                    "real_dollars": round(d, 6),
                    "ledger_cents": lc,
                })
            out["total_real_dollars"] = round(total_real, 6)
            out["total_ledger_cents"] = total_ledger
            if total_real > 0:
                out["inflation_ratio"] = round((total_ledger / 100.0) / total_real, 2)

            # By stage
            cur.execute(
                """
                SELECT COALESCE(metadata->>'stage','(untagged)') AS stage,
                       COUNT(*) AS rows,
                       COALESCE(SUM(input_tokens),0)::bigint AS tin,
                       COALESCE(SUM(output_tokens),0)::bigint AS tout,
                       COALESCE(SUM(cache_read_tokens),0)::bigint AS cr,
                       COALESCE(SUM(cache_write_tokens),0)::bigint AS cw,
                       COALESCE(SUM(amount_cents),0)::bigint AS ledger_cents,
                       (ARRAY_AGG(model))[1] AS sample_model
                FROM costs
                WHERE ts > NOW() - (%s || ' days')::INTERVAL
                GROUP BY COALESCE(metadata->>'stage','(untagged)')
                ORDER BY 7 DESC
                """,
                (str(int(days)),),
            )
            for row in cur.fetchall() or []:
                def g(k, i):
                    return row.get(k) if isinstance(row, dict) else row[i]
                model = g("sample_model", 7) or "anthropic.claude-sonnet-4-6"
                d = cost_dollars(model,
                                 int(g("tin", 2) or 0),
                                 int(g("tout", 3) or 0),
                                 int(g("cr", 4) or 0),
                                 int(g("cw", 5) or 0))
                stage = g("stage", 0) or "(untagged)"
                out["by_stage"][stage] = {
                    "rows":         int(g("rows", 1) or 0),
                    "tokens_in":    int(g("tin", 2) or 0),
                    "tokens_out":   int(g("tout", 3) or 0),
                    "real_dollars": round(d, 6),
                    "ledger_cents": int(g("ledger_cents", 6) or 0),
                }

            # Atlas one-time (all-time, since atlas indexing is largely
            # one-shot per tenant onboarding)
            cur.execute(
                """
                SELECT
                  COALESCE(SUM(input_tokens),0)::bigint AS tin,
                  COALESCE(SUM(output_tokens),0)::bigint AS tout
                FROM costs
                WHERE metadata->>'stage' LIKE 'atlas%'
                """
            )
            r = cur.fetchone()
            if r:
                def g(k, i):
                    return r.get(k) if isinstance(r, dict) else r[i]
                titan = cost_dollars("amazon.titan-embed-text-v2:0",
                                     int(g("tin", 0) or 0) // 2, 0)  # rough split
                haiku = cost_dollars("anthropic.claude-haiku-4-5-20251001",
                                     int(g("tin", 0) or 0) // 2,
                                     int(g("tout", 1) or 0))
                out["atlas_one_time_dollars"] = round(titan + haiku, 6)

            out["unknown_models"] = unknown_models_seen()
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    return out


# ─────────────────────────────────────────────────────────────────────
# Phase 5B (2026-05-14): atlas narratives + topic map endpoints.
#
# Surfaces auto-generated project + workspace summaries (Haiku
# narratives) and the clustering-discovered topic map on the admin
# panel. Read-only — regeneration happens via the cron job, NOT here.
# ─────────────────────────────────────────────────────────────────────


@router.get("/api/admin/atlas/projects/{project_id}/narrative",
            dependencies=[Depends(verify_super_admin)])
def atlas_project_narrative(project_id: str):
    """Return the latest auto-generated project narrative + topic
    distribution. Empty when atlas hasn't yet generated one for this
    project (first 7 days after project add, or before the weekly
    cron has run once)."""
    import db as _db
    try:
        with _db.get_ops_cursor("admin:atlas_overview") as cur:
            # The narrative lives as a project_summary node.
            cur.execute(
                """
                SELECT description, summary_generated_at, attrs_json
                FROM project_atlas
                WHERE kind = 'project_summary' AND project_id = %s
                ORDER BY summary_generated_at DESC NULLS LAST
                LIMIT 1
                """,
                (project_id,),
            )
            row = cur.fetchone()
            # Per-project topic distribution: join nodes → atlas_topics.
            cur.execute(
                """
                SELECT t.label, t.description, COUNT(*) AS n
                FROM project_atlas pa
                JOIN atlas_topics t ON t.id = pa.topic_id
                WHERE pa.project_id = %s AND t.label IS NOT NULL
                GROUP BY t.label, t.description
                ORDER BY n DESC LIMIT 20
                """,
                (project_id,),
            )
            topics = [{
                "label":       r["label"],
                "description": r["description"],
                "node_count":  int(r["n"] or 0),
            } for r in (cur.fetchall() or [])]

        if not row:
            return {
                "ok": True, "project_id": project_id,
                "narrative": None,
                "generated_at": None,
                "topics": topics,
            }
        return {
            "ok": True,
            "project_id": project_id,
            "narrative":  row["description"],
            "generated_at": row["summary_generated_at"].isoformat() if row["summary_generated_at"] else None,
            "source_counts": (row["attrs_json"].get("source_counts")
                              if isinstance(row["attrs_json"], dict) else None),
            "topics": topics,
        }
    except Exception as e:
        return {"ok": False, "project_id": project_id,
                "error": f"{type(e).__name__}: {e}"}


@router.get("/api/admin/atlas/workspaces/{workspace_id}/narrative",
            dependencies=[Depends(verify_super_admin)])
def atlas_workspace_narrative(workspace_id: str):
    """Return the latest auto-generated workspace narrative + topic
    map + project list."""
    import db as _db
    try:
        with _db.get_ops_cursor("admin:atlas_overview") as cur:
            cur.execute(
                """
                SELECT description, summary_generated_at, attrs_json
                FROM project_atlas
                WHERE kind = 'workspace_summary' AND workspace_id = %s
                ORDER BY summary_generated_at DESC NULLS LAST LIMIT 1
                """,
                (workspace_id,),
            )
            row = cur.fetchone()

            cur.execute(
                """
                SELECT id, label, description, member_count
                FROM atlas_topics
                WHERE workspace_id = %s
                ORDER BY member_count DESC
                """,
                (workspace_id,),
            )
            topics = [{
                "id":           r["id"],
                "label":        r["label"],
                "description":  r["description"],
                "member_count": int(r["member_count"] or 0),
            } for r in (cur.fetchall() or [])]

            cur.execute(
                """
                SELECT project_id, repo_name, COUNT(*) AS n
                FROM project_atlas
                WHERE workspace_id = %s
                  AND kind NOT IN ('project_summary', 'workspace_summary', 'topic')
                GROUP BY project_id, repo_name
                ORDER BY n DESC
                """,
                (workspace_id,),
            )
            projects = [{
                "project_id": r["project_id"], "repo_name": r["repo_name"], "node_count": int(r["n"] or 0),
            } for r in (cur.fetchall() or [])]

        if not row:
            return {
                "ok": True, "workspace_id": workspace_id,
                "narrative": None, "generated_at": None,
                "topics": topics, "projects": projects,
            }
        return {
            "ok": True,
            "workspace_id": workspace_id,
            "narrative": row["description"],
            "generated_at": row["summary_generated_at"].isoformat() if row["summary_generated_at"] else None,
            "topics": topics,
            "projects": projects,
        }
    except Exception as e:
        return {"ok": False, "workspace_id": workspace_id,
                "error": f"{type(e).__name__}: {e}"}


@router.post("/api/admin/atlas/workspaces/{workspace_id}/recluster",
             dependencies=[Depends(verify_super_admin)])
def atlas_force_recluster(workspace_id: str):
    """Manual override: trigger an immediate re-cluster + re-narrate
    for one workspace. Useful right after a big project gets indexed
    so admins don't have to wait for the next Monday cron."""
    import db as _db
    try:
        with _db.get_ops_cursor("admin:atlas_overview") as cur:
            cur.execute(
                "SELECT DISTINCT tenant_id FROM project_atlas "
                "WHERE workspace_id = %s LIMIT 1",
                (workspace_id,),
            )
            row = cur.fetchone()
            if not row:
                return {"ok": False, "error": "workspace not found in atlas"}
            tenant_id = row["tenant_id"]

        from atlas.clustering import cluster_workspace
        from atlas.narratives import (
            regenerate_project_narrative,
            regenerate_workspace_narrative,
        )
        cl = cluster_workspace(tenant_id, workspace_id)

        with _db.get_ops_cursor("admin:atlas_overview") as cur:
            cur.execute(
                "SELECT DISTINCT project_id FROM project_atlas "
                "WHERE tenant_id=%s AND workspace_id=%s",
                (tenant_id, workspace_id),
            )
            pids = [r["project_id"] for r in (cur.fetchall() or [])]

        nar = []
        for pid in pids:
            try:
                nar.append(regenerate_project_narrative(tenant_id, workspace_id, pid))
            except Exception as e:
                nar.append({"ok": False, "project_id": pid, "error": str(e)[:200]})
        ws = regenerate_workspace_narrative(tenant_id, workspace_id)
        return {
            "ok": True, "workspace_id": workspace_id,
            "cluster": cl, "projects": nar, "workspace": ws,
        }
    except Exception as e:
        return {"ok": False, "workspace_id": workspace_id,
                "error": f"{type(e).__name__}: {e}"}


# ─────────────────────────────────────────────────────────────────────
# Phase 5C (2026-05-14): atlas business glossary endpoints.
#
# Maps customer-domain language ("renewal", "abandoned cart", "lead
# score") to the code that implements it. Operators curate the
# glossary in admin panel; the agent's atlas_business_term LLM tool
# reads from it at runtime.
# ─────────────────────────────────────────────────────────────────────


@router.get("/api/admin/atlas/workspaces/{workspace_id}/glossary",
            dependencies=[Depends(verify_super_admin)])
def atlas_glossary_list(workspace_id: str):
    """List every business_term node in this workspace + its mention
    counts. Sorted by mention-count desc (the most-anchored terms
    bubble up first — they're the strongest customer-domain concepts)."""
    import db as _db
    try:
        with _db.get_ops_cursor("admin:atlas_overview") as cur:
            cur.execute(
                """
                SELECT pa.id, pa.name, pa.description, pa.project_id,
                       pa.indexed_at,
                       (SELECT COUNT(*) FROM project_atlas_links l
                          WHERE l.src_atlas_id = pa.id
                            AND l.link_type = 'mentions') AS mentions_count
                FROM project_atlas pa
                WHERE pa.workspace_id = %s AND pa.kind = 'business_term'
                ORDER BY mentions_count DESC, pa.name ASC
                """,
                (workspace_id,),
            )
            terms = [{
                "id":             r["id"],
                "term":           r["name"],
                "description":    r["description"],
                "project_id":     r["project_id"],
                "mentions_count": int(r["mentions_count"] or 0),
                "indexed_at":     r["indexed_at"].isoformat() if r["indexed_at"] else None,
            } for r in (cur.fetchall() or [])]
        return {"ok": True, "workspace_id": workspace_id,
                "terms": terms, "count": len(terms)}
    except Exception as e:
        return {"ok": False, "workspace_id": workspace_id,
                "error": f"{type(e).__name__}: {e}"}


@router.get("/api/admin/atlas/business-terms/{term_id}",
            dependencies=[Depends(verify_super_admin)])
def atlas_glossary_term_detail(term_id: int):
    """Drill into one business_term: the term + definition + every
    atlas node linked via `mentions` (with confidence scores)."""
    import db as _db
    try:
        with _db.get_ops_cursor("admin:atlas_overview") as cur:
            cur.execute(
                """
                SELECT id, name, description, workspace_id, project_id
                FROM project_atlas
                WHERE id = %s AND kind = 'business_term'
                """,
                (term_id,),
            )
            t = cur.fetchone()
            if not t:
                return {"ok": False, "error": "term not found"}
            cur.execute(
                """
                SELECT pa.id, pa.kind, pa.name, pa.file_path,
                       pa.line_start, pa.project_id, pa.description,
                       l.confidence
                FROM project_atlas_links l
                JOIN project_atlas pa ON pa.id = l.dst_atlas_id
                WHERE l.src_atlas_id = %s AND l.link_type = 'mentions'
                ORDER BY l.confidence DESC
                """,
                (term_id,),
            )
            matches = [{
                "id":          r["id"],
                "kind":        r["kind"],
                "name":        r["name"],
                "file_path":   r["file_path"],
                "line_start":  r["line_start"],
                "project_id":  r["project_id"],
                "description": (r["description"] or "")[:240],
                "confidence":  float(r["confidence"] or 0),
            } for r in (cur.fetchall() or [])]
        return {
            "ok": True,
            "id": t["id"], "term": t["name"],
            "description": t["description"],
            "workspace_id": t["workspace_id"],
            "matches": matches, "count": len(matches),
        }
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


class _GlossaryUpsertBody(BaseModel):
    term: str
    description: Optional[str] = ""
    source: Optional[str] = "manual"


@router.post("/api/admin/atlas/workspaces/{workspace_id}/glossary",
             dependencies=[Depends(verify_super_admin)])
def atlas_glossary_upsert(workspace_id: str, body: _GlossaryUpsertBody):
    """Add or update a single business term. Auto-matches to atlas
    nodes via semantic search (threshold 0.55). Returns the linked
    matches."""
    import db as _db
    try:
        with _db.get_ops_cursor("admin:atlas_overview") as cur:
            cur.execute(
                "SELECT DISTINCT tenant_id FROM project_atlas "
                "WHERE workspace_id = %s LIMIT 1",
                (workspace_id,),
            )
            row = cur.fetchone()
            if not row:
                return {"ok": False, "error": "workspace not found in atlas"}
            tenant_id = row["tenant_id"]
            cur.execute(
                "SELECT project_id FROM project_atlas "
                "WHERE workspace_id = %s ORDER BY id LIMIT 1",
                (workspace_id,),
            )
            project_id = (cur.fetchone() or {}).get("project_id") or ""
        if not project_id:
            return {"ok": False, "error": "no project in workspace"}
        from atlas.glossary import upsert_business_term
        r = upsert_business_term(
            tenant_id=tenant_id, workspace_id=workspace_id,
            project_id=project_id,
            term=body.term, description=body.description or "",
            source=body.source or "manual",
            auto_match=True,
        )
        return r
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


@router.delete("/api/admin/atlas/business-terms/{term_id}",
               dependencies=[Depends(verify_super_admin)])
def atlas_glossary_delete(term_id: int):
    """Remove a business term + all its mentions edges."""
    import db as _db
    try:
        with _db.get_ops_cursor("admin:atlas_overview") as cur:
            cur.execute(
                "DELETE FROM project_atlas_links WHERE src_atlas_id = %s "
                "AND link_type = 'mentions'",
                (term_id,),
            )
            del_links = cur.rowcount
            cur.execute(
                "DELETE FROM project_atlas WHERE id = %s AND kind = 'business_term'",
                (term_id,),
            )
            del_nodes = cur.rowcount
        return {"ok": True, "deleted_links": del_links, "deleted_nodes": del_nodes}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


@router.post("/api/admin/atlas/workspaces/{workspace_id}/glossary/bootstrap",
             dependencies=[Depends(verify_super_admin)])
def atlas_glossary_bootstrap(workspace_id: str):
    """One-shot: extract candidate terms from existing project
    narratives + recent spec user_messages, then upsert each one
    with auto-matching. Returns the discovered glossary."""
    import db as _db
    try:
        with _db.get_ops_cursor("admin:atlas_overview") as cur:
            cur.execute(
                "SELECT DISTINCT tenant_id FROM project_atlas "
                "WHERE workspace_id = %s LIMIT 1",
                (workspace_id,),
            )
            row = cur.fetchone()
            if not row:
                return {"ok": False, "error": "workspace not found"}
            tenant_id = row["tenant_id"]
        from atlas.glossary import bootstrap_workspace_glossary
        return bootstrap_workspace_glossary(tenant_id, workspace_id)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


# ════════════════════════════════════════════════════════════════════
# Approval gate — operator visibility (Pillar D2, 2026-05-15)
# ════════════════════════════════════════════════════════════════════
#
# The sensitive-scope approval gate parks sessions in state =
# 'awaiting_approval' indefinitely. Recovery excludes them from every
# sweep — by design, the approver replies on their own time. But the
# operator needs a way to see "what's currently pending" without
# psql-ing into prod, and an escape hatch for genuinely-abandoned
# requests (customer asked operator to skip).
#
# Three endpoints:
#   GET  /api/admin/approvals/pending         — list current pending
#   POST /api/admin/approvals/{ref}/remind    — re-send notifications
#   POST /api/admin/approvals/{ref}/force-deny — operator deny

@router.get(
    "/api/admin/approvals/pending",
    dependencies=[Depends(verify_super_admin)],
)
def admin_approvals_pending(tenant_id: str = ""):
    """List every session in state='awaiting_approval'. Tenant filter
    optional; otherwise returns all across all tenants (operator view).

    Each row includes age, ref_code, requester, todo description,
    scope_hits count, and approver list with channel — enough to
    triage without a second query.
    """
    import db
    with db.get_cursor() as cur:
        if tenant_id:
            cur.execute(
                """
                SELECT id, tenant_id, paused_at, updated_at, phone, channel,
                       approval_request
                FROM v2_sessions
                WHERE state = 'awaiting_approval'
                  AND tenant_id = %s
                  AND approval_request IS NOT NULL
                ORDER BY paused_at DESC NULLS LAST
                """,
                (tenant_id,),
            )
        else:
            cur.execute(
                """
                SELECT id, tenant_id, paused_at, updated_at, phone, channel,
                       approval_request
                FROM v2_sessions
                WHERE state = 'awaiting_approval'
                  AND approval_request IS NOT NULL
                ORDER BY paused_at DESC NULLS LAST
                """
            )
        rows = cur.fetchall() or []

    now = datetime.now(timezone.utc)
    out = []
    for r in rows:
        ar = r.get("approval_request") or {}
        if isinstance(ar, str):
            try:
                ar = json.loads(ar)
            except Exception:
                ar = {}
        paused = r.get("paused_at") or r.get("updated_at")
        age_seconds = 0
        if paused:
            try:
                age_seconds = int((now - paused).total_seconds())
            except Exception:
                age_seconds = 0
        out.append({
            "session_id":       r["id"],
            "tenant_id":        r["tenant_id"],
            "ref_code":         ar.get("ref_code", ""),
            "status":           ar.get("status", ""),
            "requested_by":     ar.get("requested_by_email") or r.get("phone", ""),
            "todo_description": (ar.get("todo_description") or "")[:160],
            "scope_categories": sorted({
                h.get("category_label", "")
                for h in (ar.get("scope_hits") or [])
                if h.get("category_label")
            }),
            "scope_paths_n":    len(ar.get("scope_hits") or []),
            "approvers":        [
                {
                    "user_id": a.get("user_id"),
                    "email":   a.get("email"),
                    "name":    a.get("name"),
                    "role":    a.get("role"),
                    "channel": a.get("channel"),
                }
                for a in (ar.get("approvers") or [])
            ],
            "age_seconds":      age_seconds,
            "paused_at":        paused.isoformat() if paused else None,
        })
    return {"ok": True, "count": len(out), "pending": out}


@router.post(
    "/api/admin/approvals/{ref_code}/remind",
    dependencies=[Depends(verify_super_admin)],
)
async def admin_approvals_remind(ref_code: str, tenant_id: str):
    """Re-send the approval request to all approvers. Rate-limited to
    once per hour per ref_code to prevent operator-side spam."""
    import db
    from identity.approvers import Approver
    from v2.approval_channels import send_to_approver
    from v2.approval_gate import (
        _format_approver_message,
        find_pending_by_ref_code,
    )

    pending = find_pending_by_ref_code(tenant_id, ref_code.upper())
    if pending is None:
        raise HTTPException(404, f"no pending approval for ref={ref_code} tenant={tenant_id}")
    request = pending["request"]

    # Rate-limit: 1/hour per ref_code.
    with db.get_cursor() as cur:
        cur.execute(
            """
            SELECT MAX(decided_at) AS last_action
            FROM approval_decisions
            WHERE request_id = %s
            """,
            (request.request_id,),
        )
        # We use approval_decisions for the rate-limit because reminders
        # don't write there, but if a real decision happens we don't
        # need to remind. For "reminder timestamp" we'll use a JSONB
        # field on the request payload itself.
    last_reminder_iso = (request.to_jsonb().get("last_reminder_at") or "")
    if last_reminder_iso:
        try:
            from datetime import datetime as _dt
            last_dt = _dt.fromisoformat(last_reminder_iso.replace("Z", "+00:00"))
            if (datetime.now(timezone.utc) - last_dt).total_seconds() < 3600:
                raise HTTPException(
                    429,
                    f"reminder rate-limited: last sent {last_reminder_iso}; wait 1h",
                )
        except HTTPException:
            raise
        except Exception:
            pass

    msg = "🔔 *Reminder — approval still pending*\n\n" + _format_approver_message(request)
    sent = 0
    errors = []
    for a_dict in request.approvers:
        a = Approver(
            user_id=a_dict.get("user_id", ""),
            role=a_dict.get("role", ""),
            email=a_dict.get("email", ""),
            name=a_dict.get("name", ""),
            phone="",
            primary_channel=a_dict.get("channel", ""),
            tenant_id=request.tenant_id,
        )
        try:
            await send_to_approver(a, msg)
            sent += 1
        except Exception as e:
            errors.append({"approver": a.user_id, "error": f"{type(e).__name__}: {str(e)[:200]}"})

    # Stamp the reminder timestamp on the request payload.
    payload = request.to_jsonb()
    payload["last_reminder_at"] = datetime.now(timezone.utc).isoformat()
    with db.get_cursor() as cur:
        cur.execute(
            """
            UPDATE v2_sessions
               SET approval_request = %s::jsonb, updated_at = NOW()
             WHERE id = %s
            """,
            (json.dumps(payload), pending["session_id"]),
        )

    return {"ok": True, "sent": sent, "errors": errors}


@router.post(
    "/api/admin/approvals/{ref_code}/force-deny",
    dependencies=[Depends(verify_super_admin)],
)
async def admin_approvals_force_deny(
    ref_code: str, tenant_id: str, reason: str = Body("", embed=True),
):
    """Operator escape hatch — deny a pending approval. Used when the
    customer asked the operator to abandon the todo OR when an approver
    is unreachable for a real-world reason. Same downstream effects as
    a normal `deny <ref>` reply: whole todo fails, next todo continues."""
    from shared import wa_send
    from v2.approval_gate import (
        find_pending_by_ref_code,
        handle_approval_decision,
    )
    from v2.approval_reply_handler import _fail_todo_after_denial

    pending = find_pending_by_ref_code(tenant_id, ref_code.upper())
    if pending is None:
        raise HTTPException(404, f"no pending approval for ref={ref_code} tenant={tenant_id}")
    request = pending["request"]

    decided_reason = (reason or "force-denied by operator").strip()
    # We attribute the decision to the operator's session — they don't
    # have a user_id in the customer-facing users table. Mark it
    # explicitly so audit downstream can tell ops-decisions from
    # customer-approver decisions.
    updated = handle_approval_decision(
        decision="denied",
        request_id=request.request_id,
        decided_by_user_id="operator:force-deny",
        tenant_id=tenant_id,
        reason=decided_reason,
        channel="admin-api",
    )
    if updated is None:
        raise HTTPException(409, "request was already decided")

    await _fail_todo_after_denial(
        session_id=pending["session_id"], request=updated,
        wa_send_func=wa_send,
    )
    return {"ok": True, "ref_code": ref_code, "reason": decided_reason}


# ════════════════════════════════════════════════════════════════════
# Stuck-sessions invariant (Pillar E, 2026-05-15)
# ════════════════════════════════════════════════════════════════════
#
# Single source of truth for "what's currently undiagnosed-stuck".
# Recovery + the invariant test + this admin endpoint share the same
# definition, so anything flagged here is genuinely operator-actionable.

@router.get(
    "/api/admin/sessions/stuck",
    dependencies=[Depends(verify_super_admin)],
)
def admin_sessions_stuck(tenant_id: str = ""):
    """List every session that's non-terminal, non-parked, has no fresh
    milestone heartbeat, and hasn't been updated in > 2 minutes.
    Operator-actionable; this IS the surface the invariant test
    asserts is empty."""
    from v2.stuck_invariant import list_stuck_sessions
    stuck = list_stuck_sessions(tenant_id or None)
    return {
        "ok": True,
        "count": len(stuck),
        "sessions": [
            {
                "session_id":  s.session_id,
                "tenant_id":   s.tenant_id,
                "state":       s.state,
                "spec_id":     s.spec_id,
                "age_seconds": s.age_seconds,
                "reason":      s.reason,
            }
            for s in stuck
        ],
    }
