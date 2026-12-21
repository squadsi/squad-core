"""chat/links.py — ONE helper for every URL Squad puts in a chat message (2026-11-06).

Owner report (Alex, 2026-11-06): PR links in Squad's Slack messages were not
clickable / opened the wrong page, e.g. ".../acmeapp/pull/94%E2%81%A9".
Cause: chat/card_layout isolated every Latin run of an Arabic line - URLs
included - in FSI...PDI (U+2068 / U+2069), and Slack's autolinker took the
glued PDI into the link; the Slack escaper also put U+2060 around every
"_" / "~" / "*" - inside URLs too.

Rules:
  * a URL token never contains, and is never glued to, a bidi / zero-width mark;
    marks go around it, one space away (unglue);
  * the text AROUND a URL is isolated, never the URL (split + card_layout);
  * Slack gets <url|label> (a GitHub PR: "PR repo#94"), Telegram <a href>,
    WhatsApp / plain the clean URL with a space boundary;
  * the outbound paths (Slack chat.postMessage / chat.update, Telegram API
    calls, WhatsApp / bridge sends) run unglue as a last guard, so a hand-built
    f-string with pr_url next to an RLM goes out clean too.

PURE; never raises (a failure returns the input).
"""
from __future__ import annotations

import html
import re
import time
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.chat.links")

MARKS = ("\u200e\u200f\u061c\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
         "\u2060\u2063\u200b\ufeff")
_MARK_SET = frozenset(MARKS)
# a URL candidate: a scheme or a bare github.com / www. host; it runs until whitespace,
# a markup delimiter or an Arabic letter (marks inside belong to the candidate and are
# removed from the URL)
_URL_RX = re.compile(
    r"(?:https?://|(?<![\w.@/\-])(?:www\.|github\.com/))"
    r"[^\s<>\"'\x60|\u0600-\u06FF\uE000\uE001]+", re.I)
_TRAIL = set(".,;:!?*»«،؛…") | _MARK_SET
_PAIRS = {")": "(", "]": "[", "}": "{"}
_GH_RX = re.compile(r"^(?:https?://)?(?:www\.)?github\.com/([\w.\-]+)/([\w.\-]+)/(pull|issues)/(\d+)"
                    r"([/?#].*)?$", re.I)
_AR_RX = re.compile(r"[\u0600-\u06FF]")

_cache: dict = {"t": -1e9, "v": True}


def enabled() -> bool:
    """flag store (global) then env; default on; re-read every 30 s."""
    now = time.monotonic()
    if now - _cache["t"] < 30:
        return _cache["v"]
    raw = ""
    try:
        raw = ""
    except Exception:  # noqa: BLE001 - flag store down -> env
        _log.debug("links.failed", exc_info=True)
        raw = ""
    raw = (raw or "on" or "on").strip().lower()
    _cache.update(t=now, v=raw not in ("off", "false", "0", "no"))
    return _cache["v"]


def reset_cache() -> None:
    """Tests / a flag flip: read the flag again on the next call."""
    _cache.update(t=-1e9, v=True)


def _core_end(tok: str) -> int:
    """Length of the URL inside a candidate: trailing punctuation, marks and
    unbalanced closing brackets stay outside."""
    end = len(tok)
    while end:
        c = tok[end - 1]
        if c in _TRAIL:
            end -= 1
            continue
        if c in _PAIRS:
            core = tok[:end]
            if core.count(c) > core.count(_PAIRS[c]):
                end -= 1
                continue
        break
    return end


def spans(text: str) -> list:
    """[(start, end, clean_url)] of every URL in text; start / end index the ORIGINAL
    text (marks inside the URL included), clean_url has them removed."""
    out = []
    for m in _URL_RX.finditer(text or ""):
        tok = m.group(0)
        n = _core_end(tok)
        url = "".join(c for c in tok[:n] if c not in _MARK_SET)
        if len(url) < 8 or "." not in url:
            continue
        out.append((m.start(), m.start() + n, url))
    return out


def has_url(text: str) -> bool:
    return bool(spans(text or ""))


