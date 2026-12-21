"""channels/ — how squad-core talks to people.

The engine never calls a chat platform directly. It hands an
:class:`OutboundMessage` (plain text plus optional typed card) to
:func:`deliver`, and every enabled :class:`ChannelAdapter` decides whether it
owns the recipient/channel.

Built-in adapters (always available, no external service):

* ``web``  - keeps messages in an outbox that the admin UI / API reads
            (``GET /api/channels/outbox``). Default for every message.
* ``log``  - writes each message to the structured log / stdout (CLI use).
* ``webhook`` - optional: POSTs JSON to SQ_CHANNEL_WEBHOOK_URL so you can
            bridge to any chat tool yourself.

Third-party adapters (Slack, WhatsApp, Telegram, e-mail, ...) are plugins:
expose a ChannelAdapter subclass under the Python entry-point group
``squad_core.channels`` and enable it with SQ_CHANNELS=web,log,<name>.
"""
from channels.base import ChannelAdapter, MarkupDialect, OutboundMessage, Reaction
from channels.registry import (
    DEFAULT_CHANNEL,
    adapter_for,
    attr,
    capability,
    deliver,
    deliver_sync,
    enabled_adapters,
    is_shared_chat,
    label,
    legacy_post,
    react,
    register,
    send_text,
    session_key,
    typing,
)

__all__ = [
    "DEFAULT_CHANNEL", "ChannelAdapter", "MarkupDialect", "OutboundMessage", "Reaction",
    "adapter_for", "attr", "capability", "is_shared_chat", "label", "session_key", "deliver", "deliver_sync", "enabled_adapters", "legacy_post", "react", "register", "send_text", "typing",
]
