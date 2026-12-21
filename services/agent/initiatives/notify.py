"""initiatives/notify.py — reach RACI people for Projects (R8.4, R8.6).

Reuses the approver delivery chain (v2/approver_delivery.deliver: Slack DM →
WhatsApp → email, first success wins) — no new channel code.

Gate (R9.2 + the shadow rule): a message is SENT only when
initiatives.flag.user_live(tenant, recipient) — tenant mode on, or shadow AND
the recipient is an explicitly opted internal user. Otherwise it is logged as
"suppressed" (with what would have been sent) and nothing leaves the system.

Language (2026-10-27, initiatives/lang.py): the user's preferred language →
the project's language → the language the user last wrote in → the caller's
lang (a hint) → en. Resolved HERE for every kind, so a caller that passes no
lang (the "architecture answered" notice did) can't send English to an
Arabic owner. tech_support (plain-language audience) gets the plain text
only — the technical suffix (ids) is for technical roles, and never on a
guided card (no ids in user-facing copy).

CHAT-UX P1: card= {decision_id, role: "A"|"C", en, ar} turns a gate message
into a decision card (chat/actions.deliver_card: ui_actions row, Slack
buttons, last-used channel first). en/ar there are the BUTTON-era bodies (no
typed instructions); the regular en/ar text (with the typed /project
commands) stays the fallback for channels without buttons. Cards only when
chat.cards.cards_enabled(tenant) and the decision is still proposed; any card
failure falls back to the plain text (a gate is never lost).

2026-10-26 guided flow (initiatives/guide.py, chat/guide_cards.py): every
Projects message about a project shows the stage tracker on top; internal
ids are replaced by the project's name; where cards are on, a message that
is not a decision card becomes a guide card ending with the ONE next action
as a button (WhatsApp: a numbered reply). Any failure → today's text.
2026-10-27: where cards are on, sentences that tell the user to TYPE a
/project command are dropped (the buttons carry the action; a scrubbed id
made those commands unusable anyway).
"""
from __future__ import annotations

from typing import Optional

from initiatives import flag, threads
from observability.logging import get_logger

log = get_logger(__name__)


def _approver(user: dict, tenant_id: str):
    from identity.approvers import Approver  # noqa: PLC0415
    return Approver(user_id=user["id"], role=user.get("role") or "",
                    email=(user.get("email") or "").strip(), name=user.get("name") or "",
                    phone=(user.get("phone") or "").strip(), primary_channel="",
                    tenant_id=tenant_id)


def pick_lang(user: dict, fallback: str = "en") -> str:
    lang = (user.get("lang") or "").strip().lower()
    if lang and lang != "en":
        return lang
    return fallback or "en"


def is_plain_audience(user: dict) -> bool:
    from identity.permissions import NON_TECHNICAL_ROLES  # noqa: PLC0415
    return (user.get("role") or "") in NON_TECHNICAL_ROLES


def compose(user: dict, en: str, ar: str, *, lang: str = "en", tech_suffix: str = "") -> str:
    body = ar if pick_lang(user, lang).startswith("ar") else en
    if tech_suffix and not is_plain_audience(user):
        body = f"{body}\n{tech_suffix}"
    return body


def _card_kind(tenant_id: str, card: Optional[dict]) -> str:
    """Gate kind for a card request, '' = send plain text."""
    if not card or not card.get("decision_id"):
        return ""
    from chat import cards as _cards  # noqa: PLC0415
    if not _cards.cards_enabled(tenant_id):
        return ""
    from initiatives import store  # noqa: PLC0415
    dec = store.get_decision(tenant_id, int(card["decision_id"])) or {}
    from initiatives import self_close  # noqa: PLC0415
    if not self_close.is_open(dec):
        return ""
    return _cards.decision_kind(dec, card.get("role") or "A")


