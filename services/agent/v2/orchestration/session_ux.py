"""v2/orchestration/session_ux.py - duplicate-request guard, instant approve
ack, and honest "recovered after outage" framing.

Incident 2026-10-20 (Slack, tenant_aa43b315816d96fe): a request sent during a
provider outage got stuck (session d9c37f5f); the user re-sent the same
request and got a SECOND session (d348e0a5) and a second plan. When they
clicked approve on a plan card, the click carried the rendering session id in
the sq_action button value but /message dropped it (it was only bound for
structured 'action' buttons), so it routed to "whatever is active"; the
agent's reply to the click was dropped by the Slack button forwarder, and
nothing was posted where the user clicked -> "pressed approve, nothing
happened".

Everything here is best-effort and gated by kill-switch flags (all default
ON; set to off/0/false to restore the pre-fix behaviour):

  dup-request-guard a near-duplicate re-send of an open request asks
                            "continue or start fresh?" once instead of
                            silently forking; recovery won't resurface an old
                            session when a newer session for the same request
                            exists.
  approve-instant-ack an immediate ack is posted where the user approved
                            (deduped per session across workers).
  button-session-routing multi-line (sq_action) button clicks route to the
                            session that RENDERED the card; clicks on a closed
                            card are explained, never silently re-targeted.
  recovery-honest-prefix a session interrupted by an internal failure is
                            resumed with an honest "your request from HH:MM,
                            resumed after an outage on our side" line.
  SQ_USER_DISPLAY_TZ        IANA tz for that HH:MM (default UTC, labelled).
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any, Optional

from observability.logging import get_logger
from v2.states import SESSION_TERMINAL

_log = get_logger("squadcode.session_ux")
_OFF = {"0", "off", "false", "no", "disabled"}


def _flag(name: str) -> bool:
    return (os.getenv(name, "on") or "on").strip().lower() not in _OFF


def button_session_routing_enabled() -> bool:
    return True


TERMINAL_STATES = SESSION_TERMINAL | frozenset({"closed", "partial_success"})


def is_terminal(session: Optional[dict]) -> bool:
    return bool(session) and (session.get("state") or "") in TERMINAL_STATES


# ---------------------------------------------------------------------
# Near-duplicate detection
# ---------------------------------------------------------------------

_ANGLE_LINK_RE = re.compile(r"<(https?://[^>|]+)(?:\|[^>]*)?>")
_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[\"'\u201c\u201d\u2018\u2019.,;:!?()\[\]{}<>\u2026\u060c\u061b\u061f]+")

# Shorter than this a message is a gate reply (ok / status / approve emoji),
# never a "duplicate request".
_MIN_DUP_CHARS = 20


def _normalize(text: str) -> str:
    s = _ANGLE_LINK_RE.sub(r"\1", text or "")
    s = _PUNCT_RE.sub(" ", s.casefold())
    return _WS_RE.sub(" ", s).strip()


def _tokens(text: str) -> set:
    return {t for t in _normalize(text).split(" ") if len(t) > 1}


def similarity(a: str, b: str) -> float:
    """0..1 - max of the character-sequence ratio and the keyword-overlap
    measure routing/learner.py uses."""
    na, nb = _normalize(a), _normalize(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ratio = SequenceMatcher(None, na[:2000], nb[:2000]).ratio()
    try:
        from routing.learner import _similarity as _kw_sim
        jac = float(_kw_sim(_tokens(a), _tokens(b)))
    except Exception as e:  # pragma: no cover - learner import is cheap
        _log.debug("session_ux.kw_sim_unavailable", error=str(e)[:120])
        ta, tb = _tokens(a), _tokens(b)
        jac = (len(ta & tb) / len(ta | tb)) if (ta and tb) else 0.0
    return max(ratio, jac)


# Unambiguous approvals only - "ok" / "تمام" can be conversational, and an
# instant "started" ack on those would be a lie if the router disagrees.
_STRONG_APPROVAL_WORDS = frozenset({
    "approve", "approved", "proceed", "confirm", "go ahead", "lgtm",
    "موافق", "موافقة", "وافقت", "اعتمد", "اعتمدها", "ابدأ", "ابدا", "بلش", "بلّش",
    "onayla", "aprobado", "approuve", "approuvé",
})


def is_strong_approval(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    if s.startswith("✅") or s.startswith("\U0001f44d"):
        return True
    return _normalize(s) in _STRONG_APPROVAL_WORDS


def is_near_duplicate(new_text: str, old_text: str, threshold: float = 0.85) -> bool:
    if not new_text or not old_text:
        return False
    if len(_normalize(new_text)) < _MIN_DUP_CHARS or len(_normalize(old_text)) < _MIN_DUP_CHARS:
        return False
    return similarity(new_text, old_text) >= threshold


def _json_field(session: Optional[dict], key: str, empty):
    val = (session or {}).get(key) or empty
    if isinstance(val, str):
        try:
            import json as _j
            val = _j.loads(val)
        except Exception as e:
            _log.warning("session_ux.bad_json", field=key, error=str(e)[:120])
            val = empty
    return val if isinstance(val, type(empty)) else empty


def session_data(session: Optional[dict]) -> dict:
    return _json_field(session, "data", {})


def _messages(session: Optional[dict]) -> list:
    return _json_field(session, "messages", [])


def _parse_ts(raw) -> Optional[datetime]:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except Exception as e:
        _log.debug("session_ux.bad_ts", raw=str(raw)[:40], error=str(e)[:80])
        return None


def first_user_message(session: Optional[dict]) -> tuple:
    """(text, sent_at) of the request that opened the session."""
    for m in _messages(session):
        if isinstance(m, dict) and (m.get("role") or "") == "user" and (m.get("text") or "").strip():
            ts = None
            return str(m.get("text") or ""), _parse_ts(m.get("ts"))
    created = (session or {}).get("created_at")
    return "", created if isinstance(created, datetime) else None


def first_user_text(session: Optional[dict]) -> str:
    return first_user_message(session)[0]


def find_newer_duplicate(session: dict) -> Optional[dict]:
    """A NEWER session (same phone + tenant) opened for the same request.

    Recovery uses this so an interrupted session doesn't resurface its plan
    when the user already re-sent the request and got a newer session.
    Best-effort: None on any error."""
    text = first_user_text(session)
    created = session.get("created_at")
    # created_at is REQUIRED: without it "newer" is undefined and an OLDER
    # duplicate could make us supersede the live session.
    if not text or not session.get("id") or not created:
        return None
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT id, state, messages, created_at, data, task_number, channel, thread_ts "
                "FROM v2_sessions "
                "WHERE tenant_id IS NOT DISTINCT FROM %s AND phone = %s "
                "  AND id <> %s AND created_at > %s "
                "  AND state NOT IN ('failed', 'expired') "
                "ORDER BY created_at DESC LIMIT 10",
                (session.get("tenant_id"), session.get("phone"), session["id"], created),
            )
            rows = [dict(r) for r in cur.fetchall()]
    except Exception as e:
        _log.warning("session_ux.newer_duplicate_lookup_failed", error=str(e)[:200])
        return None
    from v2.session_isolation import same_thread  # same thread only
    for r in rows:
        if same_thread(session, r) and is_near_duplicate(first_user_text(r), text):
            return r
    return None


def merge_session_data(session_id: str, patch: dict) -> bool:
    """jsonb-merge patch into v2_sessions.data WITHOUT bumping updated_at
    (marking a session must never reset staleness clocks)."""
    try:
        from psycopg2.extras import Json

        import db
        with db.get_cursor() as cur:
            cur.execute(
                "UPDATE v2_sessions SET data = COALESCE(data, '{}'::jsonb) || %s "
                "WHERE id = %s",
                (Json(patch), session_id),
            )
        return True
    except Exception as e:
        _log.warning("session_ux.merge_data_failed", session_id=str(session_id)[:16], error=str(e)[:200])
        return False


# ---------------------------------------------------------------------
# Messages (ar / en)
# ---------------------------------------------------------------------

def _is_ar(lang: str) -> bool:
    return (lang or "").lower().startswith("ar")


def dup_prompt(lang: str, task_label: str = "") -> str:
    if _is_ar(lang):
        head = "🔁 عندك طلب مفتوح على نفس الشي — نكمّل عليه ولا نبلّش جديد؟"
        if task_label:
            head += f"\n_{task_label}_"
        return head + "\n\n  1. نكمّل عليه\n  2. نبلّش جديد\n\nردّ بـ 1 أو 2."
    head = "🔁 You already have an open request for the same thing — continue it or start fresh?"
    if task_label:
        head += f"\n_{task_label}_"
    return head + "\n\n  1. Continue it\n  2. Start a new one\n\nReply with 1 or 2."


def dup_busy_note(lang: str) -> str:
    if _is_ar(lang):
        return ("🚧 عندك طلب شغّال على نفس الشي — عم كمّل عليه وما فتحت طلب جديد. "
                "ابعت ❌ إذا بدك توقفه.")
    return ("🚧 I'm already working on this same request — I didn't open a new one. "
            "Send ❌ if you want to stop it.")


def approve_ack(lang: str, *, task_no: Any = None, retargeted_from_closed: bool = False,
                progress_elsewhere: bool = False) -> str:
    ref = f" #{task_no}" if task_no else ""
    if _is_ar(lang):
        msg = "✅ تمام، بلّشت"
        if retargeted_from_closed:
            msg += ("\nملاحظة: الخطة يلي ضغطت عليها مسكّرة لأنها مكررة — "
                    f"طبّقت الموافقة على الخطة الأحدث لنفس الطلب{ref}.")
        if progress_elsewhere:
            msg += f"\nالتحديثات رح توصلك بخيط الطلب{ref}."
        return msg
    msg = "✅ On it — started"
    if retargeted_from_closed:
        msg += ("\nNote: the plan you clicked is closed (it was a duplicate) — "
                f"I applied your approval to the newer plan for the same request{ref}.")
    if progress_elsewhere:
        msg += f"\nProgress updates will go to the request's thread{ref}."
    return msg


def closed_card_note(lang: str, *, active_task_no: Any = None) -> str:
    if _is_ar(lang):
        msg = "ℹ️ هالخطة مسكّرة، فما عملت شي عليها."
        if active_task_no:
            msg += f" طلبك المفتوح هو #{active_task_no}."
        return msg
    msg = "ℹ️ That plan is closed, so I didn't act on it."
    if active_task_no:
        msg += f" Your open request is #{active_task_no}."
    return msg


def _display_tz():
    name = (os.getenv("SQ_USER_DISPLAY_TZ") or "UTC").strip() or "UTC"
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name), name
    except Exception as e:
        _log.warning("session_ux.bad_display_tz", tz=name, error=str(e)[:120])
        return timezone.utc, "UTC"


def recovered_prefix(lang: str, requested_at: Optional[datetime]) -> str:
    if requested_at is None:
        hhmm, label = "?", ""
    else:
        tz, name = _display_tz()
        if requested_at.tzinfo is None:
            requested_at = requested_at.replace(tzinfo=timezone.utc)
        hhmm = requested_at.astimezone(tz).strftime("%H:%M")
        label = " (UTC)" if name.upper() == "UTC" else ""
    if _is_ar(lang):
        return f"⏱️ هاد طلبك يلي بعتّه الساعة {hhmm}{label}، كمّله Squad بعد عطل عنده."
    return (f"⏱️ This is the request you sent at {hhmm}{label} — "
            "Squad resumed it after an outage on its side.")


# ---------------------------------------------------------------------
# Recovery marking
# ---------------------------------------------------------------------

def interrupted_by_internal_failure(session: dict) -> bool:
    """An open session whose user-visible payload never landed, or whose
    discovery hit a provider failure: the user was left hanging by US."""
    data = session_data(session)
    # NB: data.discovery_failure_signal is the CUSTOMER's bug report signal,
    # not ours - never use it here. These two are written by
    # discovery_outage.py when every LLM provider failed.
    if data.get("failure_retryable") or data.get("failure_reason") == "llm_provider_unavailable":
        return True
    # The plan card never reached the user (send died mid-outage). Scoped to
    # the first gate, which is the one that reliably stamps delivered_at.
    if (session.get("state") or "") == "spec_pending_approval" and session.get("delivered_at") is None:
        return True
    return False


def mark_recovered_after_outage(session: dict) -> bool:
    _, at = first_user_message(session)
    return merge_session_data(session["id"], {
        "recovered_after_outage": {
            "marked_at": datetime.now(timezone.utc).isoformat(),
            "requested_at": at.isoformat() if at else None,
        },
    })


def pending_recovery_prefix(session: dict, lang: str) -> Optional[str]:
    """The honest prefix for a recovered session, ONCE. None when the flag is
    off, the session isn't marked, or the prefix was already sent."""
    data = session_data(session)
    mark = data.get("recovered_after_outage")
    if not mark or data.get("recovered_prefix_sent"):
        return None
    at = _parse_ts(mark.get("requested_at") if isinstance(mark, dict) else None)
    if at is None:
        _, at = first_user_message(session)
    if session.get("id"):
        merge_session_data(session["id"], {"recovered_prefix_sent": True})
    return recovered_prefix(lang, at)


