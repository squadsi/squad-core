"""commands/result.py — what every handler returns.

Handlers don't talk to channels directly. They return a CommandResult
and the channel adapter is responsible for translating it into the
right wire format (WhatsApp text, Slack blocks, Discord embed, …).

Status field semantics
----------------------
  ok        : succeeded, `text` is the customer reply
  not_found : ref didn't resolve; reply with text but don't log alarm
  denied    : auth / scope rejection; vague reply, log for ops
  error     : anything else; reply with the safe text we crafted

Channels SHOULD always send `text` to the user. The status field is
for adapters that want to vary delivery (e.g. ephemeral on Slack,
silent reaction on Discord, etc.) — text is the lowest-common-denominator
that always works.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Status = Literal["ok", "not_found", "denied", "error"]


@dataclass
class CommandResult:
    text: str = ""
    status: Status = "ok"
    # Optional structured payload for richer channels (Slack blocks,
    # Discord embeds). Adapters that don't understand it ignore it.
    payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def ok(cls, text: str = "", payload: dict | None = None) -> "CommandResult":
        return cls(text=text, status="ok", payload=payload or {})

    @classmethod
    def not_found(cls, text: str) -> "CommandResult":
        return cls(text=text, status="not_found")

    @classmethod
    def denied(cls, text: str = "you don't have permission") -> "CommandResult":
        return cls(text=text, status="denied")

    @classmethod
    def error(cls, text: str) -> "CommandResult":
        return cls(text=text, status="error")
