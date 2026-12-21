"""chat/typed.py — typed and WhatsApp-button replies to decision cards
(CHAT-UX-PLAN.md §2.4 "Typed equivalents" + §2.5 WhatsApp, P2).

Runs inside chat.pending.maybe_consume (main._handle_v2_message, before the
/command pre-check and every legacy digit picker), only where
chat-buttons-wa is on for the tenant (default off — customers untouched):

  * WhatsApp button reply (Cloud API / 360dialog interactive) — the service
    forwards action='sqa:<id>:<key>'; it goes through the SAME ActionRouter
    click as a Slack button (tenant check, re-authorization, idempotent
    claim). A 'sqa:' action is ALWAYS consumed here (never falls through to
    the spec flow as the text "✅ Approve").
  * '1' / '2' / … — resolved through conversation_context.numbered_map: the
    newest WhatsApp card (or pick list) wins, 24h TTL (pick list 30 min),
    cleared on use, only on the channel it was sent on. A map whose card is
    no longer open is dropped and the digit continues as before.
  * 'approve' / 'go' / 'change' / 'skip' / 'keep' / 'retire' / 'answer' /
    'note' (+ Arabic) — resolved against the user's open cards on ANY channel
    (a card sent on Slack can be approved by typing on WhatsApp and vice
    versa). Exactly one match → decided; several → "Which one?" with
    numbers. Words never take over while a spec of that chat is waiting for
    approval ('approve' / 'موافق' stay with the spec flow). ✅ alone is never
    taken (spec approvals use it).
"""
from __future__ import annotations

import contextvars
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from chat import actions, cards, render_text, repo
from observability.logging import get_logger

log = get_logger(__name__)

# Bound by main.handle_message for a WhatsApp interactive reply.
inbound_action: contextvars.ContextVar = contextvars.ContextVar("chat_inbound_action",
                                                                 default="")

WORDS = {
    "approve": "approve", "approved": "approve", "go": "approve",
    "change": "change", "edit": "change",
    "skip": "skip", "keep": "keep", "retire": "retire", "answer": "answer", "note": "note",
    "retry": "retry",
    "موافق": "approve", "موافقة": "approve", "اعتمد": "approve", "اعتماد": "approve",
    "تعديل": "change", "عدّل": "change", "غيّر": "change",
    "تخطي": "skip", "تخطى": "skip", "تخطّى": "skip",
    "جرّب": "retry", "جرب": "retry",
}
_KIND_TITLE = {"charter": "Project sheet", "plan": "Plan", "checkin": "Check-in",
               "milestone_done": "Milestone done", "spec_no_pr": "Spec without a PR",
               "spec_retry": "Step stopped by an infra problem",
               "spec_fix": "Step broke a binding decision",
               "spec_hold": "Steps held after a skipped step",
               "spec_run": "Step needs a run by the team",
               "stale_decision": "Old decision", "question": "Question", "qchoice": "Question",
               "replan": "Plan change",
               "consult": "Note"}


def bind_action(action: str) -> str:
    a = (action or "").strip()
    if a.startswith(render_text.ACTION_PREFIX):
        inbound_action.set(a)
        return a
    return ""


def parse_action(action: str) -> tuple:
    """'sqa:<id>:<key>' → (id, key); ('', '') when malformed."""
    parts = (action or "").split(":")
    if len(parts) != 3 or parts[0] != "sqa" or not (8 <= len(parts[1]) <= 32) \
            or not parts[1].isalnum() or not parts[2] or len(parts[2]) > 40:
        return "", ""
    return parts[1], parts[2]


def norm(text: str) -> str:
    return (text or "").strip().strip(" .!*،,؟?").strip().lower()


def is_token(text: str) -> bool:
    """A reply this module may take: a 1–2 digit number or a card word."""
    s = norm(text)
    return (s.isdigit() and 1 <= len(s) <= 2) or s in WORDS


def _iso(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).isoformat()


def _expired(m: dict) -> bool:
    try:
        return datetime.fromisoformat(str(m.get("expires_at"))) < datetime.now(timezone.utc)
    except (TypeError, ValueError) as e:
        log.debug("chat_numbered_bad_expiry", error=str(e)[:120])
        return True


