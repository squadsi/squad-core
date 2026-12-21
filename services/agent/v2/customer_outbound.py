"""v2/customer_outbound.py — the customer-facing policy layer every push goes
through (shared.wa_send). One place decides, per message:

  1. WHERE   — the request anchor (v2.request_anchor): reply under the
               customer's original message (Slack thread / WA quote / TG reply).
  2. WHETHER — status-only bubbles become a reaction swap on that message
               (v2.request_status) and are not sent as text.
  3. HOW     — rendered for the reader (v2.audience): plain business language
               for non-technical users, the language of the request's first
               message for everyone.

Every step degrades to the legacy behaviour on any failure: the message is
then sent as-is, top-level — a customer never gets silence because a policy
lookup failed.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Optional

from observability.logging import get_logger
from v2 import audience as _aud
from v2 import request_anchor as _ra
from v2 import request_status as _rs

_log = get_logger("squadcode.customer_outbound")



def _cap(channel: str, name: str) -> bool:
    import channels as _channels  # noqa: PLC0415
    return _channels.capability((channel or "").lower(), name)


@dataclass
class Prepared:
    text: Optional[str]                 # None → suppressed (status shown as reaction)
    session: Optional[dict] = None
    anchor: Optional[dict] = None
    lang: str = ""                      # language the text was rendered for ('' = untouched)

    @property
    def reply_to(self) -> Optional[str]:
        a = self.anchor or {}
        return (a.get("root") or a.get("msg_id") or None) if a else None

    @property
    def session_id(self) -> str:
        return (self.session or {}).get("id") or ""


def session_lang(session: Optional[dict], anchor: Optional[dict] = None) -> str:
    """Language of the request's FIRST message (locked on the anchor), else
    the session's persisted [lang:xx] tag, else en."""
    lang = ((anchor or {}).get("lang") or "").strip()
    if not lang and session:
        lang = (_ra.anchor_of(session) or {}).get("lang") or ""
    if not lang and session:
        from v2.orchestration.session_manager import parse_session_lang
        lang = parse_session_lang(session.get("context_summary") or "")
    from v2 import owner_final as _of  # noqa: PLC0415 — owner-chat-owner-lang
    return _of.owner_lang(session, lang or "en")


def locked_lang(session: Optional[dict], detected: str) -> str:
    """For main's per-message detector: once a request has a first-message
    language, a later short Latin reply ("ok go") must not flip the whole
    conversation to English."""
    a = _ra.anchor_of(session) or {}
    return a.get("lang") or detected


_proj_cache: dict[str, tuple[float, tuple[str, ...]]] = {}


def _project_names(tenant_id: str) -> tuple[str, ...]:
    if not tenant_id:
        return ()
    hit = _proj_cache.get(tenant_id)
    if hit and time.monotonic() - hit[0] < 300:
        return hit[1]
    names: tuple[str, ...] = ()
    try:
        from identity.resolver import load_json
        names = tuple(sorted({
            str(p.get("name") or "").strip()
            for p in (load_json("projects") or {}).values()
            if isinstance(p, dict) and str(p.get("tenant_id") or "") == tenant_id
            and str(p.get("name") or "").strip()}))
    except Exception as e:  # noqa: BLE001
        _log.debug("outbound.project_names_failed", error=str(e)[:120])
    _proj_cache[tenant_id] = (time.monotonic(), names)
    return names


def _anchor_is_sessions(anchor: Optional[dict], session: Optional[dict]) -> bool:
    own = _ra.anchor_of(session)
    return bool(anchor and own and own.get("root") == anchor.get("root"))


