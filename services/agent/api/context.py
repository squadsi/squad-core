"""
api/context.py — Single auth context for all API endpoints.

Replaces the scattered auth checks across admin.py, routers/, and main.py.
One function, one place, all auth methods supported.
"""

import hmac
import os
from dataclasses import dataclass
from typing import Optional

from fastapi import HTTPException, Request


@dataclass
class RequestContext:
    """Auth context resolved from the incoming request."""
    tenant_id: Optional[str]   # None = super admin (sees all)
    user_id: Optional[str]
    role: str                  # "super_admin", "owner", etc. or "admin_token"
    is_super_admin: bool       # True = admin token or owner


def _bind(ctx: RequestContext) -> RequestContext:
    """RLS milestone 1: publish the resolved tenant to the per-request tenant
    box (db_rls.TenantScopeMiddleware). None for super admin = no tenant."""
    try:
        import db_rls
        db_rls.bind_request_tenant(ctx.tenant_id)
    except Exception as e:  # never fail auth over RLS plumbing
        import logging
        logging.getLogger("db.rls").debug("bind_request_tenant failed: %s", e)
    return ctx


def get_context(request: Request) -> RequestContext:
    return _bind(_get_context(request))


def _get_context(request: Request) -> RequestContext:
    """
    Resolve auth context from request. Checks in order:
    1. Google OAuth session cookie → scoped to tenant
    2. Admin JWT token → super admin
    3. Static admin token (header or cookie) → super admin

    Raises 401 if no valid auth found.
    """
    # 1. Session cookie (Google OAuth — tenant-scoped)
    session_token = request.cookies.get("session")
    if session_token:
        try:
            from api.auth import get_session
            session = get_session(session_token)
            if session:
                return RequestContext(
                    tenant_id=session.get("tenant_id"),
                    user_id=session.get("user_id"),
                    role=session.get("role", "owner"),
                    is_super_admin=False,
                )
        except Exception:
            pass

    # 2/3. Admin token (header or cookie)
    raw_token = (
        request.headers.get("x-admin-token", "").removeprefix("Bearer ").strip()
        or request.cookies.get("admin_token", "")
    )
    if raw_token:
        # Try JWT first
        try:
            from security.admin_jwt import verify_admin_jwt
            payload = verify_admin_jwt(raw_token)
            if payload and payload.get("role") == "admin":
                return RequestContext(
                    tenant_id=None,
                    user_id="admin",
                    role="admin_token",
                    is_super_admin=True,
                )
        except Exception:
            pass

        # Scoped service token (read = safe methods only) — 2026-11-09
        from security.admin_credentials import service_principal, static_token_ok
        if service_principal(raw_token, request, need="super_admin"):
            return RequestContext(
                tenant_id=None,
                user_id="admin",
                role="admin_token",
                is_super_admin=True,
            )

        # Static ADMIN_WEB_TOKEN — only while SQ_DISABLE_STATIC_ADMIN_TOKEN=off
        if static_token_ok(raw_token, request, where="api_context"):
            return RequestContext(
                tenant_id=None,
                user_id="admin",
                role="admin_token",
                is_super_admin=True,
            )

    raise HTTPException(status_code=401, detail="Unauthorized")


def get_context_with_tenant(request: Request) -> RequestContext:
    """
    Like get_context, but REQUIRES a tenant_id.
    For endpoints that must operate on a specific tenant (billing, setup, vibe files).

    Resolution order:
    1. Session cookie → tenant from session
    2. URL path → tenant from workspace/project in path
    3. Admin token → tenant that has projects (most relevant)
    """
    ctx = get_context(request)

    # Session user already has a tenant
    if ctx.tenant_id:
        return ctx

    # Super admin — resolve tenant from URL or fallback
    if ctx.is_super_admin:
        tenant_id = _resolve_tenant_from_url(request)
        if tenant_id:
            return _bind(RequestContext(
                tenant_id=tenant_id,
                user_id=ctx.user_id,
                role=ctx.role,
                is_super_admin=True,
            ))

    raise HTTPException(status_code=401, detail="No tenant found")


def _resolve_tenant_from_url(request: Request) -> Optional[str]:
    """Infer tenant from workspace or project ID in URL path."""
    path = request.url.path
    try:
        from identity.resolver import load_json

        # /api/workspaces/{wid}/... → tenant from workspace
        if "/workspaces/" in path:
            wid = path.split("/workspaces/")[1].split("/")[0]
            ws = load_json("workspaces").get(wid, {})
            if ws.get("tenant_id"):
                return ws["tenant_id"]

        # /api/projects/{pid}/... → tenant from project
        if "/projects/" in path:
            pid = path.split("/projects/")[1].split("/")[0]
            proj = load_json("projects").get(pid, {})
            if proj.get("tenant_id"):
                return proj["tenant_id"]

        # /api/index/{pid}/... → tenant from project
        if "/index/" in path:
            pid = path.split("/index/")[1].split("/")[0]
            proj = load_json("projects").get(pid, {})
            if proj.get("tenant_id"):
                return proj["tenant_id"]

        # Fallback: tenant with projects
        projects = load_json("projects")
        tenants_with_projects = set(
            p.get("tenant_id") for p in projects.values() if p.get("tenant_id")
        )
        if tenants_with_projects:
            return next(iter(tenants_with_projects))

    except Exception:
        pass

    return None
