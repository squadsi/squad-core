"""chat/actions.py — ActionRouter: one decision model for every gate button
(CHAT-UX-PLAN.md §2.4, P1).

Outbound (deliver_card): a gate message for a decision becomes a ui_actions
row + a Card; Slack gets Block Kit buttons, other channels get today's text
(typed commands) until P2. The card goes to the user's LAST-USED channel
(conversation_context.last_channel; owner decision 2026-10-25) and can be
decided from any channel.

Click (click): the payload is never trusted —
  1. the action must exist, belong to the channel's tenant, be open and
     not expired, and the option must be one of its buttons;
  2. the decision must still be the one waiting (status proposed AND the
     gate's current pending decision) — else the card is superseded;
  3. the clicker is re-authorized NOW: Projects visible to them, RACI A of
     the decision (snapshot A or an escalation target) AND their CURRENT
     global role may hold A (R8.9 — never above the global role); a consult
     note needs C (or A);
  4. needs_text buttons (Change / Answer / Add a note) store pending_input in
     conversation_context — the user's next plain message on ANY channel is
     the text (chat/pending.py), 30 min, 'cancel' or any /command clears it;
  5. otherwise claim the row (open → used, one conditional UPDATE: a double
     click / Slack retry / second channel gets "already decided") and run the
     SAME handler as the typed command (/project approve|change|answer|
     comment) — so typed and clicked decisions can never drift;
  6. on success every copy of every card for that decision is closed (buttons
     replaced by "✅ Approved by Alex · Slack · 21:04 UTC"); on a refusal the
     claim is released and nothing changed.

Typed decisions close cards too: cmd_project calls sweep_initiative after
approve / change / answer / go.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import channels as _channels
from chat import cards, repo
from initiatives import threads
from observability.logging import get_logger

log = get_logger(__name__)

_BG: set = set()


@dataclass
class ClickResult:
    ok: bool
    reply: str
    state: str              # done | pending_text | refused | already | stale | invalid | error
    ephemeral: bool = False


def _now_hm() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M UTC")


def _lang(a: dict) -> str:
    return ((a or {}).get("subject_json") or {}).get("lang") or "en"


def _bg(coro, what: str) -> None:
    async def _run():
        try:
            await coro
        except Exception as e:  # never break the caller
            log.warning("chat_bg_failed", what=what, error=str(e)[:300])
    try:
        t = asyncio.get_running_loop().create_task(_run())
    except RuntimeError as e:  # no running loop (sync caller) — skip, logged
        log.debug("chat_bg_no_loop", what=what, error=str(e)[:120])
        coro.close()
        return
    _BG.add(t)
    t.add_done_callback(_BG.discard)


# ── outbound ─────────────────────────────────────────────────────────────

def last_channel(tenant_id: str, user_id: str) -> str:
    try:
        return ((repo.ctx_get(tenant_id, user_id) or {}).get("last_channel") or "")
    except Exception as e:
        log.debug("chat_last_channel_failed", error=str(e)[:160])
        return ""


# ── 2026-10-29 owner audit: ONE open card per decision per person ─────────
# A retry, a worker restart re-running a send, a second process or the
# guide's 🏗️ button must never post the same question again under the first.
# A copy counts when it was delivered, or is still being delivered (< this
# many seconds old, no delivery recorded yet).
_INFLIGHT_S = 120
# present_here: an open copy delivered into THIS chat less than this long ago
# is "right above" — no second copy; older ones are replaced (closed + re-post).
_HERE_FRESH_S = 1800


def _live_copies(tenant_id: str, decision_id: int, user_id: str, kind: str) -> list:
    try:
        rows = repo.open_copies(tenant_id, int(decision_id), user_id,
                                consult=(kind == "consult"))
    except Exception as e:  # dedupe is best-effort — never lose a gate card
        log.warning("chat_card_dedup_read_failed", error=str(e)[:200])
        return []
    return [a for a in rows if (a.get("deliveries_json") or [])
            or int(a.get("age_s") or 0) < _INFLIGHT_S]


def _delivery_of(a: dict, user: dict):
    from v2 import approver_delivery  # noqa: PLC0415
    d = (a.get("deliveries_json") or [{}])[-1] if a.get("deliveries_json") else {}
    return approver_delivery.Delivery(
        user_id=user.get("id") or "", name=user.get("name") or "",
        channel=d.get("channel") or "web", target=d.get("target") or "",
        dm_channel=d.get("chat_id") or "", ts=str(d.get("ts") or d.get("message_id") or ""))


@threads.scoped(needs_owner=True)   # 2026-10-30: in the project's thread, the owner pinged
async def deliver_card(*, tenant_id: str, user: dict, approver: Any, kind: str, body: str,
                       fallback: str, initiative_id: str, decision_id: int, lang: str,
                       technical: bool, details: bool = False, repost: bool = False):
    """Create the action, send it (add-on buttons / web outbox) to the
    user's last-used channel first, record the delivery. Returns the
    approver_delivery.Delivery; raises like deliver() when unreachable.

    Idempotent per (decision, person): while an open copy exists the card is
    NOT sent again — the existing delivery is returned (chat_card_dedup).
    repost=True (an explicit re-present) sends a fresh copy and closes the
    older ones, so there is still exactly ONE open card."""
    from v2 import approver_delivery  # noqa: PLC0415
    older = _live_copies(tenant_id, decision_id, user["id"], kind)
    if older and not repost:
        log.info("chat_card_dedup", tenant_id=tenant_id, decision_id=decision_id,
                 action_id=older[0]["id"], kind=kind, user_id=user["id"], where="deliver")
        return _delivery_of(older[0], user)
    card = cards.build(kind, body, iid=initiative_id, did=decision_id, lang=lang,
                       technical=technical,
                       project_kind=_project_kind(tenant_id, kind, initiative_id), details=details)
    try:
        await sweep_initiative(tenant_id, initiative_id)
    except Exception as e:
        log.debug("chat_presend_sweep_failed", error=str(e)[:200])
    aid = repo.create_action(
        tenant_id=tenant_id, actor_user_id=user["id"], kind=kind, initiative_id=initiative_id,
        decision_id=decision_id, options=card.options(),
        subject={"body": body[:12000], "lang": lang, "footer": card.footer})
    if not repost:
        # two senders racing past the check above: the OLDEST copy wins
        first = next(iter(_live_copies(tenant_id, decision_id, user["id"], kind)), None)
        if first and first["id"] != aid:
            repo.supersede(aid, "superseded")
            log.info("chat_card_dedup", tenant_id=tenant_id, decision_id=decision_id,
                     action_id=first["id"], kind=kind, user_id=user["id"], where="race")
            return _delivery_of(first, user)
    prefer = last_channel(tenant_id, user["id"])
    try:
        d = await approver_delivery.deliver(approver, text=fallback, card=card, action_id=aid, prefer=prefer)
    except Exception:
        repo.supersede(aid, "expired")
        raise
    # add-ons render real buttons; the web outbox / CLI show the options and
    # answer through POST /api/chat/click (same checks as any click)
    numbered = d.channel == "web" and cards.wa_buttons_enabled(tenant_id)
    rec = {"channel": d.channel, "chat_id": d.dm_channel, "ts": d.ts, "target": d.target,
           "with_buttons": True, "numbered": numbered}
    repo.add_delivery(aid, rec)
    if numbered:
        try:
            from chat import typed  # noqa: PLC0415
            repo.ctx_set_numbered(tenant_id, user["id"], typed.card_map(aid, card, d.channel))
        except Exception as e:  # the words / buttons still work without the map
            log.warning("chat_numbered_map_failed", tenant_id=tenant_id, error=str(e)[:200])
    log.info("chat_card_sent", tenant_id=tenant_id, action_id=aid, kind=kind,
             decision_id=decision_id, channel=d.channel, user_id=user["id"],
             numbered=numbered)
    if repost and older:
        await _close_replaced(tenant_id, older, lang)
    return d


async def send_card_to_person(tenant_id: str, user: dict, approver: Any, card, aid: str,
                              fallback: str, *, prefer: str = "") -> Any:
    """A card to a person who is not in a chat with us right now: their
    last-used channel first (an add-on with buttons), else the web outbox
    (admin UI / `squad chat`). Records the delivery and, on text channels,
    the numbered map (so "1" / "2" answer it). Returns the Delivery; raises
    approver_delivery.ApproverUnreachable when nothing worked."""
    from v2 import approver_delivery  # noqa: PLC0415
    prefer = prefer or last_channel(tenant_id, user["id"])
    d = await approver_delivery.deliver(approver, text=fallback, card=card, action_id=aid, prefer=prefer)
    numbered = d.channel == "web" and cards.wa_buttons_enabled(tenant_id)
    repo.add_delivery(aid, {"channel": d.channel, "chat_id": d.dm_channel, "ts": d.ts, "target": d.target,
                            "ui": True, "with_buttons": True, "numbered": numbered})
    if numbered:
        try:
            from chat import typed  # noqa: PLC0415
            repo.ctx_set_numbered(tenant_id, user["id"], typed.card_map(aid, card, d.channel))
        except Exception as e:  # the words / buttons still work without the map
            log.warning("chat_numbered_map_failed", tenant_id=tenant_id, error=str(e)[:200])
    return d


async def _close_replaced(tenant_id: str, older: list, lang: str) -> None:
    """The older copies of a re-posted card: closed, one line, no buttons."""
    closed = [a for a in older if repo.supersede(a["id"], "superseded")]
    if not closed:
        return
    try:
        await update_copies(tenant_id, closed, outcome=lambda a: cards.t(
            "⬇️ Same question — answer it on the newer message below.",
            "⬇️ نفس السؤال — جاوبه عالرسالة الأحدث تحت.", _lang(a)))
    except Exception as e:  # the old buttons are already dead (state superseded)
        log.warning("chat_card_replace_edit_failed", error=str(e)[:200])


@threads.scoped(needs_owner=lambda b: bool(b.get("decision_id")))
async def present_here(*, tenant_id: str, user: dict, kind: str, body: str, initiative_id: str,
                       decision_id: int, lang: str, technical: bool, channel: str, chat_id: str,
                       phone: str, tracker: bool = True, details: bool = False) -> bool:
    """A gate card posted INTO the chat the user is already in (2026-10-26:
    the project sheet in the kickoff chat when the A is the requester) instead
    of their last-used DM. Same ui_actions row, click path (authorize /
    stale / claim / the typed handler), sweep and close as deliver_card.
    Only where a chat add-on can show buttons (ChannelAdapter.present_card),
    never in a shared chat. False =
    nothing posted — the caller sends today's text (typed replies keep working)."""
    if not cards.cards_enabled(tenant_id):
        return False
    adapter = _channels.adapter_for(channel)
    if adapter is None or not _channels.registry.has_hook(channel, "present_card") or not chat_id \
            or _channels.registry.is_shared_chat(channel, chat_id):
        return False
    via = channel
    # 2026-10-29 owner audit (decision 231 posted three times in 12 s: the
    # card, then two 🏗️ guide presses each posted it again): a copy of this
    # decision delivered into THIS chat a moment ago is right above — no new
    # copy. An older / elsewhere copy is replaced: the new one is posted and
    # the old one closed, so exactly one card can be answered.
    older = _live_copies(tenant_id, decision_id, user["id"], kind) if decision_id else []
    here_fresh = [a for a in older if int(a.get("age_s") or 0) < _HERE_FRESH_S and any(
        str(d.get("chat_id") or "") == str(chat_id or "")
        for d in (a.get("deliveries_json") or []))]
    if here_fresh:
        log.info("chat_card_dedup", tenant_id=tenant_id, decision_id=decision_id,
                 action_id=here_fresh[0]["id"], kind=kind, user_id=user["id"], where="here")
        return True
    # 2026-11-02 (owner): no phase breadcrumb on a decision card (chat/card_layout.py);
    # `tracker` is kept for callers, status messages carry the compact stage line
    card = cards.build(kind, body, iid=initiative_id, did=decision_id, lang=lang,
                       technical=technical,
                       project_kind=_project_kind(tenant_id, kind, initiative_id), details=details)
    if card is None:
        return False
    try:
        await sweep_initiative(tenant_id, initiative_id)   # older versions' buttons close
    except Exception as e:
        log.debug("chat_here_presweep_failed", error=str(e)[:200])
    aid = repo.create_action(
        tenant_id=tenant_id, actor_user_id=user["id"], kind=kind, initiative_id=initiative_id,
        decision_id=decision_id, options=card.options(),
        subject={"body": card.text[:12000], "lang": lang, "footer": card.footer, "in_chat": True})
    rec = None
    try:
        rec = await adapter.present_card(
            origin={"tenant_id": tenant_id, "user_id": user["id"], "channel": channel, "phone": phone,
                    "chat_id": chat_id, "lang": lang}, card=card, action_id=aid)
    except Exception as e:
        log.warning("chat_here_post_failed", tenant_id=tenant_id, channel=via, error=str(e)[:200])
    if not rec:
        repo.supersede(aid, "expired")
        return False
    repo.add_delivery(aid, {**rec, "channel": rec.get("channel") or channel})
    log.info("chat_card_in_chat", tenant_id=tenant_id, action_id=aid, kind=kind,
             decision_id=decision_id, channel=via, user_id=user["id"])
    if older:
        await _close_replaced(tenant_id, older, lang)
    return True


