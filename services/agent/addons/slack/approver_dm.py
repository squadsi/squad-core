"""Slack add-on: Approve / Reject clicks on the approval DM card (moved from v2.approver_dm_actions)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Optional

import httpx

from addons.slack import approver as slack_api
from v2 import approver_delivery as ad
from v2.approver_dm_actions import (  # noqa: F401 - shared core helpers
    _approver_name,
    _load_pending,
    _log,
    _parse_iso,
    decided_text,
)


def is_approver_dm_action(payload: dict) -> bool:
    actions = (payload or {}).get("actions") or []
    return bool(actions) and str((actions[0] or {}).get("action_id") or "").startswith(ad.ACTION_PREFIX)


def slack_time(at_iso: str = "") -> str:
    """HH:MM that Slack renders in the VIEWER's own timezone
    (<!date^epoch^{time}|fallback>); fallback is UTC."""
    dt = _parse_iso(at_iso) if at_iso else datetime.now(timezone.utc)
    return f"<!date^{int(dt.timestamp())}^{{time}}|{dt.astimezone(timezone.utc):%H:%M} UTC>"


def final_blocks(payload: dict, outcome: str) -> list[dict]:
    """The clicked card without its buttons: the original summary section
    (so the approver still sees WHAT was decided) + the outcome."""
    original = [b for b in ((payload.get("message") or {}).get("blocks") or [])
                if isinstance(b, dict) and b.get("type") == "section"][:1]
    return original + [{"type": "divider"},
                       {"type": "section", "text": {"type": "mrkdwn", "text": outcome[:2900]}}]


async def _respond(response_url: str, text: str, *, replace: bool, blocks: Optional[list] = None) -> None:
    """response_url reply. replace=True rewrites the original message;
    replace=False is an ephemeral (only for the unauthorized clicker)."""
    if not response_url:
        return
    body: dict = {"text": text}
    if replace:
        body["replace_original"] = True
        body["blocks"] = blocks or [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]
    else:
        body["response_type"] = "ephemeral"
        body["replace_original"] = False
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            await c.post(response_url, json=body)
    except Exception as e:  # noqa: BLE001
        _log.warning("approver_dm.respond_failed", error=str(e)[:160])


def _card_ref(payload: dict) -> tuple[str, str]:
    """(channel_id, ts) of the clicked card."""
    ch = ((payload.get("container") or {}).get("channel_id")
          or (payload.get("channel") or {}).get("id") or "")
    ts = ((payload.get("message") or {}).get("ts")
          or (payload.get("container") or {}).get("message_ts") or "")
    return ch, ts


async def update_card(bot_token: str, payload: dict, text: str, blocks: list) -> str:
    """Rewrite the clicked card IN PLACE (buttons gone). chat.update on
    channel+ts from the payload; response_url replace_original=true when
    chat.update is unavailable. Never posts a new message. Returns the
    method that worked ('' = both failed)."""
    ch, ts = _card_ref(payload)
    if bot_token and ch and ts:
        try:
            r = await slack_api._slack(bot_token, "chat.update",
                                body={"channel": ch, "ts": ts, "text": text[:3900], "blocks": blocks})
            if r.get("ok"):
                return "chat.update"
            _log.warning("approver_dm.chat_update_failed", error=str(r.get("error"))[:120])
        except Exception as e:  # noqa: BLE001
            _log.warning("approver_dm.chat_update_failed", error=str(e)[:160])
    url = payload.get("response_url") or ""
    if url:
        await _respond(url, text, replace=True, blocks=blocks)
        return "response_url"
    return ""


async def clicker_approver_user_id(tenant_id: str, slack_user_id: str, bot_token: str) -> str:
    """users.id of the clicking Slack user IF they are an approver for the
    tenant, else ''. Candidates: slack_user_map rows for (slack id, tenant),
    then the clicker's Slack profile email (users.info) matched to an
    approver's email."""
    if not (tenant_id and slack_user_id):
        return ""
    from identity.approvers import list_approvers
    approvers = list_approvers(tenant_id)
    by_id = {a.user_id: a for a in approvers if a.user_id}
    by_email = {a.email.lower(): a for a in approvers if a.email}
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT m.squadcode_user_id, LOWER(COALESCE(u.email, '')) AS email
                FROM slack_user_map m LEFT JOIN users u ON u.id = m.squadcode_user_id
                WHERE m.slack_user_id = %s AND m.tenant_id = %s
                """,
                (slack_user_id, tenant_id),
            )
            for r in cur.fetchall() or []:
                uid = (r.get("squadcode_user_id") or "").strip()
                if uid in by_id:
                    return uid
                em = (r.get("email") or "").strip()
                if em and em in by_email:
                    return by_email[em].user_id
    except Exception as e:  # noqa: BLE001
        _log.warning("approver_dm.map_lookup_failed", error=str(e)[:160])
    if bot_token:
        info = await slack_api._slack(bot_token, "users.info", params={"user": slack_user_id})
        user = info.get("user") or {}
        em = ((user.get("profile") or {}).get("email") or "").strip().lower()
        if info.get("ok") and slack_api._usable(user) and em in by_email:
            return by_email[em].user_id
    return ""


def _selftest_parse(value: str) -> tuple[str, str]:
    body = value[len(ad.SELFTEST_VALUE_PREFIX):]
    rid, _, ref = body.partition(":")
    return rid[:40], (ref or "S-TEST/T1")[:40]


def _selftest_claim(rid: str, record: dict) -> tuple[bool, dict]:
    """First decision wins: (won, winning record)."""
    from utils.once import claim_value
    won, existing = claim_value(f"selftest:{rid}", json.dumps(record), ttl_s=7 * 86400)
    if won:
        return True, record
    try:
        return False, (json.loads(existing) if existing else record)
    except ValueError:
        _log.warning("approver_dm.selftest_record_unreadable", rid=rid)
        return False, record


def selftest_card(ref_code: str, rid: str) -> tuple[str, list]:
    """(text, blocks) of the self-test approval card (approver format, Arabic)."""
    from types import SimpleNamespace
    req = SimpleNamespace(
        requested_by_email="Squad (اختبار داخلي)", requested_by_user_id="",
        gate_kind=ad.GATE_KIND_SELFTEST, ref_code=ref_code,
        todo_description="🧪 اختبار — ما في طلب حقيقي. اضغط موافقة أو رفض مرة وحدة وشوف كيف البطاقة بتتحدّث مكانها.",
        scope_hits=[{"category": "selftest", "category_label": "اختبار داخلي (ما رح يصير شي)",
                     "path": "sq_selftest/no-op"}],
        verdict=None,
    )
    text = "🧪 *اختبار — ما في طلب حقيقي*\n\n" + ad.render_approver_text(req, "ar")
    value = f"{ad.SELFTEST_VALUE_PREFIX}{rid}:{ref_code}"
    return text, slack_api.approval_blocks(text, value, "ar", ref_code=ref_code)


async def send_selftest_dm(tenant_id: str, email: str) -> dict:
    """Send ONE self-test approval card to the approver with this email in
    this tenant (must be on the tenant approver list). Slack DM only."""
    import secrets

    from identity.approvers import list_approvers
    appr = next((a for a in list_approvers(tenant_id) if (a.email or "").lower() == email.lower()), None)
    if appr is None:
        raise RuntimeError(f"{email} is not an approver of {tenant_id}")
    rid = secrets.token_hex(6)
    ref = f"S-TEST{rid[:4].upper()}/T1"
    text, blocks = selftest_card(ref, rid)
    d = await slack_api._send_slack(ad.hydrate(appr), tenant_id, text, blocks)
    _log.info("approver_dm.selftest_sent", tenant_id=tenant_id, user_id=appr.user_id,
              request_id=rid, ref_code=ref, dm_channel=d.dm_channel, ts=d.ts)
    return {"rid": rid, "ref": ref, **d.to_dict()}


async def _handle_selftest(tenant_id: str, bot_token: str, payload: dict, decision: str,
                           slack_uid: str, lang: str) -> None:
    rid, ref = _selftest_parse(((payload.get("actions") or [{}])[0].get("value") or ""))
    user_id = await clicker_approver_user_id(tenant_id, slack_uid, bot_token)
    if not user_id:
        await _respond(payload.get("response_url") or "", "⛔ ما عندك صلاحية توافق على تغييرات بهالـ workspace."
                       if lang == "ar" else "⛔ You're not authorized to approve changes in this workspace.",
                       replace=False)
        return
    mine = {"decision": decision, "user_id": user_id, "name": _approver_name(tenant_id, user_id),
            "at": datetime.now(timezone.utc).isoformat()}
    won, rec = _selftest_claim(rid, mine)
    outcome = decided_text(lang, rec["decision"], ref, rec.get("name") or "admin", rec.get("at") or "",
                           mine=rec.get("user_id") == user_id)
    outcome += ("\n🧪 اختبار — ما في طلب حقيقي، ما صار شي فعلياً." if lang == "ar"
                else "\n🧪 Self-test — no real request, nothing actually happened.")
    via = await update_card(bot_token, payload, outcome, final_blocks(payload, outcome))
    _log.info("approver_dm.selftest_click", tenant_id=tenant_id, request_id=rid, ref_code=ref,
              decision=rec["decision"], user_id=user_id, first=won, card_updated_via=via)


async def handle_slack_dm_action(tenant_id: str, bot_token: str, payload: dict) -> bool:
    """Handle an Approve/Reject click from the approver DM. True = handled.

    The clicked card is updated IN PLACE (buttons removed, outcome + time +
    who decided) as soon as the decision is recorded — before the parked
    work resumes. Idempotent: an already-decided request (second click, a
    race, the text command, another approver) just re-renders the card to
    the decided state; nothing new is posted."""
    if not is_approver_dm_action(payload):
        return False
    action = (payload.get("actions") or [{}])[0]
    action_id = action.get("action_id") or ""
    value = (action.get("value") or "").strip()
    response_url = payload.get("response_url") or ""
    slack_uid = (payload.get("user") or {}).get("id") or ""
    _, card_ts = _card_ref(payload)
    lang = ad.text_lang(json.dumps((payload.get("message") or {}).get("blocks") or [], ensure_ascii=False))
    decision = "approved" if action_id == ad.ACTION_APPROVE else "denied"

    if value.startswith(ad.SELFTEST_VALUE_PREFIX):
        await _handle_selftest(tenant_id, bot_token, payload, decision, slack_uid, lang)
        return True

    if value.startswith(ad.TEST_VALUE_PREFIX):
        # Legacy test card: replace in place, no ephemeral, no decision.
        txt = ("🧪 زر تجريبي — ما صار أي شي (لا موافقة ولا رفض)." if lang == "ar"
               else "🧪 Squad test button — nothing was approved or rejected.")
        via = await update_card(bot_token, payload, txt, final_blocks(payload, txt))
        _log.info("approver_dm.test_click", tenant_id=tenant_id, action_id=action_id, card_updated_via=via)
        return True

    user_id = await clicker_approver_user_id(tenant_id, slack_uid, bot_token)
    if not user_id:
        _log.warning("approver_dm.unauthorized_click", tenant_id=tenant_id, slack_user_id=slack_uid,
                     request_id=value[:40])
        await _respond(response_url, "⛔ You're not authorized to approve changes in this workspace."
                       if lang != "ar" else "⛔ ما عندك صلاحية توافق على تغييرات بهالـ workspace.",
                       replace=False)
        return True

    pending = _load_pending(tenant_id, value)
    if pending is None:
        txt = "❓ This approval request no longer exists." if lang != "ar" else "❓ طلب الموافقة هاد ما عاد موجود."
        await update_card(bot_token, payload, txt, final_blocks(payload, txt))
        return True
    req = pending["request"]

    async def _render_decided(r) -> str:
        who = _approver_name(tenant_id, r.decided_by_user_id or "", r)
        out = decided_text(lang, r.status, r.ref_code, who, r.decided_at or "",
                           mine=(r.decided_by_user_id == user_id))
        return await update_card(bot_token, payload, out, final_blocks(payload, out))

    if req.status != "pending":
        via = await _render_decided(req)
        _log.info("approver_dm.already_decided", tenant_id=tenant_id, request_id=req.request_id,
                  status=req.status, user_id=user_id, card_updated_via=via)
        return True

    from shared import wa_send
    from v2.approval_reply_handler import apply_decision
    recorded: dict = {}

    async def _on_recorded(updated) -> None:
        recorded["req"] = updated
        recorded["via"] = await _render_decided(updated)

    reason = "rejected via Slack DM button" if decision == "denied" else ""
    await apply_decision(
        pending=pending, ref_code=req.ref_code, decision=decision, user_id=user_id,
        tenant_id=tenant_id, reason=reason, channel="slack_dm", wa_send_func=wa_send,
        skip_card_ts=card_ts, on_recorded=_on_recorded,
    )
    if "req" not in recorded:
        # Lost a race (another click / approver / text command decided first):
        # show the decided state, post nothing new.
        again = _load_pending(tenant_id, value)
        via = ""
        if again is not None and again["request"].status != "pending":
            via = await _render_decided(again["request"])
        _log.info("approver_dm.race_lost", tenant_id=tenant_id, request_id=req.request_id,
                  user_id=user_id, card_updated_via=via)
        return True
    _log.info("approver_dm.decided", tenant_id=tenant_id, request_id=req.request_id,
              decision=decision, user_id=user_id, card_updated_via=recorded.get("via"))
    return True
