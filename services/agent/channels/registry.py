"""channels.registry — enabled adapters + fan-out."""
from __future__ import annotations

import asyncio
import os
from importlib import metadata

from channels.base import ChannelAdapter, OutboundMessage, Reaction
from observability.logging import get_logger

_log = get_logger("channels")
_ADAPTERS: dict[str, ChannelAdapter] = {}

#: the channel a message / session belongs to when none was recorded
DEFAULT_CHANNEL = "web"
_LOADED = False


def register(adapter: ChannelAdapter) -> None:
    _ADAPTERS[adapter.name] = adapter


def _wanted() -> list[str]:
    raw = os.getenv("SQ_CHANNELS", "web,log")
    names = [n.strip() for n in raw.split(",") if n.strip()]
    if os.getenv("SQ_CHANNEL_WEBHOOK_URL") and "webhook" not in names:
        names.append("webhook")
    return names


_EPS: list | None = None


def _entry_points() -> list:
    """Installed channel plugins (scanned once per process: the scan walks every distribution)."""
    global _EPS
    if _EPS is None:
        try:
            _EPS = list(metadata.entry_points(group="squad_core.channels"))
        except Exception as e:  # noqa: BLE001
            _log.warning("channels.entry_points_failed", error=type(e).__name__)
            _EPS = []
    return _EPS


def _load() -> None:
    global _LOADED
    if _LOADED:
        return
    _LOADED = True
    from channels.builtin import LogAdapter, WebAdapter, WebhookAdapter

    builtin = {"web": WebAdapter, "log": LogAdapter, "webhook": WebhookAdapter}
    wanted = _wanted()
    for name in wanted:
        if name in builtin and name not in _ADAPTERS:
            register(builtin[name]())
    eps = _entry_points()
    for ep in eps:
        if ep.name in wanted and ep.name not in _ADAPTERS:
            try:
                register(ep.load()())
            except Exception as e:  # noqa: BLE001
                _log.error("channels.plugin_load_failed", plugin=ep.name, error=type(e).__name__)
    missing = [n for n in wanted if n not in _ADAPTERS]
    if missing:
        _log.error("channels.adapter_missing", missing=",".join(missing),
                   hint="SQ_CHANNELS names an adapter that is neither built in nor installed")


def enabled_adapters() -> list[ChannelAdapter]:
    _load()
    return list(_ADAPTERS.values())


def adapter_for(channel: str) -> ChannelAdapter | None:
    """The (non-mirror) adapter that owns conversations on `channel`, if installed."""
    if not channel:
        return None
    for a in enabled_adapters():
        if not a.mirror and a.name == channel:
            return a
    return None


def session_key(channel: str, user_id: str, handle: str) -> str:
    """The session/conversation key for a sender on `channel`."""
    a = adapter_for(channel)
    if a is not None and a.session_by_user_id:
        return user_id or handle
    return handle or user_id


def is_shared_chat(channel: str, chat_id: str) -> bool:
    a = adapter_for(channel)
    return bool(a is not None and a.is_shared_chat(chat_id or ""))


def capability(channel: str, name: str) -> bool:
    a = adapter_for(channel)
    return bool(a is not None and getattr(a, name, False))


def has_hook(channel: str, hook: str) -> bool:
    """The channel's adapter implements an optional rich-chat hook (present_card, update_card ...)."""
    a = adapter_for(channel)
    return bool(a is not None and getattr(type(a), hook, None) is not getattr(ChannelAdapter, hook, None))


def attr(channel: str, name: str, default=None):
    """An adapter attribute for `channel` (default when no adapter is installed)."""
    a = adapter_for((channel or "").strip().lower())
    if a is None:
        return default
    v = getattr(a, name, default)
    return default if v is None else v


def label(channel: str) -> str:
    """Human label of a channel ("" for none)."""
    a = adapter_for((channel or "").strip().lower())
    return a.label() if a is not None else (channel or "")


def _targets(msg: OutboundMessage) -> list[ChannelAdapter]:
    adapters = enabled_adapters()
    owners = [a for a in adapters if a.owns(msg)]
    if not any(not a.mirror for a in owners) and msg.channel not in ("web", "log", ""):
        # No adapter for this channel (e.g. a conversation that came from a
        # chat platform whose plugin is not installed). Say so - never drop silently.
        _log.warning("channels.no_adapter_for_channel", channel=msg.channel)
    return owners


async def deliver(msg: OutboundMessage) -> str | None:
    """Send to every adapter that owns the message. Returns the first id."""
    first: str | None = None
    for a in _targets(msg):
        try:
            rid = await a.send(msg)
        except Exception as e:  # noqa: BLE001 - adapters must not break the engine
            _log.error("channels.send_failed", adapter=a.name, error=type(e).__name__)
            rid = None
        if first is None and rid:
            first = rid
    return first


def deliver_sync(msg: OutboundMessage) -> str | None:
    loop = asyncio._get_running_loop()  # None when called outside an event loop
    if loop is None:
        return asyncio.run(deliver(msg))
    loop.create_task(deliver(msg))
    return msg.id


async def send_text(to: str, text: str, channel: str = "web", chat_id: str | None = None,
                    reply_to: str | None = None, card: dict | None = None,
                    tenant_id: str | None = None, **meta) -> str | None:
    return await deliver(OutboundMessage(to=str(to or ""), text=text, channel=channel or "web",
                                         chat_id=chat_id, reply_to=reply_to, card=card,
                                         tenant_id=tenant_id, meta=meta))


async def react(to: str, message_id: str, emoji: str, channel: str = "web", chat_id: str | None = None) -> bool:
    r = Reaction(to=to, message_id=message_id, emoji=emoji, channel=channel, chat_id=chat_id)
    ok = False
    for a in enabled_adapters():
        if a.mirror or a.name == channel:
            try:
                ok = (await a.react(r)) or ok
            except Exception as e:  # noqa: BLE001
                _log.warning("channels.react_failed", adapter=a.name, error=type(e).__name__)
    return ok


async def typing(to: str, on: bool = True, channel: str = "web", chat_id: str | None = None) -> None:
    for a in enabled_adapters():
        if a.name == channel:
            try:
                await a.typing(to, on, channel=channel, chat_id=chat_id)
            except Exception as e:  # noqa: BLE001
                _log.debug("channels.typing_failed", adapter=a.name, error=type(e).__name__)


def _reset_for_tests() -> None:
    global _LOADED
    _ADAPTERS.clear()
    _LOADED = False


class _LegacyResponse:
    """Minimal httpx-like response for code written against the old bridge."""

    def __init__(self, ok: bool, msg_id: str | None):
        self.status_code = 200 if ok else 502
        self._body = {"ok": ok, "id": msg_id}

    def json(self):
        return self._body


async def legacy_post(kind: str, json: dict | None = None, **_kw) -> _LegacyResponse:
    """Adapter for call sites that used to POST {to, message, channel, chat_id,
    reply_to} / {to, message_id, emoji} to an external chat bridge."""
    p = dict(json or {})
    if kind == "react":
        ok = await react(str(p.get("to") or ""), str(p.get("message_id") or ""), str(p.get("emoji") or ""),
                         channel=p.get("channel") or "web", chat_id=p.get("chat_id"))
        return _LegacyResponse(ok, None)
    extra = {k: v for k, v in p.items() if k not in ("to", "message", "channel", "chat_id", "reply_to")}
    mid = await send_text(str(p.get("to") or ""), str(p.get("message") or ""), channel=p.get("channel") or "web",
                          chat_id=p.get("chat_id"), reply_to=p.get("reply_to"), **extra)
    return _LegacyResponse(True, mid)
