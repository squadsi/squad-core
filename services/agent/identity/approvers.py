"""identity/approvers.py — resolve the humans who can approve a
sensitive-scope plan.

Per the 2026-05-15 rule (replaces `feedback_infra_files_forbidden.md`):
when the agent's plan touches sensitive scope (DB migrations,
deployment, CI/CD, secrets, prod config, repo governance), the
pipeline pauses and asks for explicit human approval. The eligible
approvers are:

  1. The **owner** of the tenant (`tenants.owner_id`, or any user with
     `role = 'owner'` for that tenant).
  2. Any **super_admin** in the tenant (`users.role = 'super_admin'`).

Approvers are identified by `users.id`, NOT by phone — phone is just
one channel. An approver's preferred channel is resolved separately
via `pick_channel()`.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Approver:
    """One eligible approver and how to reach them."""
    user_id: str
    role: str               # 'owner' | 'super_admin'
    email: str
    name: str
    phone: str              # may be empty
    primary_channel: str    # 'slack' | 'whatsapp' | 'email' (best-effort)
    tenant_id: str


def list_approvers(tenant_id: str) -> list[Approver]:
    """Return every eligible approver for the tenant.

    Order: owners first, then super_admins, both by email (stable so
    re-runs of the same gate notify the same primary contact).

    Returns an empty list if the tenant has no approvers configured —
    callers must surface that as a hard error to the customer (we
    won't auto-bypass approval).
    """
    if not (tenant_id or "").strip():
        return []
    try:
        import db
    except Exception as e:
        _log.warning("approvers: db import failed: %s", e)
        return []

    out: list[Approver] = []

    # ── Owner: prefer the tenant row's owner_id (the canonical
    # source); fall back to anyone in users with role='owner' for the
    # same tenant. We dedupe by user_id at the end.
    owner_user_id: Optional[str] = None
    try:
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT owner_id FROM tenants WHERE id = %s",
                (tenant_id,),
            )
            row = cur.fetchone()
            if row:
                owner_user_id = (row.get("owner_id") or "").strip() or None
    except Exception as e:
        _log.warning("approvers: tenants lookup failed for %s: %s", tenant_id, e)

    # ── Owners + super_admins from users table.
    try:
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT id, email, name, role, phone
                FROM users
                WHERE tenant_id = %s
                  AND role IN ('owner', 'super_admin')
                ORDER BY
                    CASE role WHEN 'owner' THEN 0 ELSE 1 END,
                    LOWER(COALESCE(email, '')),
                    id
                """,
                (tenant_id,),
            )
            rows = cur.fetchall() or []
    except Exception as e:
        _log.warning("approvers: users lookup failed for %s: %s", tenant_id, e)
        rows = []

    seen: set[str] = set()
    for r in rows:
        uid = (r.get("id") or "").strip()
        if not uid or uid in seen:
            continue
        seen.add(uid)
        out.append(Approver(
            user_id=uid,
            role=r.get("role") or "",
            email=(r.get("email") or "").strip(),
            name=(r.get("name") or "").strip() or _name_fallback(r),
            phone=(r.get("phone") or "").strip(),
            primary_channel=pick_channel(r),
            tenant_id=tenant_id,
        ))

    # If tenants.owner_id pointed at a user we somehow missed (no role
    # set, but still the canonical owner), add them too.
    if owner_user_id and owner_user_id not in seen:
        try:
            with db.get_cursor() as cur:
                cur.execute(
                    "SELECT id, email, name, role, phone FROM users WHERE id = %s",
                    (owner_user_id,),
                )
                r = cur.fetchone()
                if r:
                    out.insert(0, Approver(
                        user_id=owner_user_id,
                        role=r.get("role") or "owner",
                        email=(r.get("email") or "").strip(),
                        name=(r.get("name") or "").strip() or _name_fallback(r),
                        phone=(r.get("phone") or "").strip(),
                        primary_channel=pick_channel(r),
                        tenant_id=tenant_id,
                    ))
        except Exception as e:
            _log.warning("approvers: canonical-owner backfill failed: %s", e)

    return out


def get_primary_approver(tenant_id: str) -> Optional[Approver]:
    """Return the first approver (owner if any, else first super_admin).

    Used by the gate to pick a single notification recipient when the
    deny-list is hit and we don't want to spam every admin.
    """
    approvers = list_approvers(tenant_id)
    return approvers[0] if approvers else None


def is_approver(user_id: str, tenant_id: str) -> bool:
    """True if `user_id` is on the approver list for `tenant_id`.

    Used by the approval-reply handler to verify that the person
    replying `approve <ref>` is actually authorized — never trust a
    reply from a non-approver.
    """
    if not user_id or not tenant_id:
        return False
    for a in list_approvers(tenant_id):
        if a.user_id == user_id:
            return True
    return False


def resolve_user_id_by_phone(phone: str, tenant_id: str = "") -> str:
    """Look up users.id from phone. Tenant-scoped when supplied so a
    phone re-used across tenants resolves to the right row.

    Returns empty string if no match — caller treats that as "not an
    approver" and proceeds with the normal gate flow.
    """
    phone = (phone or "").strip()
    if not phone:
        return ""
    try:
        import db
        with db.get_cursor() as cur:
            if tenant_id:
                cur.execute(
                    "SELECT id FROM users WHERE phone = %s AND tenant_id = %s LIMIT 1",
                    (phone, tenant_id),
                )
            else:
                cur.execute(
                    "SELECT id FROM users WHERE phone = %s LIMIT 1",
                    (phone,),
                )
            row = cur.fetchone()
            if row:
                return (row.get("id") or "").strip()
    except Exception as e:
        _log.warning("approvers: phone lookup failed for %s: %s", phone, e)
    return ""


