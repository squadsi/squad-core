"""initiatives/approvals.py — ask the A, consult C before, inform I after.

R8.4: C get a question BEFORE the A decides; I get a notice AFTER; both are
recorded on the decision's raci_snapshot ("consulted" / "informed"). R8.6:
the A question is escalated by a durable job (initiatives/escalation.py).
All delivery goes through initiatives.notify (flag-gated; shadow = logged
only, except explicitly opted internal users).
"""
from __future__ import annotations

import asyncio

from initiatives import escalation, notify, store
from initiatives.kickoff_state import now_iso
from observability.logging import get_logger

log = get_logger(__name__)


def _ref(initiative_id: str) -> str:
    return initiative_id


def _sheet(dec: dict, lang: str, user: dict) -> str:
    """The project sheet itself, for the A's card (they decide from the card,
    no /project show round-trip). '' when it can't be rendered."""
    try:
        from initiatives import charter as ch  # noqa: PLC0415
        body = store._load(dec.get("body"))
        if not isinstance(body, dict) or not body:
            return ""
        return ch.render(body, lang, technical=not notify.is_plain_audience(user or {}))[:6000]
    except Exception as e:
        log.debug("charter_card_render_failed", error=str(e)[:160])
        return ""


async def request_charter_approval(*, tenant_id: str, initiative: dict, decision_id: int,
                                   requester_id: str, lang: str = "en") -> dict:
    """Consult C, ask the A (unless the A is the requester, who is already in
    the chat), schedule the 24h escalation. Returns the bookkeeping patch."""
    iid = initiative["id"]
    dec = store.get_decision(tenant_id, decision_id) or {}
    snap = dec.get("raci_snapshot") or {}
    a_id = snap.get("A")
    name = initiative.get("name") or iid
    version = (dec.get("title") or "").rsplit("v", 1)[-1]
    consulted = []
    for uid in snap.get("C") or []:
        if uid in (a_id, requester_id):
            continue
        u = store.get_user(uid, tenant_id)
        res = await notify.send(
            tenant_id, u,
            f"Project '{name}': the project sheet (version {version}) is ready for approval. "
            f"Anything to add before it's decided? Reply: /project comment {_ref(iid)} <your note>",
            f"مشروع «{name}»: ورقة المشروع (النسخة {version}) جاهزة للاعتماد. "
            f"في شي بدك تضيفه قبل القرار؟ ردّ: /project comment {_ref(iid)} <ملاحظتك>",
            kind="consult", initiative_id=iid, lang=lang, tech_suffix=f"decision #{decision_id}",
            card={"decision_id": decision_id, "role": "C",
                  "en": f"Project '{name}': the project sheet (version {version}) is ready for "
                        f"approval. Anything to add before it's decided?",
                  "ar": f"مشروع «{name}»: ورقة المشروع (النسخة {version}) جاهزة للاعتماد. "
                        f"في شي بدك تضيفه قبل القرار؟"})
        consulted.append(notify.record(res))
    asked = {"user_id": a_id, "at": now_iso(), "in_chat": a_id == requester_id}
    if a_id and a_id != requester_id:
        u = store.get_user(a_id, tenant_id)
        sheet_en, sheet_ar = _sheet(dec, "en", u or {}), _sheet(dec, "ar", u or {})
        res = await notify.send(
            tenant_id, u,
            f"Project '{name}' needs your approval: project sheet version {version}. "
            f"Reply /project show {_ref(iid)} to read it, then /project approve {_ref(iid)} "
            f"or /project change {_ref(iid)} <what to change>.",
            f"مشروع «{name}» بحاجة موافقتك: ورقة المشروع النسخة {version}. "
            f"ردّ /project show {_ref(iid)} لتقرأها، وبعدها /project approve {_ref(iid)} "
            f"أو /project change {_ref(iid)} <شو بدك تغيّر>.",
            kind="approval_request", initiative_id=iid, lang=lang,
            tech_suffix=f"decision #{decision_id}",
            card={"decision_id": decision_id, "role": "A",
                  "en": f"Project '{name}' needs your approval: project sheet version {version}."
                        + (f"\n\n{sheet_en}" if sheet_en else ""),
                  "ar": f"مشروع «{name}» بحاجة موافقتك: ورقة المشروع النسخة {version}."
                        + (f"\n\n{sheet_ar}" if sheet_ar else "")})
        asked.update(notify.record(res))
    patch = {"asked": asked, "consulted": consulted}
    store.update_snapshot(tenant_id, decision_id, patch)
    job = escalation.schedule(tenant_id=tenant_id, initiative_id=iid, decision_id=decision_id,
                              asked_user=a_id or "", step=0)
    log.info("charter_approval_requested", tenant_id=tenant_id, initiative_id=iid,
             decision_id=decision_id, a_in_chat=asked["in_chat"], consulted=len(consulted),
             escalation_job=(job or {}).get("id"))
    return patch


