"""Slack add-on: Web API calls, workspace tokens, user mapping and the approval DM (moved from v2.approver_delivery)."""
from __future__ import annotations

import time
from typing import Any, Optional

import httpx

from identity.approvers import Approver
from v2.approver_delivery import (  # noqa: F401 - shared core helpers
    ACTION_APPROVE,
    ACTION_REJECT,
    Delivery,
    _log,
)

_SLACK_API = "https://slack.com/api/"


_RESOLVE_TTL_S = 600


_resolve_cache: dict[tuple[str, str], tuple[float, str, str]] = {}


def approval_blocks(text: str, request_id: str, lang: str, *, ref_code: str = "") -> list[dict]:
    """Section + Approve/Reject buttons. value = request_id (looked up again on
    click; the click is authorized against the approver list, never trusted)."""
    yes, no = ("✅ موافقة", "⛔ رفض") if lang == "ar" else ("✅ Approve", "⛔ Reject")
    blocks: list[dict] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}},
        {"type": "actions", "block_id": f"sq_apprdm:{request_id}"[:255], "elements": [
            {"type": "button", "style": "primary", "action_id": ACTION_APPROVE,
             "text": {"type": "plain_text", "text": yes}, "value": request_id},
            {"type": "button", "style": "danger", "action_id": ACTION_REJECT,
             "text": {"type": "plain_text", "text": no}, "value": request_id},
        ]},
    ]
    if ref_code:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f"ref `{ref_code}`"}]})
    return blocks


async def _slack(token: str, method: str, *, params: Optional[dict] = None,
                 body: Optional[dict] = None) -> dict:
    """One Slack Web API call. chat.postMessage inside a Projects scope goes
    into the project's thread (initiatives/threads.py, 2026-10-30)."""
    if method != "chat.postMessage" or body is None:
        return await _slack_raw(token, method, params=params, body=body)
    from addons.slack import threads  # noqa: PLC0415
    sent, posted = await threads.slack_prepare(token, body)
    r = await _slack_raw(token, method, params=params, body=sent)
    if await threads.slack_after(posted, r):   # the root was deleted → once more, new root
        sent, posted = await threads.slack_prepare(token, body)
        r = await _slack_raw(token, method, params=params, body=sent)
        await threads.slack_after(posted, r)
    from v2.request_anchor import log_chat_post  # noqa: PLC0415 — ts / thread_ts / channel of every post
    log_chat_post("approver_delivery", channel=(sent or {}).get("channel"),
                   thread_ts=(sent or {}).get("thread_ts"), resp=r)
    return r


async def _slack_raw(token: str, method: str, *, params: Optional[dict] = None,
                     body: Optional[dict] = None) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    if body is not None:   # no bidi / zero-width mark inside or glued to a URL
        from chat import links  # noqa: PLC0415
        body = links.payload(body)
        if method in ("chat.postMessage", "chat.update", "chat.postEphemeral"):
            from v2 import owner_no_chores as _nc  # noqa: PLC0415 — cards / blocks too
            body = _nc.payload(body)
    async with httpx.AsyncClient(timeout=10) as c:
        if body is not None:
            r = await c.post(_SLACK_API + method, headers=headers, json=body)
        else:
            r = await c.get(_SLACK_API + method, headers=headers, params=params or {})
    try:
        return r.json()
    except Exception:
        _log.debug("approver_delivery.suppressed", exc_info=True)
        return {"ok": False, "error": f"http_{r.status_code}"}


async def tenant_slack_token(tenant_id: str) -> str:
    if not tenant_id:
        return ""
    try:
        from api.slack_oauth import ensure_fresh_slack_token
        tok = (await ensure_fresh_slack_token(tenant_id)) or ""
        if tok:
            return tok
    except Exception as e:  # noqa: BLE001
        _log.warning("approver_delivery.token_failed", tenant_id=tenant_id, error=str(e)[:160])
    try:
        import db
        t = db.get_tenant(tenant_id) or {}
        return (t.get("slack_bot_token") or "").strip()
    except Exception:
        _log.debug("approver_delivery.suppressed", exc_info=True)
        return ""


