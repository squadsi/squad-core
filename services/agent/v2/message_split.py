"""v2/message_split.py — split long customer messages WITHOUT cutting them.

Why (founder report 2026-10-20, "الرسائل مقطوعة"): long bot messages were
reaching customers cut off. Root causes found in the outbound path:

  * shared.wa_send / the Node bridge / slack_formatter._split_text all chunked
    with rfind("\n", 0, N) and, when no newline sat in the second half of the
    window, hard-sliced at exactly N chars: mid-word, mid-URL, mid-*bold* and
    inside fenced code blocks (the next bubble then rendered as broken
    markdown).
  * Slack's block-kit fallback re-posted formatted["text"] (the 200-char
    notification preview), so a card whose blocks Slack rejected arrived as
    its first 200 characters plus "...".
  * Slack's chunk size (3800) exceeded the 3000-char section-block cap.

This module is the single splitter: paragraph boundary first, then line,
sentence, word; never inside a fenced code block (the fence is closed and
re-opened across the cut), never leaving a dangling inline code/bold/italic
entity, never between a surrogate pair. Pure functions, no I/O.

.
"""
from __future__ import annotations

import re

# Safe chunk sizes (chars). A chat add-on declares its own limit
# (ChannelAdapter.max_message_chars); core's built-in sinks are generous.
CHANNEL_LIMITS: dict[str, int] = {
    "web": 12000,
    "epic": 12000,
}
DEFAULT_LIMIT = 3800

_FENCE = "```"
_SENTENCE_END_RE = re.compile(r"[.!?؟。…](?=\s)|[.!?؟。…]$")


def limit_for(channel: str | None) -> int:
    ch = (channel or "").strip().lower()
    import channels as _channels  # noqa: PLC0415
    n = int(_channels.attr(ch, "max_message_chars", 0) or 0)
    return n or CHANNEL_LIMITS.get(ch, DEFAULT_LIMIT)


def _inside_fence(text: str, pos: int) -> bool:
    """True when pos falls inside an open code fence of text."""
    return text.count(_FENCE, 0, pos) % 2 == 1


def _inline_balanced(segment: str) -> bool:
    """A cut is markdown-safe when the head it leaves behind has no dangling
    inline entity on its LAST line (Slack/WA/Telegram inline entities never
    span lines, so only the tail line matters)."""
    last = segment.rsplit("\n", 1)[-1]
    if last.count("`") % 2:
        return False
    no_code = re.sub(r"`[^`]*`", "", last)
    for mark in ("*", "_", "~"):
        m = re.escape(mark)
        opens = len(re.findall(r"(?:^|[\s(])" + m + r"(?=\S)", no_code))
        closes = len(re.findall(r"(?<=\S)" + m + r"(?=$|[\s).,!?:;،])", no_code))
        if opens > closes:
            return False
    return True


def _safe_cut(text: str, max_len: int) -> int:
    """Best cut index in text[:max_len] (exclusive). Preference: blank line,
    newline, sentence end, whitespace; each candidate must leave balanced
    inline markdown. Hard cut only for one unbreakable token (a 4k URL)."""
    window = text[:max_len]
    floor = max_len // 3  # never produce absurdly small chunks

    def _ok(idx: int) -> bool:
        return idx > floor and _inline_balanced(text[:idx])

    for sep in ("\n\n", "\n"):
        idx = window.rfind(sep)
        while idx > floor:
            if _ok(idx):
                return idx
            idx = window.rfind(sep, 0, idx)
    for m in reversed(list(_SENTENCE_END_RE.finditer(window))):
        if m.end() > floor and _ok(m.end()):
            return m.end()
    idx = max(window.rfind(" "), window.rfind("\t"))
    while idx > floor:
        if _ok(idx):
            return idx
        idx = max(window.rfind(" ", 0, idx), window.rfind("\t", 0, idx))
    cut = max_len
    # never split a UTF-16 surrogate pair (defensive: Python str is code
    # points, but text that came through JSON may carry lone surrogates)
    while 1 < cut < len(text) and 0xDC00 <= ord(text[cut]) <= 0xDFFF:
        cut -= 1
    return cut


def split_message(text: str, max_len: int) -> list[str]:
    """Split text into chunks of at most max_len chars at natural boundaries.
    A fenced code block cut across chunks is closed at the end of one chunk
    and re-opened (same info string) at the start of the next."""
    if not text:
        return []
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    reopen = ""
    budget = max(200, max_len - 16)  # room for a fence close/reopen
    while remaining:
        body = reopen + remaining
        if len(body) <= max_len:
            chunks.append(body)
            break
        cut = _safe_cut(body, budget)
        head = body[:cut].rstrip()
        tail = body[cut:].lstrip("\n").lstrip(" ")
        reopen = ""
        if _inside_fence(body, cut):
            opener = body.rfind(_FENCE, 0, cut)
            nl = body.find("\n", opener)
            info = body[opener + 3:nl] if opener >= 0 and nl > opener else ""
            if len(info) > 20 or " " in info.strip():
                info = ""
            head = head + "\n" + _FENCE
            reopen = _FENCE + info + "\n"
        if not head.strip():
            head, tail, reopen = body[:budget], body[budget:], ""
        chunks.append(head)
        remaining = tail
    return [c for c in chunks if c.strip()]


def split_for_channel(text: str, channel: str | None) -> list[str]:
    """split_message for the channel; a kept block (the
    contract-problem block of the final card) is never cut — see card_v2.split."""
    from v2.contracts import card_v2 as _cv2  # noqa: PLC0415
    return _cv2.split(text, limit_for(channel), split_message)


def truncate_at_boundary(text: str, max_len: int, ellipsis: str = "…") -> str:
    """Shorten text to <= max_len at a word boundary (never mid-word or
    mid-entity), appending ellipsis only when something was dropped. For the
    few places that MUST stay short (button labels, one-line titles)."""
    text = text or ""
    if len(text) <= max_len:
        return text
    room = max(1, max_len - len(ellipsis))
    cut = text.rfind(" ", 0, room + 1)
    if cut < room // 2:
        cut = room
    head = text[:cut].rstrip(" ,;:—-")
    while head and not _inline_balanced(head):
        nxt = head.rfind(" ")
        if nxt <= 0:
            break
        head = head[:nxt].rstrip(" ,;:—-")
    return head + ellipsis