async def ask_open_question(*, tenant_id: str, initiative: dict, question: str,
                            decision_type: str = "open_question", asked_by: str = "squad",
                            lang: str = "en", subject_kind: str = "",
                            subject_key: str = "", question_ar: str = "",
                            snapshot_extra: dict | None = None,
                            hold: bool | None = None, headline: dict | None = None) -> int:
    """R3.6 — ask, never guess: route an open question to the RACI A of its
    decision type (C consulted first), log it as a PROPOSED decision and
    schedule the 24h escalation. Returns the decision id. question_ar = the
    Arabic text (architecture cards are written in both); snapshot_extra is
    stored BEFORE the card goes out (its kind / buttons read it).

    2026-10-27 (owner): ONE question at a time (initiatives/question_queue.py)
    — while another question of the project is on screen (or hold=True: a
    round created together) this one is QUEUED: no card, no timer; the
    answer to the shown one posts the next."""
    from initiatives import question_queue, raci  # noqa: PLC0415
    iid = initiative["id"]
    if decision_type not in raci.DECISION_TYPES:
        decision_type = "open_question"
    # 2026-11-03 (owner_clarity): the stored title is the card's own question in the card's
    # language, whole — not the English text cut at 300 characters
    title = None
    if headline:
        title = str(headline.get("ar" if (lang or "en").startswith("ar") else "en")
                    or headline.get("en") or "").strip() or None
    cell = store.resolve_cell(tenant_id, "initiative", iid, decision_type)
    snap = raci.snapshot(cell, level="initiative", scope_id=iid, decision_type=decision_type)
    if subject_kind and subject_key:
        # 2026-10-29 owner audit: one open question per subject — a re-run
        # (retry / restart / second tick) never asks the same thing twice
        did, created = store.open_question_once(
            tenant_id=tenant_id, initiative_id=iid, question=question, snapshot=snap,
            decision_type=decision_type, asked_by=asked_by, subject_kind=subject_kind,
            subject_key=subject_key, **({"title": title} if title else {}))
        if not created:
            log.info("project_question_dedup", tenant_id=tenant_id, initiative_id=iid,
                     decision_id=did, subject_kind=subject_kind)
            return did
        # 2026-10-31 owner (Alex, ini_677e5dfb8a): never ask what the project
        # already decided — the same subject for another draft / round, or a
        # proposal the approved sheet / earlier answers already settle
        if await _already_decided(tenant_id, iid, did, subject_kind=subject_kind,
                                  subject_key=subject_key, question=question,
                                  question_ar=question_ar, snapshot_extra=snapshot_extra,
                                  lang=lang):
            return did
    else:
        did = store.open_question(tenant_id=tenant_id, initiative_id=iid, question=question,
                                  snapshot=snap, decision_type=decision_type,
                                  asked_by=asked_by, **({"title": title} if title else {}))
    extra = dict(snapshot_extra or {})
    extra["q"] = {**(extra.get("q") or {}), "en": question[:6000],
                  "ar": (question_ar or question)[:6000], "lang": lang}
    wait = hold if hold is not None else question_queue.busy(tenant_id, iid, exclude=did)
    if wait:
        extra["queued"] = True
    store.update_snapshot(tenant_id, did, extra)
    if wait:
        log.info("project_question_queued", tenant_id=tenant_id, initiative_id=iid,
                 decision_id=did, subject_kind=subject_kind or "")
        return did
    await send_question(tenant_id=tenant_id, initiative=initiative, decision_id=did,
                        dec={"id": did, "raci_snapshot": {**snap, **extra}, "title": question,
                             "subject_kind": subject_kind, "subject_key": subject_key})
    return did


