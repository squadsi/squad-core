"""observability/log_pii.py — no phone numbers or WhatsApp JIDs in any log line (2026-11-10).

Prod 2026-11-10 17:02 (sisafix): the SISA receipt line logged the provider's
whole message key {"remoteJid": "<phone>@s.whatsapp.net", ...}. The call site
is fixed; this is the generic net behind every call site.

What is masked, in every string that reaches a log line:

* WhatsApp JIDs  966500000000@s.whatsapp.net / ...:12@s.whatsapp.net / ...@c.us /
  ...-...@g.us / ...@lid / ...@broadcast / ...@newsletter
  -> <jid>@s.whatsapp.net (the domain stays: it says what kind of chat).
* E.164 numbers, formatted or not: +966500000000, +1 (415) 555-0100
  (8-15 digits) -> <phone>.
* Hyphenated national numbers with >= 10 digits: 050-123-4567 -> <phone>.
* Any run of >= 10 digits (not inside a word / hex id, not a
  decimal such as a Slack ts 1731258164.123456) -> <phone>.
* Integer values with >= 10 digits in a structured log line -> <phone>,
  unless the key names a time / size / counter (*_ms, ts, *_bytes ...).

Where it runs (install_pii_log_guard, idempotent):

* structlog: mask_pii_processor — last in the agent chain
  (observability/logging.py); in a process that never configured structlog
  (the arq worker) it is inserted right before the default renderer, so the
  log format does not change.
* stdlib logging: a LogRecord factory masks the formatted message of every
  record (uvicorn, arq, asyncio ... whatever handler writes it).
* print() / tracebacks: sys.stdout and sys.stderr writes are masked.

Kill switch: log-pii-mask off (env only — a log processor must never read
the flag store / DB).
"""
from __future__ import annotations

import logging
import re
import sys
from typing import Any

from observability.log_privacy import record_error

_JID_RE = re.compile(
    r"(?<![A-Za-z0-9.+])\+?[0-9][0-9-]{4,}(?::\d+)?"
    r"@(s\.whatsapp\.net|c\.us|g\.us|lid|broadcast|newsletter)\b",
    re.IGNORECASE,
)
_E164_RE = re.compile(r"(?<![A-Za-z0-9+])\+\d[\d \-().]{5,22}\d(?![A-Za-z0-9])")
_NATIONAL_RE = re.compile(r"(?<![A-Za-z0-9.+-])(?:\(\d{2,4}\) ?|\d{2,4}-)\d{3,4}-\d{3,5}(?![A-Za-z0-9-])")
# '_' / '-' / '+' around a run still count as a boundary (wa_966…, user-966…, +966…);
# letters / digits / '.' do not (hex ids, decimals).
_LONG_DIGITS_RE = re.compile(r"(?<![A-Za-z0-9.])\d{10,}(?![A-Za-z0-9]|\.\d)")
_DIGIT_RE = re.compile(r"\d")

PHONE = "<phone>"
# Integer keys that are times / sizes / counters, never a phone.
_NUMERIC_META_RE = re.compile(
    r"(?:^|_)(?:ms|ns|us|ts|at|time|epoch|bytes|size|tokens|count|total|n|sec|secs|seconds|"
    r"duration|elapsed|offset|seq|version)$"
)


def enabled() -> bool:
    return True


def _phone_if(lo: int, hi: int):
    def sub(m: re.Match) -> str:
        n = sum(c.isdigit() for c in m.group(0))
        return PHONE if lo <= n <= hi else m.group(0)
    return sub


_E164_SUB = _phone_if(8, 15)
_NATIONAL_SUB = _phone_if(10, 15)


