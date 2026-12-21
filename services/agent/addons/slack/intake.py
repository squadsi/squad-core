"""addons/slack/intake.py — the Slack side of deny-by-default intake.

A Slack workspace member who is NOT a member of the tenant gets ONE polite
refusal (per 24 h, in their language) and the tenant owner gets ONE notice.
The shared texts and the membership rule are core's (security/intake_gate.py).
"""
from __future__ import annotations

from typing import Optional

from observability.logging import get_logger
from security.intake_gate import _claim, owner_notice_lang, owner_notice_text, refusal_text

log = get_logger(__name__)


def _owner(tenant_id: str, team_id: str) -> tuple[Optional[dict], str]:
    import db  # noqa: PLC0415
    with db.get_cursor() as cur:
        cur.execute("SELECT id, name, email, lang FROM users WHERE tenant_id = %s AND role = 'owner' "
                    "ORDER BY created_at ASC LIMIT 1", (tenant_id,))
        row = cur.fetchone()
        owner = dict(row) if row else None
        sid = ""
        if owner:
            cur.execute("SELECT slack_user_id FROM slack_user_map WHERE squadcode_user_id = %s "
                        "AND tenant_id = %s ORDER BY (slack_team_id = %s) DESC, created_at ASC LIMIT 1",
                        (owner["id"], tenant_id, team_id))
            r = cur.fetchone()
            sid = (dict(r).get("slack_user_id") if r else "") or ""
    return owner, sid


def _post(bot_token: str, channel: str, text: str) -> bool:
    try:
        import httpx  # noqa: PLC0415
        r = httpx.post("https://slack.com/api/chat.postMessage", timeout=10,
                       headers={"Authorization": f"Bearer {bot_token}"},
                       json={"channel": channel, "text": text})
        return bool((r.json() or {}).get("ok"))
    except Exception as e:  # noqa: BLE001
        log.warning("intake_gate.post_failed", error=str(e)[:160])
        return False


def _audit(tenant_id: str, actor: str, name: str, details: dict) -> None:
    try:
        import json  # noqa: PLC0415

        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute("INSERT INTO audit_log (project_id, actor, actor_name, action, target, details, "
                        "channel, status) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        ("", actor, (name or "")[:120], "intake.unknown_sender_refused", tenant_id,
                         json.dumps(details)[:2000], "slack", "denied"))
    except Exception as e:  # noqa: BLE001
        log.debug("intake_gate.audit_failed", error=str(e)[:160])


def refuse_unknown_slack(*, tenant_id: str, team_id: str, slack_user_id: str, bot_token: str,
                         name: str = "", email: str = "", text: str = "", channel_id: str = "") -> dict:
    """One refusal to the sender + one owner notice per (tenant, sender) per 24 h. Never raises."""
    out = {"refused": False, "owner_notified": False, "throttled": False}
    try:
        log.warning("intake_gate.unknown_sender_denied", tenant=tenant_id, team=team_id,
                    slack_user=slack_user_id)
        if not (bot_token and slack_user_id and tenant_id):
            return out
        if not _claim(f"intake_refuse:{tenant_id}:{slack_user_id}"):
            out["throttled"] = True
            return out
        owner, owner_sid = (None, "")
        try:
            owner, owner_sid = _owner(tenant_id, team_id)
        except Exception as e:  # noqa: BLE001
            log.debug("intake_gate.owner_lookup_failed", error=str(e)[:160])
        nm = (name or "").strip()
        out["refused"] = _post(bot_token, slack_user_id, refusal_text(text, nm if nm != slack_user_id else ""))
        if owner_sid and owner_sid != slack_user_id:
            who = f"{nm} (<@{slack_user_id}>)" if nm and nm != slack_user_id else f"<@{slack_user_id}>"
            out["owner_notified"] = _post(bot_token, owner_sid, owner_notice_text(
                owner_notice_lang(tenant_id, owner), who=who, channel_id=channel_id, email=email))
        _audit(tenant_id, slack_user_id, nm, {"team": team_id, "email": email, "channel": channel_id,
                                              **out})
    except Exception as e:  # noqa: BLE001
        log.warning("intake_gate.refuse_failed", error=str(e)[:200])
    return out