# ---------------------------------------------------------------------
# Once-only claims (cross-worker via Redis, in-process fallback)
# ---------------------------------------------------------------------

# Shared with the Slack webhook edge (api/slack_click_ack.py) so a click
# acked at the edge is never acked again here.
from utils.once import _reset_for_tests as _reset_once  # noqa: E402
from utils.once import claim_once  # noqa: E402,F401

APPROVE_ACK_TTL_S = 300


def approve_ack_key(session_id: str) -> str:
    return f"approve_ack:{session_id}"


def _reset_for_tests() -> None:
    _reset_once()


# ---------------------------------------------------------------------
# Thread of the request in flight (where the user clicked / typed)
# ---------------------------------------------------------------------

def current_reply_thread() -> Optional[str]:
    from .action_dispatch import current_reply_thread_var
    return current_reply_thread_var.get()


async def react_or_send_ack(wa_send, phone: str, text: str, channel: str,
                            chat_id: str, thread_ts: Optional[str], session_id: str) -> None:
    """Status-as-emoji (2026-10-20, v2/request_status.py): the bare "started"
    approve ack is a STATUS — shown as the ⚙️ reaction on the customer's
    original message. Text only if the reaction cannot be placed."""
    try:
        from v2.request_status import WORKING, mark
        if await mark(session_id, WORKING):
            return
    except Exception as e:  # noqa: BLE001
        _log.warning("session_ux.ack_reaction_failed", error=str(e)[:200])
    await send_where_user_is(wa_send, phone, text, channel, chat_id, thread_ts)


