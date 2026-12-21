"""v2/session_isolation.py — concurrent requests of ONE person stay isolated.

Incident 2026-11-08 (S-9ZMQFN, session 60103c05, Alex 13:32 UTC): a request
started in a Slack channel; while it ran, the same person typed a DIFFERENT
request top-level in her DM with the bot. Inbound routing looked up "the
person's active session" by (tenant, phone) only, so the DM message was routed
INTO the running channel request, and main._handle_v2_message overwrote the
session's chat_id with the DM. The final result card then resolved no thread
(anchor chat != session chat) and was posted top-level in the DM.

Owner decision (Alex 2026-11-08 14:00): concurrent sessions per user are fully
isolated; Squad never blocks, queues or gates concurrent requests on the same
project/files (overlap is the reviewer's responsibility).

  thread-scoped-routing (default on; alias kill strict-thread-routing off) Slack inbound
      routing by thread:
      a message inside a thread routes ONLY to the session anchored to that
      thread; a top-level message (DM or channel) is a NEW request — it never
      attaches to another running session of the same person. Implemented as
      ONE extra predicate on the active-session lookups that run with an
      inbound Slack message bound (request_anchor.bind_inbound): the session
      whose thread_ts is the message's thread root (a top-level message's root
      is its own ts, i.e. the session it just opened). Buttons / commands that
      carry a session or spec id keep resolving that id (no inbound filter on
      id lookups). WhatsApp / Telegram (no threads) and background jobs (no
      inbound message) keep the legacy per-person lookup.
      New Slack sessions carry their anchor + thread_ts from the INSERT, so the
      active-session unique guard (alembic 110: tenant, phone, thread) admits
      one running request per thread instead of one per person.
  session-chat-write-once (default on) a session's channel / chat_id are
      set at creation and never overwritten (an empty chat_id may be filled
      once). Every refused overwrite logs session.chat_overwrite_blocked
      {session, field, old, new, caller}.

Rollback: the flag = off. Never raises into callers.
"""
from __future__ import annotations

import os
import sys
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.session_isolation")

_OFF = {"0", "off", "false", "no", "disabled"}


def _on(name: str) -> bool:
    return (os.getenv(name, "on") or "on").strip().lower() not in _OFF


def strict_routing_enabled() -> bool:
    return True


def write_once_enabled() -> bool:
    return True


# ── Routing ───────────────────────────────────────────────────────────────

def _threaded(channel: str) -> bool:
    """The channel keeps one thread per request (ChannelAdapter.threads)."""
    import channels as _channels  # noqa: PLC0415
    return _channels.capability(channel or "", "threads")


def _inbound_channel() -> str:
    from v2 import request_anchor as _ra  # noqa: PLC0415
    ref = _ra.current_inbound()
    return str(getattr(ref, "channel", "") or "")


def inbound_root() -> str:
    """Slack thread root of the inbound message bound to this request context
    ('' = strict routing does not apply: flag off, anchors off, not Slack, or
    no inbound message, e.g. a background job or a button click)."""
    try:
        from v2 import request_anchor as _ra  # noqa: PLC0415
        ref = _ra.current_inbound()
        if ref is None or not _threaded(ref.channel):
            return ""
        return str(ref.root or "")
    except Exception as e:  # noqa: BLE001 — fail open to the legacy lookup
        _log.debug("isolation.inbound_root_failed", error=str(e)[:120])
        return ""


def _project_scope_iid() -> str:
    """The project (initiative) whose ONE Slack thread this message was typed
    in (initiatives/threads.bind_inbound), else ''. Project chats (kickoff /
    review / its steps) post into the project thread, not under their own
    anchor, so in that thread "this thread's session" = this project's."""
    try:
        from initiatives import threads as _pt  # noqa: PLC0415
        sc = _pt._scope.get()
        return str(sc.initiative_id or "") if sc is not None and sc.inbound else ""
    except Exception as e:  # noqa: BLE001
        _log.debug("isolation.project_scope_failed", error=str(e)[:120])
        return ""


