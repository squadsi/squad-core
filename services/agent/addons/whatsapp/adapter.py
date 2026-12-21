"""addons/whatsapp/adapter.py — WhatsApp as a squad-core ChannelAdapter (profile).

squad-core ships no WhatsApp transport. A WhatsApp package subclasses this
adapter, implements send()/react() against its bridge and registers it under
the `squad_core.channels` entry point; the capabilities below tell core how a
WhatsApp conversation behaves (no threads, phone-addressed, numbered cards).
"""
from __future__ import annotations

from addons import chat_profiles
from channels.base import ChannelAdapter, OutboundMessage
from observability.logging import get_logger

log = get_logger("addons.whatsapp")


class WhatsAppAdapter(ChannelAdapter):
    name = "whatsapp"
    person_chat = True
    phone_addressed = True        # recipients are phone numbers of known users
    project_prefix = True         # no threads: project name on top of project messages
    single_card_digits = True     # numbered text cards: a bare digit answers the only open card
    display_name = chat_profiles.WHATSAPP["display_name"]
    markup = chat_profiles.WHATSAPP["markup"]
    max_message_chars = chat_profiles.WHATSAPP["max_message_chars"]
    status_reactions = chat_profiles.WHATSAPP["status_reactions"]
    step_reactions = chat_profiles.WHATSAPP["step_reactions"]
    stage_reactions = chat_profiles.WHATSAPP["stage_reactions"]

    async def send(self, msg: OutboundMessage) -> str | None:
        log.debug("whatsapp.no_transport", hint="install a WhatsApp package that implements send()")
        return None