def _with_tracker(tenant_id: str, initiative_id: str, body: str, lang: str) -> str:
    """2026-10-26 guided flow: the stage tracker on top of an in-chat gate card."""
    try:
        from initiatives import guide  # noqa: PLC0415
        from initiatives import store as istore  # noqa: PLC0415
        ini = istore.get(tenant_id, initiative_id)
        line = guide.tracker_for(tenant_id, ini, lang) if ini else ""
        return f"{line}\n\n{body}" if line else body
    except Exception as e:  # the card goes out without it
        log.debug("chat_card_tracker_failed", error=str(e)[:160])
        return body






def _project_kind(tenant_id: str, kind: str, initiative_id: str) -> str:
    """The project's kind for a sheet card's switch button ('' = no button)."""
    if kind != "charter" or not initiative_id:
        return ""
    try:
        from initiatives import store as istore  # noqa: PLC0415
        return (istore.get(tenant_id, initiative_id) or {}).get("kind") or ""
    except Exception as e:
        log.debug("chat_card_project_kind_failed", error=str(e)[:160])
        return ""






# ── closing copies ───────────────────────────────────────────────────────



def card_title(a: dict, n: int = 60) -> str:
    body = ((a.get("subject_json") or {}).get("body") or "").strip().splitlines()
    first = (body[0] if body else "").strip(" *_")
    return first if len(first) <= n else first[: n - 1].rstrip() + "…"


