"""v2/request_anchor.py — every bot message about a request is a REPLY to the
customer's ORIGINAL message.

Product-owner requirement (2026-10-20): Slack replies go in the thread of the
customer's original message (thread_ts = that message's ts), WhatsApp replies
quote it (context.message_id), Telegram replies use reply_to_message_id. No
top-level bot message for an existing request.

Before this module the Slack path threaded under the bot's OWN first message
(shared._slack_send saved the first SENT ts as session.thread_ts), so the ack
landed top-level and the "thread" hung off a bot bubble; WhatsApp/Telegram had
no reply linkage at all; and any message sent for a session that was no
longer "active" (late PR / honesty notices after close) went top-level.

Mechanics:
  * bind_inbound() — called once per inbound message (main /message) with the
    channel-native id of the customer's message (+ its Slack thread root).
    Stored in a ContextVar, so everything that runs for this request —
    including asyncio.create_task children — sees it.
  * stamp_session() — persists the anchor on the session at intake
    (data.anchor + thread_ts for Slack). Write-once: a session's anchor never
    moves, so later answers typed top-level still reply under the original.
  * inherit_from() — a clarification session hands its anchor to the spec
    session the answer creates (the answer may be a new top-level message).
  * bind_session() — pipeline/background entry points mark which session the
    current task works for, so its messages thread correctly even after the
    session closed or while the customer already opened another request.
  * resolve_for_send() — what shared.wa_send uses to pick the anchor.

.
"""
from __future__ import annotations

import os
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Optional

from observability.logging import get_logger
from v2.states import SESSION_TERMINAL

_log = get_logger("squadcode.request_anchor")

_TERMINAL = SESSION_TERMINAL | frozenset({"closed"})


@dataclass(frozen=True)
class InboundRef:
    channel: str
    chat_id: str
    message_id: str          # the customer's message (Slack ts / wamid / TG id)
    thread_root: str = ""    # Slack: thread parent ts when the msg is a reply

    @property
    def root(self) -> str:
        return self.thread_root or self.message_id

    def as_anchor(self) -> dict:
        a = {"channel": self.channel, "chat_id": self.chat_id,
             "msg_id": self.root, "root": self.root}
        lang = _inbound_lang.get()
        if lang:
            a["lang"] = lang
        return a


_inbound: ContextVar[Optional[InboundRef]] = ContextVar("sq_inbound_ref", default=None)
_session_ctx: ContextVar[str] = ContextVar("sq_outbound_session", default="")
_inherit: ContextVar[Optional[dict]] = ContextVar("sq_anchor_inherit", default=None)
_inbound_lang: ContextVar[str] = ContextVar("sq_inbound_lang", default="")


def set_inbound_lang(lang: str) -> None:
    """Language of the inbound message; a session stamped in this context
    locks it as the request language (reply in the FIRST message's language)."""
    if lang:
        _inbound_lang.set(lang)


def bind_inbound(channel: str, chat_id: str, message_id: str | None,
                 thread_ts: str | None = None) -> None:
    """Record the customer's inbound message for this request context."""
    mid = str(message_id or "").strip()
    if not mid:
        return
    root = str(thread_ts or "").strip()
    if root == mid:
        root = ""
    _inbound.set(InboundRef((channel or "web").lower(), str(chat_id or ""), mid, root))


def _threaded(channel: str) -> bool:
    import channels as _channels  # noqa: PLC0415
    return _channels.capability(channel, "threads")


def current_inbound() -> Optional[InboundRef]:
    return _inbound.get()


def bind_session(session_id: str | None) -> None:
    if session_id:
        _session_ctx.set(str(session_id))


def current_session_id() -> str:
    return _session_ctx.get()


def inherit_from(session: Optional[dict]) -> None:
    """The next session created in this context takes the anchor of session."""
    a = anchor_of(session)
    if a and not a.get("legacy"):
        _inherit.set(dict(a))


