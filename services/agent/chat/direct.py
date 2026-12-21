"""chat/direct.py — one plain message or one personal card to ONE person, on
the channel they used last (an installed chat add-on, else the web outbox).

For notices that are not Projects gate cards (initiatives/notify.py needs
Projects to be live for the person): a killed session, a deploy that
interrupted someone's run, an admin asked to add a member. Never raises.
"""
from __future__ import annotations

from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)


def lang_of(user: dict, hint: str = "") -> str:
    lang = (user.get("lang") or "").strip().lower() or (hint or "en")
    return "ar" if lang.startswith("ar") else "en"


def _approver(user: dict, tenant_id: str):
    from identity.approvers import Approver  # noqa: PLC0415
    return Approver(user_id=user["id"], role=user.get("role") or "",
                    email=(user.get("email") or "").strip(), name=user.get("name") or "",
                    phone=(user.get("phone") or "").strip(), primary_channel="",
                    tenant_id=tenant_id)




async def send_text(tenant_id: str, user: Optional[dict], en: str, ar: str, *,
                    lang: str = "", kind: str = "notice") -> dict:
    """{sent, channel, error}."""
    out = {"sent": False, "channel": "", "error": ""}
    if not user or not user.get("id"):
        out["error"] = "no_recipient"
        return out
    text = ar if lang_of(user, lang) == "ar" else en
    try:
        from chat import actions  # noqa: PLC0415
        from v2 import approver_delivery  # noqa: PLC0415
        prefer = actions.last_channel(tenant_id, user["id"])
        d = await approver_delivery.deliver(_approver(user, tenant_id), text=text, prefer=prefer)
        out.update(sent=True, channel=d.channel)
        log.info("direct_sent", tenant_id=tenant_id, kind=kind, user_id=user["id"],
                 channel=d.channel)
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)[:300]
        log.warning("direct_send_failed", tenant_id=tenant_id, kind=kind, user_id=user["id"],
                    error=str(e)[:300])
    return out


async def send_card(tenant_id: str, user: dict, *, kind: str, body: str, buttons: list,
                    data: dict, lang: str) -> dict:
    """A personal card (ui_actions row, actor = this user, no decision): a chat
    add-on's buttons, else the web outbox with the typed alternative.
    {sent, channel, action_id, error}."""
    from dataclasses import asdict  # noqa: PLC0415

    from chat import actions, cards, repo  # noqa: PLC0415
    from chat.cards import Card  # noqa: PLC0415
    out = {"sent": False, "channel": "", "action_id": "", "error": ""}
    try:
        card = Card(kind=kind, text=body, actions=list(buttons), lang=lang)
        aid = repo.create_action(
            tenant_id=tenant_id, actor_user_id=user["id"], kind=kind, initiative_id="",
            decision_id=None, options=[asdict(b) for b in buttons],
            subject={"body": body[:6000], "lang": lang, "ui": data or {}})
        out["action_id"] = aid
        labels = " · ".join(b.label for b in buttons)
        fallback = body + ("\n\n" + cards.t(f"Options: {labels}", f"الخيارات: {labels}", lang)
                           if labels else "")
        d = await actions.send_card_to_person(tenant_id, user, _approver(user, tenant_id), card, aid, fallback)
        out.update(sent=True, channel=d.channel)
        log.info("direct_card_sent", tenant_id=tenant_id, kind=kind, user_id=user["id"],
                 channel=d.channel, action_id=aid)
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)[:300]
        log.warning("direct_card_failed", tenant_id=tenant_id, kind=kind,
                    user_id=(user or {}).get("id"), error=str(e)[:300])
    return out
