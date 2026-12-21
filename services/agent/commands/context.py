"""commands/context.py — what every handler receives.

CommandContext bundles everything a handler needs to act + identify
the caller without each handler having to know how the channel works.

Constructed by the per-channel adapter from inbound message metadata.
Handlers treat it as read-only; mutations belong on the services
layer (services.py).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Optional

Channel = str   # a ChannelAdapter name ("web", "cli", an add-on's name, "test")


@dataclass(frozen=True)
class CommandContext:
    # Tenant + caller identity
    tenant_id: str
    user_id: str = ""        # internal user id (resolved by AuthService)
    channel: Channel = "test"

    # Channel-native identifiers — the adapter fills these in. Handlers
    # rarely look at them directly; they're here for audit metadata.
    channel_user_id: str = ""    # phone for WA, Slack user_id, etc.
    channel_chat_id: str = ""    # group/dm id where the reply should go
    message_id: str = ""         # source message id, for idempotency

    # Optional extra: locale hint for localized replies
    locale: str = "en"

    # Free-form per-channel hints (signature verification metadata,
    # raw payload, etc.). Handlers should NOT read this — it's an
    # escape hatch for adapters and audit.
    meta: dict = field(default_factory=dict)

    @property
    def actor_label(self) -> str:
        """Compact label for `session_events.actor_id`. Stable across
        a single user's interactions on a channel."""
        cu = self.channel_user_id or self.user_id or "anon"
        return f"{self.channel}:{cu[:24]}"