async def _already_decided(tenant_id: str, iid: str, did: int, *, subject_kind: str,
                           subject_key: str, question: str, question_ar: str,
                           snapshot_extra: dict | None, lang: str) -> bool:
    """Architecture / reuse cards (kickoff, plan): the question #did (just
    created) is recorded as decided when a decided fact of the project already
    answers it (initiatives/decided_facts.py) — no card, no timer. Rule
    checks ('start:*') keep their own bindings. Never raises (False = ask)."""
    try:
        from initiatives import decided_facts as dfx  # noqa: PLC0415
        if subject_kind != "architecture" \
                or str(subject_key or "").startswith(("start:", "change:", "plandiff:",
                                                      "resume:")):
            return False
        arch = (snapshot_extra or {}).get("arch") or {}
        facts = await asyncio.to_thread(dfx.load, tenant_id, iid, exclude=did)
        text = dfx.question_text(question, question_ar, snapshot_extra or {})
        hit = await asyncio.to_thread(dfx.match, facts, subject_kind=subject_kind,
                                      subject_key=subject_key, text=text,
                                      contradicts=bool(arch.get("contradicts")))
        if not hit:
            return False
        if snapshot_extra:
            store.update_snapshot(tenant_id, did, dict(snapshot_extra))
        return await asyncio.to_thread(dfx.auto_decide, tenant_id, iid, did, hit, lang)
    except Exception as e:  # noqa: BLE001
        log.warning("project_question_already_decided_failed", decision_id=did,
                    error=str(e)[:200])
        return False


# ── 2026-10-27 owner: the architecture card is SHORT (initiatives/arch_card.py) ──

def short_arch(dec: dict) -> bool:
    """An architecture question stored in the v2 (short) layout."""
    snap = (dec or {}).get("raci_snapshot") or {}
    snap = snap if isinstance(snap, dict) else {}
    return (dec or {}).get("subject_kind") == "architecture" and \
        (snap.get("q") or {}).get("v") == 2


def upgrade_arch_card(tenant_id: str, initiative: dict, dec: dict) -> dict:
    """An OPEN architecture question still in the old long layout gets
    today's short card before it is shown again (its snapshot texts only —
    nothing is decided, the status never changes). Never raises."""
    if (dec or {}).get("subject_kind") != "architecture" or short_arch(dec) \
            or (dec or {}).get("status") not in (None, "proposed") or not dec.get("id"):
        return dec
    try:
        from initiatives import architecture  # noqa: PLC0415
        patch = architecture.rebuild_question(tenant_id, initiative, dec)
        if patch.get("q"):
            store.update_snapshot(tenant_id, int(dec["id"]), patch)
            return {**dec, "raci_snapshot": {**(dec.get("raci_snapshot") or {}), **patch}}
    except Exception as e:
        log.warning("project_arch_card_upgrade_failed", decision_id=dec.get("id"),
                    error=str(e)[:200])
    return dec


def arch_card_texts(tenant_id: str, iid: str, dec: dict, *, lead_en: str = "",
                    lead_ar: str = "") -> tuple:
    """(en, ar) of the short architecture card: '🏗️ Question n of N · Topic',
    ONE optional notice line, the body. No tracker, no ids."""
    from initiatives import arch_card as ac  # noqa: PLC0415
    from initiatives import question_queue  # noqa: PLC0415
    snap = dec.get("raci_snapshot") or {}
    q = snap.get("q") or {}
    row = {"id": int(dec.get("id") or 0), "subject_kind": dec.get("subject_kind"),
           "subject_key": dec.get("subject_key")}
    try:
        n, total = question_queue.position(tenant_id, iid, row)
    except Exception as e:
        log.debug("project_arch_card_position_failed", error=str(e)[:160])
        n, total = 1, 1
    if snap.get("lost_at") and not (lead_en or lead_ar):
        lead_en, lead_ar = ac.lost_notice("en"), ac.lost_notice("ar")
    en = ac.compose(ac.header(q.get("label_en") or "", n, total, "en"), lead_en, q.get("en") or "")
    ar = ac.compose(ac.header(q.get("label_ar") or "", n, total, "ar"), lead_ar, q.get("ar") or "")
    return en, ar


