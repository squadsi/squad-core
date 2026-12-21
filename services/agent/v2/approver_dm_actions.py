"""v2/approver_dm_actions.py — approver-side helpers that are channel-neutral.

  * decided_text: the final line of a decided approval card (any channel).
  * sweep_approval_reminders: one reminder per pending request after
    SQ_APPROVER_REMINDER_MINUTES (default 30), claimed atomically on the
    request payload (reminder_sent_at) so two sweepers can't double-send.

Button clicks on an add-on's approval card (e.g. Slack) live in that add-on
(addons/slack/approver_dm.py) and end in approval_reply_handler.apply_decision,
the same path as the typed `approve <ref>` / `deny <ref>`.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Optional

from observability.logging import get_logger
from v2 import approver_delivery as ad

_log = get_logger("squadcode.approver_dm_actions")


# ─── Card rendering (decided state) ──────────────────────────────────


def _parse_iso(at_iso: str) -> datetime:
    try:
        dt = datetime.fromisoformat((at_iso or "").replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        _log.debug("approver_dm.bad_decided_at", value=str(at_iso)[:40])
        return datetime.now(timezone.utc)


def decided_text(lang: str, decision: str, ref_code: str, decider: str, at_iso: str = "",
                 *, mine: bool) -> str:
    """Final state of a decided card. mine=True -> the clicker's own card
    ("✅ وافقت على الطلب S-xxx/Tn — الساعة HH:MM" + who decided);
    mine=False -> every other approver's card ("تمّت الموافقة من @x")."""
    ok = decision == "approved"
    t = f"{_parse_iso(at_iso) if at_iso else datetime.now(timezone.utc):%H:%M} UTC"
    who = f"@{decider or 'admin'}"
    if lang == "ar":
        if mine:
            head = (f"✅ وافقت على الطلب `{ref_code}` — الساعة {t}" if ok
                    else f"❌ رفضت الطلب `{ref_code}` — الساعة {t}")
            return f"{head}\n👤 القرار من: {who}"
        return (f"✅ تمّت الموافقة من {who} على الطلب `{ref_code}` — الساعة {t}" if ok
                else f"❌ تمّ الرفض من {who} للطلب `{ref_code}` — الساعة {t}")
    if mine:
        head = (f"✅ You approved `{ref_code}` — at {t}" if ok
                else f"❌ You rejected `{ref_code}` — at {t}")
        return f"{head}\n👤 Decided by: {who}"
    return (f"✅ Approved by {who} — `{ref_code}` at {t}" if ok
            else f"❌ Rejected by {who} — `{ref_code}` at {t}")


# ─── Slack I/O ───────────────────────────────────────────────────────


def _load_pending(tenant_id: str, request_id: str) -> Optional[dict]:
    """{session_id, request} for the request id in THIS tenant (any status)."""
    import db
    from v2.approval_gate import ApprovalRequest
    with db.get_cursor() as cur:
        cur.execute(
            """
            SELECT id, approval_request FROM v2_sessions
            WHERE tenant_id = %s AND approval_request IS NOT NULL
              AND approval_request->>'request_id' = %s
            ORDER BY updated_at DESC LIMIT 1
            """,
            (tenant_id, request_id),
        )
        row = cur.fetchone()
    if not row:
        return None
    raw = row.get("approval_request") or {}
    if isinstance(raw, str):
        raw = json.loads(raw)
    return {"session_id": row["id"], "request": ApprovalRequest.from_jsonb(raw)}


def _approver_name(tenant_id: str, user_id: str, request=None) -> str:
    """Display name of a decider: the request's approver snapshot first,
    then the tenant approver list."""
    for a in (getattr(request, "approvers", None) or []):
        if a.get("user_id") == user_id and (a.get("name") or a.get("email")):
            return a.get("name") or a.get("email").split("@")[0]
    try:
        from identity.approvers import list_approvers
        for a in list_approvers(tenant_id):
            if a.user_id == user_id:
                return a.name or (a.email.split("@")[0] if a.email else "admin")
    except Exception:  # noqa: BLE001
        _log.debug("approver_dm.suppressed", exc_info=True)
    return "admin"


# ─── Self-test request kind (sq_selftest) ────────────────────────────
# A synthetic, internal approval request sent in the REAL card format so the
# owner can click once and see the real behaviour. Its decision is recorded
# (Redis NX, 7 days; in-process fallback) and does NOTHING else: no session,
# no resume, no deploy, no requester message. value = "selftest:<rid>:<ref>".


# ─── Click handler ───────────────────────────────────────────────────


async def sweep_approval_reminders(limit: int = 20) -> int:
    """One reminder per pending request after N minutes. Returns #requests reminded."""
    minutes = ad.reminder_minutes()
    if minutes <= 0:
        return 0
    import db
    from identity.approvers import Approver
    from v2.approval_channels import send_to_approver
    from v2.approval_gate import ApprovalRequest
    with db.get_cursor() as cur:
        cur.execute(
            """
            SELECT id FROM v2_sessions
            WHERE state = 'awaiting_approval'
              AND approval_request->>'status' = 'pending'
              AND approval_request->>'reminder_sent_at' IS NULL
              AND paused_at < NOW() - make_interval(mins => %s)
              AND paused_at > NOW() - INTERVAL '7 days'
            ORDER BY paused_at LIMIT %s
            """,
            (minutes, limit),
        )
        ids = [r["id"] for r in cur.fetchall() or []]
    n = 0
    for sid in ids:
        now = datetime.now(timezone.utc).isoformat()
        with db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE v2_sessions
                   SET approval_request = jsonb_set(approval_request, '{reminder_sent_at}', to_jsonb(%s::text))
                 WHERE id = %s AND state = 'awaiting_approval'
                   AND approval_request->>'status' = 'pending'
                   AND approval_request->>'reminder_sent_at' IS NULL
                RETURNING approval_request
                """,
                (now, sid),
            )
            row = cur.fetchone()
        if not row:
            continue  # someone else claimed it, or it was decided meanwhile
        raw = row.get("approval_request") or {}
        if isinstance(raw, str):
            raw = json.loads(raw)
        req = ApprovalRequest.from_jsonb(raw)
        n += 1
        for a in req.approvers or []:
            appr = Approver(user_id=a.get("user_id", ""), role=a.get("role", ""), email=a.get("email", ""),
                            name=a.get("name", ""), phone="", primary_channel=a.get("channel", ""),
                            tenant_id=req.tenant_id)
            try:
                await send_to_approver(appr, "", request=req, reminder=True)
            except Exception as e:  # noqa: BLE001
                _log.warning("approver_dm.reminder_failed", request_id=req.request_id,
                             user_id=appr.user_id, error=str(e)[:200])
        _log.info("approver_dm.reminder_sent", request_id=req.request_id, session_id=sid)
    return n


async def reminder_tick() -> None:
    """Recovery-loop hook: run the reminder sweep; never raises (a failure
    here must not skip the loop's other sweeps)."""
    try:
        await sweep_approval_reminders()
    except Exception as e:  # noqa: BLE001
        _log.warning("approver_dm.reminder_sweep_failed", error=str(e)[:200])