async def send_where_user_is(wa_send, phone: str, text: str, channel: str,
                             chat_id: str, thread_ts: Optional[str]) -> None:
    """Post text in the channel/thread the user just acted in. Falls back to
    the normal (session-thread) send when the thread is unknown or the
    channel isn't Slack. Never raises."""
    import channels as _channels
    if thread_ts is not None and _channels.capability(channel, "threads"):
        try:
            from shared import send_in_thread
            await send_in_thread(phone, text, channel, chat_id, thread_ts=(thread_ts or None))
            return
        except Exception as e:  # noqa: BLE001
            _log.warning("session_ux.in_thread_send_failed", error=str(e)[:200])
    try:
        await wa_send(phone, text, channel, chat_id)
    except Exception as e:  # noqa: BLE001
        _log.warning("session_ux.ack_send_failed", error=str(e)[:200])


# ---------------------------------------------------------------------
# SpecOrchestrator hooks (kept here so the frozen orchestrator stays flat)
# ---------------------------------------------------------------------

def _orch_mod():
    from . import spec_orchestrator as so
    return so


def is_approve_input(text: str) -> bool:
    from .action_dispatch import current_button_action
    btn = current_button_action()
    if btn in ("approve_analysis", "approve_plan", "approve_todo"):
        return True
    if btn and btn != "sq_action":
        return False
    return is_strong_approval(text or "")