async def _send_arch(tenant_id: str, initiative: dict, dec: dict, lead_en: str,
                     lead_ar: str) -> dict:
    iid = initiative["id"]
    did = int(dec.get("id") or 0)
    snap = dec.get("raci_snapshot") or {}
    lang = (snap.get("q") or {}).get("lang") or "en"
    name = initiative.get("name") or iid
    en, ar = arch_card_texts(tenant_id, iid, dec, lead_en=lead_en, lead_ar=lead_ar)
    consulted = []
    for uid in snap.get("C") or []:
        if uid == snap.get("A"):
            continue
        c_en = f"Project '{name}' has an open question for the decision-maker:\n{en}"
        c_ar = f"مشروع «{name}» فيه سؤال مفتوح لصاحب القرار:\n{ar}"
        res = await notify.send(
            tenant_id, store.get_user(uid, tenant_id),
            f"{c_en}\nYour input helps: /project comment {iid} <your note>",
            f"{c_ar}\nرأيك بيساعد: /project comment {iid} <ملاحظتك>",
            kind="consult", initiative_id=iid, lang=lang, tech_suffix=f"decision #{did}",
            card={"decision_id": did, "role": "C", "en": f"{c_en}\nYour input helps.",
                  "ar": f"{c_ar}\nرأيك بيساعد.", "tracker": False})
        consulted.append(notify.record(res))
    res = await notify.send(
        tenant_id, store.get_user(snap.get("A") or "", tenant_id),
        f"📁 {name}\n{en}\nReply: /project answer {iid} {did} <your answer>",
        f"📁 {name}\n{ar}\nردّ: /project answer {iid} {did} <جوابك>",
        kind="question", initiative_id=iid, lang=lang, tech_suffix=f"decision #{did}",
        card={"decision_id": did, "role": "A", "en": en, "ar": ar, "tracker": False,
              "details": True})
    reposted = bool(snap.get("asked"))
    patch = {"asked": {**notify.record(res), "user_id": snap.get("A")}, "consulted": consulted}
    store.update_snapshot(tenant_id, did, patch)
    escalation.schedule(tenant_id=tenant_id, initiative_id=iid, decision_id=did,
                        asked_user=snap.get("A") or "", step=0,
                        key_suffix=":shown" if reposted else "")
    log.info("project_question_shown", tenant_id=tenant_id, initiative_id=iid, decision_id=did,
             sent=res.get("sent"), layout="arch_v2")
    return patch


