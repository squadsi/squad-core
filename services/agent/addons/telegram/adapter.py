"""addons/telegram/adapter.py — Telegram as a squad-core ChannelAdapter (profile).

squad-core ships no Telegram transport. A Telegram package subclasses this
adapter, implements send()/react() against the Bot API and registers it under
the `squad_core.channels` entry point. Telegram has no threads, but a reply
quotes the message it answers (follow-ups find their request that way).
"""
from __future__ import annotations

from addons import chat_profiles
from channels.base import ChannelAdapter, OutboundMessage
from observability.logging import get_logger

log = get_logger("addons.telegram")


class TelegramAdapter(ChannelAdapter):
    name = "telegram"
    person_chat = True
    reply_quotes = True
    single_card_digits = True
    display_name = chat_profiles.TELEGRAM["display_name"]
    markup = chat_profiles.TELEGRAM["markup"]
    max_message_chars = chat_profiles.TELEGRAM["max_message_chars"]
    status_reactions = chat_profiles.TELEGRAM["status_reactions"]
    step_reactions = chat_profiles.TELEGRAM["step_reactions"]
    stage_reactions = chat_profiles.TELEGRAM["stage_reactions"]

    async def send(self, msg: OutboundMessage) -> str | None:
        log.debug("telegram.no_transport", hint="install a Telegram package that implements send()")
        return None
