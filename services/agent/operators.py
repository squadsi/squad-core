"""operators.py — the first operator (admin) of a self-hosted squad-core.

squad-core is single-tenant ('tenant_default', alembic 113). The operator is a
normal `users` row in that tenant with role 'owner' (so the command layer,
approvals and the Projects RACI accept them) whose conversation key is
`web:<user id>` — the key the web outbox, the admin UI and `squad chat` use.

Created on first run from env (SQ_OPERATOR_EMAIL [+ SQ_OPERATOR_NAME]) or with
`squad admin create --email you@example.com` (POST /api/setup/operator).
Idempotent: the same e-mail returns the existing operator.
"""
from __future__ import annotations

import os
import re
import uuid

from observability.logging import get_logger

_log = get_logger("operators")

DEFAULT_TENANT = "tenant_default"
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def conversation_key(user_id: str) -> str:
    return f"web:{user_id}"


def _tenant_id() -> str:
    return (os.getenv("SQ_DEFAULT_TENANT_ID") or DEFAULT_TENANT).strip()


def get_operator(email: str = "") -> dict | None:
    """The operator with this e-mail, else the first owner of the tenant."""
    import db

    tid = _tenant_id()
    with db.get_cursor() as cur:
        if email:
            cur.execute("SELECT * FROM users WHERE tenant_id = %s AND LOWER(email) = LOWER(%s) "
                        "ORDER BY created_at LIMIT 1", (tid, email.strip()))
        else:
            cur.execute("SELECT * FROM users WHERE tenant_id = %s AND role = 'owner' "
                        "ORDER BY created_at LIMIT 1", (tid,))
        row = cur.fetchone()
    return dict(row) if row else None


def ensure_operator(email: str, name: str = "", *, lang: str = "en") -> tuple[dict, bool]:
    """Create (or return) the operator. Returns (user row, created)."""
    email = (email or "").strip()
    if not _EMAIL.match(email):
        raise ValueError("a valid e-mail is required for the operator")
    existing = get_operator(email)
    if existing:
        return existing, False
    import db

    tid = _tenant_id()
    uid = "usr_" + uuid.uuid4().hex[:16]
    with db.get_cursor() as cur:
        cur.execute("INSERT INTO tenants (id, name, plan, status) VALUES (%s, 'Default workspace', "
                    "'self_hosted', 'active') ON CONFLICT (id) DO NOTHING", (tid,))
        cur.execute(
            "INSERT INTO users (id, tenant_id, phone, email, name, role, status, lang) "
            "VALUES (%s, %s, %s, %s, %s, 'owner', 'active', %s)",
            (uid, tid, conversation_key(uid), email, name or email.split("@")[0], lang))
        cur.execute("UPDATE tenants SET owner_id = %s WHERE id = %s AND owner_id IS NULL", (uid, tid))
    try:
        from identity import resolver

        resolver.invalidate_cache("user:")
    except Exception as e:  # noqa: BLE001 - cache is a 30 s TTL anyway
        _log.info("operators.cache_invalidate_failed", error=type(e).__name__)
    _log.info("operators.created", user_id=uid, tenant_id=tid)
    grant_owner_access()
    return get_operator(email) or {"id": uid, "tenant_id": tid, "email": email, "role": "owner",
                                    "phone": conversation_key(uid)}, True


def grant_owner_access(project_id: str = "") -> int:
    """Single tenant: every operator (role owner) is a member of every project
    (one project, or all when project_id is ''). Untenanted projects created
    with the admin token are adopted into the default tenant. Returns #rows
    added. Never raises."""
    try:
        import db

        tid = _tenant_id()
        with db.get_cursor() as cur:
            cur.execute("UPDATE projects SET tenant_id = %s WHERE tenant_id IS NULL"
                        + (" AND id = %s" if project_id else ""), (tid, project_id) if project_id else (tid,))
            cur.execute(
                "INSERT INTO memberships (tenant_id, user_id, project_id, role) "
                "SELECT %s, u.id, p.id, 'owner' FROM users u JOIN projects p ON p.tenant_id = u.tenant_id "
                "WHERE u.tenant_id = %s AND u.role = 'owner'" + (" AND p.id = %s" if project_id else "")
                + " ON CONFLICT (user_id, project_id) DO NOTHING",
                (tid, tid, project_id) if project_id else (tid, tid))
            n = cur.rowcount or 0
        try:
            from identity import resolver

            resolver.invalidate_cache("user_projects:")
        except Exception as e:  # noqa: BLE001 - 30 s TTL anyway
            _log.info("operators.cache_invalidate_failed", error=type(e).__name__)
        return n
    except Exception as e:  # noqa: BLE001
        _log.warning("operators.grant_failed", error=type(e).__name__)
        return 0


def ensure_from_env() -> dict | None:
    """First run: SQ_OPERATOR_EMAIL creates the operator once. Never raises."""
    email = (os.getenv("SQ_OPERATOR_EMAIL") or "").strip()
    if not email:
        return None
    try:
        user, created = ensure_operator(email, os.getenv("SQ_OPERATOR_NAME", ""))
        if created:
            _log.info("operators.created_from_env", user_id=user.get("id"))
        return user
    except Exception as e:  # noqa: BLE001 - boot must not fail on this
        _log.warning("operators.env_create_failed", error=type(e).__name__)
        return None
