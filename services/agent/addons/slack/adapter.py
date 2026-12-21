"""addons/slack/adapter.py — Slack as a squad-core ChannelAdapter.

Renders typed cards as Block Kit (addons/slack/render.py) and talks to the
Slack Web API with the tenant's bot token (addons/slack/approver.py). The
inbound side (Events API / Socket Mode / OAuth install) is not shipped with
squad-core; a Slack package registers this adapter under the
`squad_core.channels` entry point and posts inbound messages to the core
ingress (channels.inbound).

Enable: SQ_CHANNELS=web,log,slack (+ the package that provides inbound).
"""
from __future__ import annotations

from typing import Any

from addons import chat_profiles
from addons.slack import approver as api
from addons.slack import render
from channels.base import ChannelAdapter, OutboundMessage, Reaction
from observability.logging import get_logger

log = get_logger("addons.slack")


def _problems(r: dict) -> list:
    """Slack's own reasons for invalid_blocks (json pointers + rule text)."""
    msgs = ((r or {}).get("response_metadata") or {}).get("messages") or []
    return [str(m)[:200] for m in msgs[:5]]


class SlackAdapter(ChannelAdapter):
    name = "slack"
    session_by_user_id = True      # Slack sessions are keyed by the Squad user id
    multi_select = True            # the repo picker's multi-select list
    threads = True                 # one thread per request (root = the person's message)
    person_chat = True
    replies_via_send = True        # /message replies are forwarded through shared.wa_send
    display_name = chat_profiles.SLACK["display_name"]
    markup = chat_profiles.SLACK["markup"]
    max_message_chars = chat_profiles.SLACK["max_message_chars"]
    status_reactions = chat_profiles.SLACK["status_reactions"]
    step_reactions = chat_profiles.SLACK["step_reactions"]
    stage_reactions = chat_profiles.SLACK["stage_reactions"]

    async def person_handles(self, tenant_id: str, person: Any) -> list[str]:
        return list(api._mapped_slack_ids(tenant_id, person) or [])

    def format_links(self, text: str) -> str:
        from chat import links  # noqa: PLC0415
        return links.angle_bare(text)

    def is_shared_chat(self, chat_id: str) -> bool:
        """Slack IM ids start with 'D' — anything else is a channel/group."""
        return not (chat_id or "").startswith("D")

    async def send(self, msg: OutboundMessage) -> str | None:
        token = await api.tenant_slack_token(msg.tenant_id or "")
        if not token:
            return None
        body: dict = {"channel": msg.chat_id or msg.to, "text": (msg.text or "")[:3900], "unfurl_links": False}
        if msg.reply_to:
            body["thread_ts"] = msg.reply_to
        r = await api._slack(token, "chat.postMessage", body=body)
        return (r or {}).get("ts") if (r or {}).get("ok") else None

    async def react(self, reaction: Reaction) -> bool:
        return False   # needs the tenant token: reactions go through the Slack package

    async def present_card(self, *, origin: dict, card: Any, action_id: str, prefix: str = "",
                           thread_ts: str = "", select: dict | None = None) -> dict | None:
        """Post the card as Block Kit. invalid_blocks with a multi-select -> once
        more without it — a card must never silently degrade to text."""
        token = await api.tenant_slack_token(origin.get("tenant_id") or "")
        chat = origin.get("chat_id") or ""
        if not token or not chat:
            return None
        if prefix:
            await api._slack(token, "chat.postMessage", body={"channel": chat, "text": prefix[:3900],
                                                               "unfurl_links": False})
        attempts = [render.blocks(card, action_id, select=select)]
        if select:
            attempts.append(render.blocks(card, action_id))
        for n, blocks in enumerate(attempts, start=1):
            body = {"channel": chat, "text": (card.text or "")[:3000], "blocks": blocks, "unfurl_links": False}
            if thread_ts:
                body["thread_ts"] = thread_ts
            r = await api._slack(token, "chat.postMessage", body=body)
            if r.get("ok"):
                ch = r.get("channel")
                return {"channel": "slack", "chat_id": ch if isinstance(ch, str) and ch else chat,
                        "ts": r.get("ts") or ""}
            log.warning("slack_card_post_failed", error=r.get("error"), attempt=n, problems=_problems(r))
            if r.get("error") != "invalid_blocks":
                break
        return None

    async def update_card(self, *, tenant_id: str, delivery: dict, text: str, card: Any = None,
                          action_id: str = "", closed_line: str = "", status: str = "") -> bool:
        if not delivery.get("chat_id") or not delivery.get("ts"):
            return False
        token = await api.tenant_slack_token(tenant_id)
        if not token:
            return False
        if closed_line:
            msg, blocks = f"{text[:200]}\n{closed_line}", render.closed_blocks(text, closed_line)
        elif card is not None:
            msg, blocks = text[:300], render.open_blocks(text, action_id, card.options(), status=status,
                                                          footer=getattr(card, "footer", "") or "")
        else:
            msg, blocks = text[:3900], None
        body: dict = {"channel": delivery["chat_id"], "ts": delivery["ts"], "text": msg[:3000]}
        if blocks is not None:
            body["blocks"] = blocks
        r = await api._slack(token, "chat.update", body=body)
        if not r.get("ok") and r.get("error") == "invalid_blocks":
            body.pop("blocks", None)      # never leave the card stale over a block issue
            r = await api._slack(token, "chat.update", body=body)
        if not r.get("ok"):
            log.warning("slack_card_update_failed", error=r.get("error"))
        return bool(r.get("ok"))

    async def send_to_person(self, *, tenant_id: str, person: dict, text: str, card: Any = None,
                             action_id: str = "") -> dict | None:
        if not api.tenant_has_slack(tenant_id):
            return None
        from identity.approvers import Approver  # noqa: PLC0415
        a = Approver(user_id=person.get("user_id") or "", role="", email=person.get("email") or "",
                     name=person.get("name") or "", phone=person.get("phone") or "", primary_channel="slack",
                     tenant_id=tenant_id)
        blocks = render.blocks(card, action_id) if card is not None and action_id else None
        d = await api._send_slack(a, tenant_id, (card.text if card is not None else text) if blocks else text,
                                  blocks)
        return {"chat_id": d.dm_channel, "ts": d.ts, "target": d.target}