async def prepare(recipient: str, message: str, channel: str,
                  chat_id: str | None) -> Prepared:
    """Apply anchor + status + audience policy to one outbound message."""
    channel = (channel or "web").lower()
    if not _cap(channel, "person_chat") or not message:
        return Prepared(message)
    if _aud._APPROVER_RE.search(message):
        # A message to an APPROVER about someone else's request — not part of
        # the recipient's own request thread; leave it exactly as written.
        return Prepared(message)
    try:
        session = await asyncio.to_thread(
            _ra.resolve_session_sync, recipient, channel, chat_id or recipient)
        anchor = await asyncio.to_thread(
            _ra.resolve_for_send, session, channel, chat_id or recipient)
    except Exception as e:  # noqa: BLE001
        _log.warning("outbound.anchor_failed", error=str(e)[:160])
        session, anchor = None, None

    status, suppress, force = _rs.classify(message)
    if status or suppress:
        try:
            if status:
                shown = await _rs.set_status(
                    anchor, status, recipient=recipient, channel=channel,
                    chat_id=chat_id, force=force,
                    session_id=(session or {}).get("id")
                    if _anchor_is_sessions(anchor, session) else None)
            else:
                shown = bool(anchor and anchor.get("msg_id")
                             and (anchor.get("status") or _rs.pending_status_for(anchor)))
            if suppress and shown:
                _log.info("outbound.status_as_reaction", channel=channel,
                          status=status or "-", chars=len(message))
                return Prepared(None, session, anchor)
        except Exception as e:  # noqa: BLE001
            _log.warning("outbound.status_failed", error=str(e)[:160])

    if session and _has_slots(message):
        message = await _localize_slots(message, session)
    text = message
    lang = ""
    _dnt_tok = None
    try:
        tenant_id = (session or {}).get("tenant_id") or ""
        from v2 import language_layer as _ll  # noqa: PLC0415 — owner-dnt-names
        _dnt_tok = _ll.bind_dnt_names(_project_names(tenant_id))
        level = await asyncio.to_thread(_aud.level_for, recipient, tenant_id or None)
        from v2 import command_reply as _cr  # noqa: PLC0415
        cmd = _cr.current()
        if cmd is not None and not session:
            # a command's own reply is already written in the question's
            # language (cmd.lang) — never re-localized to some session's language; only the
            # plain-language rewrite for non-technical readers, in that same language.
            lang = cmd.lang or "en"
            if level == _aud.NON_TECHNICAL:
                text = await _aud.render(message, lang=lang, level=level,
                                         project_names=_project_names(tenant_id))
        else:
            lang = session_lang(session, anchor)
            text = await _aud.render(
                message, lang=lang, level=level,
                project_names=_project_names(tenant_id))
    except Exception as e:  # noqa: BLE001
        _log.warning("outbound.render_failed", error=str(e)[:160])
        text = message
    finally:
        if _dnt_tok is not None:
            from v2 import language_layer as _ll  # noqa: PLC0415
            _ll.reset_dnt_names(_dnt_tok)
    return Prepared(text, session, anchor, lang)


def _has_slots(text: str) -> bool:
    try:
        from v2 import card_sentences as _cs  # noqa: PLC0415
        return isinstance(text, str) and _cs.SLOT_START in text
    except Exception as e:  # noqa: BLE001
        _log.debug("outbound.slots_check_failed", error=type(e).__name__)
        return False


async def _localize_slots(text: str, session: Optional[dict]) -> str:
    """plan-card-owner (Alex 2026-11-25): a card built from card_sentences slots (the plan card) is rendered here,
    once, in the request's stored language + the reader's dialect — fixed sentences from templates, Arabic slots
    through the register pass. Off = the slots are only stripped (the English card, translated as before)."""
    try:
        from v2 import card_sentences as _cs  # noqa: PLC0415
        from v2 import plan_card_owner as _pco  # noqa: PLC0415
        if not _pco.on(str((session or {}).get("tenant_id") or "")):
            return _cs.strip(text)
        return await _cs.localize_for(text, session)
    except Exception as e:  # noqa: BLE001
        _log.warning("outbound.localize_slots_failed", error=type(e).__name__)
        return text


def status_only(channel: str, text: str) -> bool:
    """True for a returned Slack reply that is a pure status bubble ("Already
    processing…"): main must NOT translate it first — shared.wa_send has to
    recognise it (English catalogue) to turn it into the reaction instead."""
    if not _cap(channel, "replies_via_send"):
        return False
    return _rs.classify(text or "")[1]


