"""user_lookup.py — tenant-aware user resolution (P0.4).

`users` has no unique constraint on phone/email, so the same value can
legitimately exist under two tenants. Callers that know their tenant
pass tenant_id and get only that tenant's row; true entry points
(inbound webhooks, where the tenant is unknown until the user resolves)
get a DETERMINISTIC oldest-row pick plus a cross_tenant_user_collision
warning — never the Postgres-arbitrary row the old fetchone() returned,
which at the ingress resolver decided the tenant for the whole
conversation (and stuck in the 30s resolver cache).

Lives outside db.py deliberately: the god-module ratchet froze db.py's
size, and this is exactly the kind of cohesive unit that should be
peeled out of it. db.py keeps thin delegating wrappers so the
`db.get_user_by_phone(...)` call sites stay valid.
"""
from __future__ import annotations

from typing import Optional

_UNSCOPED_ORDER = " ORDER BY created_at ASC NULLS LAST, id ASC"


def _pick_user_row(rows: list, *, kind: str, key_hint: str) -> Optional[dict]:
    """Deterministic pick for an UNSCOPED lookup: oldest row wins, and a
    collision across tenants is logged loudly so it can be swept."""
    if not rows:
        return None
    tenants = {r.get("tenant_id") for r in rows}
    if len(tenants) > 1:
        from observability.logging import get_logger
        get_logger("db.user_lookup").warning(
            "cross_tenant_user_collision",
            kind=kind,
            key_hint=key_hint,
            rows=len(rows),
            tenants=sorted(str(t) for t in tenants),
        )
    return dict(rows[0])


def _mask_key(value: str) -> str:
    """Last 4 chars only — enough to find the row, no PII in logs."""
    return f"…{value[-4:]}" if len(value) > 4 else "…"


def get_user_by_phone(phone: str, tenant_id: str = "") -> Optional[dict]:
    """Get user by phone — probes phone, id (WhatsApp users store phone
    as id), and wa_lid columns. Pass tenant_id whenever the caller
    already knows it; only true entry points may omit it."""
    import db
    scope_sql = " AND tenant_id = %s" if tenant_id else ""
    # Web channel ("Talk to Squad" in the portal): the conversation key is
    # "web:<users.id>" (web_intake_store.web_phone). It is no phone, id or
    # wa_lid value, so before 2026-10-31 every web message was rejected at
    # /message as unknown_user and the portal waited forever ("Squad is on
    # it…", 0 replies ever). Resolve it by the user's id — the portal session
    # already authenticated that user; tenant-scoped like every other probe.
    web_uid = _web_user_id(phone)
    if web_uid is not None:
        if not web_uid:
            return None
        params = (web_uid, tenant_id) if tenant_id else (web_uid,)
        with db.get_cursor() as cur:
            cur.execute(f"SELECT * FROM users WHERE id = %s{scope_sql}", params)
            row = cur.fetchone()
        return dict(row) if row else None
    with db.get_cursor() as cur:
        for column in ("phone", "id", "wa_lid"):
            params = (phone, tenant_id) if tenant_id else (phone,)
            cur.execute(
                f"SELECT * FROM users WHERE {column} = %s{scope_sql}{_UNSCOPED_ORDER}",
                params,
            )
            rows = cur.fetchall() or []
            if rows:
                return _pick_user_row(
                    rows, kind=f"phone:{column}", key_hint=_mask_key(phone))
    return None


WEB_KEY_PREFIX = "web:"   # == web_intake_store.WEB_PREFIX (no import: keep this leaf-level)


def _web_user_id(key: str) -> Optional[str]:
    """"web:<user_id>" → user_id ("" for a bare "web:"), else None."""
    if key and key.startswith(WEB_KEY_PREFIX):
        return key[len(WEB_KEY_PREFIX):].strip()
    return None


def get_user_by_email(email: str, tenant_id: str = "") -> Optional[dict]:
    """Get user by email. Pass tenant_id whenever the caller knows it —
    see get_user_by_phone."""
    import db
    scope_sql = " AND tenant_id = %s" if tenant_id else ""
    params = (email, tenant_id) if tenant_id else (email,)
    with db.get_cursor() as cur:
        cur.execute(
            f"SELECT * FROM users WHERE email = %s{scope_sql}{_UNSCOPED_ORDER}",
            params,
        )
        rows = cur.fetchall() or []
    return _pick_user_row(rows, kind="email", key_hint=_mask_key(email))


def tenant_ids_for_email(email: str) -> set[str]:
    """Distinct tenants holding a user with this email. Lets genuinely
    global flows (ops waitlist conversion) refuse ambiguity instead of
    acting on an arbitrary tenant."""
    import db
    if not email:
        return set()
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT DISTINCT tenant_id FROM users"
            " WHERE email = %s AND tenant_id IS NOT NULL",
            (email,),
        )
        return {r["tenant_id"] for r in (cur.fetchall() or [])}


def audit_owner_email_duplicates(cur) -> None:
    """Record duplicate tenants.owner_email values to error_log.

    The guarded DO-block migration in db.init_schema only RAISEs a
    server-side WARNING when duplicates block uq_tenants_owner_email —
    this surfaces the same fact where an operator actually looks.
    Called from init_schema with its cursor; never raises.
    """
    try:
        cur.execute(
            "SELECT lower(owner_email) AS email, COUNT(*) AS n"
            " FROM tenants"
            " WHERE owner_email IS NOT NULL AND owner_email <> ''"
            " GROUP BY lower(owner_email) HAVING COUNT(*) > 1")
        dupes = cur.fetchall() or []
        if dupes:
            import db
            db.log_error(
                "init_schema",
                "owner_email_duplicates",
                f"{len(dupes)} owner_email value(s) shared by multiple"
                " tenants — uq_tenants_owner_email NOT enforced; sweep"
                " these rows (P0.4)",
                context={"emails": [d["email"] for d in dupes][:20]},
            )
    except Exception:
        pass