def is_duplicate_approve_event(session: dict, text: str) -> bool:
    """Two approve events for the SAME session+gate within a few seconds are
    one human action delivered twice (2026-10-20: 70 ms apart -> two
    confirmation prompts). Drop the second. A human's follow-up confirm click
    happens at a DIFFERENT gate state (..._confirmation), so never collides."""
    state = session.get("state") or ""
    if state not in _orch_mod().PARKED_GATE_STATES or not is_approve_input(text):
        return False
    sid = str(session.get("id") or "")
    if not sid or claim_once(f"approve_evt:{sid}:{state}", ttl_s=3):
        return False
    _log.info("approve.duplicate_event_dropped", session_id=sid[:16], state=state)
    return True


def instant_approve_ack(orch, session: dict, text: str, channel: str, chat_id: str,
                        *, retargeted_from_closed: bool = False) -> bool:
    """Post the instant approve ack where the user approved, BEFORE the
    seconds-long classify + gate handling. One ack per session per approval
    flow, across workers. Never raises, never blocks routing."""
    try:
        state = session.get("state") or ""
        if state not in _orch_mod().PARKED_GATE_STATES or not is_approve_input(text):
            return False
        return post_approve_ack(orch, session, channel, chat_id,
                                retargeted_from_closed=retargeted_from_closed)
    except Exception as e:
        _log.warning("approve_ack.failed", error=str(e)[:200])
        return False