def card_map(action_id: str, card, channel: str) -> dict:
    return {"token": secrets.token_hex(4), "mode": "card", "action_id": action_id,
            "lang": card.lang,
            "items": render_text.numbered_items(card), "channel": channel,
            "expires_at": _iso(timedelta(hours=cards.NUMBERED_TTL_H))}


def _invalid(lang: str = "en") -> str:
    return cards.t("This button isn't valid any more — nothing was changed.",
                   "هالزر ما عاد صالح — ما تغيّر شي.", lang)


async def _click(tenant_id: str, user: dict, aid: str, key: str, phone: str, channel: str,
                 chat_id: str, via: str) -> str:
    res = await actions.click(tenant_id=tenant_id, user_id=user["id"], action_id=aid, key=key,
                              channel=channel, chat_id=chat_id, channel_user_id=phone)
    log.info("chat_typed_decision", tenant_id=tenant_id, action_id=aid, key=key, via=via,
             channel=channel, state=res.state, user_id=user["id"])
    return res.reply or cards.t("✅ Done.", "✅ تم.", "en")


async def route(*, tenant_id: str, user: dict, text: str, phone: str, channel: str,
                chat_id: str, action: str = "") -> Optional[str]:
    """Reply when consumed, else None (the message continues as before)."""
    if action:
        aid, key = parse_action(action)
        if not aid or not cards.wa_buttons_enabled(tenant_id):
            return _invalid()
        try:
            repo.ctx_clear_numbered(tenant_id, user["id"])
        except Exception as e:
            log.debug("chat_numbered_clear_failed", error=str(e)[:160])
        return await _click(tenant_id, user, aid, key, phone, channel, chat_id, "button")
    if not cards.wa_buttons_enabled(tenant_id):
        return None
    s = norm(text)
    if s.isdigit() and 1 <= len(s) <= 2:
        return await _digit(tenant_id, user, s, phone, channel, chat_id)
    key = WORDS.get(s)
    if key:
        return await _word(tenant_id, user, key, phone, channel, chat_id)
    return None


# Channels without real buttons: a bare digit may answer the user's ONLY open
# card even when it was sent elsewhere (CHAT-UX P3 fix of the P2 gap).
def single_card_channel(channel: str) -> bool:
    import channels as _channels  # noqa: PLC0415
    return _channels.capability(channel or "", "single_card_digits")


def _session_busy(tenant_id: str, phone: str) -> bool:
    """A v2 session of this chat may own a bare digit (spec number pickers,
    clarification options, kickoff) — then the digit is never ours."""
    try:
        from v2.orchestration import session_manager  # noqa: PLC0415
        return bool(session_manager.get_active_session(phone, tenant_id))
    except Exception as e:  # unknown → be safe, leave the digit alone
        log.debug("chat_digit_session_check_failed", error=str(e)[:160])
        return True


async def _digit_single(tenant_id, user, s, phone, channel, chat_id) -> Optional[str]:
    """No numbered map for this chat: '1' / '2' answers the user's single
    open decision card (e.g. a plan card sent only on Slack, answered on
    WhatsApp) — only when exactly one card is open, the digit is one of its
    options, and no spec / picker of this chat is waiting for a reply."""
    if not single_card_channel(channel):
        return None
    from chat import ui  # noqa: PLC0415
    acts = [a for a in repo.open_for_user(tenant_id, user["id"])
            if a.get("kind") in cards.A_KINDS and a.get("kind") not in ui.UI_KINDS]
    if len(acts) != 1:
        return None
    opts = acts[0].get("options_json") or []
    if not (1 <= int(s) <= len(opts)):
        return None
    if repo.spec_waiting_for(tenant_id, phone) or _session_busy(tenant_id, phone):
        log.info("chat_typed_digit_left_to_session", tenant_id=tenant_id, user_id=user["id"])
        return None
    if not _still_waiting(tenant_id, acts[0]):
        return None
    key = (opts[int(s) - 1] or {}).get("key") or ""
    return await _click(tenant_id, user, acts[0]["id"], key, phone, channel, chat_id,
                        "number_single")