def is_approver_by_phone(phone: str, tenant_id: str) -> Optional[Approver]:
    """If the user identified by `phone` IS an approver for this
    tenant, return their `Approver` record. Else None.

    Legacy phone-only resolver — kept for backward compatibility.
    New callers should use `resolve_requester_as_approver`, which
    matches by user_id first (per the approval-gate hard rule that
    approvers are identified by users.id, not phone).
    """
    if not phone or not tenant_id:
        return None
    user_id = resolve_user_id_by_phone(phone, tenant_id)
    if not user_id:
        return None
    for a in list_approvers(tenant_id):
        if a.user_id == user_id:
            return a
    return None


def resolve_epic_initiator(phone: str, tenant_id: str) -> str:
    """users.id of the RACI A behind a Projects epic-spec session, or ''.

    Projects (Phase 3) runs each epic-spec in a headless session whose identity
    slot is the synthetic sink key `epic:<epic_id>:<epic_spec_id>` — so pipeline
    chatter never reaches a human and never collides with the A's own chat
    session. Every human touchpoint is the initiative's RACI A, stored on the
    epic as `epics.initiator_user_id` (re-bound to the CURRENT A on every
    tick). Only initiative epics of THIS tenant qualify; plain epics and any
    other shape resolve to '' (unchanged behaviour). This returns an identity,
    never a permission: callers still intersect it with the tenant's approver
    list (users.role), so a RACI A never exceeds their global role.
    """
    import re
    m = re.match(r"^epic:(\d+):\d+$", (phone or "").strip())
    if not m or not (tenant_id or "").strip():
        return ""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT initiator_user_id FROM epics WHERE id = %s AND tenant_id = %s "
                "AND source_kind = 'initiative'",
                (int(m.group(1)), tenant_id),
            )
            row = cur.fetchone()
            if row:
                return (row.get("initiator_user_id") or "").strip()
    except Exception as e:  # noqa: BLE001
        _log.warning("approvers: epic initiator lookup failed: %s", type(e).__name__)
    return ""


def resolve_requester_as_approver(
    *,
    tenant_id: str,
    candidates: list[str],
) -> Optional[Approver]:
    """Return the requester's `Approver` record if any of the supplied
    channel-bound identifiers resolves to a user on the approver list.

    Why this exists (replaces `is_approver_by_phone` in the gate):
    different channel handlers stamp different things into the
    session's identity slot. WhatsApp puts a real phone number;
    Slack puts the resolved `user_id`; some web flows put an email.
    The legacy phone-only lookup missed Slack sessions entirely —
    the value sitting in `session.phone` was a `user_*` id, and
    `WHERE users.phone = 'user_*...'` matched nothing.

    Per the hard rule (feedback_approval_user_id.md): approvers are
    identified by `users.id`. Channel resolution is the implementation's
    job. So we try each candidate in three shapes — direct user_id,
    email, then legacy phone-to-user_id — and the first that lands on
    a user already on the approver list wins.

    Returns None if no candidate matches (caller proceeds with the
    normal peer-notification gate).
    """
    if not (tenant_id or "").strip():
        return None
    approvers = list_approvers(tenant_id)
    if not approvers:
        return None
    by_id = {a.user_id: a for a in approvers if a.user_id}
    by_email = {a.email.lower(): a for a in approvers if a.email}
    for raw in candidates:
        cand = (raw or "").strip()
        if not cand:
            continue
        if cand in by_id:
            return by_id[cand]
        if "@" in cand and cand.lower() in by_email:
            return by_email[cand.lower()]
        uid = resolve_user_id_by_phone(cand, tenant_id)
        if uid and uid in by_id:
            return by_id[uid]
    return None


from observability.logging import get_logger as _get_logger  # noqa: E402

_log_pick = _get_logger("identity.approvers")


def pick_channel(user_row: dict) -> str:
    """Pick the primary channel for a user (a best-effort hint; the delivery
    layer may override it).

    Order:
      1. the chat channel the person is linked on (channel_identities, newest
         active row) — only when that channel's add-on is installed
      2. email — fallback (we have email for owners by definition)
      3. "" — the web outbox
    """
    user_id = (user_row.get("id") or "").strip()
    email = (user_row.get("email") or "").strip()
    if user_id:
        try:
            import channels as _channels
            import db
            with db.get_cursor() as cur:
                cur.execute(
                    "SELECT channel FROM channel_identities WHERE user_id = %s AND status = 'active' "
                    "ORDER BY verified_at DESC NULLS LAST LIMIT 5",
                    (user_id,),
                )
                for row in cur.fetchall() or []:
                    ch = (dict(row).get("channel") or "").strip()
                    if ch and _channels.adapter_for(ch) is not None:
                        return ch
        except Exception as e:  # noqa: BLE001 — a hint only
            _log_pick.debug("approvers.pick_channel_lookup_failed", error=type(e).__name__)
    if email and "@" in email:
        return "email"
    return ""


def _name_fallback(user_row: dict) -> str:
    """When the user row has no name set, pick the most useful fallback
    for display (email local-part, then phone, then a generic label)."""
    email = (user_row.get("email") or "").strip()
    if email and "@" in email:
        return email.split("@", 1)[0]
    phone = (user_row.get("phone") or "").strip()
    if phone:
        return phone
    return "approver"
