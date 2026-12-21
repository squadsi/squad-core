"""channels.base — the adapter contract."""
from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class OutboundMessage:
    """One message from the engine to a person.

    ``to`` is the recipient reference the engine knows (user id, e-mail,
    phone, chat id ...). ``channel`` is the channel the conversation
    started on (``web`` when unknown). ``card`` is an optional typed card
    (see chat/cards.py) serialised to a dict, so adapters can render buttons.
    """

    to: str
    text: str
    channel: str = "web"
    chat_id: str | None = None
    reply_to: str | None = None
    card: dict[str, Any] | None = None
    tenant_id: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=lambda: "msg_" + uuid.uuid4().hex[:16])
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MarkupDialect:
    """How a chat renders generic Markdown (**bold**, [t](u), # heading, ~~x~~, - item).

    Core converts templates / LLM text with these knobs; an adapter only
    declares its dialect, it never ships a converter of its own.
    """

    #: wrap for **bold** / # headings ("*" = single-star bold)
    bold: str = "*"
    #: wrap for __italic__
    italic: str = "_"
    #: wrap for ~~strike~~ ("" = drop the marks, keep the text)
    strike: str = "~"
    #: [t](u) -> "angle" <u|t> · "paren" t (u) · "keep" unchanged
    links: str = "keep"
    #: replacement for "- " / "* " list bullets ("" = keep)
    bullet: str = ""


@dataclass
class Reaction:
    to: str
    message_id: str
    emoji: str
    channel: str = "web"
    chat_id: str | None = None


class ChannelAdapter:
    """Subclass and register to deliver messages somewhere.

    ``name`` identifies the adapter in SQ_CHANNELS. ``owns`` decides whether
    this adapter handles a given message; the default owns its own channel
    name only. Adapters must never raise: return None on failure and log.
    """

    name: str = "base"
    #: deliver every message regardless of its channel (mirrors: web/log)
    mirror: bool = False

    # ── capabilities (core asks these instead of branching on channel names) ──
    #: the conversation/session key is the Squad user id, not the sender handle
    session_by_user_id: bool = False
    #: cards can carry a multi-select list (e.g. the repo picker)
    multi_select: bool = False
    #: real inline buttons under a numbered list
    inline_buttons: bool = False

    # Conversation shape
    #: a request lives in its own thread (thread root = the person's message);
    #: replies, routing and session isolation are scoped to that thread
    threads: bool = False
    #: a reply quotes the message it answers (follow-ups find their request by
    #: the quoted message or a PR link in it)
    reply_quotes: bool = False
    #: a person's chat (the customer-facing policies apply: request anchors,
    #: status reactions, owner-minimal, plain-language rendering)
    person_chat: bool = False
    #: recipients are phone numbers of known users (unknown numbers are skipped)
    phone_addressed: bool = False
    #: no threads: a project message carries the project name on top
    project_prefix: bool = False
    #: a bare digit may answer the person's only open card (no real buttons)
    single_card_digits: bool = False
    #: replies returned by /message are forwarded through the send pipeline
    #: (rendered there), so /message must not render them a second time
    replies_via_send: bool = False

    # Rendering
    #: label shown to people ("Slack", "Email", ...); "" = the adapter name
    display_name: str = ""
    #: generic Markdown -> this dialect (None = plain Markdown, unchanged)
    markup: MarkupDialect | None = None
    #: max characters per message (0 = core default)
    max_message_chars: int = 0
    #: request status -> reaction (RECEIVED, UNDERSTANDING, ... see v2/request_status)
    status_reactions: dict = {}
    #: per-step status -> reaction (WORKING, VERIFYING, ... see v2/todo_messages)
    step_reactions: dict = {}
    #: pipeline stage -> (unicode, platform name) for shared.wa_react; {} = core table
    stage_reactions: dict = {}

    def label(self) -> str:
        return self.display_name or self.name

    def format_links(self, text: str) -> str:
        """Already-rendered text -> this chat's link syntax (bare URLs). Default: unchanged."""
        return text

    def is_shared_chat(self, chat_id: str) -> bool:
        """True when chat_id is a group/channel (personal cards are never posted there)."""
        return False

    def owns(self, msg: OutboundMessage) -> bool:
        return self.mirror or msg.channel == self.name

    async def send(self, msg: OutboundMessage) -> str | None:  # pragma: no cover - interface
        raise NotImplementedError

    async def react(self, reaction: Reaction) -> bool:
        return False

    async def typing(self, to: str, on: bool, channel: str = "web", chat_id: str | None = None) -> None:
        return None

    # ── optional rich-chat hooks ─────────────────────────────────────────
    # Core never renders platform payloads (Block Kit, inline keyboards,
    # interactive WhatsApp lists). A chat add-on implements these; the
    # defaults mean "not supported here" and core falls back to plain text
    # through deliver() (numbered options, typed replies).

    async def present_card(self, *, origin: dict, card: Any, action_id: str, prefix: str = "",
                           thread_ts: str = "", select: dict | None = None) -> dict | None:
        """Show a typed card (chat.cards.Card) with real buttons in origin's chat.
        Return the delivery record ({"channel", "chat_id", "ts"/"message_id", ...})
        or None when the card could not be shown (core then sends text)."""
        return None

    async def update_card(self, *, tenant_id: str, delivery: dict, text: str, card: Any = None,
                          action_id: str = "", closed_line: str = "", status: str = "") -> bool:
        """Re-render a delivered card: closed (closed_line set, buttons removed)
        or still open with card's buttons and a status line."""
        return False

    async def send_to_person(self, *, tenant_id: str, person: dict, text: str, card: Any = None,
                             action_id: str = "") -> dict | None:
        """Reach a person (approver / owner) directly on this channel. person =
        {user_id, name, email, phone}. Return a delivery record or None."""
        return None

    async def person_handles(self, tenant_id: str, person: Any) -> list[str]:
        """This channel's ids for a person (approver / reviewer) — used to tell
        "the requester himself" apart. Default: none known."""
        return []

    async def resolve_actor(self, channel_user_id: str, meta: dict) -> dict | None:
        """Map this channel's user id to {"tenant_id", "user_id"} (None = unknown)."""
        return None
