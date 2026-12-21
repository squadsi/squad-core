"""security/v2_tenant_scope.py — v2 tenant isolation helpers (W1, 2026-10-19).

Audit v2-core S2/S3:
  * S2: any tenant OWNER was treated as a platform-wide admin by the v2
    button/target-session gate (spec_orchestrator `_resolve_target_session`
    / `_can_act_on_session`) — an owner of tenant A could approve, cancel or
    drive tenant B's session given its id.
  * S3: v2 session lookup/creation keyed on phone only (get_active_v2_session
    without a tenant, create_v2_session's "return existing" probe) — a phone
    registered under two tenants resolved the OTHER tenant's session.

Rules enforced here (one source of truth, kept out of the frozen god-modules):
  * `owner` (and a tenant-row `super_admin` role, which tenant owners can
    assign via POST /api/users) is an admin of ITS OWN tenant only.
  * Platform-wide (cross-tenant) power for a chat identity is decided ONLY by
    security.tenant_guards.is_super_admin_email (SQ_SUPER_ADMIN_EMAILS) on the
    user record the phone resolves to — never by the stored role.
  * Every phone-keyed v2 session lookup carries a tenant_id. No tenant →
    no session (fail closed) + a `v2_tenant.missing` warning.

The index DDL is shared by Alembic 086 and db.init_schema's boot path (same
pattern as security/session_tokens.py + Alembic 085).
"""
from __future__ import annotations

from typing import Optional

from observability.logging import get_logger

_log = get_logger("security.v2_tenant_scope")

# Roles that make a user an admin of THEIR OWN tenant (never cross-tenant).
TENANT_ADMIN_ROLES = frozenset({"owner", "super_admin"})

# Idempotent DDL shared by Alembic 086 and db.init_schema's boot path.
# Must equal the tuple inlined in alembic/versions/086_* (a unit test pins it).
V2_SESSION_TENANT_INDEX_DDL: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_v2_sessions_tenant_phone_state "
    "ON v2_sessions(tenant_id, phone, state)",
)


def ensure_v2_session_tenant_index() -> None:
    """Boot-time mirror of Alembic 086. Best-effort: logged, never raised."""
    import db

    for stmt in V2_SESSION_TENANT_INDEX_DDL:
        try:
            with db.get_cursor() as cur:
                cur.execute(stmt)
        except Exception as e:  # noqa: BLE001 — logged, boot continues
            _log.error("v2 tenant index boot DDL failed (%s): %s", stmt[:60], e)


def _suffix(phone: Optional[str]) -> str:
    return (phone or "")[-6:]


def log_missing_tenant(where: str, phone: Optional[str]) -> None:
    """Fail-closed audit line for a phone-keyed v2 lookup with no tenant."""
    _log.warning("v2_tenant.missing", where=where, phone_suffix=_suffix(phone))


def require_tenant(where: str, phone: Optional[str], tenant_id: Optional[str]) -> str:
    """Raise ValueError (logged) when a v2 session write has no tenant."""
    if not tenant_id:
        log_missing_tenant(where, phone)
        raise ValueError(f"{where} requires tenant_id (W1 fail-closed)")
    return tenant_id


def resolve_inbound_tenant(phone: str, explicit_tenant_id: Optional[str] = None,
                           *, where: str = "inbound") -> str:
    """resolve_tenant_for_inbound + cost attribution (2026-10-26): the resolved
    tenant enters the billing context of the inbound handler, so every LLM call
    of this message (router, language layer, classifiers, tasks it spawns) is
    recorded on the tenant. Each request/event runs in its own context copy; a
    later message re-resolves and overwrites it."""
    tenant_id = resolve_tenant_for_inbound(phone, explicit_tenant_id, where=where)
    if tenant_id:
        try:
            from cost import context as _cc  # noqa: PLC0415
            _cc.update(tenant_id=tenant_id, source=f"chat:{where}"[:60])
        except Exception as e:  # noqa: BLE001 — attribution never blocks a message
            _log.debug("v2_tenant.cost_context_failed", where=where, error=str(e)[:120])
    return tenant_id