def _data(session: Optional[dict]) -> dict:
    d = (session or {}).get("data") or {}
    if isinstance(d, str):
        import json
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.debug("anchor.bad_session_data", error=str(e)[:80])
            d = {}
    return d if isinstance(d, dict) else {}


def anchor_of(session: Optional[dict]) -> Optional[dict]:
    """The persisted anchor of a session ({channel, chat_id, msg_id, root,
    status?}) or None. Legacy Slack sessions only carry thread_ts (often the
    bot's own first message) — returned as a thread-only anchor (no msg_id, so
    no status reactions are attempted on a bot message)."""
    if not session:
        return None
    a = _data(session).get("anchor")
    if isinstance(a, dict) and a.get("root"):
        return a
    ts = (session or {}).get("thread_ts")
    if ts and _threaded(session.get("channel") or ""):
        return {"channel": session.get("channel"), "chat_id": session.get("chat_id") or "",
                "root": ts, "msg_id": "", "legacy": True}
    return None


def chat_matches(anchor: Optional[dict], channel: str, chat_id: str | None) -> bool:
    if not anchor:
        return False
    if (anchor.get("channel") or "") != (channel or "web"):
        return False
    a_chat = str(anchor.get("chat_id") or "")
    return not a_chat or not chat_id or a_chat == str(chat_id)


def _candidate_anchor(channel: str, chat_id: str) -> Optional[dict]:
    inh = _inherit.get()
    if inh and chat_matches(inh, channel, chat_id):
        return dict(inh)
    ref = _inbound.get()
    if ref and ref.channel == (channel or "web") and (
            not chat_id or not ref.chat_id or ref.chat_id == str(chat_id)):
        return ref.as_anchor()
    return None


def anchor_for_new_session(channel: str, chat_id: str) -> Optional[dict]:
    """Anchor a session being created right now should carry, if any."""
    return _candidate_anchor(channel, chat_id)


def stamp_session(session: Optional[dict]) -> Optional[dict]:
    """Persist the request anchor on the session (write-once). Returns the
    anchor in effect. Never raises."""
    if not session:
        return anchor_of(session)
    existing = anchor_of(session)
    if existing:
        return existing
    cand = _candidate_anchor(session.get("channel") or "", session.get("chat_id") or "")
    if not cand and _session_ctx.get() and _session_ctx.get() != session.get("id"):
        # Background job (no inbound message): a session opened while working
        # for another one (e.g. a clarification raised by the spec-gen job)
        # belongs to the same request → same anchor.
        try:
            import db
            parent = anchor_of(db.get_v2_session_by_id(_session_ctx.get()))
            if parent and chat_matches(parent, session.get("channel") or "",
                                       session.get("chat_id") or ""):
                cand = dict(parent)
        except Exception as e:  # noqa: BLE001
            _log.debug("anchor.parent_lookup_failed", error=str(e)[:120])
    if not cand:
        return None
    try:
        from v2.request_status import pending_status_for
        st = pending_status_for(cand)
        if st:
            cand["status"] = st
    except Exception as e:  # noqa: BLE001
        _log.debug("anchor.pending_status_failed", error=str(e)[:120])
    fields: dict = {"data": {"anchor": cand}}
    if _threaded(cand.get("channel") or ""):
        fields["thread_ts"] = cand["root"]
    try:
        import db
        db.update_v2_session(session["id"], **fields)
        if not isinstance(session.get("data"), dict):
            session["data"] = {}
        session["data"]["anchor"] = cand
        if "thread_ts" in fields:
            session["thread_ts"] = fields["thread_ts"]
    except Exception as e:  # noqa: BLE001
        _log.warning("anchor.stamp_failed", session=str(session.get("id"))[:16],
                     error=str(e)[:160])
        return None
    return cand


def _recipient_owns(session: dict, recipient: str) -> bool:
    if not recipient:
        return False
    if recipient in (session.get("phone"), session.get("owner_phone")):
        return True
    return recipient in (session.get("contributors") or [])