async def _wa_notices(actions: list, notice: Callable[[dict], str], skip_target: str) -> int:
    """Copies that cannot be edited (numbered text on a text channel) get ONE
    short follow-up ("✅ Approved by Alex · 21:04 UTC — <card>"), except the
    chat the decision was made in (that reply already carries the line)."""
    targets = []
    for a in actions:
        for d in a.get("deliveries_json") or []:
            tgt = str(d.get("target") or "")
            if d.get("numbered") and tgt and tgt.lstrip("+") != (skip_target or "").lstrip("+"):
                line = notice(a)
                if line and (tgt, line, d.get("channel") or "web") not in targets:
                    targets.append((tgt, line, d.get("channel") or "web"))
    if not targets:
        return 0
    import shared  # noqa: PLC0415
    n = 0
    for tgt, line, ch in targets:
        try:
            await shared.wa_send(tgt, line, ch)
            n += 1
        except Exception as e:
            log.warning("chat_notice_failed", error=str(e)[:200])
    return n


async def update_copies(tenant_id: str, actions: list, *,
                        outcome: Optional[Callable[[dict], str]] = None,
                        status: str = "", wa_notice: Optional[Callable[[dict], str]] = None,
                        skip_wa: str = "", options: Optional[list] = None) -> int:
    """Re-render every delivered copy through the add-on that delivered it
    (ChannelAdapter.update_card): closed (outcome(action) line, no buttons) or
    still open with a status line. Copies that cannot be edited get a short
    follow-up when wa_notice is given. options = the buttons to show instead
    of the card's own (the waiting-for-text state shows only ↩️ Cancel).
    Best-effort; returns #copies updated."""
    if wa_notice is not None:
        try:
            await _wa_notices(actions, wa_notice, skip_wa)
        except Exception as e:
            log.warning("chat_notices_failed", error=str(e)[:200])
    n = 0
    for a in actions:
        subj = a.get("subject_json") or {}
        body = subj.get("body") or ""
        for d in a.get("deliveries_json") or []:
            adapter = _channels.adapter_for(d.get("channel") or "")
            if adapter is None or not _channels.registry.has_hook(d.get("channel") or "", "update_card"):
                continue
            opts = options if options is not None else (a.get("options_json") or [])
            card = cards.Card(kind=a.get("kind") or "", text=body, lang=_lang(a), footer=subj.get("footer") or "",
                              actions=[cards.Button(**{k: o[k] for k in ("key", "label", "style", "needs_text", "row")
                                                       if k in o}) for o in opts] if outcome is None else [])
            try:
                ok = await adapter.update_card(tenant_id=tenant_id, delivery=d, text=body, card=card,
                                               action_id=a["id"], closed_line=outcome(a) if outcome else "",
                                               status=status)
                n += 1 if ok else 0
            except Exception as e:
                log.warning("chat_card_update_error", channel=d.get("channel"), error=str(e)[:200])
    return n


def _who(tenant_id: str, user_id: str) -> str:
    if not user_id:
        return ""
    try:
        from initiatives import store as istore  # noqa: PLC0415
        u = istore.get_user(user_id, tenant_id) or {}
        return u.get("name") or (u.get("email") or "").split("@")[0] or user_id
    except Exception as e:
        log.debug("chat_who_failed", error=str(e)[:120])
        return user_id


def _decided_line(tenant_id: str, a: dict, dec: dict) -> str:
    lang = _lang(a)
    st = (dec or {}).get("status") or ""
    if st in ("active", "rejected"):
        key = "change" if st == "rejected" else (
            "answer" if a.get("kind") in ("spec_no_pr", "spec_retry", "spec_fix", "spec_cleared",
                                          "spec_hold", "spec_run", "stale_decision", "question",
                                          "qchoice", "replan")
            else "approve")
        return cards.outcome_line(a.get("kind") or "", key, _who(tenant_id, dec.get("decided_by")),
                                  "", "", lang)
    return cards.superseded_line(lang, st)


def _wa_line(line_of: Callable[[dict], str]) -> Callable[[dict], str]:
    def f(a: dict) -> str:
        line = line_of(a)
        title = card_title(a)
        return f"{line} — {title}" if line and title else line
    return f


async def close_decision(tenant_id: str, decision_id: int, outcome: Callable[[dict], str],
                         also: Optional[list] = None, skip_wa: str = "") -> int:
    """Close every open card for this decision (all users, all channels) +
    the given already-claimed ones."""
    acts = [a for a in repo.open_for_decision(tenant_id, decision_id) if repo.supersede(a["id"])]
    seen = {a["id"] for a in acts}
    acts += [a for a in also or [] if a and a["id"] not in seen]
    return await update_copies(tenant_id, acts, outcome=outcome, wa_notice=_wa_line(outcome),
                               skip_wa=skip_wa)


def _decided_notice(tenant_id: str) -> Callable[[dict], str]:
    """WhatsApp follow-up only for a real decision (approved / changed /
    answered elsewhere) — never for a card merely replaced by a newer one."""
    def f(a: dict) -> str:
        dec = a.get("_dec") or {}
        if dec.get("status") not in ("active", "rejected"):
            return ""
        return _wa_line(lambda x: _decided_line(tenant_id, x, dec))(a)
    return f


async def sweep_initiative(tenant_id: str, initiative_id: str) -> int:
    """Close cards whose decision is no longer the waiting one (decided by a
    typed command, superseded by a new version, ...). Idempotent."""
    if not tenant_id or not initiative_id:
        return 0
    from initiatives import store as istore  # noqa: PLC0415
    closed = []
    for a in repo.open_for_initiative(tenant_id, initiative_id):
        dec = istore.get_decision(tenant_id, a["decision_id"]) if a.get("decision_id") else None
        if _stale_reason(tenant_id, a, dec) and repo.supersede(a["id"]):
            a["_dec"] = dec
            closed.append(a)
    if closed:
        log.info("chat_cards_swept", tenant_id=tenant_id, initiative_id=initiative_id,
                 n=len(closed))
        await update_copies(tenant_id, closed,
                            outcome=lambda x: _decided_line(tenant_id, x, x.get("_dec") or {}),
                            wa_notice=_decided_notice(tenant_id))
    return len(closed)


