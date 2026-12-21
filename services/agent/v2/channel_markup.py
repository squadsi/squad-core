"""v2/channel_markup.py — convert generic Markdown to the channel's own markup.

Every customer message is authored in a loose Markdown dialect: hand-written
templates use the chat style (``*bold*`` / ``_italic_``) but LLM-authored text
(PR "what was fixed" summaries, audience rewrites, translations) routinely
emits GitHub Markdown — ``**bold**``, ``__x__``, ``[label](url)``, ``# Heading``.
Many chats render those literally, so a reader would see raw ``**`` asterisks.

``to_channel(text, channel)`` is applied ONCE on the outbound path
(``shared._wa_send_raw``) so every template and every LLM string is covered —
no per-template fix-ups. Code fences and inline code are never touched.

The target dialect is the channel adapter's ``markup`` (channels.MarkupDialect:
bold / italic / strike wraps, link style angle | paren | keep, bullet glyph).
Channels without a dialect (web outbox, log, webhook) get the Markdown as is.

Kill switch: final-msg-clarity off (shared with the final-message clarity
work) returns the text unchanged. Pure; never raises.
"""

from __future__ import annotations

import re

_FENCE_RE = re.compile(r"(```[\s\S]*?```|`[^`\n]+`)")
_HEADING_RE = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$", re.M)
_BOLD_STAR_RE = re.compile(r"\*\*(?=\S)([^\n]+?)(?<=\S)\*\*")
_BOLD_UNDER_RE = re.compile(r"(?<![\w_])__(?=\S)([^\n]+?)(?<=\S)__(?![\w_])")
_STRIKE_RE = re.compile(r"~~(?=\S)([^\n]+?)(?<=\S)~~")
_LINK_RE = re.compile(r"\[([^\[\]\n]+)\]\((https?://[^\s)]+)\)")
_BULLET_RE = re.compile(r"^([ \t]*)[-*][ \t]+(?=\S)", re.M)


def final_msg_clarity_enabled() -> bool:
    """final-msg-clarity (default on): channel markup + clearer final
    messages (step counting, single failure listing, no resend advice)."""
    return True


def _angle_link(m: re.Match) -> str:
    label = m.group(1).replace("|", "/")
    return f"<{m.group(2)}|{label}>"


def _paren_link(m: re.Match) -> str:
    label, url = m.group(1).strip(), m.group(2)
    return url if label == url else f"{label} ({url})"


def convert(seg: str, dialect) -> str:
    """One prose segment (no code) -> dialect. PURE."""
    b = dialect.bold

    def _heading(m: re.Match) -> str:
        inner = m.group(1).strip().replace("**", "").strip("*").strip()
        return f"{b}{inner}{b}" if inner else ""

    seg = _HEADING_RE.sub(_heading, seg)
    seg = _BOLD_STAR_RE.sub(lambda m: f"{b}{m.group(1).strip('*')}{b}", seg)
    seg = _BOLD_UNDER_RE.sub(lambda m: f"{dialect.italic}{m.group(1)}{dialect.italic}", seg)
    seg = _STRIKE_RE.sub(lambda m: f"{dialect.strike}{m.group(1)}{dialect.strike}", seg)
    if dialect.links == "angle":
        seg = _LINK_RE.sub(_angle_link, seg)
    elif dialect.links == "paren":
        seg = _LINK_RE.sub(_paren_link, seg)
    if dialect.bullet:
        seg = _BULLET_RE.sub(lambda m: f"{m.group(1)}{dialect.bullet}", seg)
    return seg


def to_channel(text, channel):
    """Convert generic Markdown in ``text`` to ``channel``'s markup."""
    if not text or not isinstance(text, str):
        return text
    try:
        import channels as _channels  # noqa: PLC0415
        dialect = _channels.attr((channel or "").strip().lower(), "markup", None)
        if dialect is None:
            return text
        parts = _FENCE_RE.split(text)
        # split() with one capture group: even indices = prose, odd = code.
        return "".join(p if i % 2 else convert(p, dialect) for i, p in enumerate(parts))
    except Exception as e:  # noqa: BLE001 — formatting must never block a send
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.channel_markup").warning("channel_markup.failed", error=str(e)[:160])
        return text


__all__ = ["convert", "final_msg_clarity_enabled", "to_channel"]