def split(text: str) -> list:
    """[(is_url, piece)] - URL pieces are the clean URL bytes."""
    text = text or ""
    out, last = [], 0
    for s, e, url in spans(text):
        if s > last:
            out.append((False, text[last:s]))
        out.append((True, url))
        last = e
    if last < len(text):
        out.append((False, text[last:]))
    return out


def map_text(text: str, fn: Callable[[str], str],
             url_fn: Optional[Callable[[str], str]] = None) -> str:
    """fn() on the text between URLs, url_fn() (default: as is) on each clean URL."""
    try:
        return "".join((url_fn(p) if url_fn else p) if u else fn(p) for u, p in split(text or ""))
    except Exception:  # noqa: BLE001
        _log.debug("links.failed", exc_info=True)
        return text


def unglue(text: str) -> str:
    """The guard: no mark inside a URL; a mark (or an Arabic letter) right before /
    after a URL is moved one space away, so an FSI...PDI / RLM pair stays balanced
    and no autolinker takes it into the link. Idempotent."""
    if not text or not isinstance(text, str):
        return text
    try:
        if not any(c in _MARK_SET for c in text) and not _AR_RX.search(text):
            return text
        out, last = [], 0
        for s, e, url in spans(text):
            out.append(text[last:s])
            if s and (text[s - 1] in _MARK_SET or _AR_RX.match(text[s - 1])):
                out.append(" ")
            out.append(url)
            nxt = text[e:e + 1]
            if nxt and (nxt in _MARK_SET or _AR_RX.match(nxt)):
                out.append(" ")
            last = e
        out.append(text[last:])
        return "".join(out)
    except Exception:  # noqa: BLE001
        _log.debug("links.failed", exc_info=True)
        return text


def label(url: str, before: str = "") -> str:
    """A short link label: GitHub PR -> "PR repo#94" (just "repo#94" when the text right
    before already says PR); issue -> "repo#12"; anything else -> ""."""
    m = _GH_RX.match(url or "")
    if not m:
        return ""
    ref = f"{m.group(2)}#{m.group(4)}"
    if (m.group(5) or "").startswith("/files"):
        ref += " · files"
    if m.group(3).lower() == "pull" and not re.search(r"\bPR\b[\s:#\d·\-—(]*$", strip(before), re.I):
        return f"PR {ref}"
    return ref


def strip(s: str) -> str:
    return "".join(c for c in (s or "") if c not in _MARK_SET)


def _href(url: str) -> str:
    return url if re.match(r"https?://", url, re.I) else "https://" + url


# -- per channel ------------------------------------------------------------

def angle_url(url: str, before: str = "") -> str:
    """<url|label> (or <url>), escaped the way Slack mrkdwn wants it."""
    u = _href(url).replace("&", "&amp;").replace("<", "%3C").replace(">", "%3E").replace("|", "%7C")
    lab = label(url, before)
    if not lab:
        return f"<{u}>"
    lab = lab.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("|", "/")
    return f"<{u}|{lab}>"


def angle_line(text: str, esc: Callable[[str], str]) -> str:
    """One line of Slack mrkdwn: esc() on the text, <url|label> for each URL."""
    try:
        out, prev = [], ""
        for is_url, p in split(text or ""):
            if is_url:
                out.append(angle_url(p, prev))
            else:
                out.append(esc(p))
                prev = p
        return "".join(out)
    except Exception:  # noqa: BLE001
        _log.debug("links.failed", exc_info=True)
        return esc(text or "")


_ANGLE_KEEP = re.compile(r"(\x60\x60\x60[\s\S]*?\x60\x60\x60|\x60[^\x60\n]+\x60|<[^<>\n]+>)")


def angle_bare(text: str) -> str:
    """Already-formatted Slack text (shared._slack_send): bare URLs -> <url|label>;
    code and existing <...> (links, mentions) are left alone."""
    if not text or not isinstance(text, str) or ("://" not in text and "github.com/" not in text):
        return text
    try:
        parts = _ANGLE_KEEP.split(text)
        out = []
        for i, p in enumerate(parts):
            if i % 2:
                out.append(p)
                continue
            acc, prev = [], ""
            for is_url, q in split(p):
                if is_url:
                    acc.append(angle_url(q.replace("&amp;", "&"), prev))
                else:
                    acc.append(q)
                    prev = q
            out.append("".join(acc))
        return _DOUBLE_WRAP.sub(r"\1", "".join(out))
    except Exception:  # noqa: BLE001
        _log.debug("links.failed", exc_info=True)
        return text


