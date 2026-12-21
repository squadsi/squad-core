"""commands/adapters/message.py — channel-agnostic message ⇄ commands bridge (web, CLI, any channel plugin).

One public function: `maybe_handle_command(text, phone, tenant_id,
channel, chat_id) → str | None`. Call it BEFORE the existing
orchestrator dispatch. If it returns a string, send it as the reply
and don't route the message anywhere else.

Tenant resolution
-----------------
The caller passes `tenant_id` because main.py already resolves it
once per message (and we don't want to do it twice). If the caller
doesn't have it (early in the flow), we fall through — the dispatcher
+ AuthService combo will refuse via the `tenant_member` scope check.
"""
from __future__ import annotations

import logging
from typing import Optional

from ..context import CommandContext
from ..dispatcher import dispatch

_log = logging.getLogger("squadcode.commands.adapters.message")


async def maybe_handle_command(
    *,
    text: str,
    phone: str,
    tenant_id: str = "",
    chat_id: str = "",
    channel: str = "web",
    message_id: str = "",
    route_plain: bool = False,
) -> Optional[str]:
    """Dispatch `text` if it's a slash command. Returns:

      * the reply text (str) if we handled the command
      * None if `text` isn't a slash command or the dispatcher
        couldn't run (auth missing, services not installed)

    Never raises. Failures land as customer-visible error replies
    rather than blowing up the caller.
    """
    if text and phone and tenant_id and route_plain:
        # ask-build-handoff (2026-11-24, ASK-CP8VYY): a copied «_`/build ASK-X`_» is the
        # command it wraps, and a plain «كمّل» / «نفّذ» / "build it" right after the person's
        # saved answer continues THAT answer into /build — never a new request + clarifier.
        try:
            from v2 import ask_build_handoff as _abh  # noqa: PLC0415
            _rw = _abh.rewrite_inbound(text=text, phone=phone, tenant_id=tenant_id)
            if _rw:
                text = _rw
        except Exception as e:  # noqa: BLE001 — the unchanged flow always works
            _log.warning("message.adapter.ask_handoff_failed: %s", str(e)[:200])
    if not text or not text.lstrip().startswith("/"):
        if route_plain and text and phone and tenant_id:
            # CHAT-UX P3: plain language → the intent router (chat/router.py;
            # shadow = log only, on = internal tenant).
            # None = not taken → the caller's spec flow, unchanged. Never raises.
            from chat.router import maybe_route  # noqa: PLC0415
            return await maybe_route(phone=phone, text=text, channel=channel or "web",
                                     chat_id=chat_id or phone, tenant_id=tenant_id)
        return None
    if not phone:
        return None

    ctx = CommandContext(
        tenant_id=tenant_id or "",
        user_id="",                 # AuthService will fill this in
        # This adapter serves the whole MESSAGE path, not just WhatsApp —
        # Slack/Telegram messages route through here too. It used to
        # hardcode "whatsapp", so an /ask typed in a Slack channel ACKed on
        # Slack but delivered its ANSWER to the asker's WhatsApp
        # (2026-07-19 incident). Propagate the real source channel.
        channel=channel or "web",
        channel_user_id=phone,
        channel_chat_id=chat_id or phone,
        message_id=message_id,
        locale="en",
        # The /message pipeline verified this tenant BEFORE calling us
        # (2026-07-20 incident: channel="slack" with no slack_team_id in
        # meta made AuthService.resolve deny an already-verified user —
        # "you don't have access to this workspace" after the ack).
        # Hand the verified tenant to auth so it doesn't re-derive it
        # from Slack metadata this path never had.
        meta={"verified_tenant_id": tenant_id or ""},
    )
    try:
        result = await dispatch(text, ctx)
    except Exception as e:  # noqa: BLE001
        _log.exception("message.adapter.crashed", error=str(e)[:200])
        return "❌ command system error — please try again"

    if result is None:
        return None
    payload = result.payload or {}
    if payload.get("ui"):
        # CHAT-UX P3: a card (menu / projects / pick) — Slack DM: Block Kit
        # posted here (""); WhatsApp / Telegram: numbered text.
        try:
            from chat import ui  # noqa: PLC0415
            card = payload["ui"]
            return await ui.present(ui.Origin.of(card.get("origin") or {}), card,
                                    prefix=payload.get("lead") or "")
        except Exception as e:  # noqa: BLE001 — the text fallback always works
            _log.warning("message.adapter.card_failed: %s", str(e)[:200])
            return result.text or "✅"
    if payload.get("presented") and not result.text:
        return ""  # the handler already showed its card
    return result.text or "✅"