def resolve_session_sync(recipient: str, channel: str, chat_id: str | None) -> Optional[dict]:
    """The session an outbound message to recipient on chat_id is about.
    SYNC (DB) — call via asyncio.to_thread.

    1. The session bound to this task (bind_session), when the recipient is
       its requester and it lives in the same chat.
    2. Else the recipient's most recent session in this very chat (non-
       terminal first, then the newest closed one within 48h — late PR /
       honesty notices after close must still thread). Scoped by chat id,
       which is workspace-unique on Slack, so no cross-tenant pick."""
    import db
    from v2 import command_reply as _cr
    cmd = _cr.current()   # a command's reply never joins another request
    sid = _session_ctx.get()
    if sid:
        try:
            s = db.get_v2_session_by_id(sid)
            if s and _recipient_owns(s, recipient) and (
                    (s.get("channel") or "") == channel
                    and (not chat_id or not s.get("chat_id") or s.get("chat_id") == chat_id)) and (
                    cmd is None or _cr.owns_session(s)):
                return s
        except Exception as e:  # noqa: BLE001
            _log.debug("anchor.bound_session_lookup_failed", error=str(e)[:120])
    chat = chat_id or recipient
    # while a Slack message is being handled, "the
    # session in this chat" is the one of ITS thread — never another running
    # request of the same person in the same DM / channel.
    from v2.session_isolation import active_filter
    xf, xp = active_filter()
    # Command scope: only a session the command itself created (/build's spec session);
    # /ask and /analyze create none → no fallback at all (reply top-level / own thread).
    cf, cp = _cr.created_after_sql() if cmd is not None else ("", ())
    # A message typed IN a thread already pins its own session (xf) — staleness is moot there.
    sf, sp = stale_fallback_filter() if not xf else ("", ())
    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"""
                SELECT * FROM v2_sessions
                 WHERE (phone = %s OR owner_phone = %s)
                   AND channel = %s AND chat_id = %s
                   AND updated_at > now() - interval '48 hours'{xf}{cf}{sf}
                 ORDER BY (state <> ALL(%s)) DESC, updated_at DESC
                 LIMIT 1
                """,
                (recipient, recipient, channel, chat, *xp, *cp, *sp, sorted(_TERMINAL)),
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:  # noqa: BLE001
        _log.debug("anchor.session_lookup_failed", error=str(e)[:120])
        return None


# ── anchor-fallback-skip-stale (2026-11-09, forensic-ask ASK-ZMGHRF) ─────────────
# The 48 h fallback above picked a day-old clarification session parked on the customer
# (awaiting_clarification) for an UNRELATED send (an /ask answer) → the answer went into that
# request's thread, in its language. A session parked on the person for more than
# SQ_ANCHOR_FALLBACK_STALE_HOURS (default 2) is no longer "the conversation in this chat":
# the fallback skips it. Sends bound to that session (bind_session / bind_job — its own
# reminders, resumes, cards) are unaffected (step 1 above). Rollback: flag = off.
STALE_PARKED_STATES = ("awaiting_clarification", "waiting_for_continue_or_new",
                       "waiting_for_clarification")


def _stale_skip_enabled() -> bool:
    return True


def _stale_hours() -> float:
    try:
        h = float(os.getenv("SQ_ANCHOR_FALLBACK_STALE_HOURS", "2") or 2)
    except ValueError as e:
        _log.debug("anchor.stale_hours_bad", error=type(e).__name__)
        h = 2.0
    return h if h > 0 else 2.0


def stale_fallback_filter() -> tuple[str, tuple]:
    """SQL predicate (+ params): the fallback never picks a session parked on the person
    longer than the stale window. ('', ()) when the flag is off."""
    if not _stale_skip_enabled():
        return "", ()
    return (" AND NOT (state = ANY(%s) AND updated_at < now() - make_interval(secs => %s))",
            (list(STALE_PARKED_STATES), _stale_hours() * 3600.0))