def post_approve_ack(orch, session: dict, channel: str, chat_id: str,
                     *, retargeted_from_closed: bool = False) -> bool:
    """Claim the per-session ack key and post the ack (no state/text checks —
    callers decide WHEN an approval is real). Never raises."""
    try:
        so = _orch_mod()
        state = session.get("state") or ""
        sid = str(session.get("id") or "")
        from v2 import plan_handoff as _ph  # noqa: PLC0415 — a request-only ✅ starts nothing: no "started" ack
        if not _ph.may_approve(session.get("phone") or "", session.get("tenant_id") or "", session):
            _log.info("approve_ack.request_only_no_ack", session_id=sid[:16])
            return False
        if not sid or not claim_once(approve_ack_key(sid), ttl_s=APPROVE_ACK_TTL_S):
            _log.info("approve_ack.deduped", session_id=sid[:16])
            return False
        phone = session.get("phone", "") or ""
        lang = so.session_manager.reply_lang(phone, session=session)
        thread = current_reply_thread()
        sess_thread = session.get("thread_ts") or ""
        import channels as _channels
        elsewhere = bool(_channels.capability(channel, "threads") and thread is not None and sess_thread
                         and thread != sess_thread)
        msg = approve_ack(lang, task_no=session.get("task_number"),
                          retargeted_from_closed=retargeted_from_closed, progress_elsewhere=elsewhere)
        try:  # the generic "got your message" ack is redundant now
            orch._ack_sent_at[phone] = time.monotonic()
        except Exception as e:
            _log.debug("approve_ack.throttle_mark_failed", error=str(e)[:80])
        import asyncio

        from v2.request_anchor import anchor_of
        if "\n" not in msg and (anchor_of(session) or {}).get("msg_id"):
            asyncio.create_task(react_or_send_ack(orch.wa_send, phone, msg, channel, chat_id, thread, sid))
        else:
            asyncio.create_task(send_where_user_is(orch.wa_send, phone, msg, channel, chat_id, thread))
        _log.info("approve_ack.sent", session_id=sid[:16], state=state,
                  retargeted=retargeted_from_closed, in_click_thread=thread is not None)
        return True
    except Exception as e:
        _log.warning("approve_ack.failed", error=str(e)[:200])
        return False


async def handle_click_on_closed_session(orch, target: dict, text: str, phone: str, tenant_id: str,
                                         workspace_id: str, channel: str, chat_id: str) -> Optional[str]:
    """A button on a card whose session is already terminal. Approve + the
    user's open session is a parked duplicate of the SAME request -> apply it
    there and SAY so; anything else -> a one-line "that plan is closed" note.
    Never falls into _route_session's terminal branch (which would open a
    brand-new session from the emoji). None = not applicable."""
    if not is_terminal(target):
        return None
    so = _orch_mod()
    lang = so.session_manager.reply_lang(phone, tenant_id, session=target)
    try:
        active = so.session_manager.get_active_session(phone, tenant_id)
    except Exception as e:
        _log.warning("routing.closed_card_active_lookup_failed", error=str(e)[:200])
        active = None
    from v2 import session_isolation as _iso  # noqa: PLC0415 — never another thread's request
    active = active if _iso.same_thread(target, active) else None
    if (active and active.get("id") != target.get("id")
            and (active.get("state") or "") in so.PARKED_GATE_STATES
            and is_approve_input(text)
            and is_near_duplicate(first_user_text(active), first_user_text(target))):
        _log.info("routing.closed_card_retarget", clicked=str(target.get("id", ""))[:16],
                  applied_to=str(active.get("id", ""))[:16])
        if is_duplicate_approve_event(active, text):
            return ""
        instant_approve_ack(orch, active, text, channel, chat_id, retargeted_from_closed=True)
        return await orch._route_session(active, text, tenant_id, workspace_id, channel, chat_id)
    _log.info("routing.closed_card_click", clicked=str(target.get("id", ""))[:16], state=target.get("state", ""))
    from v2 import closed_note_i18n as _cni  # noqa: PLC0415 — English once → the STORED language
    en = _iso.closed_note("en", target)
    return await _cni.note_for(target, en, tenant_id=tenant_id)