def schedule_sweep(tenant_id: str, initiative_id: str) -> None:
    _bg(sweep_initiative(tenant_id, initiative_id), "sweep")


# ── checks ───────────────────────────────────────────────────────────────

def _self_closed(dec: dict) -> bool:
    from initiatives import self_close  # noqa: PLC0415
    return self_close.is_self_closed(dec)


def _archived(tenant_id: str, iid: str) -> bool:
    try:
        from initiatives import store as _st  # noqa: PLC0415
        return bool((_st.get(tenant_id, iid) or {}).get("archived_at"))
    except Exception as e:  # never block a card on the extra check
        log.debug("chat_card_archived_check_failed", error=str(e)[:160])
        return False


def _stale_reason(tenant_id: str, a: dict, dec: Optional[dict]) -> str:
    """'' = the card's decision is still the one waiting."""
    lang = _lang(a)
    if a.get("is_expired"):
        return cards.t("This card expired.", "هالبطاقة انتهت صلاحيتها.", lang)
    if not dec:
        return cards.superseded_line(lang)
    if dec.get("status") != "proposed":
        return cards.superseded_line(lang, dec.get("status") or "")
    if _self_closed(dec):     # 2026-11-02: Squad closed its own false alarm (self_close)
        return cards.superseded_line(lang, "superseded")
    kind, iid, did = a.get("kind"), a.get("initiative_id") or "", int(a.get("decision_id") or 0)
    if iid and _archived(tenant_id, iid):   # alembic 101: read-only — its cards close
        return cards.t("📦 This project is archived (read-only) — /project unarchive "
                       f"{iid} brings it back.",
                       f"📦 هالمشروع مؤرشف (للقراءة بس) — /project unarchive {iid} "
                       "بيرجّعه.", lang)
    if kind == "charter":
        from initiatives import store as istore  # noqa: PLC0415
        pc = istore.pending_charter(tenant_id, iid)
        if not pc or int(pc["id"]) != did:
            return cards.superseded_line(lang)
    elif kind in ("plan", "checkin", "milestone_done"):
        from initiatives import gates  # noqa: PLC0415
        g = gates.pending_gate(tenant_id, iid)
        if not g or int(g["id"]) != did:
            return cards.superseded_line(lang)
    elif kind in ("brief", "phase_next"):   # 2026-10-31 Discovery
        from initiatives import discovery_flow  # noqa: PLC0415
        g = (discovery_flow.pending_brief if kind == "brief" else
             discovery_flow.pending_phase)(tenant_id, iid)
        if not g or int(g["id"]) != did:
            return cards.superseded_line(lang)
    return ""


def authorize(tenant_id: str, a: dict, dec: dict, user: dict) -> str:
    """'' = allowed. Re-checked at every click (the A may have moved since the
    card was sent: escalation, re-assignment, role change)."""
    from commands.handlers.project import _refusal  # noqa: PLC0415
    from initiatives import flag, raci  # noqa: PLC0415
    from initiatives import store as istore  # noqa: PLC0415
    lang = _lang(a)
    uid = user.get("id") or ""
    if not flag.user_live(tenant_id, uid):
        return cards.t("Projects isn't enabled for you in this workspace.",
                       "المشاريع مش مفعّلة إلك بهالمساحة.", lang)
    snap = dec.get("raci_snapshot") or {}
    if a.get("kind") == "consult":
        if uid in (snap.get("C") or []) or istore.may_decide(dec, uid):
            return ""
        return _refusal("not_accountable", lang)
    dtype = dec.get("decision_type") or "open_question"
    if not istore.may_decide(dec, uid) or not raci.role_allows(user.get("role") or "", "A", dtype):
        return _refusal("not_accountable", lang)
    return ""


def command_for(kind: str, key: str, iid: str, did: int, text: str = "",
                value: str = "") -> tuple:
    """(verb, rest) of the /project handler that the button stands for."""
    text = (text or "").strip()
    if kind == "qchoice":
        # 2026-11-03: an option button records its plain answer sentence through the
        # SAME answer path as a typed answer (initiatives/plain_question.py)
        if key.startswith("o"):
            return ("answer", f"{iid} {did} {value.strip()}") if value.strip() else ("", "")
        return "answer", f"{iid} {did} {text}"
    if kind == "replan":   # 2026-11-03: ✅ = apply the re-plan, ✏️ = another round
        return "answer", f"{iid} {did} " + ("ok" if key == "approve" else text)
    if kind == "charter" and key == "kind":
        return "kind", f"{iid} switch"
    if kind == "charter" and key == "redraft":
        return "redraft", iid
    if kind == "milestone_done" and key == "attest":   # owner-attested done
        return "approve", f"{iid} attested"
    if kind in ("charter", "plan", "checkin", "milestone_done", "brief", "phase_next"):
        return ("approve", iid) if key == "approve" else ("change", f"{iid} {text}")
    if kind == "brief_choice":   # 2026-10-31: 1️⃣ / 2️⃣ / 3️⃣ = that option (discovery_flow)
        return "answer", f"{iid} {did} " + (key if key in ("o1", "o2", "o3") else text)
    if kind in ("spec_no_pr", "spec_retry", "spec_fix", "spec_cleared", "spec_hold", "spec_run",
                "stale_decision", "question"):
        word = {"skip": "skip", "keep": "keep", "retire": "retire", "retry": "retry",
                "accept": "accept", "ran": f"ran: {text}", "nomerge": "nomerge"}.get(key) or text
        return "answer", f"{iid} {did} {word}"
    if kind == "arch":
        # ✅ OK = the recommendation on the card stands (architecture.accepted)
        return "answer", f"{iid} {did} " + ("ok" if key == "keep" else text)
    if kind == "reuse":
        # ♻️ / ➕ / 🆕 (initiatives/reuse.py: the choice → the binding line)
        return "answer", f"{iid} {did} " + (key if key in ("reuse", "extend", "new") else text)
    if kind == "consult":
        return "comment", f"{iid} {text}"
    return "", ""


async def _run_handler(ctx, user: dict, verb: str, rest: str, lang: str):
    from commands.handlers import project as P  # noqa: PLC0415
    return await P._HANDLERS[verb](ctx, user, rest, lang)


def _refused(text: str, state: str = "refused") -> ClickResult:
    return ClickResult(False, text, state, ephemeral=True)


async def _already(tenant_id: str, a: dict) -> ClickResult:
    lang = _lang(a)
    if a.get("state") == "used" and a.get("used_by"):
        line = cards.outcome_line(a.get("kind") or "", a.get("used_option") or "",
                                  _who(tenant_id, a["used_by"]), a.get("used_channel") or "",
                                  "", lang)
        return _refused(cards.t(f"Already decided — {line}.", f"انحسم من قبل — {line}.", lang),
                        "already")
    return _refused(cards.superseded_line(lang), "already")


# ── the router ───────────────────────────────────────────────────────────