def active_filter() -> tuple[str, tuple]:
    """Extra SQL predicate (+ params) for 'the person's active session' while
    an inbound Slack message is bound: only the session of THIS thread (in a
    project's thread: that project's session)."""
    root = inbound_root()
    if not root:
        return "", ()
    ch = _inbound_channel()
    iid = _project_scope_iid()
    if iid:
        return (" AND channel = %s AND (thread_ts = %s OR data->>'initiative_id' = %s)",
                (ch, root, iid))
    return " AND channel = %s AND thread_ts = %s", (ch, root)


def clar_filter() -> tuple[str, tuple]:
    """Same, for a pending clarification (anchored on data.anchor or thread_ts)."""
    root = inbound_root()
    if not root:
        return "", ()
    return (" AND channel = %s AND (thread_ts = %s OR data->'anchor'->>'root' = %s)",
            (_inbound_channel(), root, root))


def create_scope(channel: str, chat_id: str) -> tuple[str, tuple, dict]:
    """db.create_v2_session: (extra WHERE for the in-transaction 'already has an
    active session' probe, its params, {thread_ts, data} for the INSERT).

    Strict mode + a Slack session being created for an inbound message: the
    probe only matches a running session of the SAME thread, and the row is
    inserted with its anchor (data.anchor + thread_ts) so the unique guard
    (tenant, phone, thread) is decided at insert time. Otherwise ("", (), {}):
    the legacy one-per-person probe and an anchor stamped after insert."""
    try:
        if not _threaded(channel) or not inbound_root():
            return "", (), {}
        from v2 import request_anchor as _ra  # noqa: PLC0415
        cand = _ra.anchor_for_new_session(channel, chat_id or "")
        root = str((cand or {}).get("root") or "")
        if not root:
            return "", (), {}
        try:
            from v2.request_status import pending_status_for  # noqa: PLC0415
            st = pending_status_for(cand)
            if st:
                cand = {**cand, "status": st}
        except Exception as e:  # noqa: BLE001
            _log.debug("isolation.pending_status_failed", error=str(e)[:120])
        return (" AND channel = %s AND thread_ts = %s", (channel, root),
                {"thread_ts": root, "data": {"anchor": dict(cand)}})
    except Exception as e:  # noqa: BLE001 — legacy create on any failure
        _log.warning("isolation.create_scope_failed", error=str(e)[:160])
        return "", (), {}


# ── chat write-once ───────────────────────────────────────────────────────

_SKIP_FRAMES = ("db.py", "session_isolation.py", "session_manager.py", "session_guard.py")


def _caller() -> str:
    f = sys._getframe(1) if hasattr(sys, "_getframe") else None
    while f is not None:
        fn = f.f_code.co_filename.rsplit("/", 1)[-1]
        if fn not in _SKIP_FRAMES:
            return f"{fn}:{f.f_code.co_name}:{f.f_lineno}"
        f = f.f_back
    return "?"


def _current_chat(session_id: str) -> Optional[dict]:
    import db  # noqa: PLC0415
    with db.get_cursor() as cur:
        cur.execute("SELECT channel, chat_id FROM v2_sessions WHERE id = %s", (session_id,))
        row = cur.fetchone()
    return dict(row) if row else None


def guard_chat_write(session_id: str, fields: dict, *, current: Optional[dict] = None) -> dict:
    """db.update_v2_session: drop a write that would MOVE an existing session to
    another chat / channel. Returns the fields to apply (a copy when changed).
    An empty chat_id may be filled once. Never raises (fail open)."""
    if not fields or ("chat_id" not in fields and "channel" not in fields):
        return fields
    try:
        row = current if current is not None else _current_chat(session_id)
        if not row or not str(row.get("chat_id") or ""):
            return fields   # unknown row / not bound to a chat yet → set once
        out = dict(fields)
        for key in ("chat_id", "channel"):
            if key not in out:
                continue
            old, new = str(row.get(key) or ""), str(out.get(key) or "")
            if new == old or (key == "channel" and not old):
                continue
            out.pop(key)
            _log.warning("session.chat_overwrite_blocked", session=str(session_id)[:16],
                         field=key, old=old, new=new, caller=_caller())
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("isolation.write_guard_failed", error=str(e)[:160])
        return fields