def mask_pii(text: Any) -> Any:
    """Mask phone-like numbers and WhatsApp JIDs in a string (non-strings unchanged)."""
    if not isinstance(text, str) or not text:
        return text
    if len(_DIGIT_RE.findall(text)) < 8:
        return text  # fewer than 8 digits: nothing phone-like (fast path)
    s = _JID_RE.sub(lambda m: f"<jid>@{m.group(1)}", text)
    s = _E164_RE.sub(_E164_SUB, s)
    s = _NATIONAL_RE.sub(_NATIONAL_SUB, s)
    return _LONG_DIGITS_RE.sub(PHONE, s)


def _mask_int(key: Any, v: int) -> Any:
    if isinstance(v, bool) or abs(v) < 1_000_000_000:
        return v
    if isinstance(key, str) and _NUMERIC_META_RE.search(key.lower()):
        return v
    return PHONE


def _mask_value(key: Any, value: Any, depth: int = 0) -> Any:
    if isinstance(value, str):
        return mask_pii(value)
    if isinstance(value, int):
        return _mask_int(key, value)
    if depth >= 4:
        return value
    if isinstance(value, dict):
        return {k: _mask_value(k, v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_value(key, v, depth + 1) for v in value]
    if isinstance(value, tuple):
        return tuple(_mask_value(key, v, depth + 1) for v in value)
    return value


def mask_pii_processor(logger: Any, method_name: str, event_dict: dict) -> dict:
    """structlog processor: mask phones / JIDs in every value of the line."""
    try:
        for k in list(event_dict.keys()):
            event_dict[k] = _mask_value(k, event_dict[k])
    except Exception as e:  # noqa: BLE001 — logging must never raise
        record_error("mask_pii_processor", e)
    return event_dict


# ── stdlib records + raw streams ─────────────────────────────────────────

def _wrap_record_factory() -> None:
    current = logging.getLogRecordFactory()
    if getattr(current, "_sq_pii_masked", False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = current(*args, **kwargs)
        try:
            # A structlog record carries its event dict as msg — the processor masks that one.
            if isinstance(record.msg, str):
                msg = record.getMessage()
                masked = mask_pii(msg)
                if masked != msg:
                    record.msg, record.args = masked, None
        except Exception as e:  # noqa: BLE001 — a bad %-format stays the handler's problem
            record_error("pii_record_factory", e)
        return record

    factory._sq_pii_masked = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)


class MaskingStream:
    """Text stream wrapper: every write() is masked; everything else passes through."""

    _sq_pii_masked = True

    def __init__(self, stream: Any):
        self._stream = stream

    def write(self, text: Any) -> Any:
        return self._stream.write(mask_pii(text))

    def flush(self) -> None:
        self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def is_masked_stream(stream: Any) -> bool:
    s = stream
    for _ in range(5):
        if s is None:
            return False
        if getattr(type(s), "_sq_pii_masked", False):
            return True
        s = vars(s).get("_stream") if hasattr(s, "__dict__") else None
    return False


def _wrap_streams() -> None:
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is not None and not is_masked_stream(stream):
            setattr(sys, name, MaskingStream(stream))


def _structlog_net() -> None:
    import structlog  # noqa: PLC0415

    procs = list(structlog.get_config().get("processors") or [])
    if any(p is mask_pii_processor for p in procs):
        return
    # Configured elsewhere without the net, or still on the defaults: add it
    # right before the renderer (the last processor) — same format, masked.
    procs.insert(max(len(procs) - 1, 0), mask_pii_processor)
    structlog.configure(processors=procs)


def install_pii_log_guard(*, structlog_net: bool = True, streams: bool = True) -> None:
    """Idempotent. Call once per process at startup (the agent via
    configure_logging; the arq worker in startup())."""
    steps = [("record_factory", _wrap_record_factory)]
    if structlog_net:
        steps.append(("structlog", _structlog_net))
    if streams:
        steps.append(("streams", _wrap_streams))
    for step, fn in steps:
        try:
            fn()
        except Exception as e:  # noqa: BLE001 — logging setup must never break startup
            record_error(f"install_pii_log_guard.{step}", e)