async def _load_checked(tenant_id: str, action_id: str, key: str, user_id: str):
    """(action, option, user, decision, refusal ClickResult|None)."""
    from initiatives import store as istore  # noqa: PLC0415
    a = repo.get_action(action_id) if action_id else None
    if not a or a.get("tenant_id") != tenant_id:
        # wrong tenant looks exactly like a missing id (no oracle)
        return None, None, None, None, _refused(
            "This button isn't valid here. / هالزر مش صالح هون.", "invalid")
    lang = _lang(a)
    opt = cards.option(a.get("options_json") or [], key)
    if not opt:
        return a, None, None, None, _refused(cards.superseded_line(lang), "invalid")
    if a.get("state") != "open":
        return a, opt, None, None, await _already(tenant_id, a)
    user = istore.get_user(user_id, tenant_id) if user_id else None
    if not user:
        return a, opt, None, None, _refused(cards.t(
            "I couldn't match you to a member of this workspace.",
            "ما قدرت لاقيك كعضو بهالمساحة.", lang))
    dec = istore.get_decision(tenant_id, a["decision_id"]) if a.get("decision_id") else None
    stale = _stale_reason(tenant_id, a, dec)
    if stale:
        if repo.supersede(a["id"]):
            a["_dec"] = dec or {}
            await update_copies(tenant_id, [a], outcome=lambda x: _decided_line(
                tenant_id, x, dec or {}), wa_notice=_decided_notice(tenant_id))
        return a, opt, user, dec, _refused(stale, "stale")
    err = authorize(tenant_id, a, dec, user)
    if err:
        log.info("chat_click_refused", tenant_id=tenant_id, action_id=a["id"], user_id=user_id)
        return a, opt, user, dec, _refused(err)
    return a, opt, user, dec, None


def _observe(channel: str, state: str, t0: float, a: Optional[dict] = None) -> None:
    """CHAT-UX P6 dashboards: tap → handled (every click) and card sent →
    deciding tap (decided cards). Never raises."""
    try:
        import time as _time  # noqa: PLC0415

        from observability.metrics import (  # noqa: PLC0415
            chat_click_handle_seconds,
            chat_decision_latency_seconds,
        )
        chat_click_handle_seconds.labels(channel=channel or "?", state=state).observe(
            max(0.0, _time.monotonic() - t0))
        created = (a or {}).get("created_at")
        if state == "done" and isinstance(created, datetime):
            age = (datetime.now(timezone.utc) - created).total_seconds()
            chat_decision_latency_seconds.labels(channel=channel or "?",
                                                 kind=(a or {}).get("kind") or "?").observe(
                max(0.0, age))
    except Exception as e:
        log.debug("chat_click_metric_failed", error=str(e)[:120])


async def click(*, tenant_id: str, user_id: str, action_id: str, key: str, channel: str,
                chat_id: str = "", channel_user_id: str = "",
                selected: Optional[list] = None) -> ClickResult:
    import time as _time  # noqa: PLC0415

    from security import decision_actor  # noqa: PLC0415
    t0 = _time.monotonic()
    # 2026-10-29 Phase 6 / 19: a press is the presser's OWN channel event —
    # never replayed "as the user" from a shell (10-28 21:24, decision #213)
    import contextlib  # noqa: PLC0415
    try:
        owner = (decision_actor.as_owner(user_id, channel) if user_id
                 else contextlib.nullcontext())
        owner.__enter__()
    except decision_actor.ReplayRefused as e:
        decision_actor.audit_replay_refused(tenant_id=tenant_id, user_id=user_id,
                                            what=f"click {action_id}:{key}", channel=channel)
        log.warning("chat_click_replay_refused", tenant_id=tenant_id, action_id=action_id,
                    error=str(e)[:200])
        return _refused("A button press can only come from the person's own chat — nothing "
                        "was changed. / الضغطة لازم تجي من محادثة الشخص نفسه — ما تغيّر شي.",
                        "replay_refused")
    try:
        res = await _click(tenant_id=tenant_id, user_id=user_id, action_id=action_id, key=key,
                           channel=channel, chat_id=chat_id, channel_user_id=channel_user_id,
                           selected=selected)
    finally:
        owner.__exit__(None, None, None)
    a = None
    if res.state == "done":
        try:
            a = repo.get_action(action_id) if action_id else None
        except Exception as e:
            log.debug("chat_click_metric_action_failed", error=str(e)[:120])
    _observe(channel, res.state, t0, a)
    return res


async def _click(*, tenant_id: str, user_id: str, action_id: str, key: str, channel: str,
                 chat_id: str = "", channel_user_id: str = "",
                 selected: Optional[list] = None) -> ClickResult:
    # CHAT-UX P3: menus / confirm / pick cards (no decision behind them)
    from chat import ui  # noqa: PLC0415
    a0 = repo.get_action(action_id) if action_id else None
    threads.bind_for_action(tenant_id, a0)   # 2026-10-30: reply + follow-ups in its thread
    if a0 and a0.get("kind") == "member_add":   # 2026-10-29 Phase 7 / 23 (identity/no_projects.py)
        from identity import no_projects  # noqa: PLC0415
        return await no_projects.click(tenant_id=tenant_id, user_id=user_id, a=a0, key=key,
                                       channel=channel)
    if a0 and a0.get("kind") in ui.UI_KINDS:
        return await ui.click(tenant_id=tenant_id, user_id=user_id, a=a0, key=key,
                              channel=channel, chat_id=chat_id, channel_user_id=channel_user_id,
                              selected=selected)
    if key == cards.CANCEL_BUTTON.key:
        return await _cancel_click(tenant_id, a0, user_id)
    a, opt, user, dec, refusal = await _load_checked(tenant_id, action_id, key, user_id)
    if refusal is not None:
        return refusal
    lang = _lang(a)
    try:
        repo.ctx_touch(tenant_id, user["id"], project_id=a.get("initiative_id") or "")
    except Exception as e:
        log.debug("chat_ctx_touch_failed", error=str(e)[:160])
    if key == cards.DETAILS_BUTTON.key:
        return await _details(tenant_id, a, user, channel=channel, chat_id=chat_id,
                              phone=channel_user_id)
    if a.get("kind") == "milestone_done" and key in ("dead_rm", "dead_keep"):
        # 2026-11-02: the goal card's dead-file list (initiatives/dead_review.py)
        from initiatives import dead_review  # noqa: PLC0415
        if key == "dead_keep":
            return await dead_review.keep(tenant_id, a, user, lang)
        note = dead_review.cleanup_note(dead_review.listed(tenant_id, a))
        if not note:
            return _refused(cards.superseded_line(lang), "invalid")
        return await decide(tenant_id, a, user, key=key, text=note, channel=channel,
                            chat_id=chat_id, channel_user_id=channel_user_id)
    if opt.get("needs_text"):
        from datetime import timedelta  # noqa: PLC0415
        prev = _live_pending(tenant_id, user["id"])
        again = bool(prev) and prev.get("action_id") == a["id"] and prev.get("key") == key
        exp = datetime.now(timezone.utc) + timedelta(minutes=cards.PENDING_TTL_MIN)
        if not again:
            repo.ctx_set_pending(tenant_id, user["id"], {
                "action_id": a["id"], "key": key, "kind": a.get("kind"),
                "initiative_id": a.get("initiative_id"), "decision_id": a.get("decision_id"),
                "channel": channel, "chat": chat_id, "expires_at": exp.isoformat()})
        prompt = {
            "change": cards.t("✏️ What should change? Send it as your next message — here or on "
                              "any channel you use with me. Type cancel to stop.",
                              "✏️ شو بدك تغيّر؟ ابعتها برسالتك الجاية — هون أو على أي قناة "
                              "بتحكيني منها. اكتب cancel لتلغي.", lang),
            "answer": cards.t("✏️ What's your answer? Send it as your next message. Type cancel "
                              "to stop.", "✏️ شو جوابك؟ ابعته برسالتك الجاية. اكتب cancel لتلغي.",
                              lang),
            "ran": cards.t("✅ Paste the results (or attach the file) as your next message. Type "
                           "cancel to stop.", "✅ الصق النتايج (أو ارفق الملف) برسالتك الجاية. "
                           "اكتب cancel لتلغي.", lang),
            "note": cards.t("📝 Send your note as your next message. Type cancel to stop.",
                            "📝 ابعت ملاحظتك برسالتك الجاية. اكتب cancel لتلغي.", lang),
            "ask": cards.t("❓ What's your question? Send it as your next message — I'll answer "
                           "it and ask the decision again. Type cancel to stop.",
                           "❓ شو سؤالك؟ ابعته برسالتك الجاية — بجاوبك وبرجع بسألك القرار. "
                           "اكتب cancel لتلغي.", lang),
        }.get(key) or cards.t("Send it as your next message.", "ابعتها برسالتك الجاية.", lang)
        if again:
            # a double press / Slack retry: same state, nothing re-sent or re-edited
            log.info("chat_click_pending_again", tenant_id=tenant_id, action_id=a["id"], key=key)
            return ClickResult(True, prompt, "pending_text")
        if prev and prev.get("action_id") and prev.get("action_id") != a["id"] \
                and not prev.get("ui"):
            await _reopen(tenant_id, prev["action_id"])   # that card's buttons come back
        # 2026-10-26 owner: the pressed card changes IN PLACE — who pressed what,
        # where, when; its buttons give way to ↩️ Cancel
        await update_copies(tenant_id, [a], status=cards.waiting_line(
            key, user.get("name") or "", channel, _now_hm(), lang),
            options=[_cancel_option(lang)])
        log.info("chat_click_pending_text", tenant_id=tenant_id, action_id=a["id"], key=key,
                 user_id=user["id"], channel=channel)
        return ClickResult(True, prompt, "pending_text")
    return await decide(tenant_id, a, user, key=key, text="", channel=channel, chat_id=chat_id,
                        channel_user_id=channel_user_id)