def orphan_key(phone: str, tenant_id: str) -> str:
    """i18n key for a bare approve / cancel that matched no session. With strict
    routing, a top-level "cancel" while the person HAS a running request
    elsewhere must not say "no active task" (untrue) — it says where to act."""
    if not inbound_root() or not phone or not tenant_id:
        return "orphan_approval_no_session"
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute("SELECT 1 FROM v2_sessions WHERE tenant_id = %s "
                        "AND (phone = %s OR owner_phone = %s) "
                        "AND state NOT IN ('completed', 'expired', 'failed', 'cancelled', 'closed') "
                        "LIMIT 1", (tenant_id, phone, phone))
            running = cur.fetchone() is not None
    except Exception as e:  # noqa: BLE001
        _log.debug("isolation.orphan_lookup_failed", error=str(e)[:120])
        running = False
    return "orphan_reply_in_thread" if running else "orphan_approval_no_session"


def note_isolated(phone: str, tenant_id: str) -> None:
    """Strict routing found no session for this thread: if the legacy per-person
    lookup WOULD have attached the message to a running request, say so once
    (routing.strict_isolated) — the post-deploy measure of the behaviour change
    (Slack does not record whether a past message was typed in a thread)."""
    root = inbound_root()
    if not root or not phone or not tenant_id:
        return
    try:
        import db  # noqa: PLC0415
        from v2 import request_anchor as _ra  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute("SELECT id, state, chat_id, thread_ts FROM v2_sessions WHERE tenant_id = %s "
                        "AND (phone = %s OR owner_phone = %s) AND left(id, 5) <> 'clar_' "
                        "AND state NOT IN ('completed', 'expired', 'failed', 'cancelled', 'closed') "
                        "ORDER BY created_at DESC LIMIT 1", (tenant_id, phone, phone))
            row = cur.fetchone()
        if not row:
            return
        ref = _ra.current_inbound()
        _log.info("routing.strict_isolated", legacy_session=str(row["id"])[:16], legacy_state=row["state"],
                  same_chat=bool(ref and ref.chat_id == (row.get("chat_id") or "")),
                  in_thread=bool(ref and ref.thread_root))
    except Exception as e:  # noqa: BLE001
        _log.debug("isolation.note_failed", error=str(e)[:120])


def _root_of(session: Optional[dict]) -> str:
    from v2.request_anchor import anchor_of  # noqa: PLC0415
    a = anchor_of(session) or {}
    return str(a.get("root") or (session or {}).get("thread_ts") or "")


def same_thread(a: Optional[dict], b: Optional[dict]) -> bool:
    """Two sessions belong to the same request thread (Slack). Non-Slack (no threads) or flag
    off → True (legacy comparison)."""
    ca, cb = (a or {}).get("channel") or "", (b or {}).get("channel") or ""
    if ca != cb or not _threaded(ca):
        return True
    ra_, rb_ = _root_of(a), _root_of(b)
    return bool(ra_) and ra_ == rb_


def closed_note(lang: str, target: dict) -> str:
    """'That plan is closed' — never a pointer to another thread's request. When the same
    thread has open questions: 'I have N questions for you first (in this thread)'."""
    from v2.request_scope import open_questions_in_thread  # noqa: PLC0415
    n = open_questions_in_thread(target)
    if (lang or "").startswith("ar"):
        msg = "ℹ️ هالخطة مسكّرة، فما عملت شي عليها."
        return msg + (f" عندي {n} أسئلة إلك أول، هون بنفس الـ thread." if n else "")
    msg = "ℹ️ That plan is closed, so I didn't act on it."
    if n:
        msg += f" I have {n} question{'s' if n != 1 else ''} for you first, here in this thread."
    return msg


__all__ = ["strict_routing_enabled", "write_once_enabled",
           "inbound_root", "active_filter", "clar_filter", "create_scope", "guard_chat_write",
           "orphan_key", "note_isolated", "same_thread", "closed_note"]
