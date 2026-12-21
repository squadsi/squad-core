"""security/admin_roles.py — S1 (backend.md): role-aware admin gate.

Before this module, verify_admin_token accepted ANY valid Google session that
carried a tenant_id, so every member of a tenant (tech_support, reviewer, …)
could call every tenant-admin endpoint (settings, users, projects, tokens…).

Now a session passes the admin gate only when, for the session's OWN tenant:
  * the user is the tenant owner (tenants.owner_id == session.user_id, or
    tenants.owner_email == the Google-verified session email), or
  * users.role is an admin role (ADMIN_ROLES — every role that holds the
    `manage_workspace` permission in identity/permissions.py: owner,
    super_admin) AND users.tenant_id == the session tenant, or
  * the email is a platform super-admin (SQ_SUPER_ADMIN_EMAILS).
A tenant-scoped role never grants cross-tenant access: tenant scoping is
still done by get_tenant_id_from_session (session tenant). Cross-tenant
("see all") stays limited to platform admins (tenant-less super-admin
session, admin JWT, ADMIN_WEB_TOKEN — the internal-service path).

(default "on"). "off" restores the old
"any tenant session is an admin" behaviour (incident escape hatch only).
"""
from __future__ import annotations

import time

from identity.permissions import ROLE_PERMISSIONS
from observability.logging import get_logger

_log = get_logger("security.admin_roles")

# Roles that administer a tenant — derived, not hand-listed, so a future
# role that gains manage_workspace is picked up automatically.
ADMIN_ROLES: frozenset[str] = frozenset(
    r for r, perms in ROLE_PERMISSIONS.items() if "manage_workspace" in perms
)

_CACHE_TTL_S = 30.0
_cache: dict[tuple[str, str, str], tuple[str | None, float]] = {}


def enforcement_on() -> bool:
    return True


def _lookup_tenant_role(user_id: str, tenant_id: str, email: str) -> str | None:
    """DB lookup (read-only). Returns the admin role held in tenant_id, or
    None. Raises on DB error (callers fail closed)."""
    import db

    with db.get_cursor() as cur:
        cur.execute("SELECT owner_id, owner_email FROM tenants WHERE id = %s", (tenant_id,))
        t = cur.fetchone()
        if not t:
            return None
        if user_id and (t.get("owner_id") or "") == user_id:
            return "owner"
        owner_email = (t.get("owner_email") or "").strip().lower()
        if email and owner_email and owner_email == email:
            return "owner"
        if not user_id:
            return None
        cur.execute("SELECT role, tenant_id FROM users WHERE id = %s", (user_id,))
        u = cur.fetchone()
        if u and (u.get("tenant_id") or "") == tenant_id and u.get("role") in ADMIN_ROLES:
            return u["role"]
    return None


def session_admin_role(session: dict) -> str | None:
    """The admin role this session holds in its own tenant, or None.
    'platform_super_admin' for SQ_SUPER_ADMIN_EMAILS. Fails closed."""
    from security.tenant_guards import is_super_admin_email

    email = (session.get("email") or "").strip().lower()
    if is_super_admin_email(email):
        return "platform_super_admin"
    tenant_id = (session.get("tenant_id") or "").strip()
    if not tenant_id:
        return None
    user_id = (session.get("user_id") or "").strip()
    key = (user_id, tenant_id, email)
    hit = _cache.get(key)
    now = time.monotonic()
    if hit and hit[1] > now:
        return hit[0]
    try:
        role = _lookup_tenant_role(user_id, tenant_id, email)
    except Exception as e:  # fail closed, but say why
        _log.warning("admin_roles.lookup_failed_deny", error=f"{type(e).__name__}: {str(e)[:160]}")
        return None
    _cache[key] = (role, now + _CACHE_TTL_S)
    return role


def clear_cache() -> None:
    _cache.clear()


def check_session_admin(request) -> str | None:
    """Session-cookie leg of verify_admin_token (both copies).

    Returns "ok" (session is an admin of its tenant), "denied" (valid tenant
    session, but not an admin role) or None (no usable session — the caller
    goes on to the token/JWT legs)."""
    token = request.cookies.get("session")
    if not token:
        return None
    try:
        from api.auth import get_session
        from security.tenant_guards import is_super_admin_email

        session = get_session(token)
    except Exception as e:
        _log.warning("admin_roles.session_lookup_failed", error=type(e).__name__)
        return None
    if not session:
        return None
    # Day-0: tenant-less sessions resolve to "no tenant" = see-all in every
    # tenant guard, so they must not pass (super-admins excepted).
    if not ((session.get("tenant_id") or "").strip() or is_super_admin_email(session.get("email"))):
        return None
    if session_admin_role(session):
        return "ok"
    _log.warning(
        "admin_roles.denied_non_admin",
        tenant=(session.get("tenant_id") or "")[:20],
        user=(session.get("user_id") or "")[:20],
        path=request.url.path,
    )
    return "denied"


def verify_admin_request(request, x_admin_token: str | None) -> None:
    """Canonical implementation behind api.admin.verify_admin_token and
    routers.auth.verify_admin_token (they used to be two drifting copies).

    Accepts: (1) a session of a tenant ADMIN (see module doc), (2) an admin
    JWT, (3) a scoped service token (security/admin_credentials: read = safe
    methods only, super_admin), (4) the static ADMIN_WEB_TOKEN only while
    SQ_DISABLE_STATIC_ADMIN_TOKEN=off (default on = refused), (5) the
    admin_token cookie (JWT; static only while the switch is off).
    Raises 403 for a valid non-admin member session, else 401."""
    from fastapi import HTTPException

    from security.admin_credentials import service_principal, static_token_ok

    sess = check_session_admin(request)
    if sess == "ok":
        return

    def _jwt_ok(tok: str) -> bool:
        try:
            from security.admin_jwt import verify_admin_jwt

            payload = verify_admin_jwt(tok)
            return bool(payload and payload.get("role") == "admin")
        except Exception as e:  # invalid/expired JWT, or no JWT secret configured
            _log.debug("admin_roles.jwt_rejected", error=type(e).__name__)
            return False

    tok = (x_admin_token or "").removeprefix("Bearer ").strip()
    if tok:
        if (_jwt_ok(tok) or service_principal(tok, request, need="admin")
                or static_token_ok(tok, request, where="verify_admin")):
            return
    admin_cookie = request.cookies.get("admin_token", "")
    if admin_cookie and (_jwt_ok(admin_cookie) or static_token_ok(admin_cookie, request, where="admin_cookie")):
        return
    if sess == "denied":
        raise HTTPException(status_code=403, detail="admin role required")
    raise HTTPException(status_code=401, detail="Unauthorized")