async def send_question(*, tenant_id: str, initiative: dict, decision_id: int,
                        lead_en: str = "", lead_ar: str = "",
                        dec: dict | None = None) -> dict:
    """Show ONE open question to its A (C consulted first): the card with
    "Question n of N" on top, then the 24h escalation timer. Used for a new
    question and for the next one of the queue (question_queue.advance)."""
    from initiatives import question_queue  # noqa: PLC0415
    iid = initiative["id"]
    did = int(decision_id)
    dec = dec or store.get_decision(tenant_id, did) or {}
    dec = upgrade_arch_card(tenant_id, initiative, dec)
    snap = dec.get("raci_snapshot") or {}
    q = snap.get("q") or {}
    question = q.get("en") or str(dec.get("title") or "")
    q_ar = q.get("ar") or question
    lang = q.get("lang") or "en"
    name = initiative.get("name") or iid
    row = {"id": did, "subject_kind": dec.get("subject_kind"),
           "subject_key": dec.get("subject_key")}
    if short_arch(dec):
        return await _send_arch(tenant_id, initiative, {**dec, "id": did}, lead_en, lead_ar)
    if snap.get("lost_at") and not (lead_en or lead_ar):
        # 2026-10-27: an answer we received but failed to record — said plainly,
        # the owner answers again (his text was never stored, nothing is guessed)
        at = str(snap["lost_at"])[:5]
        lead_en = (f"⚠️ The answer you sent at {at} UTC didn't reach this question — a Squad "
                   "mistake, not yours, and it's fixed. Please answer it again here.")
        lead_ar = (f"⚠️ الجواب اللي بعتته الساعة {at} UTC ما وصل لهالسؤال — الغلط من Squad مش "
                   "منك، وانصلّح. جاوبه مرة تانية هون لو سمحت.")
    c_en = question_queue.counter_for(tenant_id, iid, row, "en")
    c_ar = question_queue.counter_for(tenant_id, iid, row, "ar")
    # 2026-11-02 (owner): the card is the shared layout (chat/card_layout.py) — title,
    # "project · goal · step", «شو صار», «💡 توصيتي», «اختياراتك»; the counter / a
    # lost-answer notice sit right under the title; no "needs your answer:" run-on head
    from chat import card_layout as cl  # noqa: PLC0415
    from chat import cards as _cards  # noqa: PLC0415
    qkind = _cards.decision_kind(dec, "A") or "question"
    card_en = cl.insert_notes(question if cl.is_layout(question) else cl.normalize(
        f"📁 {name}\n{question}", "en", kind=qkind), [lead_en, c_en], "en")
    card_ar = cl.insert_notes(q_ar if cl.is_layout(q_ar) else cl.normalize(
        f"📁 {name}\n{q_ar}", "ar", kind=qkind), [lead_ar, c_ar], "ar")
    consulted = []
    for uid in snap.get("C") or []:
        if uid == snap.get("A"):
            continue
        res = await notify.send(
            tenant_id, store.get_user(uid, tenant_id),
            f"Project '{name}' has an open question for the decision-maker: {question}\n"
            f"Your input helps: /project comment {iid} <your note>",
            f"مشروع «{name}» فيه سؤال مفتوح لصاحب القرار: {q_ar}\n"
            f"رأيك بيساعد: /project comment {iid} <ملاحظتك>",
            kind="consult", initiative_id=iid, lang=lang, tech_suffix=f"decision #{did}",
            card={"decision_id": did, "role": "C",
                  "en": f"Project '{name}' has an open question for the decision-maker: "
                        f"{question}\nYour input helps.",
                  "ar": f"مشروع «{name}» فيه سؤال مفتوح لصاحب القرار: {q_ar}\n"
                        f"رأيك بيساعد."})
        consulted.append(notify.record(res))
    res = await notify.send(
        tenant_id, store.get_user(snap.get("A") or "", tenant_id),
        f"{card_en}\nReply: /project answer {iid} {did} <your answer>",
        f"{card_ar}\nردّ: /project answer {iid} {did} <جوابك>",
        kind="question", initiative_id=iid, lang=lang, tech_suffix=f"decision #{did}",
        card={"decision_id": did, "role": "A", "en": card_en, "ar": card_ar})
    reposted = bool(snap.get("asked"))
    patch = {"asked": {**notify.record(res), "user_id": snap.get("A")}, "consulted": consulted}
    store.update_snapshot(tenant_id, did, patch)
    escalation.schedule(tenant_id=tenant_id, initiative_id=iid, decision_id=did,
                        asked_user=snap.get("A") or "", step=0,
                        key_suffix=":shown" if reposted else "")
    log.info("project_question_shown", tenant_id=tenant_id, initiative_id=iid, decision_id=did,
             sent=res.get("sent"), counter=bool(c_en))
    return patch


async def inform_after(*, tenant_id: str, initiative: dict, decision_id: int, decider_id: str,
                       approved: bool, lang: str = "en") -> list:
    """I get a notice AFTER the decision (C too: they were asked before)."""
    iid = initiative["id"]
    dec = store.get_decision(tenant_id, decision_id) or {}
    snap = dec.get("raci_snapshot") or {}
    name = initiative.get("name") or iid
    targets = [u for u in list(snap.get("I") or []) + list(snap.get("C") or [])
               if u and u != decider_id]
    informed, seen = [], set()
    for uid in targets:
        if uid in seen:
            continue
        seen.add(uid)
        u = store.get_user(uid, tenant_id)
        if approved:
            en = f"Project '{name}': the project sheet was approved. Next step has started."
            ar = f"مشروع «{name}»: انعتمدت ورقة المشروع. بلّشت الخطوة الجاية."
        else:
            en = f"Project '{name}': the project sheet was sent back for changes."
            ar = f"مشروع «{name}»: ورقة المشروع رجعت للتعديل."
        res = await notify.send(tenant_id, u, en, ar, kind="inform", initiative_id=iid,
                                lang=lang, tech_suffix=f"decision #{decision_id}")
        informed.append(notify.record(res))
    store.update_snapshot(tenant_id, decision_id, {"informed": informed})
    return informed