async def _details(tenant_id: str, a: dict, user: dict, *, channel: str, chat_id: str,
                   phone: str) -> ClickResult:
    """🔎 Details on an architecture card (2026-10-27 owner): the full context
    (every repo + stack, the sheet quotes, workspace guidance, the plan's
    original text) as a paginated read — Slack: in the card's thread;
    Telegram / elsewhere: a separate message. The card itself, its buttons
    and the decision never change."""
    from chat import guide_cards, ui  # noqa: PLC0415
    from initiatives import store as istore  # noqa: PLC0415
    lang = _lang(a)
    iid, did = a.get("initiative_id") or "", int(a.get("decision_id") or 0)
    ini = istore.get(tenant_id, iid) if iid else None
    if not ini or not did:
        return _refused(cards.superseded_line(lang), "invalid")
    # an add-on that threads replies posts the details under the card it delivered here
    thread = next((str(d.get("ts") or "") for d in a.get("deliveries_json") or []
                   if d.get("channel") == channel and d.get("chat_id") == chat_id and d.get("ts")), "")
    here = ui.Origin(tenant_id, user["id"], channel or "web",
                     _channels.registry.session_key(channel or "web", user["id"], phone or user["id"]),
                     chat_id or "", lang)
    doc = "brief" if a.get("kind") == "brief" else f"arch:{did}"   # 2026-10-31 Discovery
    p = guide_cards.page_card(here, user, ini, doc, 1, thread=thread)
    reply = await ui.present(here, p, thread_ts=thread)
    log.info("chat_arch_details", tenant_id=tenant_id, action_id=a["id"], decision_id=did,
             channel=channel, thread=bool(thread))
    return ClickResult(True, reply, "details", ephemeral=True)


def _label_of(a: dict, key: str) -> str:
    return (cards.option(a.get("options_json") or [], key) or {}).get("label") or key


def _cancel_option(lang: str) -> dict:
    from dataclasses import asdict  # noqa: PLC0415
    return asdict(cards.localize_buttons([cards.CANCEL_BUTTON], lang)[0])


def _live_pending(tenant_id: str, user_id: str) -> dict:
    try:
        p = (repo.ctx_get(tenant_id, user_id) or {}).get("pending_input") or {}
        if not isinstance(p, dict) or not p:
            return {}
        if datetime.fromisoformat(str(p.get("expires_at"))) < datetime.now(timezone.utc):
            return {}
        return p
    except Exception as e:
        log.debug("chat_pending_read_failed", error=str(e)[:160])
        return {}


async def _reopen(tenant_id: str, action_id: str) -> None:
    """A card that waited for text gets its own buttons back (cancel / another
    card's text button pressed / a question answered / a refusal)."""
    try:
        a = repo.get_action(action_id) if action_id else None
        if a and a.get("state") == "open":
            await update_copies(tenant_id, [a], status="")
    except Exception as e:
        log.warning("chat_card_reopen_failed", error=str(e)[:200])


async def _cancel_click(tenant_id: str, a: Optional[dict], user_id: str) -> ClickResult:
    """↩️ Cancel on a card that waits for text. Idempotent (a second press
    just says nothing is waiting)."""
    if not a or a.get("tenant_id") != tenant_id:
        return _refused("This button isn't valid here. / هالزر مش صالح هون.", "invalid")
    lang = _lang(a)
    p = _live_pending(tenant_id, user_id) if user_id else {}
    mine = p.get("action_id") == a["id"]
    if mine:
        repo.ctx_clear_pending(tenant_id, user_id, a["id"])
    if a.get("state") == "open" and (mine or not p):
        await update_copies(tenant_id, [a], status="")
    log.info("chat_click_cancel", tenant_id=tenant_id, action_id=a["id"], had_pending=mine)
    if not mine:
        return ClickResult(True, "", "cancelled")
    return ClickResult(True, cards.t("OK — cancelled, nothing changed. The card's buttons are back.",
                                     "تمام — ألغيت، ما تغيّر شي. رجعت أزرار البطاقة.", lang),
                       "cancelled", ephemeral=True)


