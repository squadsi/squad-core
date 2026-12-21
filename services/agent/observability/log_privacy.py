"""observability/log_privacy.py — never log what a customer wrote (2026-10-27).

Owner decision (2026-10-27): container logs -> CloudWatch must carry NO message
content — not the inbound chat text, not a 50-char preview, not an LLM
prompt/answer. Log *metadata* instead:

    from observability.log_privacy import text_meta, text_tag
    log.info("message.received", msg_id=mid, **text_meta(text))
        # -> text_len=42 text_sha=1a2b3c4d text_lang=ar
    print(f"[spec] handling {text_tag(text)}")
        # -> "len=42 sha=1a2b3c4d lang=ar"

text_sha is the first 8 hex chars of sha256(text): enough to correlate two
log lines about the same message, useless for reading it back.

Two guards keep it that way:

* tests/test_log_privacy_guard.py (CI): a structlog/stdlib log call may not
  pass a content key (text, text_preview, body, prompt, answer ...) and a
  log/print f-string may not interpolate a content-named value unless it is
  wrapped in len() / text_tag() / text_meta() / sha8().
* redact_content_processor (runtime, wired in observability/logging.py): the
  safety net. Drops any content key that still reaches a log line (replaced by
  a count + sha8) and runs the secret redactor over every remaining string.
"""
from __future__ import annotations

import contextlib
import hashlib
import re
import sys
from typing import Any, Optional

# Keys whose VALUE is (or previews) what a person or a model wrote.
CONTENT_KEYS = frozenset({
    "text", "text_preview", "message_text", "msg_text", "body", "content",
    "prompt", "answer", "reply", "query", "question", "user_message",
    "user_text", "raw_text", "final_text", "transcript", "caption",
    "input_text", "output_text", "response_text", "snippet", "preview",
    "utterance", "feedback", "said", "posted", "message", "msg",
    "raw_body", "user_prompt", "system_prompt", "completion", "spec_request",
    "original_text", "clarified_text",
})
_CONTENT_RE = re.compile(r"(?:_preview|_snippet|_excerpt|_prompt|_answer|_reply|_body)$|^preview_")
# Metadata ABOUT content is fine (length, hash, language, counts, types, ids).
_META_SUFFIX_RE = re.compile(
    r"_(?:len|length|chars|bytes|sha|sha8|hash|lang|count|n|kind|type|id|ids|ms|ok|url|path|"
    r"keys|status|code|mode|source|format)$"
)
# Explicitly non-content keys that would otherwise match the patterns above.
ALLOWED_KEYS = frozenset({
    "preview_url",   # a deploy preview URL, not text
})


def is_content_key(key: Any) -> bool:
    if not isinstance(key, str) or not key:
        return False
    k = key.lower()
    if k in ALLOWED_KEYS or _META_SUFFIX_RE.search(k):
        return False
    return k in CONTENT_KEYS or bool(_CONTENT_RE.search(k))


def _as_str(text: Any) -> str:
    if isinstance(text, str):
        return text
    if isinstance(text, bytes):
        return text.decode("utf-8", "replace")
    return "" if text is None else str(text)


def sha8(text: Any) -> str:
    return hashlib.sha256(_as_str(text).encode("utf-8", "replace")).hexdigest()[:8]


_AR = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
_LATIN = re.compile(r"[A-Za-z]")


def lang_guess(text: Any) -> str:
    """Script-based guess: ar | en | mixed | none | other. Never a model call."""
    s = text if isinstance(text, str) else ""
    ar = len(_AR.findall(s))
    la = len(_LATIN.findall(s))
    if not ar and not la:
        return "other" if s.strip() else "none"
    tot = ar + la
    if ar / tot >= 0.8:
        return "ar"
    if la / tot >= 0.8:
        return "en"
    return "mixed"


def text_meta(text: Any, prefix: str = "text", *, intent: Optional[str] = None) -> dict:
    """Log-safe description of a piece of text — length, sha8, language guess
    (+ intent label when the caller has one). Splat into a log call."""
    s = _as_str(text)
    out = {f"{prefix}_len": len(s), f"{prefix}_sha": sha8(s), f"{prefix}_lang": lang_guess(s)}
    if intent:
        out["intent"] = intent
    return out


def text_tag(text: Any) -> str:
    """text_meta as a short string for print()/f-string log lines."""
    s = _as_str(text)
    return f"len={len(s)} sha={sha8(s)} lang={lang_guess(s)}"


# ── runtime safety net (structlog processor) ────────────────────────────

_REPORTED: set = set()


def record_error(where: str, exc: BaseException) -> None:
    """A processor cannot log through structlog (it would recurse). Report a
    failure ONCE per site straight to the real stderr — type name only."""
    if where in _REPORTED:
        return
    _REPORTED.add(where)
    with contextlib.suppress(Exception):  # stderr gone/closed — nothing left to tell
        sys.__stderr__.write(f"[log_privacy] {where} failed: {type(exc).__name__} (logging continues)\n")


def _redact_secret(v: str) -> str:
    try:
        from security.secret_redactor import redact_text  # noqa: PLC0415
        return redact_text(v)
    except Exception as e:  # noqa: BLE001 — never break logging
        record_error("secret_redactor", e)
        return v


def _scrub(value: Any, dropped: list, depth: int = 0) -> Any:
    if isinstance(value, str):
        return _redact_secret(value)
    if depth >= 3:
        return value
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if is_content_key(k) and isinstance(v, (str, bytes)) and v:
                dropped.append(sha8(v))
                continue
            out[k] = _scrub(v, dropped, depth + 1)
        return out
    if isinstance(value, list):
        return [_scrub(v, dropped, depth + 1) for v in value]
    if isinstance(value, tuple):
        return tuple(_scrub(v, dropped, depth + 1) for v in value)
    return value


def redact_content_processor(logger: Any, method_name: str, event_dict: dict) -> dict:
    """structlog processor: drop content keys, secret-redact every string.

    A dropped key leaves content_dropped (count) and content_dropped_sha (sha8
    list) so the line still correlates — the key NAME is not echoed, so a
    count of e.g. "text_preview" in the logs stays at zero."""
    try:
        dropped: list = []
        for k in list(event_dict.keys()):
            v = event_dict[k]
            if is_content_key(k) and v not in (None, "", b"", [], {}, ()) \
                    and isinstance(v, (str, bytes, dict, list, tuple)):
                dropped.append(sha8(v if isinstance(v, (str, bytes)) else repr(v)))
                del event_dict[k]
                continue
            event_dict[k] = _scrub(v, dropped)
        if dropped:
            event_dict["content_dropped"] = len(dropped)
            event_dict["content_dropped_sha"] = dropped[:8]
    except Exception as e:  # noqa: BLE001 — logging must never raise
        record_error("redact_content_processor", e)
    return event_dict
