"""initiatives/review.py — the second discussion (inventory review) flow, R4.6/R4.7.

Status inventory_review → the A runs /project review <id> (or POST
/api/initiatives/{id}/review): Squad walks the report one topic at a time
(review_state.build_topics), every reply is mapped to structured corrections
(corrections.interpret — rules for explicit replies, Jev choice otherwise),
echoed back as PROPOSED decisions, and becomes ACTIVE only when the A says
yes. /project done-review <id> (or 'done' in the chat) closes it: the
confirmed list becomes the project's code (initiative_code_links) and the
project moves to planning.

Chat plumbing mirrors the kickoff: an interactive session state
(PROJECT_REVIEW, routed by v2/interactive_routes.py) whose replies come to
review_reply(); the walk state lives on initiatives.charter_json["review"] so
it survives the 30-min session expiry (/project review <id> resumes).

The core (start / handle) is transport-free: it returns the messages to send,
so the API and the chat share it. Gate: flag.user_live (shadow = opted users).
"""
from __future__ import annotations

import asyncio
from typing import Optional

from cost.context import project_attributed
from initiatives import corrections, flag, store
from initiatives import review_state as rs
from observability.logging import get_logger

log = get_logger(__name__)

PROJECT_REVIEW = "project_review"


def _t(lang: str, en: str, ar: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def _technical(user: dict) -> bool:
    from initiatives.notify import is_plain_audience  # noqa: PLC0415
    return not is_plain_audience(user or {})


def save_state(tenant_id: str, initiative_id: str, state: dict) -> None:
    store.save_charter_key(tenant_id, initiative_id, "review", state)


def load_state(ini: dict) -> dict:
    return (ini.get("charter_json") or {}).get("review") or {}


def _threshold(report: dict) -> float:
    return float((report.get("summary") or {}).get("threshold") or 0.5)


def _current_topic(state: dict) -> Optional[dict]:
    topics = state.get("topics") or []
    i = int(state.get("idx") or 0)
    return topics[i] if 0 <= i < len(topics) else None


def start(*, tenant_id: str, user: dict, ini: dict, lang: str, restart: bool = False) -> list:
    """Begin or resume the walk. Returns the messages to send."""
    if ini.get("status") != "inventory_review":
        return [_t(lang, f"This project isn't waiting for an inventory review (status: "
                         f"{ini.get('status')}).",
                   f"هالمشروع مش مستني مراجعة جرد (الحالة: {ini.get('status')}).")]
    run, report = corrections.overlaid_report(tenant_id, ini["id"])
    if not report:
        return [_t(lang, f"No inventory yet. Start it: /project inventory {ini['id']}",
                   f"ما في جرد لسا. ابدأه: /project inventory {ini['id']}")]
    state = load_state(ini)
    if restart or not state or state.get("stage") != "walk" \
            or state.get("run_version") != report.get("version"):
        state = rs.new_state(report, lang=lang, user_id=user["id"])
        # 2026-10-29 (forensics §1.1: 370 items accepted in 9 s): the key items get an
        # explicit decision each, right after the summary (initiatives/inventory_focus.py)
        from initiatives import inventory_focus, start_check  # noqa: PLC0415
        inventory_focus.attach(state, report,
                               cap=start_check.binding(tenant_id, ini["id"]).get("capability"))
    state["lang"] = lang or state.get("lang") or "en"
    msg = rs.render_topic(state, report, technical=_technical(user))
    if not corrections.is_accountable(tenant_id, ini["id"], user["id"]):
        msg += "\n\n" + _t(lang, "(You're not the decision-maker here: your corrections are "
                                  "recorded and sent to them to confirm.)",
                            "(إنت مش صاحب القرار هون: تصحيحاتك بتنسجل وبتروح إله ليأكدها.)")
    rs.add_turn(state, "squad", msg)
    save_state(tenant_id, ini["id"], state)
    log.info("inventory_review_started", tenant_id=tenant_id, initiative_id=ini["id"],
             topics=len(state.get("topics") or []), idx=state.get("idx"))
    return [msg]


def _confirm_prompt(props: list[dict], lang: str, ids: list[int], is_a: bool) -> str:
    lines = [_t(lang, "I understood:", "فهمت:")]
    for p in props:
        lines.append("• " + (p.get("label_ar") if lang.startswith("ar") else p.get("label_en")))
    if is_a:
        lines.append(_t(lang, "Is that right? Reply 'yes' to save it as a decision, 'no' to drop it.",
                        "صح؟ ردّ «نعم» لينحفظ كقرار، أو «لا» لنلغيه."))
    else:
        lines.append(_t(lang, f"Saved as a proposal (#{', #'.join(map(str, ids))}) for the "
                              "decision-maker to confirm.",
                        f"انحفظ كاقتراح (#{', #'.join(map(str, ids))}) لصاحب القرار ليأكده."))
    return "\n".join(lines)


def _ids_kw(*_a, **kw) -> dict:
    """Billing attribution (cost.context.project_attributed)."""
    ini = kw.get("ini") or {}
    return {"tenant_id": kw.get("tenant_id") or ini.get("tenant_id"), "initiative_id": ini.get("id")}


def _ids_session(session: dict, *_a, **_kw) -> dict:
    from initiatives import kickoff  # noqa: PLC0415
    return {"tenant_id": session.get("tenant_id"),
            "initiative_id": kickoff._session_data(session).get("initiative_id")}


@project_attributed("review", _ids_kw)
async def handle(*, tenant_id: str, user: dict, ini: dict, text: str, lang: str,
                 jev=None) -> list:
    """One owner reply in the walk. Returns the messages to send."""
    iid = ini["id"]
    state = load_state(ini)
    if not state or state.get("stage") != "walk":
        return start(tenant_id=tenant_id, user=user, ini=ini, lang=lang)
    state["lang"] = lang or state.get("lang") or "en"
    lang = state["lang"]
    run, report = corrections.overlaid_report(tenant_id, iid)
    if not report:
        return [_t(lang, "The inventory report is gone — run /project inventory first.",
                   "تقرير الجرد مش موجود — شغّل /project inventory أول.")]
    is_a = corrections.is_accountable(tenant_id, iid, user["id"])
    rs.add_turn(state, "user", text)
    out: list[str] = []
    technical = _technical(user)

    def save() -> None:
        save_state(tenant_id, iid, state)

    def advance() -> None:
        state["idx"] = int(state.get("idx") or 0) + 1
        out.append(rs.render_topic(state, report, technical=technical))

    pend = state.get("pending") or []
    if pend and is_a and (rs.is_word(text, rs.YES_WORDS) or rs.is_word(text, rs.NO_WORDS)):
        approve = rs.is_word(text, rs.YES_WORDS)
        res = corrections.decide(tenant_id=tenant_id, initiative_id=iid, user_id=user["id"],
                                 approve=approve, decision_ids=pend, report=report)
        state["pending"] = []
        if approve:
            out.append(_t(lang, f"✅ Saved ({len(res['decided'])} decision(s)).",
                          f"✅ انحفظ ({len(res['decided'])} قرار)."))
            run, report = corrections.overlaid_report(tenant_id, iid)
        else:
            out.append(_t(lang, "OK, dropped. Tell me again in other words, or 'next'.",
                          "تمام، لغيته. قلّي بكلام تاني، أو «التالي»."))
            save()
            return out
        advance()
        save()
        return out
    if rs.is_word(text, rs.STOP_WORDS):
        save()
        return [_t(lang, f"Paused — continue any time with /project review {iid}.",
                   f"وقفنا — كمّل أي وقت بـ /project review {iid}.")]
    focus_msg = _focus_turn(tenant_id, iid, state, text, lang, technical, user["id"]) \
        if is_a else None
    if focus_msg is not None:
        if focus_msg == FOCUS_FINISH:   # ✅ accept Squad's recommendations → close the review
            rs.add_turn(state, "squad", "(accepted Squad's recommendations — closing the review)")
            save()
            return [finish_text(tenant_id=tenant_id, user=user, ini=ini, lang=lang)]
        if focus_msg:
            rs.add_turn(state, "squad", focus_msg)
            save()
            return [focus_msg]
        advance()             # 'next' on the key items → the remaining checks
        save()
        return out
    if rs.is_word(text, rs.DONE_WORDS):
        save()
        return [finish_text(tenant_id=tenant_id, user=user, ini=ini, lang=lang)]
    if rs.is_word(text, rs.NEXT_WORDS) or (pend == [] and rs.is_word(text, rs.YES_WORDS)
                                           and (_current_topic(state) or {}).get("kind")
                                           == "summary"):
        advance()
        save()
        return out
    if rs.is_word(text, rs.BACK_WORDS):
        state["idx"] = max(0, int(state.get("idx") or 0) - 1)
        out.append(rs.render_topic(state, report, technical=technical))
        save()
        return out
    topic = _current_topic(state) or {"kind": "summary"}
    asked = next((t["text"] for t in reversed(state.get("turns") or []) if t["role"] == "squad"),
                 "")
    got = await asyncio.to_thread(
        corrections.interpret, tenant_id=tenant_id, initiative_id=iid, topic=topic,
        question_text=asked, text=text, report_items=report.get("items") or [],
        threshold=_threshold(report), jev=jev)
    trail = state.setdefault("jev", [])
    trail.append({"idx": state.get("idx"), "source": got["source"],
                  **{k: (got.get("jev") or {}).get(k) for k in ("verdict", "confidence", "outcome")},
                  "agree": got.get("agree")})
    del trail[:-60]
    props = got["corrections"]
    if not props:
        msg = _t(lang, "I'm not sure what to change from that. Could you say it with the item "
                       "number (e.g. '2 isn't payments', '3 is still used'), 'next' to skip, or "
                       f"use /project correct {iid} <item> <exclude|include|alive|dead> [note]?",
                 "ما فهمت شو لازم غيّر. فيك تقولها مع رقم البند (مثلاً «2 مش تبع الدفع»، «3 لسا "
                 "مستعمل»)، أو «التالي» للتخطي، أو استعمل "
                 f"/project correct {iid} <البند> <exclude|include|alive|dead> [ملاحظة]؟")
        rs.add_turn(state, "squad", msg)
        save()
        return [msg]
    jev_info = None
    if got.get("jev") and got["jev"].get("verdict"):
        jev_info = {"verdict": got["jev"]["verdict"], "confidence": got["jev"]["confidence"],
                    "evidence": got["jev"].get("evidence")}
    ids = corrections.record(tenant_id=tenant_id, initiative_id=iid, corrections=props,
                             actor_id=user["id"], source=f"review:{got['source']}", active=False,
                             jev=jev_info, report=report)
    msg = _confirm_prompt(props, lang, ids, is_a)
    if is_a:
        state["pending"] = ids
    else:
        await _ask_a(tenant_id, ini, ids, props, lang)
    rs.add_turn(state, "squad", msg)
    save()
    return [msg]


FOCUS_FINISH = "\x00focus_finish"


def _focus_turn(tenant_id: str, iid: str, state: dict, text: str, lang: str, technical: bool,
                user_id: str, report: Optional[dict] = None) -> Optional[str]:
    """The key-items card (inventory_focus). None = not the focus topic's
    business; '' = advance to the remaining checks; FOCUS_FINISH = close the
    review now; else the card again.

    2026-10-31 (owner live, blocked): «✅ اعتمد توصيات Squad للكل» / «اعتمد» /
    «ok all» / «موافق» / 'done' accept Squad's recommendation for every group
    still open and close the review (the plan is next); 'next' does the same
    and goes on to the remaining checks; «2 ما نلمسه» changes group 2. Never a
    dead end: finishing is always allowed (undecided = Squad's recommendation,
    recorded as such)."""
    from initiatives import inventory_focus as ifc  # noqa: PLC0415
    focus = state.get("focus")
    if not focus or not focus.get("items"):
        return None
    topics = state.get("topics") or []
    fidx = next((i for i, t in enumerate(topics) if t.get("kind") == "focus"), None)
    on_focus = fidx is not None and int(state.get("idx") or 0) == fidx
    if not on_focus or rs.is_word(text, rs.BACK_WORDS):
        return None
    head = f"[{(fidx or 0) + 1}/{len(topics)}] "
    finish = ifc.is_accept_all(text) or rs.is_word(text, rs.DONE_WORDS)
    if finish or rs.is_word(text, rs.NEXT_WORDS):
        if ifc.accept_rest(focus, user_id=user_id) or not focus.get("recorded"):
            focus["recorded"] = True
            ifc.record(tenant_id, iid, focus, user_id)
        log.info("inventory_focus_decided", initiative_id=iid, items=len(focus["items"]),
                 how="accept_all" if finish else "next")
        return FOCUS_FINISH if finish else ""
    got = ifc.parse_groups(text, focus)
    if got:
        ifc.apply(focus, got, user_id=user_id)
        return head + ifc.render(focus, lang, technical=technical, report=report,
                                 note=_t(lang, "✅ Noted.", "✅ سجّلتها."))
    return head + ifc.render(focus, lang, technical=technical, report=report, note=_t(
        lang, "I didn't catch a decision there — use the buttons, or type e.g. «ok all» / "
              "«2 don't touch». A question? «❓ Question».",
        "ما فهمت قرار من رسالتك — استعمل الأزرار، أو اكتب مثلاً «اعتمد» / «2 ما نلمسه». عندك "
        "سؤال؟ «❓ سؤال»."))


async def _ask_a(tenant_id: str, ini: dict, ids: list[int], props: list[dict], lang: str) -> None:
    from initiatives import notify  # noqa: PLC0415
    a = corrections.snapshot(tenant_id, ini["id"]).get("A")
    labels = "; ".join(p.get("label_en") or "" for p in props)[:500]
    labels_ar = "; ".join(p.get("label_ar") or "" for p in props)[:500]
    await notify.send(
        tenant_id, store.get_user(a or "", tenant_id),
        f"Project '{ini.get('name')}': a correction of the inventory needs your OK: {labels}. "
        f"Reply /project confirm {ini['id']} or /project reject {ini['id']}.",
        f"مشروع «{ini.get('name')}»: في تصحيح للجرد بدّه موافقتك: {labels_ar}. "
        f"ردّ /project confirm {ini['id']} أو /project reject {ini['id']}.",
        kind="correction_confirm", initiative_id=ini["id"], lang=lang,
        tech_suffix="decision #" + ", #".join(map(str, ids)))


def finish_text(*, tenant_id: str, user: dict, ini: dict, lang: str) -> str:
    """Close the review (A only) and describe the result."""
    run, report = corrections.overlaid_report(tenant_id, ini["id"])
    thr = _threshold(report or {})
    try:
        res = corrections.finish(tenant_id=tenant_id, initiative_id=ini["id"], user_id=user["id"],
                                 threshold=thr)
    except store.StoreError as e:
        log.info("inventory_review_finish_refused", initiative_id=ini["id"], error=str(e))
        if str(e) == "pending_corrections":
            return _t(lang, f"Some corrections still wait for a yes/no: /project confirm {ini['id']} "
                            f"or /project reject {ini['id']} first.",
                      f"في تصحيحات لسا مستنية نعم/لا: /project confirm {ini['id']} أو "
                      f"/project reject {ini['id']} أول.")
        if str(e) == "not_accountable":
            return _t(lang, "Only the project's decision-maker can close the review.",
                      "بس صاحب القرار بالمشروع بقدر يسكّر المراجعة.")
        if str(e) == "focus_undecided":
            from initiatives import inventory_focus as ifc  # noqa: PLC0415
            st0 = load_state(store.get(tenant_id, ini["id"]) or ini)
            body = ifc.render(st0.get("focus") or {}, lang, technical=_technical(user))
            return body + "\n" + _t(lang, f"Reply here or: /project review {ini['id']} "
                                          "<your decisions>",
                                    f"ردّ هون أو: /project review {ini['id']} <قراراتك>")
        return "⚠️ " + str(e)
    st = load_state(store.get(tenant_id, ini["id"]) or ini)
    if st:
        st["stage"] = "finished"
        save_state(tenant_id, ini["id"], st)
    links = res.get("links") or {}
    dflt = res.get("focus_defaulted") or []
    tail = ("\n" + _t(lang, f"ℹ️ {len(dflt)} of the key parts kept Squad's recommendation "
                            "(you didn't change them).",
                      f"ℹ️ {len(dflt)} من الأجزاء المهمة ماشيين على توصية Squad (ما غيّرتهم).")) \
        if dflt else ""
    if res.get("unreviewed"):
        from initiatives import inventory_focus as ifc  # noqa: PLC0415
        return ifc.unreviewed_line(res["unreviewed"], lang) + "\n" + _t(
            lang, f"Review closed (decision #{res['decision_id']}). Next: planning.",
            f"سكّرنا المراجعة (قرار #{res['decision_id']}). الخطوة الجاية: التخطيط.") + tail
    return _t(lang, f"✅ Review closed (decision #{res['decision_id']}). "
                    f"{links.get('confirmed', 0)} part(s) are now the project's code, "
                    f"{links.get('rejected', 0)} removed. Next: planning. "
                    f"See the code list: /project code {ini['id']}",
              f"✅ سكّرنا المراجعة (قرار #{res['decision_id']}). "
              f"{links.get('confirmed', 0)} جزء صاروا كود المشروع، و{links.get('rejected', 0)} "
              f"انشالوا. الخطوة الجاية: التخطيط. قائمة الكود: /project code {ini['id']}") + tail


# ── chat session (interactive state PROJECT_REVIEW) ──────────────────────

@project_attributed("review", _ids_kw)
async def open_chat(*, ctx, user: dict, ini: dict, lang: str, restart: bool = False) -> list:
    """Open the interactive session (so plain replies route here) and return
    the first messages. Falls back to command-only use when another task is
    active for this user."""
    from initiatives import kickoff  # noqa: PLC0415
    msgs = start(tenant_id=ctx.tenant_id, user=user, ini=ini, lang=lang, restart=restart)
    if ini.get("status") != "inventory_review":
        return msgs
    try:
        from commands.handlers.project import _phone_and_ws  # noqa: PLC0415
        phone, ws = _phone_and_ws(ctx)
        sid = kickoff.open_session(phone=phone, tenant_id=ctx.tenant_id, workspace_id=ws,
                                   channel=ctx.channel,
                                   chat_id=ctx.channel_chat_id or ctx.channel_user_id,
                                   initiative_id=ini["id"], user_id=user["id"],
                                   state=PROJECT_REVIEW)
    except Exception as e:  # no session → commands still work
        log.warning("review_session_open_failed", initiative_id=ini["id"], error=str(e)[:200])
        sid = None
    if not sid:
        msgs.append(_t(lang, f"(You have another task open — reply with /project review "
                             f"{ini['id']} <your answer> instead.)",
                       f"(عندك جلسة تانية شغّالة — ردّ بـ /project review {ini['id']} <جوابك> بدالها.)"))
    return msgs


@project_attributed("review", _ids_session)
async def review_reply(session: dict, text: str, *, channel, chat_id, wa_send) -> str:
    """Route one plain reply of the review chat. Returns "" (replies are sent)."""
    from initiatives import kickoff  # noqa: PLC0415
    sid, phone = session.get("id"), session.get("phone", "")
    tenant_id = session.get("tenant_id", "") or ""
    data = kickoff._session_data(session)
    iid, uid = data.get("initiative_id") or "", data.get("initiative_user_id") or ""
    if not flag.user_live(tenant_id, uid):
        log.info("review_reply_flag_off", tenant_id=tenant_id, initiative_id=iid)
        kickoff._close(sid, "projects_off")
        return ""
    ini = store.get(tenant_id, iid)
    user = store.get_user(uid, tenant_id)
    if not ini or not user:
        kickoff._close(sid, "project_missing")
        return ""
    if ini.get("archived_at") or (ini.get("status") or "") in ("cancelled", "archived"):
        kickoff._close(sid, "project_ended")       # routed like a DM message (2026-10-26)
        await kickoff.ended_chat(tenant_id, uid, ini, text, phone=phone, channel=channel,
                                 chat_id=chat_id, wa_send=wa_send)
        return ""
    from initiatives import lang as ilang  # noqa: PLC0415
    prev = load_state(ini).get("lang") or ilang.resolve(tenant_id, user, ini)
    # 2026-10-31: «ok» / «next» / «Main App» typed by an Arabic speaker never flips the language
    lang = ilang.sticky(prev, text)
    msgs = await handle(tenant_id=tenant_id, user=user, ini=ini, text=text, lang=lang)
    if not await _guided_reply(tenant_id, user, ini, msgs, phone=phone, channel=channel,
                               chat_id=chat_id, lang=lang, wa_send=wa_send):
        for m in msgs:
            await wa_send(phone, m, channel, chat_id)
    fresh = store.get(tenant_id, iid) or {}
    if rs.is_word(text, rs.STOP_WORDS) or fresh.get("status") != "inventory_review" \
            or load_state(fresh).get("stage") == "finished":
        kickoff._close(sid, "review_paused" if fresh.get("status") == "inventory_review"
                       else "completed")
    return ""


async def _guided_reply(tenant_id: str, user: dict, ini: dict, msgs: list, *, phone: str,
                        channel: str, chat_id: str, lang: str, wa_send) -> bool:
    """2026-10-26 guided flow: the walk's reply as a check card (tracker +
    ⏭️ Next · ✅ Finish, or ✅ Yes · ❌ No) where cards are on. False = not
    shown (the caller sends the plain text)."""
    try:
        from chat import cards as _cards  # noqa: PLC0415
        if not msgs or not _cards.cards_enabled(tenant_id):
            return False
        from chat import guide_cards, ui  # noqa: PLC0415
        here = ui.Origin(tenant_id, user["id"], channel, ui.session_key(channel, user["id"], phone),
                         chat_id or phone, lang)
        out = await guide_cards.show_walk(here, user, ini, msgs)
        if out:
            await wa_send(phone, out, channel, chat_id)
        return True
    except Exception as e:  # the plain replies still go out
        log.warning("review_guided_reply_failed", initiative_id=ini.get("id"), error=str(e)[:200])
        return False


# ── one explicit correction (command / API) ──────────────────────────────

CORRECT_VERBS = {"exclude": "exclude", "remove": "exclude", "no": "exclude", "شيل": "exclude",
                 "include": "include", "confirm": "include", "yes": "include", "keep": "keep",
                 "alive": "alive", "working": "alive", "used": "alive", "شغال": "alive",
                 "dead": "dead", "unused": "dead", "old": "dead", "قديم": "dead",
                 "partial": "partial", "primary": "primary", "note": "note"}


def resolve_target(ref: str, report: dict, state: dict) -> tuple:
    """'#3' (item of the current review topic) | 'c2' (conflict) | provider |
    atlas key | path fragment → (kind, entries); kind: items | conflict | provider."""
    import re  # noqa: PLC0415
    ref = (ref or "").strip()
    topics = state.get("topics") or []
    i = int(state.get("idx") or 0)
    cur = topics[i] if 0 <= i < len(topics) else {}
    m = re.fullmatch(r"#?(\d{1,2})", ref)
    if m and cur.get("items"):
        return "items", [e for e in cur["items"] if e["n"] == int(m.group(1))]
    m = re.fullmatch(r"[cC](\d{1,2})", ref)
    if m:
        t = [x for x in rs.build_topics(report) if x["kind"] == "conflict"]
        n = int(m.group(1))
        return "conflict", [t[n - 1]] if 1 <= n <= len(t) else []
    if ref.lower() in rs.PROVIDER_ALIASES:
        return "provider", [ref.lower()]
    items = [x for x in report.get("items") or [] if x.get("key")]
    if ref.startswith("ak1_") and len(ref) >= 10:
        return "items", [x for x in items if str(x["key"]).startswith(ref)]
    low = ref.lower()
    return "items", [x for x in items if low and x.get("level") == "file"
                     and low in f"{x.get('repo')}/{x.get('file')}".lower()]


def build_correction(ref: str, verb_word: str, note: str, report: dict, state: dict) -> tuple:
    """(correction, None) or (None, 'verb' | 'not_found' | 'too_many')."""
    verb = CORRECT_VERBS.get((verb_word or "").lower())
    if not verb:
        return None, "verb"
    thr = _threshold(report)
    kind, ents = resolve_target(ref, report, state)
    if not ents:
        return None, "not_found"
    if kind == "items" and len(ents) > 40:
        return None, "too_many"
    first = (note.split() or [""])[0]
    if kind == "conflict":
        topic = ents[0]
        if verb == "primary" and first.isdigit():
            return rs.conflict_correction(topic, "primary", primary=int(first), note=note), None
        if verb == "exclude" and first.isdigit():
            return rs.conflict_correction(topic, "exclude", primary=int(first), note=note), None
        return rs.conflict_correction(topic, "keep_all", note=note), None
    if kind == "provider":
        c = rs.provider_correction({"keep": "include", "partial": "dead"}.get(verb, verb), ents[0],
                                   report.get("items") or [], thr, note=note)
        return (c, None) if c else (None, "not_found")
    entries = [e if "n" in e else rs._entry(n, e) for n, e in enumerate(ents, 1)]
    keys = [e["key"] for e in entries]
    d = rs._items_desc(entries)
    if verb == "partial":
        return rs.make("health", keys, health="partial", note=note,
                       label_en=f"Partly used / superseded: {d}",
                       label_ar=f"مستعمل جزئياً / في أحدث منه: {d}"), None
    if verb == "note":
        return rs.make("note", keys, note=note or ref, label_en=f"Note on {d}: {note[:150]}",
                       label_ar=f"ملاحظة على {d}: {note[:150]}"), None
    if verb == "primary":
        return None, "verb"
    return rs.item_correction({"keep": "include"}.get(verb, verb), entries, note=note), None
