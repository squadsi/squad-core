"""v2/command_reply.py — a command's asynchronous reply lands where the command was issued.

Live case 2026-11-09 12:41 (ASK-ZMGHRF, forensic-ask-2026-11-09): an English /sq-ask in the
asker's Slack DM was answered, but the answer was posted INSIDE the thread of an unrelated,
day-old clarification session (awaiting_clarification) and translated to that session's
language (Arabic). cmd_ask sends its answer with a plain wa_send (no session);
customer_outbound.prepare -> request_anchor.resolve_session_sync then fell back to "the
recipient's most recent session in this chat (48 h)" and resolve_for_send / session_lang used
that session's thread + language.

cmd-reply-in-place (default on; rollback = off, env or feature_flags row, no restart):
the background part of a command (/ask, /analyze, /build, /feature, /epic, /hunter) runs inside
a CommandScope:

  * WHERE  — the chat the command came from. Slack slash commands cannot run in threads → top
             level; a command typed as a message INSIDE a Slack thread replies in that thread
             (the inbound thread root). WhatsApp / Telegram: no reply quote, top level.
  * WHOSE  — never another request's session: the 48 h "most recent session in this chat"
             fallback is off; only a session the command itself created (created_at >= the
             command's start, e.g. /build's spec session) may carry its messages.
  * LANG   — the language of the command's own text (question), the caller's stored
             language as fallback — never a stale session's language. Text the handler already
             produced in that language is not machine-translated again.
  * LOG    — one 'cmd.reply_posted' line per send: command, channel, chat, thread, session
             (or none), lang.

Never raises into callers; any failure = legacy behaviour.
"""
from __future__ import annotations

import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.command_reply")

_OFF = ("0", "off", "false", "no", "disabled")
# Clock-skew margin between the app host and the DB when deciding "created by this command".
_CREATED_MARGIN_S = 5.0


def enabled() -> bool:
    return True


@dataclass(frozen=True)
class CommandScope:
    command: str
    channel: str
    chat_id: str
    thread_ts: str = ""       # Slack thread the command was typed in ('' = top level)
    lang: str = ""            # reply language (question language > stored language)
    started_at: float = 0.0   # epoch seconds; sessions created after this belong to the command

    def thread_anchor(self) -> Optional[dict]:
        """A thread-only anchor (no msg_id → no status reactions) for the command's thread."""
        if not self.thread_ts or not _threaded(self.channel):
            return None
        return {"channel": self.channel, "chat_id": self.chat_id, "root": self.thread_ts,
                "msg_id": "", "command": self.command}


def _threaded(channel: str) -> bool:
    import channels as _channels  # noqa: PLC0415
    return _channels.capability(channel or "", "threads")


_scope: ContextVar[Optional[CommandScope]] = ContextVar("sq_command_scope", default=None)


def current() -> Optional[CommandScope]:
    return _scope.get()


def _inbound_thread(channel: str, chat_id: str) -> str:
    """The Slack thread root of the inbound message this command was typed in ('' when the
    command was typed top-level, is a slash command, or the channel has no threads)."""
    try:
        from v2 import request_anchor as _ra  # noqa: PLC0415
        ref = _ra.current_inbound()
        if ref is None or ref.channel != (channel or "") or not _threaded(channel):
            return ""
        if ref.chat_id and chat_id and ref.chat_id != str(chat_id):
            return ""
        return str(ref.thread_root or "")
    except Exception as e:  # noqa: BLE001
        _log.debug("command_reply.inbound_thread_failed", error=type(e).__name__)
        return ""


def begin(command: str, channel: str, chat_id: str, lang: str = "") -> Optional[CommandScope]:
    """Enter the scope for the CURRENT task (call at the top of the command's background
    coroutine — asyncio tasks own a context copy, so it never leaks to the caller)."""
    try:
        if not enabled():
            return None
        ch = (channel or "web").lower()
        sc = CommandScope(command=(command or "").lstrip("/")[:40], channel=ch,
                          chat_id=str(chat_id or ""), thread_ts=_inbound_thread(ch, chat_id),
                          lang=(lang or "").lower(), started_at=time.time())
        _scope.set(sc)
        return sc
    except Exception as e:  # noqa: BLE001
        _log.warning("command_reply.begin_failed", error=type(e).__name__)
        return None


def set_lang(lang: str) -> None:
    """Refine the reply language once the caller (stored language) is known."""
    sc = _scope.get()
    if sc is not None and lang:
        _scope.set(replace(sc, lang=lang.lower()))


def owns_session(session: Optional[dict]) -> bool:
    """True when the session was created by the running command (after its start)."""
    sc = _scope.get()
    if sc is None or not session:
        return False
    ca = session.get("created_at")
    try:
        ts = ca.timestamp() if hasattr(ca, "timestamp") else float(ca)
    except (TypeError, ValueError) as e:
        _log.debug("command_reply.created_at_unreadable", error=type(e).__name__)
        return False
    return ts >= sc.started_at - _CREATED_MARGIN_S


def created_after_sql() -> tuple[str, tuple]:
    """SQL predicate (+ params) restricting a session lookup to the command's own sessions."""
    sc = _scope.get()
    if sc is None:
        return "", ()
    return " AND created_at >= to_timestamp(%s)", (sc.started_at - _CREATED_MARGIN_S,)


def log_posted(*, channel: str, chat_id: str | None, thread: str | None, session_id: str,
               lang: str, handle) -> None:
    sc = _scope.get()
    if sc is None:
        return
    try:
        _log.info("cmd.reply_posted", command=sc.command, channel=channel or "",
                  chat=str(chat_id or ""), thread=str(thread or "") or "top-level",
                  session=session_id or "none", lang=lang or sc.lang or "",
                  ok=handle is not None)
    except Exception as e:  # noqa: BLE001
        _log.debug("command_reply.log_failed", error=type(e).__name__)


# ── question language ─────────────────────────────────────────────────────

_TR_CHARS = re.compile(r"[ğĞşŞıİ]")
_AR_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]")
_LATIN_LANGS = ("tr", "es", "fr", "de")


def question_lang(text: str) -> str:
    """Language the question is WRITTEN in ('' when there is nothing to judge).

    Arabic vs Latin by the >=80 % script rule (v2.feature_design_state.reply_language — a stray
    Arabic word does not flip an English question); a Latin question is then told apart from
    English by its marker words (v2.language_layer.detect_language) or Turkish-only letters
    (ğ ş ı İ), so a Turkish question gets a Turkish answer instead of English."""
    s = text or ""
    if not any(c.isalpha() for c in s):
        return ""
    try:
        from v2.feature_design_state import reply_language  # noqa: PLC0415
        base = reply_language(s)
    except Exception as e:  # noqa: BLE001
        _log.debug("command_reply.script_lang_failed", error=type(e).__name__)
        base = ""
    if base == "ar":
        return "ar"
    try:
        from v2.language_layer import detect_language  # noqa: PLC0415
        latin = (detect_language(_AR_RE.sub(" ", s)) or "").strip().lower()
    except Exception as e:  # noqa: BLE001
        _log.debug("command_reply.latin_lang_failed", error=type(e).__name__)
        latin = ""
    if latin in _LATIN_LANGS:
        return latin
    if len(_TR_CHARS.findall(s)) >= 2:
        return "tr"
    return base or "en"
