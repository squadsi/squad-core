"""chat/pending.py — "✏️ Change → your next message is the change"
(CHAT-UX-PLAN.md §2.4 + §2.7, P1).

Runs in main._handle_v2_message BEFORE the /command pre-check, for tenants
with cards on (chat.cards.cards_enabled — customers in Projects shadow are
untouched: no query, no write). For the Squad user behind the inbound
message (tenant-scoped; Slack passes the user id, WhatsApp / Telegram a
phone — never matched across tenants):

  * records the last channel the user wrote on (throttled) — gate cards go
    to the last-used channel;
  * if a Change / Answer / Add-a-note click is waiting (pending_input, 30
    min), the message IS that text: the same checks as a click run again
    (card still open, decision still waiting, the user still the A) and the
    same handler as the typed command applies it. Works from any channel
    (shared memory keyed by tenant + user; task sessions stay per channel).
  * 'cancel' clears it ("nothing changed"); any /command clears it and runs
    normally; an expired one is dropped silently.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Optional

from chat import actions, cards, repo, typed
from observability.logging import get_logger

log = get_logger(__name__)

CANCEL_WORDS = {"cancel", "stop", "never mind", "nevermind", "الغاء", "إلغاء", "الغي", "ألغي",
                "لا خلص", "بلاش"}
_TOUCH_EVERY_S = 600
_USER_TTL_S = 300
_touch_cache: dict = {}
_user_cache: dict = {}


def _phones(phone: str) -> tuple:
    p = (phone or "").strip()
    digits = p.lstrip("+")
    out = [p, digits, "+" + digits] if digits.isdigit() else [p]
    try:
        from identity import resolver  # noqa: PLC0415
        c = resolver.canonical_phone(p)
        if c:
            out += [c, "+" + c.lstrip("+")]
    except Exception as e:
        log.debug("chat_canonical_phone_failed", error=str(e)[:120])
    return tuple(dict.fromkeys(x for x in out if x))


def resolve_user(tenant_id: str, phone: str, channel: str) -> Optional[dict]:
    key = (tenant_id, phone)
    hit = _user_cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    from channels.registry import capability  # noqa: PLC0415
    phones = () if capability(channel, "session_by_user_id") else _phones(phone)
    u = repo.user_in_tenant(tenant_id, phone, phones=phones)
    # A miss is not cached: a just-invited user's replies were refused for 5 min
    # (cache audit 2026-10-27). Bounded — both dicts are per process.
    if u is None:
        _user_cache.pop(key, None)
        return u
    if len(_user_cache) > 10_000:
        _user_cache.clear()
    _user_cache[key] = (time.monotonic() + _USER_TTL_S, u)
    return u


def text_lang(text: str) -> str:
    """'ar' / 'en' for a message with letters, '' otherwise (digits, emoji)."""
    if not any(c.isalpha() for c in text or ""):
        return ""
    from chat.intents import is_arabic  # noqa: PLC0415
    return "ar" if is_arabic(text) else "en"


def _touch(tenant_id: str, user_id: str, channel: str, chat_id: str, lang: str = "") -> None:
    """Last channel + chat (cards go there) and the last language the user
    wrote in (2026-10-26: Projects messages follow it)."""
    key = (tenant_id, user_id)
    prev = _touch_cache.get(key)
    now = time.monotonic()
    if prev and prev[0] == channel and (not lang or prev[2] == lang)             and now - prev[1] < _TOUCH_EVERY_S:
        return
    if len(_touch_cache) > 10_000:
        _touch_cache.clear()
    _touch_cache[key] = (channel, now, lang or (prev[2] if prev else ""))
    repo.ctx_touch(tenant_id, user_id, channel=channel, chat=chat_id, lang=lang)


def _expired(p: dict) -> bool:
    try:
        return datetime.fromisoformat(str(p.get("expires_at"))) < datetime.now(timezone.utc)
    except (TypeError, ValueError) as e:  # unreadable expiry → treat as expired
        log.debug("chat_pending_bad_expiry", error=str(e)[:120])
        return True


async def _restore(tenant_id: str, action_id: str) -> None:
    """The card waited for text ("✏️ Alex is answering · ↩️ Cancel"): its own
    buttons come back (still-open cards only)."""
    await actions._reopen(tenant_id, action_id)


async def maybe_consume(*, phone: str, text: str, channel: str, chat_id: str,
                        tenant_id: str, action: str = "") -> Optional[str]:
    """Reply text when the message was consumed (change applied / cancelled /
    refused / typed or button decision, P2), else None (the message continues
    down the normal path). A WhatsApp 'sqa:' button reply is ALWAYS consumed.
    Never raises."""
    action = action or typed.inbound_action.get()
    try:
        if action and (not tenant_id or not phone or not cards.cards_enabled(tenant_id)):
            return typed._invalid()
        if not text or not tenant_id or not phone or not cards.cards_enabled(tenant_id):
            return None
        user = resolve_user(tenant_id, phone, channel)
        if not user:
            return typed._invalid() if action else None
        from security import decision_actor  # noqa: PLC0415 — Phase 6 / 19
        with decision_actor.as_owner(user["id"], channel):   # the user's own message
            return await _consume_for(user, phone=phone, text=text, channel=channel,
                                      chat_id=chat_id, tenant_id=tenant_id, action=action)
    except Exception as e:
        log.warning("chat_pending_failed", tenant_id=tenant_id, error=str(e)[:300])
        return typed._invalid() if action else None


async def _consume_for(user: dict, *, phone: str, text: str, channel: str, chat_id: str,
                       tenant_id: str, action: str) -> Optional[str]:
    try:
        try:
            _touch(tenant_id, user["id"], channel, chat_id, "" if action else text_lang(text))
        except Exception as e:
            log.debug("chat_touch_failed", error=str(e)[:160])
        row = repo.ctx_get(tenant_id, user["id"]) or {}
        p = row.get("pending_input") or None
        if p and isinstance(p, dict):
            if not action:
                return await _consume(tenant_id, user, p, text, phone, channel, chat_id)
            # a button press while text was awaited: the button wins
            repo.ctx_clear_pending(tenant_id, user["id"], p.get("action_id") or "")
            await _restore(tenant_id, p.get("action_id") or "")
        if not action:  # 2026-10-30: typed IN a project thread → its open question
            from initiatives import threads  # noqa: PLC0415
            r = await threads.route_typed(tenant_id=tenant_id, user=user, text=text, phone=phone,
                                          channel=channel, chat_id=chat_id)
            if r is not None:
                return r
        if not action:  # hotfix 2026-10-26: typed repo names answer an open repo card
            from chat import ui  # noqa: PLC0415
            r = await ui.maybe_repo_reply(tenant_id, user, text, phone, channel, chat_id)
            if r is not None:
                return r
        return await typed.route(tenant_id=tenant_id, user=user, text=text, phone=phone,
                                 channel=channel, chat_id=chat_id, action=action)
    except Exception as e:
        log.warning("chat_pending_failed", tenant_id=tenant_id, error=str(e)[:300])
        return typed._invalid() if action else None


def _tenant(phone: str, explicit_tenant_id, where: str) -> str:
    from security.v2_tenant_scope import resolve_inbound_tenant  # noqa: PLC0415
    return resolve_inbound_tenant(phone, explicit_tenant_id, where=where) or ""


def short_dedup(phone: str, text: str, action: str, explicit_tenant_id) -> bool:
    """main._is_dup: card replies ('1', 'approve', a WhatsApp button) get the
    short approval window — only where chat-buttons-wa is on (customers:
    unchanged; plain messages: no lookup at all). Never raises."""
    try:
        if not action and not typed.is_token(text):
            return False
        tid = _tenant(phone, explicit_tenant_id, "chat.short_dedup")
        return bool(tid) and cards.wa_buttons_enabled(tid)
    except Exception as e:
        log.debug("chat_short_dedup_failed", error=str(e)[:160])
        return False


def dedup_hint(phone: str, text: str, explicit_tenant_id=None, channel: str = "") -> tuple:
    """main._is_dup: (short window?, key suffix). A WhatsApp card button keys
    on its action too, so two different cards' '✅ Approve' are distinct.

    2026-10-27 (owner, Acme Funnels): a typed answer while a card waits
    for text (✏️ Answer → pending_input) keys on THAT card — the same short
    answer ("Ok") to two different questions within the 120 s window was
    dropped as a duplicate of the first (message.deduplicated, 4 answers
    lost). Provider retries are caught earlier by the durable inbox (event /
    message id), so this never lets a real retry through twice."""
    action = typed.inbound_action.get()
    sfx = f"|{action}" if action else ""
    if not action:
        sfx = awaited_suffix(phone, explicit_tenant_id, channel)
    return short_dedup(phone, text, action, explicit_tenant_id), sfx


def awaited_suffix(phone: str, explicit_tenant_id=None, channel: str = "") -> str:
    """'|pi:<card>:<button>' when this user's next message is awaited by a
    card (pending_input, not expired), else ''. Customers without cards: no
    lookup. Never raises."""
    try:
        tid = _tenant(phone, explicit_tenant_id, "chat.dedup_awaited")
        if not tid or not phone or not cards.cards_enabled(tid):
            return ""
        user = resolve_user(tid, phone, channel)
        if not user:
            return ""
        p = (repo.ctx_get(tid, user["id"]) or {}).get("pending_input") or None
        if not p or not isinstance(p, dict) or _expired(p):
            return ""
        return f"|pi:{p.get('action_id') or ''}:{p.get('key') or ''}"
    except Exception as e:
        log.debug("chat_dedup_awaited_failed", error=str(e)[:160])
        return ""


def captures(phone: str, text: str, channel: str, explicit_tenant_id, action: str = "") -> bool:
    """main: skip the '📥 received' ack when a decision card takes the message
    (Change text, a card button, a typed card reply). Never raises."""
    action = action or typed.inbound_action.get()
    try:
        if (action or "").startswith("sqa:"):
            return True
        tid = _tenant(phone, explicit_tenant_id, "chat.captures")
        return bool(tid) and will_capture(phone=phone, text=text, channel=channel,
                                          tenant_id=tid, action=action)
    except Exception as e:
        log.debug("chat_captures_failed", error=str(e)[:160])
        return False


def will_capture(*, phone: str, text: str, channel: str, tenant_id: str,
                 action: str = "") -> bool:
    """True when maybe_consume will (very likely) take this message — main
    skips the '📥 received' ack for it (captured Change text, a card button,
    a typed card reply). Customers (no cards) → False, no query. Never raises."""
    try:
        if (action or "").startswith("sqa:"):
            return True
        if not text or not tenant_id or not phone or not cards.cards_enabled(tenant_id):
            return False
        if text.strip().startswith("/"):
            return False
        if typed.is_token(text) and cards.wa_buttons_enabled(tenant_id):
            return True
        from chat import router  # noqa: PLC0415 — P3: the router answers it
        if router.will_take(tenant_id, text):
            return True
        user = resolve_user(tenant_id, phone, channel)
        if not user:
            return False
        p = (repo.ctx_get(tenant_id, user["id"]) or {}).get("pending_input") or None
        if bool(p) and isinstance(p, dict) and not _expired(p):
            return True
        from initiatives import threads  # noqa: PLC0415 — a typed answer in a project thread
        return threads.will_take(tenant_id, user, text)
    except Exception as e:
        log.debug("chat_will_capture_failed", error=str(e)[:160])
        return False


async def _consume(tenant_id: str, user: dict, p: dict, text: str, phone: str, channel: str,
                   chat_id: str) -> Optional[str]:
    aid = p.get("action_id") or ""
    s = text.strip()
    lang = p.get("lang") or ((repo.get_action(aid) or {}).get("subject_json") or {}).get(
        "lang") or "en"
    if s.startswith("/") or _expired(p):
        repo.ctx_clear_pending(tenant_id, user["id"], aid)
        if not p.get("ui"):
            await _restore(tenant_id, aid)
        log.info("chat_pending_cleared", tenant_id=tenant_id, user_id=user["id"],
                 reason="command" if s.startswith("/") else "expired")
        return None
    if s.lower().strip(" .!") in CANCEL_WORDS:
        repo.ctx_clear_pending(tenant_id, user["id"], aid)
        if p.get("ui"):
            return cards.t("OK — cancelled, nothing changed.", "تمام — ألغيت، ما تغيّر شي.", lang)
        await _restore(tenant_id, aid)
        return cards.t("OK — cancelled, nothing changed. The buttons on the card still work.",
                       "تمام — ألغيت، ما تغيّر شي. أزرار البطاقة لسا شغّالة.", lang)
    if p.get("ui"):  # CHAT-UX P3: New project / Change / Other repo text
        from chat import ui  # noqa: PLC0415
        return await ui.consume_text(tenant_id, user, p, s, phone, channel, chat_id)
    a, opt, u, dec, refusal = await actions._load_checked(
        tenant_id, aid, p.get("key") or "", user["id"])
    repo.ctx_clear_pending(tenant_id, user["id"], aid)
    if refusal is not None:
        await _restore(tenant_id, aid)
        return refusal.reply + "\n" + cards.t("(Your message was not applied.)",
                                              "(رسالتك ما انطبّقت.)", _lang_of(a, lang))
    res = await actions.decide(tenant_id, a, u, key=p.get("key") or "", text=s, channel=channel,
                               chat_id=chat_id, channel_user_id=phone)
    if res.state != "done":
        # a question answered / a refusal: the decision is still open — the
        # card gets its buttons back (it showed "… is answering · ↩️ Cancel")
        await _restore(tenant_id, aid)
    log.info("chat_pending_consumed", tenant_id=tenant_id, user_id=user["id"], action_id=aid,
             state=res.state, channel=channel, from_channel=p.get("channel"))
    return res.reply or cards.t("✅ Done.", "✅ تم.", _lang_of(a, lang))


def _lang_of(a: Optional[dict], fallback: str) -> str:
    return ((a or {}).get("subject_json") or {}).get("lang") or fallback