async def _deliver(tenant_id: str, user: dict, text: str, *, card: Optional[dict],
                   initiative_id: str, lang: str, en: str, ar: str):
    from v2 import approver_delivery  # noqa: PLC0415
    approver = _approver(user, tenant_id)
    try:
        ckind = _card_kind(tenant_id, card)
    except Exception as e:
        log.warning("projects_card_kind_failed", tenant_id=tenant_id, error=str(e)[:200])
        ckind = ""
    if ckind:
        ulang = pick_lang(user, lang)
        body = compose(user, card.get("en") or en, card.get("ar") or ar, lang=lang)
        try:
            from chat import actions as _actions  # noqa: PLC0415
            return await _actions.deliver_card(
                tenant_id=tenant_id, user=user, approver=approver, kind=ckind, body=body,
                fallback=text, initiative_id=initiative_id,
                decision_id=int(card["decision_id"]), lang="ar" if ulang.startswith("ar") else "en",
                technical=not is_plain_audience(user), details=bool(card.get("details")),
                repost=bool(card.get("repost")))
        except approver_delivery.ApproverUnreachable:
            raise
        except Exception as e:  # card machinery broke → today's text, never lose a gate
            log.warning("projects_card_failed_fallback_text", tenant_id=tenant_id,
                        initiative_id=initiative_id, error=str(e)[:300])
    return await approver_delivery.deliver(approver, text=text)


# 2026-10-30: every Projects message goes into the project's ONE thread
@threads.scoped(needs_owner=lambda b: bool(b.get("card")) or threads.needs_owner_kind(
    b.get("kind") or ""))
async def send(tenant_id: str, user: Optional[dict], en: str, ar: str, *, kind: str,
               initiative_id: str = "", lang: str = "en", tech_suffix: str = "",
               card: Optional[dict] = None) -> dict:
    """Deliver one Projects message. Never raises. Returns
    {sent, suppressed, channel, error}."""
    out = {"sent": False, "suppressed": False, "channel": "", "error": "",
           "user_id": (user or {}).get("id", ""), "at": ""}
    if not user or not user.get("id"):
        out["error"] = "no_recipient"
        log.warning("projects_notify_no_recipient", tenant_id=tenant_id, kind=kind,
                    initiative_id=initiative_id)
        return out
    from initiatives.kickoff_state import now_iso  # noqa: PLC0415
    out["at"] = now_iso()
    lang = _resolve_lang(tenant_id, user, initiative_id, lang)
    if not flag.user_live(tenant_id, user["id"]):
        out["suppressed"] = True
        log.info("projects_notify_suppressed", tenant_id=tenant_id, kind=kind,
                 initiative_id=initiative_id, user_id=user["id"],
                 mode=flag.mode(tenant_id), chars=len(en or ""))
        return out
    guided = False
    if initiative_id:
        en, ar, card, guided = _guided(tenant_id, initiative_id, en, ar, card)
    en, card = await _any_lang(tenant_id, user, initiative_id, lang, en, card)
    if guided:
        tech_suffix = ""   # ids never on a guided card
    text = compose(user, en, ar, lang=lang, tech_suffix=tech_suffix)
    if guided and not card and kind not in _NO_GUIDE_CARD:
        try:
            from chat import guide_cards  # noqa: PLC0415
            r = await guide_cards.push_notice(tenant_id, user, initiative_id, text,
                                              lang=pick_lang(user, lang), kind=kind)
            if r.get("sent"):
                out.update(sent=True, channel=r.get("channel") or "")
                log.info("projects_notify_sent", tenant_id=tenant_id, kind=kind,
                         initiative_id=initiative_id, user_id=user["id"], channel=out["channel"],
                         guided=True)
                return out
        except Exception as e:  # the plain text below still goes out
            log.warning("projects_notify_guided_failed", tenant_id=tenant_id, kind=kind,
                        error=str(e)[:200])
    try:
        d = await _deliver(tenant_id, user, text, card=card, initiative_id=initiative_id,
                           lang=lang, en=en, ar=ar)
        out.update(sent=True, channel=d.channel)
        log.info("projects_notify_sent", tenant_id=tenant_id, kind=kind,
                 initiative_id=initiative_id, user_id=user["id"], channel=d.channel)
    except Exception as e:  # ApproverUnreachable or anything else — never raise
        out["error"] = str(e)[:300]
        log.warning("projects_notify_failed", tenant_id=tenant_id, kind=kind,
                    initiative_id=initiative_id, user_id=user["id"], error=str(e)[:300])
    return out


