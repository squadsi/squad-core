"""security/tenant_guards.py — small authz helpers added by the Day-0
security hotfix (2026-10-19). Kept out of api/admin.py (frozen god-module).
"""
from __future__ import annotations

import os

from fastapi import HTTPException, Request


def is_super_admin_email(email: str | None) -> bool:
    """True iff the email is listed in SQ_SUPER_ADMIN_EMAILS (same default
    as verify_super_admin)."""
    raw = os.getenv("SQ_SUPER_ADMIN_EMAILS", "")
    supers = {e.strip().lower() for e in raw.split(",") if e.strip()}
    return bool(email) and email.strip().lower() in supers


def forbid_reserved_super_admin_identity(request: Request, *values: str | None) -> None:
    """W1: chat-side platform super-admin (security.v2_tenant_scope.
    is_chat_super_admin) is keyed on the user's email being in
    SQ_SUPER_ADMIN_EMAILS, so a tenant caller must not be able to create a
    user carrying such an address (POST /api/users takes a free-form email).
    Admin-token callers (no session tenant) and super-admin sessions pass."""
    if not any(is_super_admin_email(v) for v in values):
        return
    from api.admin import get_tenant_id_from_session

    if not get_tenant_id_from_session(request):
        return
    session = None
    token = request.cookies.get("session")
    if token:
        from api.auth import get_session
        session = get_session(token)
    if session and is_super_admin_email(session.get("email")):
        return
    raise HTTPException(status_code=403, detail="This email is reserved")


def require_integration_in_tenant(request: Request, platform: str, ext_key: str) -> None:
    """Only let a tenant caller remove integrations bound to one of ITS
    projects. Global rows (project_id '*'/empty) are platform-wide and need
    super-admin. Super admin / admin-token (no session tenant) passes,
    mirroring require_project_in_tenant."""
    from api.admin import get_tenant_id_from_session, require_project_in_tenant

    if not get_tenant_id_from_session(request):
        return
    import db as _idb
    with _idb.get_cursor() as cur:
        cur.execute(
            "SELECT project_id FROM integrations WHERE platform=%s AND external_key=%s",
            (platform, ext_key),
        )
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Integration not found")
    pid = (row["project_id"] or "").strip()
    if not pid or pid == "*":
        raise HTTPException(status_code=403, detail="super-admin required")
    require_project_in_tenant(request, pid)
