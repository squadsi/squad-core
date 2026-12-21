"""v2/orchestration/reviewer_route.py — deliver a PR-review notice on the
reviewer's REAL channel, record failure as failure, and never "review" the
requester's own request (review-notify-fix, default on; off = the legacy
wa_send(identity, msg) of pr_review_notify).

Incident 2026-11-08 (S-9ZMQFN): the reviewer identity was an email address;
pr_review_notify called wa_send(email, msg) with the default WhatsApp channel,
the WhatsApp service tried the email as a JID, every attempt failed, wa_send
returned None without raising and the log said sent=1 — three times. The
"reviewer" was also the requester herself under another identity (owner on the
Slack id, super_admin on the email), because only the exact requester id was
excluded.

Now:
  * the identity is resolved to a user / Approver and delivered through
    v2.approver_delivery (Slack DM in the request's workspace → WhatsApp ONLY
    for a real phone number → email ONLY via the email channel); the first
    channel that works wins; ApproverUnreachable = NOT sent;
  * the requester and every identity linked to them (same user row, same email
    across user rows, their phones, their Slack accounts in this workspace,
    their channel identities) are excluded.
Never raises.
"""
from __future__ import annotations

import dataclasses
from typing import Iterable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.reviewer_route")

def enabled() -> bool:
    return True


def _norm(v) -> str:
    return str(v or "").strip().lstrip("+").lower()


def _rows(sql: str, params: tuple) -> list[dict]:
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute(sql, params)
            return [dict(r) for r in (cur.fetchall() or [])]
    except Exception as e:  # noqa: BLE001
        _log.debug("reviewer_route.lookup_failed", error=str(e)[:120])
        return []


def linked_identities(keys: Iterable[str], tenant_id: str) -> set[str]:
    """Every identity key of the person(s) behind keys: user ids, phones,
    emails (all user rows sharing an email), Slack user ids in this tenant and
    channel identities. Lower-cased; read-only."""
    seed = {_norm(k) for k in keys if _norm(k)}
    if not seed:
        return set()
    users = _rows("SELECT id, phone, email FROM users WHERE LOWER(id) = ANY(%s) "
                  "OR LOWER(COALESCE(phone, '')) = ANY(%s) OR LOWER(COALESCE(email, '')) = ANY(%s)",
                  (list(seed), list(seed), list(seed)))
    emails = {_norm(u.get("email")) for u in users if _norm(u.get("email"))}
    if emails:
        users += _rows("SELECT id, phone, email FROM users WHERE LOWER(COALESCE(email, '')) = ANY(%s)",
                       (list(emails),))
    out = set(seed)
    for u in users:
        out |= {_norm(u.get("id")), _norm(u.get("phone")), _norm(u.get("email"))}
    ids = [u["id"] for u in users if u.get("id")]
    if ids:
        for r in _rows("SELECT slack_user_id FROM slack_user_map WHERE squadcode_user_id = ANY(%s) "
                       "AND (%s = '' OR tenant_id = %s)", (ids, tenant_id or "", tenant_id or "")):
            out.add(_norm(r.get("slack_user_id")))
        for r in _rows("SELECT external_id FROM channel_identities WHERE user_id = ANY(%s)", (ids,)):
            out.add(_norm(r.get("external_id")))
    out.discard("")
    return out


def _resolve(key: str, tenant_id: str):
    """identity.approvers.Approver for a reviewer identity key (user id / phone /
    email), bound to the request's tenant (its Slack workspace). None = nobody."""
    from approval.notifier import _resolve_approver  # noqa: PLC0415
    from identity.approvers import Approver  # noqa: PLC0415
    a = _resolve_approver(key, tenant_id) or _resolve_approver(key, "")
    if a is None:
        from v2.approver_delivery import _valid_phone  # noqa: PLC0415
        k = (key or "").strip()
        if "@" in k:
            a = Approver(user_id="", role="", email=k, name=k.split("@")[0], phone="",
                         primary_channel="email", tenant_id=tenant_id)
        elif _valid_phone(k):
            a = Approver(user_id="", role="", email="", name=k[-4:], phone=k,
                         primary_channel="web", tenant_id=tenant_id)
        else:
            return None
    return dataclasses.replace(a, tenant_id=tenant_id or a.tenant_id)


async def deliver(key: str, msg: str, *, tenant_id: str, requester_ids: set[str]) -> bool:
    """True only when the notice really reached the reviewer."""
    try:
        a = _resolve(key, tenant_id)
        if a is None:
            _log.warning("pr_review_notify.no_channel", reason="unknown_identity")
            return False
        mine = linked_identities([key, a.user_id, a.email, a.phone], tenant_id)
        import channels as _channels  # noqa: PLC0415
        for adapter in _channels.enabled_adapters():   # the reviewer's handles on each chat add-on
            try:
                mine |= {_norm(s) for s in await adapter.person_handles(tenant_id, a)}
            except Exception as e:  # noqa: BLE001
                _log.debug("reviewer_route.person_handles_failed", adapter=adapter.name, error=str(e)[:120])
        if mine & requester_ids:
            _log.info("pr_review_notify.skip_requester_identity", user_id=a.user_id or "-")
            return False
        from v2 import approver_delivery  # noqa: PLC0415
        d = await approver_delivery.deliver(a, text=msg)
        _log.info("pr_review_notify.delivered", channel=d.channel, user_id=a.user_id or "-")
        return True
    except Exception as e:  # noqa: BLE001 — ApproverUnreachable or anything: NOT sent
        _log.warning("pr_review_notify.not_sent", error=f"{type(e).__name__}: {str(e)[:200]}")
        return False


def requester_identities(requester_phone: str, requester: Optional[dict], tenant_id: str) -> set[str]:
    r = requester or {}
    return linked_identities([requester_phone, r.get("id"), r.get("phone"), r.get("email")], tenant_id)


__all__ = ["enabled", "linked_identities", "requester_identities", "deliver"]