# gate cards that queue behind a question on screen (the plan card has its
# own rule above: it is withdrawn and re-drafted after the questions)
GATE_KINDS_QUEUED = ("milestone_checkin", "milestone_done")


async def request_decision(*, tenant_id: str, initiative: dict, decision_id: int, en: str,
                           ar: str, kind: str, consult_en: str = "", consult_ar: str = "",
                           lang: str = "en", tech_suffix: str = "", card_en: str = "",
                           card_ar: str = "", consult_card_en: str = "",
                           consult_card_ar: str = "", release: bool = False) -> dict:
    """Phase 3 gates (plan approval, milestone check-in, milestone done): ask
    the snapshot's A with the given text, consult C first (when a consult text
    is given), schedule the 24h escalation (R8.6). Shadow: notify.send only
    delivers to opted users. Returns the bookkeeping patch."""
    iid = initiative["id"]
    if kind == "plan_approval":
        from initiatives import question_queue  # noqa: PLC0415
        if question_queue.open_rows(tenant_id, iid):
            # 2026-10-27 owner: never a plan card while a question is open
            log.info("project_plan_card_held", tenant_id=tenant_id, initiative_id=iid,
                     decision_id=decision_id)
            return {"held": True}
    elif kind in GATE_KINDS_QUEUED and not release:
        from initiatives import question_queue  # noqa: PLC0415
        if question_queue.busy(tenant_id, iid, exclude=decision_id):
            # 2026-10-29 owner audit (two cards back-to-back): a check-in /
            # goal-done card waits while a question is on screen; the answer
            # to the last question posts it (question_queue.advance)
            store.update_snapshot(tenant_id, decision_id, {"queued": True, "gate_msg": {
                "en": en, "ar": ar, "kind": kind, "consult_en": consult_en,
                "consult_ar": consult_ar, "lang": lang, "tech_suffix": tech_suffix,
                "card_en": card_en, "card_ar": card_ar, "consult_card_en": consult_card_en,
                "consult_card_ar": consult_card_ar}})
            log.info("project_gate_card_queued", tenant_id=tenant_id, initiative_id=iid,
                     decision_id=decision_id, kind=kind)
            return {"held": True, "queued": True}
    dec = store.get_decision(tenant_id, decision_id) or {}
    snap = dec.get("raci_snapshot") or {}
    a_id = snap.get("A")
    consulted = []
    if consult_en:
        for uid in snap.get("C") or []:
            if uid == a_id:
                continue
            res = await notify.send(tenant_id, store.get_user(uid, tenant_id), consult_en,
                                    consult_ar or consult_en, kind="consult", initiative_id=iid,
                                    lang=lang, tech_suffix=tech_suffix or f"decision #{decision_id}",
                                    card={"decision_id": decision_id, "role": "C",
                                          "en": consult_card_en or consult_en,
                                          "ar": consult_card_ar or consult_ar or consult_en})
            consulted.append(notify.record(res))
    res = await notify.send(tenant_id, store.get_user(a_id or "", tenant_id), en, ar, kind=kind,
                            initiative_id=iid, lang=lang,
                            tech_suffix=tech_suffix or f"decision #{decision_id}",
                            card={"decision_id": decision_id, "role": "A",
                                  "en": card_en or en, "ar": card_ar or ar})
    patch = {"asked": {**notify.record(res), "user_id": a_id}, "consulted": consulted}
    store.update_snapshot(tenant_id, decision_id, patch)
    escalation.schedule(tenant_id=tenant_id, initiative_id=iid, decision_id=decision_id,
                        asked_user=a_id or "", step=0)
    log.info("project_gate_requested", tenant_id=tenant_id, initiative_id=iid,
             decision_id=decision_id, kind=kind, sent=res.get("sent"),
             suppressed=res.get("suppressed"))
    return patch
