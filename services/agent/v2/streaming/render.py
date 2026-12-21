"""Pure CustomerEvent → chat message. No IO, no DB — testable in isolation.

One renderer per surface; this is the chat one. A web/SSE surface renders
the same CustomerEvent into JSON client-side. Because the event is already
curated + scrubbed upstream, the renderer only adds presentation (an emoji
+ the step counter) — it never reaches into raw internal text.
"""
from __future__ import annotations

from v2.streaming.curate import CustomerEvent

_EMOJI = {
    "understanding": "🔍",
    "planning": "📝",
    "paused": "⏸️",
    "building": "🔨",
    "reviewing": "🔎",
    "finalizing": "📦",
    "done": "🎉",
    "hiccup": "⏳",
    "stopped": "⚠️",
}


def render_chat(ev: CustomerEvent) -> str:
    """A single customer-safe chat line. Total — never raises."""
    try:
        emoji = _EMOJI.get(ev.phase, "•")
        label = (ev.label or "").strip() or "Working on it"
        if ev.phase == "building" and isinstance(ev.step, dict):
            i, n = ev.step.get("i"), ev.step.get("n")
            if isinstance(i, int) and isinstance(n, int) and n > 0:
                return f"{emoji} {label} ({i}/{n})"
        return f"{emoji} {label}"
    except Exception:
        return "🔨 Working on it"


__all__ = ["render_chat"]