async def pre_route(orch, session: dict, text: str, phone: str, tenant_id: str, workspace_id: str,
                    channel: str, chat_id: str, *, clicked: bool = False) -> Optional[str]:
    """Runs right before SpecOrchestrator._route_session. Returns a reply to
    short-circuit routing, or None to continue. Fail-open: any error -> None
    (normal routing), never a lost message."""
    try:
        return await _pre_route(orch, session, text, phone, tenant_id, workspace_id,
                                channel, chat_id, clicked=clicked)
    except Exception as e:
        _log.warning("session_ux.pre_route_failed", error=str(e)[:200])
        return None


async def _pre_route(orch, session: dict, text: str, phone: str, tenant_id: str, workspace_id: str,
                     channel: str, chat_id: str, *, clicked: bool = False) -> Optional[str]:
    if clicked:
        closed = await handle_click_on_closed_session(
            orch, session, text, phone, tenant_id, workspace_id, channel, chat_id)
        if closed is not None:
            return closed
    if is_duplicate_approve_event(session, text):
        return ""
    from .approve_direct import early_ack_allowed  # typed: ack when it fires
    if early_ack_allowed(text):
        instant_approve_ack(orch, session, text, channel, chat_id)
    return None


async def _send_dup_prompt(orch, session: dict, text: str, lang: str, channel: str, chat_id: str) -> str:
    """Same state transition as SpecOrchestrator._fire_continue_or_cancel_prompt
    (waiting_for_continue_or_new; option 2 runs the stashed message as a new
    task) but with the duplicate-specific question."""
    so = _orch_mod()
    sid = session["id"]
    fresh = so.session_manager.get_session_by_id(sid) or session
    data = dict(session_data(fresh))
    data["pending_new_message"] = text or ""
    data["pre_continue_state"] = fresh.get("state") or session.get("state") or ""
    data["dup_prompted"] = True
    so.session_manager.update(sid, state="waiting_for_continue_or_new",
                              channel=channel, chat_id=chat_id, data=data)
    label = (first_user_text(session) or "").strip().splitlines()[0][:80] if first_user_text(session) else ""
    await orch.wa_send(session.get("phone", ""), dup_prompt(lang, label), channel, chat_id)
    return ""


async def on_route_session(orch, session: dict, text: str, tenant_id: str,
                           channel: str, chat_id: str) -> Optional[str]:
    """Top of SpecOrchestrator._route_session: (1) the honest "resumed after
    an outage" line for a recovered session, once; (2) the duplicate-request
    guard. Returns a reply to short-circuit, or None to continue. Fail-open."""
    try:
        from v2 import route_target as _rt  # noqa: PLC0415 — routefix: [Choose another project] / target answer
        _route_reply = await _rt.on_route_session(orch, session, text, tenant_id, channel, chat_id)
        if _route_reply is not None:
            return _route_reply
        so = _orch_mod()
        phone = session.get("phone", "") or ""
        data = session_data(session)
        maybe_prefix = bool(data.get("recovered_after_outage")) and not data.get("recovered_prefix_sent")
        maybe_dup = not data.get("dup_prompted") and is_near_duplicate(
            text, first_user_text(session))
        if not (maybe_prefix or maybe_dup):
            return None  # hot path: no lang lookup, no I/O
        lang = so.session_manager.reply_lang(phone, tenant_id, session=session)
        pref = pending_recovery_prefix(session, lang) if maybe_prefix else None
        if pref:
            await orch.wa_send(phone, pref, channel, chat_id)
        if not maybe_dup:
            return None
        return await maybe_handle_duplicate_request(orch, session, text, lang, channel, chat_id)
    except Exception as e:
        _log.warning("session_ux.on_route_failed", error=str(e)[:200])
        return None