def resolve_tenant_for_inbound(phone: str, explicit_tenant_id: Optional[str] = None,
                               *, where: str = "inbound") -> str:
    """Tenant for an inbound chat message, using the existing resolvers.

    1. `explicit_tenant_id` — set by the receive handler when the channel
       itself identifies the tenant (Slack: team_id → tenants.slack_team_id).
    2. The sender's user record (identity.resolver.get_user_tenant_id). The
       WhatsApp/Telegram bots are single platform-wide numbers, so the
       sender's registration is the only tenant signal those channels carry.
    3. The tenant of the first of the sender's projects that has one.

    Returns "" when none resolves; the caller must fail closed (no session).
    """
    if explicit_tenant_id:
        return explicit_tenant_id
    if not phone:
        return ""
    try:
        from identity.resolver import get_user_projects, get_user_tenant_id, load_json
        tenant_id = get_user_tenant_id(phone) or ""
        if not tenant_id:
            all_proj = load_json("projects") or {}
            for pid in get_user_projects(phone) or {}:
                tenant_id = (all_proj.get(pid) or {}).get("tenant_id") or ""
                if tenant_id:
                    break
    except Exception as e:  # noqa: BLE001 — resolver/DB failure → fail closed
        _log.warning("v2_tenant.resolve_failed", where=where,
                     phone_suffix=_suffix(phone), error=str(e)[:200])
        tenant_id = ""
    if not tenant_id:
        log_missing_tenant(where, phone)
    return tenant_id


def is_chat_super_admin(phone: str) -> bool:
    """Platform super-admin check for a chat identity (phone / channel id).

    Decided ONLY via is_super_admin_email (SQ_SUPER_ADMIN_EMAILS) on the
    user record the phone canonically resolves to. The stored `role` is
    deliberately ignored: tenant owners can assign `super_admin` to users
    in their own tenant, so it carries no platform-wide meaning.
    """
    if not phone:
        return False
    try:
        from identity.resolver import get_user
        from security.tenant_guards import is_super_admin_email
        return is_super_admin_email((get_user(phone) or {}).get("email"))
    except Exception as e:  # noqa: BLE001 — lookup failure → not super-admin
        _log.warning("v2_tenant.super_admin_lookup_failed",
                     phone_suffix=_suffix(phone), error=str(e)[:200])
        return False


def is_tenant_admin(phone: str, tenant_id: str) -> bool:
    """True iff `phone` resolves to a user IN `tenant_id` with an admin role."""
    if not phone or not tenant_id:
        return False
    try:
        import db
        from identity.resolver import canonical_phone
        user = (db.get_user_by_phone(canonical_phone(phone), tenant_id=tenant_id)
                or db.get_user_by_phone(phone, tenant_id=tenant_id) or {})
    except Exception as e:  # noqa: BLE001 — lookup failure → deny
        _log.warning("v2_tenant.role_lookup_failed",
                     phone_suffix=_suffix(phone), error=str(e)[:200])
        return False
    if (user.get("tenant_id") or "") != tenant_id:
        return False
    return (user.get("role") or "").lower() in TENANT_ADMIN_ROLES


def can_act_on_v2_session(session: dict, phone: str, tenant_id: str) -> bool:
    """Authorize a chat identity acting on a v2 session (button target etc.).

    Allowed when:
      * the session is in the caller's tenant AND the caller is the session's
        own phone or an admin (owner) of that tenant; or
      * the caller is a platform super-admin (is_chat_super_admin).
    A session with no tenant is reachable by super-admins only.
    """
    session = session or {}
    sess_tenant = (session.get("tenant_id") or "").strip()
    if sess_tenant and sess_tenant == (tenant_id or "").strip():
        if phone and (session.get("phone") or "") == phone:
            return True
        if is_tenant_admin(phone, sess_tenant):
            return True
    return is_chat_super_admin(phone)


def delivery_tenant_for_recipient(user_id: str) -> Optional[str]:
    """OUTBOUND-DELIVERY ONLY: tenant of the recipient's most recent active
    v2 session, used to pick which Slack workspace bot token to send WITH.

    wa_send/_slack_send carry no tenant, so this is the one deliberate
    cross-tenant phone lookup left. It returns only a tenant id (never the
    session row) and is used to message the SAME recipient; it must never
    feed an authorization decision or an inbound session lookup.
    """
    if not user_id:
        return None
    try:
        import db
        from v2.states import SESSION_TERMINAL
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT tenant_id FROM v2_sessions"
                " WHERE (phone = %s OR owner_phone = %s)"
                " AND NOT (state = ANY(%s)) AND COALESCE(tenant_id, '') <> ''"
                " ORDER BY created_at DESC LIMIT 1",
                (user_id, user_id, sorted(SESSION_TERMINAL | {"closed"})),
            )
            row = cur.fetchone()
    except Exception as e:  # noqa: BLE001 — delivery falls back to other tiers
        _log.warning("v2_tenant.delivery_lookup_failed",
                     phone_suffix=_suffix(user_id), error=str(e)[:200])
        return None
    return (row or {}).get("tenant_id") or None
