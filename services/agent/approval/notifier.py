"""approval/notifier.py — legacy (v1 approval/queue) approver notifications.

2026-10-21: notify_approvers used to POST every request ONLY to WhatsApp
(WA_URL/send by phone) — approvers without a phone (super-admins) were never
reached and a WA failure was dropped silently. Each identifier (phone, user
id or email) is now resolved to a users row and routed through the same
multi-channel sender as the v2 gate (v2/approver_delivery: Slack DM ->
WhatsApp -> email, next channel on failure). Identifiers that resolve to no
user fall back to WhatsApp by phone. Failures are logged, never silent.
"""
import os

import httpx

import channels as _channels
from approval.diff_formatter import format_approval_message
from observability.logging import get_logger

_log = get_logger("squadcode.approval.notifier")


def _resolve_approver(ident: str, tenant_id: str = ""):
    """identity.approvers.Approver for a phone / user id / email, or None."""
    ident = (ident or "").strip()
    if not ident:
        return None
    try:
        import db
        from identity.approvers import Approver, pick_channel
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT id, email, name, role, phone, tenant_id FROM users
                WHERE (id = %s OR phone = %s OR LOWER(COALESCE(email, '')) = LOWER(%s))
                  AND (%s = '' OR tenant_id = %s)
                ORDER BY CASE WHEN id = %s THEN 0 ELSE 1 END
                LIMIT 1
                """,
                (ident, ident, ident, tenant_id or "", tenant_id or "", ident),
            )
            r = cur.fetchone()
        if not r:
            return None
        return Approver(
            user_id=r.get("id") or "", role=r.get("role") or "", email=(r.get("email") or "").strip(),
            name=(r.get("name") or "").strip(), phone=(r.get("phone") or "").strip(),
            primary_channel=pick_channel(r), tenant_id=r.get("tenant_id") or tenant_id or "",
        )
    except Exception as e:  # noqa: BLE001
        _log.warning("notifier.resolve_failed", error=str(e)[:160])
        return None


async def _wa_post(phone: str, msg: str) -> None:
    async with httpx.AsyncClient(timeout=15) as client:
        r = await _channels.legacy_post("send", json={"to": phone, "message": msg})
    if r.status_code >= 300:
        raise RuntimeError(f"wa http {r.status_code}")


async def notify_approvers(approvers: list[str], request: dict):
    """Send approval request to all approvers with a clear diff — on the
    channel each approver actually uses. Returns [(ident, channel|None)]."""
    msg = format_approval_message(request)
    tenant_id = (request or {}).get("tenant_id") or ""
    out = []
    for ident in approvers or []:
        a = _resolve_approver(ident, tenant_id)
        try:
            from v2.approver_delivery import deliver
            if a is not None:
                d = await deliver(a, text=msg)
                out.append((ident, d.channel))
                continue
        except Exception as e:  # noqa: BLE001 — fall back to the plain outbox below
            _log.warning("notifier.multichannel_failed", ident=str(ident)[-4:], error=str(e)[:200])
        phone = (a.phone if a is not None else ident) or ""
        if phone.strip().lstrip("+").isdigit():
            try:
                await _wa_post(phone, msg)
                out.append((ident, "web"))
                continue
            except Exception as e:  # noqa: BLE001
                _log.warning("notifier.whatsapp_failed", ident=str(ident)[-4:], error=str(e)[:200])
        _log.error("notifier.approver_unreachable", ident=str(ident)[-4:], request_id=(request or {}).get("id"))
        out.append((ident, None))
    return out


async def notify_requester(phone: str, request: dict, approved: bool, reason: str = ""):
    status = "✅ Approved" if approved else "❌ Rejected"
    action = request.get("action", "")
    proj   = request.get("project_id", "")
    rid    = request.get("id", "")
    desc   = request.get("description", "")[:150]

    if approved:
        msg = (
            f"{status} — Your request is being executed ⚙️\n"
            f"Project: {proj}\n"
            f"Request: {desc}"
        )
    else:
        msg = (
            f"{status} — Your request was rejected\n\n"
            f"Project: {proj}\n"
            f"Request: {desc}\n"
        )
        if reason:
            msg += f"\n💬 Reason: {reason}\n"
        msg += "\nYou can resubmit the request after modifying it."

    async with httpx.AsyncClient() as client:
        await _channels.legacy_post("send", json={"to": phone, "message": msg})