async def _any_lang(tenant_id: str, user: dict, initiative_id: str, lang: str, en: str,
                    card: Optional[dict], *, render=None, stored=None) -> tuple:
    """projects-any-lang (default on): a reader whose stored language is neither English
    nor Arabic gets the English copy rendered ONCE through the shared language layer
    (v2/migration_owner.render: cached, English on any failure); Arabic / English readers are
    unchanged. Never raises."""
    try:
        if lang.startswith("ar"):
            return en, card
        from initiatives import lang as ilang  # noqa: PLC0415
        target = (stored or ilang.stored_any)(tenant_id, user, initiative_id=initiative_id, hint=lang)
        if not target or target in ("en", "ar"):
            return en, card
        from v2 import migration_owner as _mo  # noqa: PLC0415
        rnd = render or _mo.render
        out_en = _mo.finish(await rnd(en, target), target) if en else en
        if card and card.get("en"):
            card = {**card, "en": _mo.finish(await rnd(card["en"], target), target)}
        log.info("projects_notify_any_lang", tenant_id=tenant_id, lang=target, changed=out_en != en)
        return out_en, card
    except Exception as e:  # noqa: BLE001 — English, as before
        log.warning("projects_notify_any_lang_failed", tenant_id=tenant_id, error=str(e)[:160])
        return en, card


def _resolve_lang(tenant_id: str, user: dict, initiative_id: str, hint: str) -> str:
    """initiatives/lang.resolve — preferred → project → last-used → hint."""
    try:
        from initiatives import lang as ilang  # noqa: PLC0415
        return ilang.resolve(tenant_id, user, initiative_id=initiative_id, hint=hint)
    except Exception as e:  # noqa: BLE001 — the hint, as before
        log.debug("projects_notify_lang_failed", error=str(e)[:120])
        return hint or "en"


# plain text (+ tracker) — a "project ended" notice offering "start again" would be odd
_NO_GUIDE_CARD = ("inventory_ready", "project_cancelled")


def _guided(tenant_id: str, initiative_id: str, en: str, ar: str,
            card: Optional[dict]) -> tuple:
    """(en, ar, card, cards_on): ids → the project's name; the stage tracker
    on top where cards are on. Never raises."""
    try:
        from initiatives import guide, store  # noqa: PLC0415
        from initiatives import lang as ilang  # noqa: PLC0415
        ini = store.get(tenant_id, initiative_id) or {}
        names = {initiative_id: ini.get("name") or ""}
        en = guide.scrub_ids(en, names, tenant_id)
        ar = guide.scrub_ids(ar, names, tenant_id, lang="ar")
        from chat import cards as _cards  # noqa: PLC0415
        if not ini or not _cards.cards_enabled(tenant_id):
            return en, ar, card, False
        en, ar = ilang.strip_typed(en), ilang.strip_typed(ar)

        def _card_text(c: dict, k: str) -> str:
            return ilang.strip_typed(guide.scrub_ids(c.get(k) or "", names, tenant_id,
                                                     lang=k))
        if card:
            # 2026-11-02 (owner): NO phase breadcrumb on a decision card — the card has
            # its own title + "project · goal · step" line (chat/card_layout.py); the
            # plain-text fallback of a card has none either
            card = dict(card)
            card["en"], card["ar"] = _card_text(card, "en"), _card_text(card, "ar")
            return en, ar, card, True
        # status / progress messages keep the stage — compact: «المرحلة: التنفيذ (8/8)»
        f = guide.facts(tenant_id, ini)
        t_en, t_ar = guide.tracker(f, "en"), guide.tracker(f, "ar")
        en, ar = f"{t_en}\n{en}", f"{t_ar}\n{ar}"
        return en, ar, card, True
    except Exception as e:
        log.warning("projects_notify_guide_failed", initiative_id=initiative_id,
                    error=str(e)[:200])
        return en, ar, card, False


def record(result: dict) -> dict:
    """Compact form stored on decision_log.raci_snapshot (consulted /
    informed / escalations bookkeeping)."""
    return {k: result.get(k) for k in ("user_id", "sent", "suppressed", "channel", "error", "at")}
