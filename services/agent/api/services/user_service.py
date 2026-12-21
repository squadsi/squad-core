"""
api/services/user_service.py — User and membership business logic.
"""

from identity.resolver import load_json, save_json


def list_users(tenant_id: str | None = None) -> dict:
    """List users, optionally filtered by tenant.

    2026-05-11 SECURITY: strict tenant match — pre-fix included a legacy
    `or not u.get("tenant_id")` fallback that leaked any future untenanted
    user record to every tenant. Live audit confirmed zero such rows.
    """
    users = load_json("users")
    if tenant_id:
        users = {uid: u for uid, u in users.items() if u.get("tenant_id") == tenant_id}
    return users


def list_memberships_for_tenant(tenant_id: str) -> dict:
    """List memberships for users belonging to a specific tenant.

    Replaces the unfiltered list_memberships() — agents must use this
    when scoping to a caller. Joins via users.tenant_id since the
    memberships table itself doesn't have a strict tenant filter in
    every callsite.
    """
    if not tenant_id:
        return {}
    users = load_json("users") or {}
    tenant_user_ids = {uid for uid, u in users.items()
                       if isinstance(u, dict) and u.get("tenant_id") == tenant_id}
    memberships = load_json("memberships") or {}
    return {uid: m for uid, m in memberships.items() if uid in tenant_user_ids}


def add_user(phone: str, name: str, role: str, id_type: str, tenant_id: str = None, workspace_id: str = None) -> dict:
    """Add a new user. Returns the created user."""
    from admin.commands import add_user as _add_user
    result = _add_user(phone, name, role, workspace_id, id_type)
    return {"message": result, "phone": phone}


def delete_user(phone: str) -> bool:
    """Delete a user."""
    from admin.commands import remove_user as _remove_user
    result = _remove_user(phone)
    return "✅" in result


def list_memberships() -> dict:
    """List all memberships."""
    return load_json("memberships")


def assign_role(phone: str, project_id: str, role: str) -> tuple[bool, str]:
    """Assign a role to a user on a project."""
    from identity.permissions import assign_role as _assign
    return _assign(phone, project_id, role)