def _mapped_slack_ids(tenant_id: str, approver: Approver) -> list[str]:
    """slack_user_map rows in THIS tenant for the approver (same user id, or a
    user row with the same email). Newest first. Read-only."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT m.slack_user_id
                FROM slack_user_map m
                LEFT JOIN users u ON u.id = m.squadcode_user_id
                WHERE m.tenant_id = %s
                  AND (m.squadcode_user_id = %s
                       OR (%s <> '' AND LOWER(COALESCE(u.email, '')) = LOWER(%s)))
                ORDER BY m.created_at DESC NULLS LAST
                """,
                (tenant_id, approver.user_id, approver.email or "", approver.email or ""),
            )
            rows = cur.fetchall() or []
    except Exception as e:  # noqa: BLE001
        _log.warning("approver_delivery.map_lookup_failed", tenant_id=tenant_id, error=str(e)[:160])
        return []
    out: list[str] = []
    for r in rows:
        sid = (r.get("slack_user_id") or "").strip()
        if sid and sid not in out:
            out.append(sid)
    return out


def _usable(user: dict) -> bool:
    return bool(user) and not user.get("deleted") and not user.get("is_bot")


async def resolve_slack_user_id(tenant_id: str, approver: Approver, token: str) -> tuple[str, str]:
    """(slack_user_id, how) in the tenant's workspace, or ("", why-not).
    Deleted accounts (e.g. a stale mapping) are skipped."""
    key = (tenant_id, approver.user_id)
    hit = _resolve_cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1], hit[2]
    why: list[str] = []
    found, how = "", ""
    for sid in _mapped_slack_ids(tenant_id, approver):
        info = await _slack(token, "users.info", params={"user": sid})
        if info.get("ok"):
            if _usable(info.get("user") or {}):
                found, how = sid, "mapping"
                break
            why.append(f"{sid}:deleted")
            continue
        err = info.get("error") or "error"
        if err in ("user_not_found", "user_not_visible", "account_inactive"):
            why.append(f"{sid}:{err}")
            continue
        # users.info unavailable (scope / rate limit): trust the mapping.
        found, how = sid, f"mapping(unverified:{err})"
        break
    if not found and approver.email:
        r = await _slack(token, "users.lookupByEmail", params={"email": approver.email})
        if r.get("ok") and _usable(r.get("user") or {}):
            found, how = r["user"]["id"], "email_lookup"
        else:
            why.append(f"lookupByEmail:{r.get('error') or 'deleted'}")
    if not found:
        how = ",".join(why) or "no_mapping_no_email"
    _resolve_cache[key] = (time.monotonic() + _RESOLVE_TTL_S, found, how)
    return found, how


async def _send_slack(approver: Approver, tenant_id: str, text: str,
                      blocks: Optional[list]) -> Delivery:
    token = await tenant_slack_token(tenant_id)
    if not token:
        raise RuntimeError("tenant has no Slack connection")
    sid, how = await resolve_slack_user_id(tenant_id, approver, token)
    if not sid:
        raise RuntimeError(f"no Slack account in workspace ({how})")
    op = await _slack(token, "conversations.open", body={"users": sid})
    if not op.get("ok"):
        _resolve_cache.pop((tenant_id, approver.user_id), None)
        raise RuntimeError(f"conversations.open {op.get('error')}")
    dm = (op.get("channel") or {}).get("id") or ""
    body: dict = {"channel": dm, "text": text[:3900], "unfurl_links": False}
    if blocks:
        body["blocks"] = blocks
    pm = await _slack(token, "chat.postMessage", body=body)
    if not pm.get("ok"):
        raise RuntimeError(f"chat.postMessage {pm.get('error')}")
    return Delivery(user_id=approver.user_id, name=approver.name, channel="slack",
                    target=sid, dm_channel=dm, ts=pm.get("ts") or "")


def tenant_has_slack(tenant_id: str) -> bool:
    if not tenant_id:
        return False
    try:
        import db
        t = db.get_tenant(tenant_id) or {}
        return bool((t.get("slack_bot_token") or "").strip())
    except Exception:
        _log.debug("approver_delivery.suppressed", exc_info=True)
        return False