async def _digit(tenant_id, user, s, phone, channel, chat_id) -> Optional[str]:
    m = (repo.ctx_get(tenant_id, user["id"]) or {}).get("numbered_map") or None
    if not isinstance(m, dict) or m.get("channel") not in ("", None, channel):
        return await _digit_single(tenant_id, user, s, phone, channel, chat_id)
    if _expired(m):
        repo.ctx_clear_numbered(tenant_id, user["id"], m.get("token") or "")
        return await _digit_single(tenant_id, user, s, phone, channel, chat_id)
    items = m.get("items") or {}
    lang = m.get("lang") or "en"
    if m.get("mode") == "pick":
        aid, key = items.get(s) or "", m.get("key") or ""
    else:
        aid = m.get("action_id") or ""
        a = repo.get_action(aid) if aid else None
        if not a or a.get("state") != "open" or a.get("is_expired"):
            # the card was decided / replaced → the digit is not ours any more
            repo.ctx_clear_numbered(tenant_id, user["id"], m.get("token") or "")
            return await _digit_single(tenant_id, user, s, phone, channel, chat_id)
        key = items.get(s) or ""
        lang = (a.get("subject_json") or {}).get("lang") or lang
    if not aid or not key:
        n = len(items)
        return cards.t(f"Reply with a number from 1 to {n}.", f"ردّ برقم من 1 لـ {n}.", lang)
    repo.ctx_clear_numbered(tenant_id, user["id"], m.get("token") or "")
    return await _click(tenant_id, user, aid, key, phone, channel, chat_id, "number")


def _still_waiting(tenant_id: str, a: dict) -> bool:
    from initiatives import store as istore  # noqa: PLC0415
    dec = istore.get_decision(tenant_id, a["decision_id"]) if a.get("decision_id") else None
    return not actions._stale_reason(tenant_id, a, dec)


def _title(tenant_id: str, a: dict) -> str:
    name = ""
    try:
        from initiatives import store as istore  # noqa: PLC0415
        name = (istore.get(tenant_id, a.get("initiative_id") or "") or {}).get("name") or ""
    except Exception as e:
        log.debug("chat_pick_title_failed", error=str(e)[:120])
    body = ((a.get("subject_json") or {}).get("body") or "").strip().splitlines()
    first = body[0][:60] if body else ""
    kind = _KIND_TITLE.get(a.get("kind") or "", a.get("kind") or "")
    return " — ".join(x for x in (f"{kind}: {name}" if name else kind, first) if x)


async def _word(tenant_id, user, key, phone, channel, chat_id) -> Optional[str]:
    from chat import ui  # noqa: PLC0415
    acts = [a for a in repo.open_for_user(tenant_id, user["id"])
            if a.get("kind") not in ui.UI_KINDS and cards.option(a.get("options_json") or [], key)]
    if not acts:
        return None
    if repo.spec_waiting_for(tenant_id, phone):
        log.info("chat_typed_word_left_to_spec", tenant_id=tenant_id, user_id=user["id"])
        return None
    acts = [a for a in acts if _still_waiting(tenant_id, a)]
    if not acts:
        return None
    from initiatives import threads  # noqa: PLC0415 — typed in a project thread: its cards
    acts = threads.prefer_project(acts)
    if len(acts) == 1:
        return await _click(tenant_id, user, acts[0]["id"], key, phone, channel, chat_id,
                            "word")
    acts = acts[:9]
    lang = ((acts[0].get("subject_json") or {}).get("lang")) or "en"
    m = {"token": secrets.token_hex(4), "mode": "pick", "key": key, "channel": channel,
         "lang": lang,
         "items": {str(i): a["id"] for i, a in enumerate(acts, start=1)},
         "expires_at": _iso(timedelta(minutes=cards.PICK_TTL_MIN))}
    repo.ctx_set_numbered(tenant_id, user["id"], m)
    log.info("chat_typed_pick", tenant_id=tenant_id, user_id=user["id"], key=key, n=len(acts))
    return render_text.pick_text(lang, [(i, _title(tenant_id, a))
                                            for i, a in enumerate(acts, start=1)])