async def _arch_question(tenant_id: str, a: dict, user: dict, text: str, lang: str) -> ClickResult:
    """❓ Question on an architecture (or plan) card: Squad answers with its
    reasoning and asks the SAME decision again — never recorded as the answer."""
    from initiatives import clarify  # noqa: PLC0415
    from initiatives import store as istore  # noqa: PLC0415
    iid, did = a.get("initiative_id") or "", int(a.get("decision_id") or 0)
    ini = istore.get(tenant_id, iid) or {"id": iid}
    dec = istore.get_decision(tenant_id, did) or {"id": did}
    reason = await clarify.answer_decision_question(
        tenant_id=tenant_id, ini=ini, dec=dec, reply=text, lang=lang, user_id=user["id"],
        where=f"{a.get('kind') or 'arch'}_card", intent={"intent": "question", "source": "button"})
    msg = "\n".join([cards.t("💬 My reasoning: ", "💬 تفسيري: ", lang) + reason, "",
                     clarify.reask_line(dec, iid, lang)])
    log.info("chat_arch_question", tenant_id=tenant_id, action_id=a["id"], decision_id=did)
    return ClickResult(False, msg, "clarify")


def answer_quote(text: str, n: int = 160) -> str:
    """' — «the answer»' for the decided card's last line (the owner's own
    words, on their own card). PURE."""
    s = " ".join((text or "").split())
    if not s:
        return ""
    return " — «" + (s if len(s) <= n else s[: n - 1].rstrip() + "…") + "»"


async def _questions_first(tenant_id: str, a: dict, user: dict, *, channel: str, chat_id: str,
                           phone: str, lang: str) -> ClickResult:
    """✅ Approve on a plan while a blocking question is open (2026-10-27
    owner): the plan was written before the answers — it is withdrawn
    (system) and a friendly card offers the ONE open question: 🏗️ Continue
    the questions. No ids, no typed command."""
    iid, did = a.get("initiative_id") or "", int(a.get("decision_id") or 0)
    if a.get("kind") == "plan" and did:
        from initiatives import gates  # noqa: PLC0415
        await gates.withdraw_plan(tenant_id, iid, did, reason="approve pressed while questions "
                                  "were open", lang=lang)
    else:
        await _reopen(tenant_id, a["id"])
    from chat import guide_cards  # noqa: PLC0415
    reply = await guide_cards.questions_first(tenant_id, user, iid, channel=channel,
                                              chat_id=chat_id, phone=phone, lang=lang)
    return ClickResult(False, reply, "refused", ephemeral=False)


async def decide(tenant_id: str, a: dict, user: dict, *, key: str, text: str, channel: str,
                 chat_id: str = "", channel_user_id: str = "") -> ClickResult:
    """Claim → run the typed-command handler → close every copy. The caller
    has already run _load_checked (or re-runs it for pending text).
    2026-10-29 Phase 6 / 19: runs as the presser's own channel event (a typed
    answer to a pending ✏️ reaches here without a click) — refused outside the
    running service."""
    from security import decision_actor  # noqa: PLC0415
    try:
        owner = decision_actor.as_owner(user.get("id") or "", channel)
        owner.__enter__()
    except decision_actor.ReplayRefused as e:
        decision_actor.audit_replay_refused(tenant_id=tenant_id, user_id=user.get("id") or "",
                                            what=f"decide {a.get('id')}:{key}", channel=channel)
        log.warning("chat_decide_replay_refused", tenant_id=tenant_id, error=str(e)[:200])
        return _refused("A decision can only come from the person's own chat — nothing was "
                        "changed. / القرار لازم يجي من محادثة الشخص نفسه — ما تغيّر شي.",
                        "replay_refused")
    try:
        return await _decide(tenant_id, a, user, key=key, text=text, channel=channel,
                             chat_id=chat_id, channel_user_id=channel_user_id)
    finally:
        owner.__exit__(None, None, None)


async def _decide(tenant_id: str, a: dict, user: dict, *, key: str, text: str, channel: str,
                  chat_id: str = "", channel_user_id: str = "") -> ClickResult:
    from commands.context import CommandContext  # noqa: PLC0415
    from initiatives import store as istore  # noqa: PLC0415
    lang = _lang(a)
    kind, iid, did = a.get("kind") or "", a.get("initiative_id") or "", int(a.get("decision_id") or 0)
    if kind in ("arch", "plan", "reuse", "brief", "brief_choice") and key == "ask":   # ❓ — the SAME card re-asked
        try:
            return await _arch_question(tenant_id, a, user, text, lang)
        except Exception as e:
            log.warning("chat_arch_question_failed", tenant_id=tenant_id, error=str(e)[:300])
            return _refused(cards.t("I couldn't answer that right now — nothing was changed.",
                                    "ما قدرت جاوب هلّق — ما تغيّر شي.", lang), "error")
    value = ""
    if kind == "qchoice" and key.startswith("o"):
        from initiatives import plain_question  # noqa: PLC0415
        value = plain_question.answer_for(
            (istore.get_decision(tenant_id, did) or {}).get("raci_snapshot") or {}, key)
    verb, rest = command_for(kind, key, iid, did, text, value)
    if not verb:
        return _refused(cards.superseded_line(lang), "invalid")
    claimed = repo.claim(a["id"], user_id=user["id"], option=key, channel=channel)
    if not claimed:
        return await _already(tenant_id, repo.get_action(a["id"]) or a)
    working = {**a, **{k: v for k, v in claimed.items() if v}}
    if not text:
        # 2026-10-26 owner: the pressed card changes at once (who · what · when,
        # buttons gone) — the handler may take a while; the final line follows
        await update_copies(tenant_id, [working], status=cards.working_line(
            _label_of(a, key), user.get("name") or user["id"], channel, _now_hm(), lang),
            options=[])
    ctx = CommandContext(tenant_id=tenant_id, user_id=user["id"], channel=channel or "web",
                         channel_user_id=channel_user_id or user["id"],
                         channel_chat_id=chat_id or channel_user_id or user["id"],
                         message_id=f"sqa:{a['id']}:{key}",
                         meta={"verified_tenant_id": tenant_id, "via": "card", "key": key})
    try:
        res = await _run_handler(ctx, user, verb, rest, lang)
    except istore.StoreError as e:
        repo.release(a["id"], user_id=user["id"])
        from commands.handlers.project import _refusal  # noqa: PLC0415
        log.info("chat_decide_refused", tenant_id=tenant_id, action_id=a["id"], error=str(e)[:80])
        if str(e) in ("questions_open", "start_questions_open", "plan_drops_open"):
            return await _questions_first(tenant_id, a, user, channel=channel, chat_id=chat_id,
                                          phone=channel_user_id, lang=lang)
        await _reopen(tenant_id, a["id"])
        return _refused(_refusal(str(e), lang))
    except Exception as e:
        repo.release(a["id"], user_id=user["id"])
        await _reopen(tenant_id, a["id"])
        log.warning("chat_decide_failed", tenant_id=tenant_id, action_id=a["id"],
                    error=str(e)[:300])
        return _refused(cards.t("Something went wrong — nothing was changed. Try again.",
                                "صار خطأ — ما تغيّر شي. جرّب كمان مرة.", lang), "error")
    reply = getattr(res, "text", "") or ""
    after = istore.get_decision(tenant_id, did) or {}
    # Decided by THIS user now (never credit someone else's concurrent
    # decision). A consult note never decides; a charter change re-drafts
    # asynchronously (the next version supersedes this one) — both count.
    done = (after.get("status") != "proposed" and after.get("decided_by") == user["id"]) or \
        kind == "consult" or (kind == "charter" and key in ("change", "kind", "redraft"))
    if (getattr(res, "payload", None) or {}).get("clarify"):
        # 2026-10-26: the text was a question back — Squad answered it; the SAME
        # decision stays open and this card's buttons keep working
        repo.release(a["id"], user_id=user["id"])
        await _reopen(tenant_id, a["id"])
        log.info("chat_decide_clarified", tenant_id=tenant_id, action_id=a["id"], kind=kind,
                 key=key, decision_id=did)
        return ClickResult(False, reply, "clarify")
    if not done:
        repo.release(a["id"], user_id=user["id"])
        await _reopen(tenant_id, a["id"])
        return _refused(reply or cards.superseded_line(lang))
    try:
        repo.ctx_clear_pending(tenant_id, user["id"], a["id"])
    except Exception as e:
        log.debug("chat_clear_pending_failed", error=str(e)[:160])
    who, at = user.get("name") or user["id"], _now_hm()
    claimed["subject_json"] = claimed.get("subject_json") or a.get("subject_json")
    claimed["deliveries_json"] = claimed.get("deliveries_json") or a.get("deliveries_json")

    said = answer_quote(text) if text and key in ("answer", "change", "note") else ""
    if kind == "qchoice" and key.startswith("o"):
        said = answer_quote(_label_of(a, key))

    def line(x: dict) -> str:   # 2026-10-27: the card shows the answer it recorded
        return cards.outcome_line(kind, key, who, channel, at, _lang(x)) + said
    skip_wa = channel_user_id or chat_id or ""
    if kind == "consult":
        await update_copies(tenant_id, [claimed], outcome=line, wa_notice=_wa_line(line),
                            skip_wa=skip_wa)
    else:
        await close_decision(tenant_id, did, line, also=[claimed], skip_wa=skip_wa)
        if kind in ("arch", "reuse", "question", "qchoice"):
            # 2026-10-27 owner: a decided architecture card keeps 🔁 Change decision
            from initiatives import decision_change  # noqa: PLC0415
            await decision_change.offer_on_closed(
                tenant_id, {**a, **{k: v for k, v in claimed.items() if v}}, user, lang,
                line(claimed))
    if not _channels.registry.has_hook(channel, "update_card") and cards.wa_buttons_enabled(tenant_id):
        reply = "\n".join(x for x in (reply, line(claimed)) if x)   # text channels: the line in the reply
    log.info("chat_decided", tenant_id=tenant_id, action_id=a["id"], kind=kind, key=key,
             decision_id=did, user_id=user["id"], channel=channel,
             status_after=after.get("status"))
    return ClickResult(True, reply, "done")