# [label](<url|label>) — a Markdown link whose URL was already made a Slack link: keep ONE link
_DOUBLE_WRAP = re.compile(r"\[[^\[\]\n]*\]\(\s*(<https?://[^<>\s|]+(?:\|[^<>\n]*)?>)\s*\)")


def angle_formatted(formatted: dict) -> dict:
    """format_for_slack() output: angle_bare() on the fallback text and every mrkdwn
    section (never on button labels). Flag off / any error -> unchanged."""
    try:
        if not enabled() or not isinstance(formatted, dict):
            return formatted
        out = dict(formatted)
        if isinstance(out.get("text"), str):
            out["text"] = angle_bare(out["text"])
        blocks = []
        for b in out.get("blocks") or []:
            t = b.get("text") if isinstance(b, dict) else None
            if b.get("type") == "section" and isinstance(t, dict) and t.get("type") == "mrkdwn":
                b = {**b, "text": {**t, "text": angle_bare(t.get("text") or "")}}
            blocks.append(b)
        if "blocks" in out:
            out["blocks"] = blocks
        return out
    except Exception:  # noqa: BLE001
        _log.debug("links.failed", exc_info=True)
        return formatted


def html_line(text: str) -> str:
    """One line of Telegram HTML: the text escaped, each URL an <a href> (label = the PR
    label or the URL itself)."""
    try:
        out, prev = [], ""
        for is_url, p in split(text or ""):
            if is_url:
                lab = label(p, prev) or p
                out.append(f'<a href="{html.escape(_href(p), quote=True)}">'
                           f'{html.escape(lab, quote=False)}</a>')
            else:
                out.append(html.escape(p, quote=False))
                prev = p
        return "".join(out)
    except Exception:  # noqa: BLE001
        _log.debug("links.failed", exc_info=True)
        return html.escape(text or "", quote=False)


# -- masking (Markdown cleanup must not eat a URL's "__" / "*" / backtick) ----

def mask(text: str) -> tuple:
    """(text with each URL as a private-use token, urls)."""
    urls: list = []

    def keep(p: str) -> str:
        urls.append(p)
        return f"\uE000{len(urls) - 1}\uE001"
    if not text:
        return text, urls
    return map_text(text, lambda s: s, keep), urls


def unmask(text: str, urls: list) -> str:
    if not urls:
        return text
    return re.sub("\uE000(\\d+)\uE001",
                  lambda m: urls[int(m.group(1))] if int(m.group(1)) < len(urls) else "",
                  text or "")


def payload(body):
    """unglue() every message string ('text' / 'caption' / 'message' / 'fallback') in a
    Slack / Telegram / bridge payload, blocks included. Never raises."""
    try:
        if not enabled():
            return body
        return _walk(body)
    except Exception:  # noqa: BLE001
        _log.debug("links.failed", exc_info=True)
        return body


_TEXT_KEYS = ("text", "fallback", "caption", "message", "pretext")


def _walk(v, key: str = ""):
    if isinstance(v, str):
        if key == "url":   # a button / attachment link: the URL alone, no mark at all
            return strip(v)
        return unglue(v) if key in _TEXT_KEYS else v
    if isinstance(v, dict):
        return {k: _walk(x, k) for k, x in v.items()}
    if isinstance(v, list):
        return [_walk(x, key) for x in v]
    return v


def guard(text: str) -> str:
    """unglue() behind the flag - for a single outbound string."""
    try:
        return unglue(text) if enabled() else text
    except Exception:  # noqa: BLE001
        _log.debug("links.failed", exc_info=True)
        return text


__all__ = ["MARKS", "enabled", "spans", "split", "has_url", "map_text", "unglue",
           "label", "angle_url", "angle_line", "angle_bare", "angle_formatted", "html_line", "mask",
           "unmask", "payload", "guard", "strip", "reset_cache"]
