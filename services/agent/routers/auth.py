"""
routers/auth.py — Shared auth dependency functions for all routers.
verify_admin_token and verify_workspace_token live here to avoid circular imports.
"""
import os

from fastapi import Header, HTTPException, Request


def verify_admin_token(request: Request, x_admin_token: str = Header(None)):
    """Admin gate: a tenant-ADMIN session (owner / super_admin role of the
    session's own tenant, or a platform super-admin), an admin JWT, the
    static ADMIN_WEB_TOKEN (internal services/CLI) or the admin_token cookie.
    S1: a non-admin member session gets 403 (admin-role-enforce, default
    on). Single implementation: security/admin_roles.verify_admin_request."""
    from security.admin_roles import verify_admin_request
    verify_admin_request(request, x_admin_token)


def verify_super_admin(request: Request, x_admin_token: str = Header(None)):
    """Stricter gate for destructive / infrastructure ops — ONE implementation:
    api.admin.verify_super_admin (OAuth session in SQ_SUPER_ADMIN_EMAILS — no
    default list —, the Admin UI's admin JWT cookie, an admin JWT / scoped
    service token / static master token in X-Admin-Token). Imported lazily: the
    routers import this module before api.admin is importable."""
    from api.admin import verify_super_admin as _verify  # noqa: PLC0415
    return _verify(request, x_admin_token)


def _resolve_workspace_from_token(token: str) -> str | None:
    """
    Returns workspace_id if token matches a workspace token,
    or None if it's the super-admin token.
    Raises 401 if token is invalid.
    """
    import hmac as _hmac

    from security.admin_credentials import static_token_ok
    if static_token_ok(token, where="workspace_token"):
        return None  # super-admin: sees all workspaces (only while the static switch is off)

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


def _require_admin(request: Request) -> None:
    """
    Call directly inside an endpoint body to enforce admin auth.

    Extracts the x-admin-token header and delegates to verify_admin_token.
    Use this instead of calling verify_admin_token(...) manually — it
    ensures the correct two-argument signature is always used.

    Usage::
        async def my_endpoint(request: Request):
            _require_admin(request)
            ...
    """
    verify_admin_token(request, request.headers.get("x-admin-token"))