# ── 2026-11-02: every OPEN decision card re-written in the shared layout ──

def open_gate_actions(tenant_id: str = "", initiative_id: str = "") -> list:
    """Open, unexpired decision cards (all tenants when tenant_id is '')."""
    sql = ("SELECT * FROM ui_actions WHERE state = 'open' AND decision_id IS NOT NULL "
           "AND expires_at > now()")
    params: list = []
    if tenant_id:
        sql += " AND tenant_id = %s"
        params.append(tenant_id)
    if initiative_id:
        sql += " AND initiative_id = %s"
        params.append(initiative_id)
    return repo._exec(sql + " ORDER BY created_at", tuple(params), fetch="all") or []


def relaid_text(tenant_id: str, a: dict, dec: dict) -> tuple:
    """(kind, Card) — the open card a in today's layout. Cards whose facts are stored
    (a step-bounds card) are rebuilt from them; any other one from its stored body
    (the old breadcrumb and inline option legend dropped, nothing else)."""
    subj = a.get("subject_json") or {}
    lang = subj.get("lang") or "en"
    kind = a.get("kind") or ""
    if kind != "consult":
        kind = cards.decision_kind(dec, "A") or kind
    body = subj.get("body") or ""
    snap = dec.get("raci_snapshot") or {}
    if isinstance(snap, dict) and isinstance(snap.get("bounds_hold"), dict) and kind != "consult":
        try:
            from initiatives import step_bounds_recheck  # noqa: PLC0415
            body = step_bounds_recheck.card_for_decision(tenant_id, dec, lang) or body
        except Exception as e:  # noqa: BLE001 — the stored body, re-laid
            log.warning("chat_relayout_bounds_failed", decision_id=dec.get("id"), error=str(e)[:200])
    c = cards.build(kind, body, iid=a.get("initiative_id") or "", did=int(a["decision_id"]),
                    lang=lang, details=any((o or {}).get("key") == "details"
                                           for o in a.get("options_json") or []))
    return kind, c


async def relayout_open(tenant_id: str = "", *, initiative_id: str = "", dry: bool = False,
                        decision_id: int = 0, active_only: bool = True) -> list:
    """Re-write OPEN decision cards in place (same message, same buttons' action id)
    in the shared layout — only for active projects unless active_only=False. Nothing is
    decided or sent anew. Returns one row per card."""
    from initiatives import store as istore  # noqa: PLC0415
    out = []
    for a in open_gate_actions(tenant_id, initiative_id):
        if decision_id and int(a.get("decision_id") or 0) != int(decision_id):
            continue
        tid = a["tenant_id"]
        if active_only and a.get("initiative_id"):
            ini = istore.get(tid, a["initiative_id"]) or {}
            if not ini or ini.get("archived_at") or ini.get("status") in ("cancelled", "archived",
                                                                           "done"):
                continue
        dec = istore.get_decision(tid, int(a["decision_id"])) or {}
        if dec.get("status") != "proposed" or _self_closed(dec):
            continue
        try:
            kind, c = relaid_text(tid, a, dec)
        except Exception as e:  # noqa: BLE001 — one card never blocks the others
            log.warning("chat_relayout_failed", action_id=a.get("id"), error=str(e)[:200])
            continue
        if c is None:
            continue
        row = {"action_id": a["id"], "tenant_id": tid, "decision_id": int(a["decision_id"]),
               "kind": kind, "was": a.get("kind"), "lang": (a.get("subject_json") or {}).get("lang"),
               "before": ((a.get("subject_json") or {}).get("body") or "")[:1500],
               "after": c.text[:1500], "copies": 0}
        if not dry and c.text != row["before"]:
            if kind != a.get("kind"):
                repo._exec("UPDATE ui_actions SET kind = %s WHERE id = %s AND state = 'open'",
                           (kind, a["id"]))
            if repo.refresh_card(a["id"], body=c.text, options=c.options(), footer=c.footer):
                row["copies"] = await update_copies(tid, [repo.get_action(a["id"]) or a],
                                                    status="")
        out.append(row)
        log.info("chat_card_relaid", tenant_id=tid, action_id=a["id"], kind=kind,
                 decision_id=row["decision_id"], copies=row["copies"], dry=dry)
    return out
