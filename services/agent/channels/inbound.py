"""channels/inbound.py — the core ingress seam.

Chat add-ons and the built-in web/CLI channel hand an inbound message to the
engine through `submit()` instead of POSTing to /message with the bridge
secret. main.py registers the handler at import (set_handler); the engine
answers with {"reply": ...} and sends everything else through
channels.deliver (web outbox, log, add-ons).
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable

_HANDLER: Callable[..., Awaitable[dict]] | None = None


def set_handler(fn: Callable[..., Awaitable[dict]]) -> None:
    global _HANDLER
    _HANDLER = fn


def ready() -> bool:
    return _HANDLER is not None


async def submit(*, sender: str, text: str, channel: str = "web", chat_id: str = "",
                 tenant_id: str = "", action: str = "", session_id: str = "", **extra: Any) -> dict:
    """One inbound message from an already-authenticated sender."""
    if _HANDLER is None:
        raise RuntimeError("engine ingress not initialised (main.py not loaded)")
    return await _HANDLER(sender=sender, text=text, channel=channel, chat_id=chat_id or sender,
                          tenant_id=tenant_id, action=action, session_id=session_id, **extra)