def resolve_for_send(session: Optional[dict], channel: str,
                     chat_id: str | None) -> Optional[dict]:
    """Anchor to reply under for an outbound message, or None (top-level)."""
    from v2 import command_reply as _cr
    cmd = _cr.current()
    if cmd is not None and not session:
        # a command reply with no session of its own goes where the
        # command was issued — its Slack thread when typed in one, else top-level. Never the
        # inbound message's own thread or another request's anchor.
        a = cmd.thread_anchor()
        return a if a and chat_matches(a, channel, chat_id) else None
    a = anchor_of(session)
    cand = _candidate_anchor(channel, chat_id or "")
    if a and chat_matches(a, channel, chat_id):
        # A CLOSED session's thread is only right for its own late notices;
        # a fresh inbound top-level message is a new request -> its own anchor.
        terminal = (session.get("state") or "") in _TERMINAL
        if terminal and cand and cand.get("root") != a.get("root"):
            return cand
        return a
    if cand and session and not anchor_of(session) and (
            (session.get("state") or "") not in _TERMINAL):
        # An active session that predates its anchor (created by a path that
        # did not stamp) — adopt the inbound anchor now.
        stamped = stamp_session(session)
        return stamped or cand
    return cand


def thread_guard_mode() -> str:
    return "on"


def guard_target(session: Optional[dict], channel: str, chat_id: str | None,
                 thread_ts: str | None) -> Optional[dict]:
    """PURE. The request's anchor when this send would leave the request's thread, else None:
    a real (non-legacy) anchor on this channel, in ANOTHER chat than the caller's, and the
    send has no thread of its own (= it would land top-level in the caller's chat)."""
    a = anchor_of(session)
    if not a or a.get("legacy") or not a.get("root") or thread_ts:
        return None
    if (a.get("channel") or "") != (channel or ""):
        return None
    a_chat, chat = str(a.get("chat_id") or ""), str(chat_id or "")
    if not a_chat or not chat or a_chat == chat:
        return None
    return a


def apply_thread_guard(session: Optional[dict], channel: str, chat_id: str | None,
                       thread_ts: str | None, *, force_thread: bool = False) -> tuple:
    """(chat, thread_ts) to post with. Never raises (any failure → unchanged)."""
    try:
        mode = thread_guard_mode()
        if force_thread or mode == "off":
            return chat_id, thread_ts
        a = guard_target(session, channel, chat_id, thread_ts)
        if not a:
            return chat_id, thread_ts
        fields = {"session": str((session or {}).get("id") or ""), "caller_chat": str(chat_id or ""),
                  "anchor_chat": str(a.get("chat_id") or ""), "thread": str(a.get("root") or ""),
                  "channel": channel, "mode": mode}
        if mode == "shadow":
            _log.warning("thread_guard_would_redirect", **fields)
            return chat_id, thread_ts
        _log.warning("thread_guard_redirect", **fields)
        return str(a["chat_id"]), str(a["root"])
    except Exception as e:  # noqa: BLE001
        _log.warning("thread_guard_failed", error=type(e).__name__)
        return chat_id, thread_ts


def log_chat_post(path: str, *, channel: str | None, thread_ts: str | None, resp,
                   session_id: str = "") -> None:
    """ONE 'chat_post' line per chat post: ts + thread_ts + channel (never the
    text) — the 60103c05 post could not be proven from records. No behaviour change."""
    try:
        r = resp if isinstance(resp, dict) else {}
        _log.info("chat_post", path=path, ok=bool(r.get("ok")), ts=str(r.get("ts") or ""),
                  thread_ts=str(thread_ts or ""), channel=str(r.get("channel") or channel or ""),
                  session=str(session_id or ""), error=str(r.get("error") or ""))
    except Exception as e:  # noqa: BLE001
        _log.debug("chat_post_log_failed", error=type(e).__name__)