def bind_inbound_message(msg, channel: str, chat_id: str) -> None:
    """main /message entry: remember the customer's message id (+ Slack
    thread root) for this request context. Never raises."""
    try:
        _ra.bind_inbound(channel, chat_id, getattr(msg, "message_id", None),
                         getattr(msg, "thread_ts", None))
    except Exception as e:  # noqa: BLE001
        _log.debug("outbound.bind_inbound_failed", error=str(e)[:120])
    try:   # replies to what the owner just wrote are conversation, never diverted
        from v2 import owner_minimal as _om  # noqa: PLC0415
        _om.mark_inbound()
    except Exception as e:  # noqa: BLE001
        _log.debug("outbound.owner_minimal_mark_failed", error=type(e).__name__)
    # CHAT-UX P2: a WhatsApp decision-card button ('sqa:<id>:<key>') — taken
    # by chat.pending before any other routing (never the spec flow).
    try:
        from chat.typed import bind_action  # noqa: PLC0415
        bind_action(getattr(msg, "action", None) or "")
    except Exception as e:  # noqa: BLE001
        _log.warning("outbound.chat_action_bind_failed", error=str(e)[:120])
    # Projects (2026-10-30): typed IN a project's thread → that project's scope
    # (replies stay in the thread; a typed answer reaches its question card).
    if getattr(msg, "thread_ts", None) and _cap(channel, "threads"):
        from initiatives import threads  # noqa: PLC0415
        threads.bind_inbound(getattr(msg, "tenant_id", None) or "", channel, chat_id,
                             getattr(msg, "thread_ts", None) or "",
                             getattr(msg, "message_id", None) or "")


def bind_request(phone: str, tenant_id: str | None, detected_lang: str,
                 session: Optional[dict]) -> str:
    """main._handle_v2_message, after language detection: bind the reader's
    audience (for LLM prompts) and the request language, and return the
    language to use — the request's FIRST-message language when it has one.
    SYNC (one cached DB read)."""
    lang = detected_lang
    try:
        lang = locked_lang(session, detected_lang)
        _ra.set_inbound_lang(lang)
        _aud.bind(_aud.level_for(phone, tenant_id))
    except Exception as e:  # noqa: BLE001
        _log.debug("outbound.bind_request_failed", error=str(e)[:120])
    return lang


def bind_job(session_id: str, tenant_id: str | None = None) -> None:
    """Background job entry (spec-gen worker, pipelines): the messages this
    task sends are about session_id, and LLM-written customer texts target
    its requester's audience. SYNC, never raises."""
    try:
        _ra.bind_session(session_id)
        import db
        s = db.get_v2_session_by_id(session_id) or {}
        from v2 import language_layer as _ll  # noqa: PLC0415 — owner-dnt-names for this job's texts
        _ll.bind_dnt_names(_project_names(str(tenant_id or s.get("tenant_id") or "")))
        if s.get("phone"):
            _aud.bind(_aud.level_for(s["phone"], tenant_id or s.get("tenant_id")))
    except Exception as e:  # noqa: BLE001
        _log.debug("outbound.bind_job_failed", error=str(e)[:120])


async def render_reply(phone: str, tenant_id: str | None, channel: str,
                       text: str, lang: str) -> str:
    """Audience pass for a RETURNED reply (main /message). Slack replies are
    forwarded through shared.wa_send (which renders them) — skip there to
    avoid a second LLM pass; WhatsApp/Telegram replies leave via the bridge
    directly, so render them here. Language translation already happened."""
    if not text or _cap(channel, "replies_via_send"):
        return text
    try:
        level = await asyncio.to_thread(_aud.level_for, phone, tenant_id)
        if level != _aud.NON_TECHNICAL:
            return text
        return await _aud.render(text, lang=lang or "en", level=level,
                                 project_names=_project_names(tenant_id or ""))
    except Exception as e:  # noqa: BLE001
        _log.warning("outbound.render_reply_failed", error=str(e)[:160])
        return text