async def maybe_handle_duplicate_request(orch, session: dict, text: str, lang: str,
                                         channel: str, chat_id: str) -> Optional[str]:
    """The user re-sent (nearly) the same request while it is still open. Ask
    ONCE "continue it or start fresh?" (parked gate) / say we're already on
    it (work state) instead of letting the router fork or re-answer."""
    from .action_dispatch import current_button_action
    if current_button_action():
        return None
    so = _orch_mod()
    state = session.get("state") or ""
    parked = state in so.PARKED_GATE_STATES and not state.endswith("_confirmation")
    if not (parked or state in so.SpecOrchestrator._WORK_STATES):
        return None
    if session_data(session).get("dup_prompted"):
        return None
    if not is_near_duplicate(text, first_user_text(session)):
        return None
    from v2.request_anchor import current_inbound  # noqa: PLC0415 — same thread only
    from v2.session_isolation import _root_of, inbound_root  # noqa: PLC0415
    if inbound_root() and current_inbound() and inbound_root() != _root_of(session):
        return None
    _log.info("intake.duplicate_request", session_id=str(session.get("id"))[:16], state=state)
    if parked:
        return await _send_dup_prompt(orch, session, text, lang, channel, chat_id)
    merge_session_data(session["id"], {"dup_prompted": True})
    return dup_busy_note(lang)


# ---------------------------------------------------------------------
# Recovery hooks (v2/recovery_agent.py)
# ---------------------------------------------------------------------

# Waiting on the USER, nothing in flight. Deliberately NOT all of
# recovery_agent.INTERACTIVE_STATES: e.g. execution_completed_orphan already
# has a PR and must never be auto-closed.
SUPERSEDABLE_STATES = frozenset({
    "spec_awaiting_planner_answer", "spec_pending_approval", "spec_pending_confirmation",
    "spec_todos_pending_approval", "spec_todos_pending_confirmation",
    "spec_plans_pending_approval", "spec_plans_pending_confirmation",
    "spec_awaiting_preview_approval", "spec_generating", "intake",
    "waiting_for_continue_or_new", "awaiting_clarification", "clarifying",
    "pending_analysis_approval", "pending_plan_approval", "pending_confirmation",
})


def supersede_if_newer_duplicate(sess: dict) -> bool:
    """Cancel sess (silently) when a NEWER session for the same request
    exists, so recovery never resurfaces the old plan (2026-10-20: two plans
    for one request). True when superseded. Never raises."""
    try:
        if (sess.get("state") or "") not in SUPERSEDABLE_STATES:
            return False
        newer = find_newer_duplicate(sess)
        if not newer:
            return False
        sid = sess["id"]
        from . import session_manager as _sm
        _sm.update(sid, state="cancelled")
        merge_session_data(sid, {"superseded_by": str(newer.get("id"))})
        spec_id = (session_data(sess).get("spec_id") or "").strip()
        from v2 import cancellation as _canc
        if spec_id:
            from v2.spec import update_spec
            update_spec(spec_id, state="cancelled")
            _canc.cascade_cancel_to_milestones(spec_id, reason="superseded_by_newer_duplicate")
        _canc.invalidate_cache(sid)
        _log.info("recovery.superseded_by_newer_duplicate", session_id=str(sid)[:16],
                  newer=str(newer.get("id"))[:16])
        return True
    except Exception as e:
        _log.warning("recovery.supersede_failed", error=str(e)[:200])
        return False


def mark_if_interrupted_by_outage(sess: dict) -> bool:
    """Flag an open session that OUR failure left hanging so the next message
    on it opens with the honest HH:MM line."""
    if (sess.get("state") or "") not in SUPERSEDABLE_STATES:
        return False
    if session_data(sess).get("recovered_after_outage") or not interrupted_by_internal_failure(sess):
        return False
    return mark_recovered_after_outage(sess)


def recovery_triage(sess: dict) -> bool:
    """Boot recovery, per open session. True -> superseded (skip it). Never raises."""
    if supersede_if_newer_duplicate(sess):
        return True
    try:
        mark_if_interrupted_by_outage(sess)
    except Exception as e:
        _log.warning("recovery.mark_outage_failed", error=str(e)[:200])
    return False


def recovered_prefix_line(sess: dict) -> str:
    """'' or the honest prefix + newline, for recovery-sent notices."""
    try:
        from .session_manager import parse_session_lang
        _, at = first_user_message(sess)
        return recovered_prefix(parse_session_lang(sess.get("context_summary") or ""), at) + "\n"
    except Exception as e:
        _log.warning("recovery.prefix_line_failed", error=str(e)[:200])
        return ""
