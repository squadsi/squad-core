"""v2/prelocalized.py — mark text that is ALREADY in the reader's language so
the outbound translate / plain-language rewrite passes leave it untouched.

Some customer texts are rendered deterministically in the session language
from structured facts (contract-drift explanations — v2/contracts/drift_i18n).
Running them through the LLM translate (audience.render → language_layer)
again paraphrases identifiers and, for a mixed message, re-translates the
Arabic block. A pre-localized span is wrapped in invisible sentinels
(START … END, zero-width — harmless if a path forgets to strip them):

  * audience.render masks each span as an inline-code token `⟦L<n>⟧` (the
    translate layer already protects inline code), renders the rest as usual
    and swaps the spans back — a span whose token the rewrite dropped is
    appended, never lost;
  * language_layer._protect_code protects whole spans too (defence in depth
    for a direct translate_from_english call).

The sentinels are always stripped from the rendered result. Pure; never raises.
"""
from __future__ import annotations

import re
from typing import Awaitable, Callable

from observability.logging import get_logger

_log = get_logger("squadcode.prelocalized")

START = "\u2060\u2063"   # WORD JOINER + INVISIBLE SEPARATOR
END = "\u2063\u2060"
SPAN_RE = re.compile(re.escape(START) + r"([\s\S]*?)" + re.escape(END))
_MARK_RE = re.compile(re.escape(START) + "|" + re.escape(END))
_TOKEN_RE = re.compile(r"`?⟦\s*L\s*(\d+)\s*⟧`?")


def mark(text: str) -> str:
    """text wrapped as pre-localized ("" stays "")."""
    return f"{START}{text}{END}" if text else text


def has(text) -> bool:
    return isinstance(text, str) and START in text


def strip(text: str) -> str:
    """Remove every sentinel (idempotent)."""
    return _MARK_RE.sub("", text) if isinstance(text, str) and text else text


def split(text: str) -> tuple[str, list[str]]:
    """(text with each span replaced by an inline-code token, spans)."""
    spans: list[str] = []

    def _tok(m: re.Match) -> str:
        spans.append(m.group(1))
        return f"`⟦L{len(spans) - 1}⟧`"
    return SPAN_RE.sub(_tok, text or ""), spans


def restore(text: str, spans: list[str]) -> str:
    """Swap tokens back to their spans; append any span whose token was lost."""
    used: set[int] = set()

    def _back(m: re.Match) -> str:
        n = int(m.group(1))
        if n < len(spans):
            used.add(n)
            return spans[n]
        return ""
    out = _TOKEN_RE.sub(_back, text or "")
    missing = [s for n, s in enumerate(spans) if n not in used]
    if missing:
        out = out.rstrip() + "\n\n" + "\n".join(missing)
    return strip(out)


async def render_around(text: str, render: Callable[[str], Awaitable[str]]) -> str:
    """render(text) for everything EXCEPT the pre-localized spans. A text that
    is entirely pre-localized is returned as-is (sentinels stripped)."""
    masked, spans = split(text)
    if not spans:
        try:
            return strip(await render(strip(text)))
        except Exception as e:  # noqa: BLE001
            _log.warning("prelocalized.render_failed", error=str(e)[:160])
            return strip(text)
    if not _TOKEN_RE.sub("", masked).strip():
        return restore(masked, spans)
    try:
        out = await render(masked)
    except Exception as e:  # noqa: BLE001
        _log.warning("prelocalized.render_failed", error=str(e)[:160])
        out = masked
    return restore(out or masked, spans)


__all__ = ["END", "SPAN_RE", "START", "has", "mark", "render_around", "restore", "split", "strip"]
