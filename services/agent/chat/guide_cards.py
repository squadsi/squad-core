"""chat/guide_cards.py — the guided Projects flow as cards (2026-10-26).

initiatives/guide.py decides WHAT (stage tracker, the one next step, the
inventory summary, the decisions); this module SHOWS it and runs the clicks:

  guide         the next-step card: 📁 name + tracker, what is needed, ONE
                button (the step) — "/project", "what's next", "شو بعدين",
                every Projects message (initiatives/notify.py)
  inv_decision  one inventory decision (a conflict the sweep found): the
                question, why it matters, Squad's suggestion (⭐), options as
                buttons + ❓ Ask a question + 🔎 Show details. REUSABLE (asking
                or opening the details never uses it up); an option claims it
                atomically, records the decision (the A's explicit choice =
                an active correction, corrections.record) and the NEXT card
                appears at once — after the last one the checks start without
                being asked
  review_step   one check of the inventory review (review.py walk) with
                ⏭️ Next · ✅ Finish (+ ✅ Yes / ❌ No when a correction waits)
  page          a long read (inventory report, a decision's details) split in
                pages for the Telegram / Slack limits: ◀️ · ▶️ · ⬅️ Back to
                next step. REUSABLE.
  name_clash    "/project new X" when X (or a very similar name) exists:
                ▶️ Continue that one · ♻️ Replace it · ✏️ Use a new name
  clash_confirm Replace = end + archive the old one (its history is kept) —
                asked to confirm first

All of them are chat/ui.py UI cards (ui_actions rows, personal, the same
click / numbered-reply plumbing on Slack, Telegram and WhatsApp). Internal
ids are never shown; names only.
"""
from __future__ import annotations

import asyncio
import re
from typing import Optional

import channels as _channels
from chat import cards, repo
from chat.cards import Button, t
from initiatives import guide, threads
from observability.logging import get_logger

log = get_logger(__name__)

KINDS = ("guide", "inv_decision", "review_step", "page", "name_clash", "clash_confirm")
REUSABLE = ("inv_decision", "page")
PAGE_CHARS = 2600          # Slack sections 2900 / Telegram 4096 incl. the head
_NEXT_LABEL = "⬅️ Back to next step"


def _ui():
    from chat import ui  # noqa: PLC0415
    return ui


def _name(ini: dict) -> str:
    return ini.get("name") or t("this project", "هالمشروع", "en")


def _technical(user: dict) -> bool:
    from initiatives.notify import is_plain_audience  # noqa: PLC0415
    return not is_plain_audience(user or {})


def _a_name(tenant_id: str, f: guide.Facts) -> str:
    if not f.a_user:
        return ""
    try:
        from initiatives import store  # noqa: PLC0415
        return (store.get_user(f.a_user, tenant_id) or {}).get("name") or ""
    except Exception as e:
        log.debug("guide_a_name_failed", error=str(e)[:120])
        return ""


# ── the next-step card ───────────────────────────────────────────────────

def next_card(origin, user: dict, ini: dict, *, lead: str = "", extra: Optional[list] = None,
              f: Optional[guide.Facts] = None) -> dict:
    lang = origin.lang
    f = f or guide.facts(origin.tenant_id, ini)
    step = guide.next_step(f, name=_name(ini), lang=lang, user_id=user.get("id") or "",
                           a_name=_a_name(origin.tenant_id, f))
    body = "\n\n".join(x for x in (guide.header(_name(ini), guide.tracker(f, lang)), lead,
                                   step.text) if x)
    btns = [Button(step.key, step.label, "primary", step.key == "new")]
    if step.key == "restart" and not ini.get("archived_at"):
        btns.append(Button("archive", "🗄 Archive"))
    btns += [b for b in extra or [] if b.key not in {x.key for x in btns}]
    from initiatives import rename  # noqa: PLC0415 — 2026-10-26: A-only ✏️ Rename
    if "rename" not in {x.key for x in btns} and rename.can_offer(origin.tenant_id, ini, user):
        btns.append(Button("rename", "✏️ Rename", "", True, row=9))
    log.info("guide_next_card", tenant_id=origin.tenant_id, initiative_id=ini.get("id"),
             stage=step.stage, key=step.key, needs_you=step.needs_you, channel=origin.channel)
    return _ui().make(origin, "guide", body, btns, {"iid": ini["id"], "stage": step.stage})


async def present_next(origin, user: dict, ini: dict, *, lead: str = "", prefix: str = "",
                       extra: Optional[list] = None) -> str:
    return await _ui().present(origin, next_card(origin, user, ini, lead=lead, extra=extra),
                               prefix=prefix)


async def what_next(origin, user: dict, ref: str = "", *, projects: Optional[list] = None) -> str:
    """'/project', "what's next", "شو بعدين": the current stage + the one thing
    needed + its button. Without a name it NEVER defaults to an ended / done /
    archived project (owner 2026-10-26): the most recent ACTIVE one (the one the
    user was last in, else the only one), several active → which one?, none →
    "No active projects" + ➕ Start a new project · 📂 My projects · 🗂 Ended."""
    ui = _ui()
    from chat import resolver  # noqa: PLC0415
    if projects is None:
        from initiatives import store  # noqa: PLC0415
        projects = store.list_for_tenant(origin.tenant_id, limit=50)
    named = bool((ref or "").strip()) and not resolver.is_generic(ref)
    if not named:
        # owner 2026-10-26: ONE entry point — "/project" == "/projects" == "مشاريعي" ==
        # "what's next" → the Projects home card
        return await ui.present(origin, home_card(origin, user, projects or []))
    pool = projects
    r = resolver.resolve(origin.tenant_id, origin.user_id, ref or "", intent="status",
                         projects=pool)
    log.info("guide_what_next", tenant_id=origin.tenant_id, status=r.status, via=r.via,
             channel=origin.channel)
    if r.status == "resolved":
        resolver.remember(origin.tenant_id, origin.user_id, r.project["id"])
        from initiatives import store  # noqa: PLC0415
        ini = store.get(origin.tenant_id, r.project["id"]) or r.project
        return await present_next(origin, user, ini,
                                  extra=[Button("list", "📂 All projects")])
    if r.status == "ambiguous" and r.candidates:
        return await ui.present(origin, ui.disambig_card(origin, r.candidates, "next"))
    return await ui.present(origin, ui.menu_card(origin, not_found=named))


MAX_HOME_ACTIVE = 3


def home_card(origin, user: dict, projects: Optional[list] = None) -> dict:
    """The Projects home: every active project (the one the user was last in
    first) with its stage and its ONE next-action button, then ➕ New project ·
    📂 All projects · 🗂 Ended projects. "/project", "/projects", "مشاريعي",
    "what's next" all land here."""
    lang = origin.lang
    if projects is None:
        from initiatives import store  # noqa: PLC0415
        projects = store.list_for_tenant(origin.tenant_id, limit=50)
    active = [p for p in projects or [] if guide.is_active(p)]
    cur = ""
    try:
        cur = (repo.ctx_get(origin.tenant_id, origin.user_id) or {}).get(
            "current_project_id") or ""
    except Exception as e:
        log.debug("guide_home_ctx_failed", error=str(e)[:120])
    active.sort(key=lambda p: (p["id"] != cur, p.get("created_by") != origin.user_id))
    ended = [p for p in projects or [] if not guide.is_active(p)]
    lines, btns, acts = [], [], []
    if active:
        lines.append(t("📁 *Your projects*", "📁 *مشاريعك*", lang))
        from initiatives import store  # noqa: PLC0415
        for i, p in enumerate(active[:MAX_HOME_ACTIVE], start=1):
            ini = store.get(origin.tenant_id, p["id"]) or p
            f = guide.facts(origin.tenant_id, ini)
            step = guide.next_step(f, name=_name(ini), lang=lang, user_id=user.get("id") or "",
                                   a_name=_a_name(origin.tenant_id, f))
            lines.append(f"\n*{_name(ini)}*\n{guide.tracker(f, lang)}\n{step.text}")
            label = cards.localize_label(step.label, lang)
            if len(active) > 1:
                label = f"{label} · {guide.clip(_name(ini), 18)}"
            btns.append(Button(f"a{i}", label, "primary" if i == 1 and step.needs_you else "",
                               row=i))
            acts.append([ini["id"], step.key])
        if len(active) > MAX_HOME_ACTIVE:
            lines.append(t(f"\n+{len(active) - MAX_HOME_ACTIVE} more — 📂 All projects.",
                           f"\n+{len(active) - MAX_HOME_ACTIVE} كمان — 📂 كل المشاريع.", lang))
    elif projects:
        lines.append(t("📁 No active projects right now." + (f" ({len(ended)} ended.)"
                                                             if ended else ""),
                       "📁 ما في مشاريع شغّالة هلّق." + (f" ({len(ended)} منتهية.)"
                                                        if ended else ""), lang))
    else:
        lines.append(t("📁 No projects yet. Start one — tell me what it is, or tap below.",
                       "📁 ما في مشاريع لسّا. ابدأ واحد — احكيلي شو هو، أو اكبس تحت.", lang))
    nav = 9
    btns.append(Button("new", "➕ New project", "" if active else "primary", True, row=nav))
    if projects:
        btns.append(Button("list", "📂 All projects", "", row=nav))
    if ended:
        btns.append(Button("ended", "🗂 Ended projects", "", row=nav + 1))
    log.info("guide_home_card", tenant_id=origin.tenant_id, active=len(active),
             ended=len(ended), channel=origin.channel)
    return _ui().make(origin, "guide", "\n".join(lines), btns,
                      {"iid": "", "stage": "home", "acts": acts})


def ended_card(origin) -> dict:
    """🗂 Ended projects: one button each (→ its card: start again / archive)."""
    from initiatives import store  # noqa: PLC0415
    lang = origin.lang
    rows = [p for p in store.list_for_tenant(origin.tenant_id, limit=50)
            if not guide.is_active(p)]
    try:
        rows += store.list_archived(origin.tenant_id, limit=20)
    except Exception as e:
        log.debug("guide_ended_archived_failed", error=str(e)[:120])
    ui = _ui()
    lines = [t("🗂 *Ended projects*", "🗂 *المشاريع المنتهية*", lang)]
    for p in rows[:12]:
        lines.append(f"• {p.get('name')} — "
                     f"{ui.status_label(p.get('status') or '', lang, bool(p.get('archived_at')))}"
                     + (f" · {guide.date_label(p, lang)}" if guide.date_label(p, lang) else ""))
    if not rows:
        lines.append(t("None.", "ما في.", lang))
    shown = rows[:4]
    btns = [Button(f"p{i}", "📁 " + guide.clip(p.get("name") or "", 24))
            for i, p in enumerate(shown, start=1)]
    btns.append(Button("new", "➕ New project", "primary" if not shown else "", True))
    return ui.make(origin, "guide", "\n".join(lines), btns,
                   {"iid": "", "stage": "ended", "ids": [p["id"] for p in shown]})


# ── a message in the chat of a project that has ended ────────────────────

async def ended_chat_message(*, tenant_id: str, user_id: str, ini: dict, text: str,
                             channel: str, chat_id: str, phone: str) -> str:
    """Owner bug 2026-10-26: a NEW-project request typed in an ended project's
    chat got "this project chat is closed. /project status ini_…" — a dead end.
    A closed chat never swallows a message: it goes through the normal intent
    router as if sent in the DM. A new project → the guided creation (the
    message is its goal); another clear project question → its answer;
    anything else → the ended notice + ➕ new project with this message ·
    ♻️ start again from the ended one · 🛠 it's a task · 📂 my projects.
    Returns the text to send ('' = a card was posted)."""
    from chat import intents, router  # noqa: PLC0415
    from initiatives import store  # noqa: PLC0415
    ui = _ui()
    user = store.get_user(user_id, tenant_id) or {"id": user_id}
    lang = "ar" if intents.is_arabic(text) else guide.lang_for(tenant_id, user, ini)
    origin = ui.Origin(tenant_id, user_id, channel, _channels.registry.session_key(channel, user_id, phone),
                       chat_id or phone, lang)
    name = _name(ini)
    ev = router.evidence(tenant_id, user_id)
    v = await intents.classify(text, tenant_id=tenant_id, evidence=ev, jev=router.jev_seam)
    d = intents.decision(v, has_context=ev["context"])
    log.info("guide_ended_chat_message", tenant_id=tenant_id, intent=v.intent, decision=d,
             channel=channel)
    if v.intent == "project_new" and d in ("route", "ask"):
        lead = t(f"📦 “{name}” has ended — I'll take this as a new project.",
                 f"📦 مشروع «{name}» انتهى — رح اعتبر رسالتك مشروع جديد.", lang)
        return await _with_lead(origin, lead, _new_slots(text, v.slots), text)
    if v.is_project and d == "route" and v.intent != "project_decide":
        return await router.handle(origin, user, v, text, ev) or ""
    body = t(f"📦 “{name}” has ended, so its chat is closed. What should I do with your "
             "message?",
             f"📦 مشروع «{name}» انتهى، فمحادثته تسكّرت. شو بتحب أعمل برسالتك؟", lang)
    btns = [Button("newmsg", "➕ Start a new project with this message", "primary"),
            Button("restart", "♻️ Start again from the ended one"),
            Button("task", "🛠 It's a task"), Button("home", "📂 My projects")]
    return await ui.present(origin, ui.make(origin, "guide", body, btns, {
        "iid": "", "stage": "ended_chat", "old": ini["id"], "text": text[:4000]}))


def _new_slots(text: str, slots: dict) -> dict:
    from chat import intents  # noqa: PLC0415
    s = dict(slots or {}) or intents.extract_new(text, text)
    if not (s.get("goal") or "").strip():
        s["goal"] = (text or "").strip()[:2000]
    return s


async def _with_lead(origin, lead: str, slots: dict, text: str) -> str:
    """The "here's what I understood" new-project card, with a lead line."""
    ui = _ui()
    s, err = await ui._resolved_slots(origin, slots)
    if err:   # unknown repo names → asked later with the repo card
        s["repos"], s["repo_ids"], s["repo_names"] = None, None, None
    return await ui.present(origin, ui.confirm_card(origin, s, text), prefix=lead)


async def restart_from(here, user: dict, old: dict) -> str:
    """➕ Start again from this: a new project with the old one's goal, repos and
    kickoff answers (linked in both decision logs). Nothing of the old one changes."""
    ui = _ui()
    slots = guide.restart_slots(here.tenant_id, old)
    log.info("guide_restart_requested", tenant_id=here.tenant_id, restarted_from=old["id"],
             repos=len(slots.get("repos") or []), channel=here.channel)
    out = await ui.proceed_new(here, user, slots)
    lead = t(f"♻️ Starting again from “{old.get('name')}” — I kept its goal, repos and kickoff "
             "answers.",
             f"♻️ عم نبدأ من جديد من «{old.get('name')}» — خلّيت الهدف والريبوهات وأجوبة نقاش "
             "البداية.", here.lang)
    return "\n".join(x for x in (lead, out) if x)


# ── inventory decisions ──────────────────────────────────────────────────

def _report(tenant_id: str, iid: str):
    from initiatives import corrections  # noqa: PLC0415
    _run, report = corrections.overlaid_report(tenant_id, iid)
    return report


def decision_card(origin, ini: dict, report: dict, topic: dict, *, n: int, total: int,
                  f: Optional[guide.Facts] = None, lead: str = "") -> dict:
    lang = origin.lang
    f = f or guide.facts(origin.tenant_id, ini)
    view = guide.decision_view(topic, report, lang)
    body = guide.decision_text(view, n=n, total=total, name=_name(ini),
                               line=guide.tracker(f, lang), lang=lang)
    if lead:   # the inventory summary rides on the first card (one message)
        head, _, rest = body.partition("\n\n")
        body = "\n\n".join((head, lead, rest))
    btns = [Button(c.key, c.label, "primary" if c.recommended else "", row=1 + i)
            for i, c in enumerate(view.choices)]
    btns += [Button("ask", "❓ Ask a question", "", True, row=9),
             Button("details", "🔎 Show details", "", row=9)]
    data = {"iid": ini["id"], "ckey": view.ckey, "n": n, "total": total,
            "version": report.get("version"),
            "choices": [{"key": c.key, "label": c.label, "resolution": c.resolution,
                         "primary": c.primary, "recommended": c.recommended}
                        for c in view.choices]}
    return _ui().make(origin, "inv_decision", body, btns, data)


async def _close_open_decisions(tenant_id: str, user_id: str, iid: str, line: str,
                                kind: str = "inv_decision") -> None:
    """One live card of a kind per project: older copies close (↓ newer below)."""
    try:
        from chat import actions  # noqa: PLC0415
        olds = [a for a in repo.open_for_user(tenant_id, user_id, limit=50)
                if a.get("kind") == kind
                and ((a.get("subject_json") or {}).get("ui") or {}).get("iid") == iid]
        closed = [a for a in olds if repo.supersede(a["id"])]
        if closed:
            await actions.update_copies(tenant_id, closed, outcome=lambda x: line)
    except Exception as e:
        log.warning("guide_close_old_decisions_failed", error=str(e)[:200])


async def present_decisions(origin, user: dict, ini: dict, *, lead: str = "",
                            prefix: str = "") -> str:
    """Show the first undecided inventory decision (or move on when none)."""
    report = _report(origin.tenant_id, ini["id"])
    if not report:
        return await present_next(origin, user, ini, prefix=prefix)
    topics = guide.open_conflict_topics(report)
    if not topics:
        return await after_decisions(origin, user, ini, prefix=prefix)
    total = len(report.get("conflicts") or []) + len(report.get("resolved_conflicts") or [])
    n = total - len(topics) + 1
    await _close_open_decisions(origin.tenant_id, origin.user_id, ini["id"],
                                t("↓ Moved to the newer card below.",
                                  "↓ انتقلت للبطاقة الأحدث تحت.", origin.lang))
    f = guide.facts(origin.tenant_id, ini)
    p = decision_card(origin, ini, report, topics[0], n=n, total=total, f=f, lead=lead)
    log.info("guide_decision_presented", tenant_id=origin.tenant_id, initiative_id=ini["id"],
             n=n, total=total, channel=origin.channel)
    return await _ui().present(origin, p, prefix=prefix)


async def decide(here, user: dict, a: dict, data: dict, key: str) -> str:
    """An option on a decision card: record it (the A's choice), close the
    card, show the next one — or start the checks after the last."""
    from initiatives import corrections, store  # noqa: PLC0415
    lang = here.lang
    ini = store.get(here.tenant_id, data.get("iid") or "")
    if not ini:
        return t("That project isn't there any more.", "هالمشروع ما عاد موجود.", lang)
    ch = next((c for c in data.get("choices") or [] if c.get("key") == key), None)
    if not ch:
        return t("This button isn't valid any more.", "هالزر ما عاد صالح.", lang)
    if not corrections.is_accountable(here.tenant_id, ini["id"], user["id"]):
        return t("Only the project's decision-maker can decide this.",
                 "بس صاحب القرار بالمشروع بيقدر يقرّر هالشي.", lang)
    report = _report(here.tenant_id, ini["id"]) or {}
    topic = next((x for x in guide.open_conflict_topics(report)
                  if x.get("ckey") == data.get("ckey")), None)
    if not repo.claim(a["id"], user_id=user["id"], option=key, channel=here.channel):
        return t("This was already decided.", "هالقرار انحسم من قبل.", lang)
    if topic is None:   # decided elsewhere meanwhile
        await _close(here.tenant_id, a, t("✓ Already decided", "✓ انحسم من قبل", lang))
        return await present_decisions(here, user, ini)
    choice = guide.Choice(key, ch.get("label") or key, ch.get("resolution") or "keep_all",
                          int(ch.get("primary") or 0), bool(ch.get("recommended")))
    corr = guide.correction_for(topic, choice, note=f"chosen on a card ({here.channel})")
    try:
        corrections.record(tenant_id=here.tenant_id, initiative_id=ini["id"], corrections=[corr],
                           actor_id=user["id"], source="guide:card", active=True, report=report)
    except store.StoreError as e:
        repo.release(a["id"], user_id=user["id"])
        log.info("guide_decision_refused", initiative_id=ini["id"], error=str(e)[:160])
        return t("Only the project's decision-maker can decide this.",
                 "بس صاحب القرار بالمشروع بيقدر يقرّر هالشي.", lang)
    who = user.get("name") or ""
    plain = re.sub(r"^[^\w]+", "", choice.label) or choice.label
    await _close(here.tenant_id, a, f"✓ {plain}" + (f" · {who}" if who else ""))
    log.info("guide_decision_taken", tenant_id=here.tenant_id, initiative_id=ini["id"],
             key=key, resolution=choice.resolution, recommended=choice.recommended,
             channel=here.channel)
    ini = store.get(here.tenant_id, ini["id"]) or ini
    return await present_decisions(here, user, ini)


async def _close(tenant_id: str, a: dict, line: str) -> None:
    from chat import actions  # noqa: PLC0415
    try:
        fresh = repo.get_action(a["id"]) or a
        await actions.update_copies(tenant_id, [fresh], outcome=lambda x: line)
    except Exception as e:
        log.debug("guide_close_failed", error=str(e)[:160])


async def after_decisions(origin, user: dict, ini: dict, *, prefix: str = "") -> str:
    """Every decision is answered → go on by itself: the checks, or (none)
    the 'make the plan' step."""
    lead = t("✅ All decisions are in.", "✅ خلصت كل القرارات.", origin.lang)
    f = guide.facts(origin.tenant_id, ini)
    if f.questions and (not f.a_user or f.a_user == user.get("id")):
        return await start_checks(origin, user, ini, lead=lead, prefix=prefix)
    return await present_next(origin, user, ini, lead=lead, prefix=prefix)


# ── the checks (inventory review walk) ───────────────────────────────────

def on_focus(state: dict) -> bool:
    """The walk is on the key-items card (inventory_focus). PURE."""
    topics = state.get("topics") or []
    i = int(state.get("idx") or 0)
    return 0 <= i < len(topics) and topics[i].get("kind") == "focus" and \
        bool((state.get("focus") or {}).get("items"))


def _walk_buttons(state: dict) -> list:
    if state.get("pending"):
        return [Button("yes", "✅ Yes, save it", "primary"), Button("no", "❌ No")]
    if on_focus(state):   # 2026-10-31: ONE primary action; finishing is always allowed
        return [Button("accept_all", "✅ Accept Squad's recommendations for all", "primary",
                       row=1),
                Button("change", "✏️ Change one", needs_text=True, row=2),
                Button("ask", "❓ Question", needs_text=True, row=2),
                Button("details", "🔎 Show details", row=2)]
    topics = state.get("topics") or []
    if int(state.get("idx") or 0) >= len(topics):
        return [Button("done", "✅ Finish — make the plan", "primary")]
    return [Button("next", "⏭️ Next"), Button("done", "✅ Finish review")]


_HINT_EN = "Reply in your own words, 'next' to skip, 'done' to finish."
_HINT_AR = "ردّ بكلامك، «التالي» للتخطي، «خلصنا» للإنهاء."
_FINISHED_RX = re.compile(r"^✅ (?:Review closed|سكّرنا المراجعة)")


def buttonize(text: str, lang: str) -> str:
    """A walk message as a card: no '[2/5]' counters, no relevance numbers,
    and the typed hint points at the buttons. PURE."""
    s = re.sub(r"(?m)^\[\d+/\d+\]\s*", "", text or "")
    s = re.sub(r" \(rel \d\.\d\d\)", "", s)
    s = re.sub(r" — part \d+, (\d+) in total\.", r" (\1 in all).", s)
    s = re.sub(r" — جزء \d+، المجموع (\d+)\.", r" (المجموع \1).", s)
    s = s.replace(_HINT_EN, "Reply in your own words — or use the buttons.")
    s = s.replace(_HINT_AR, "ردّ بكلامك — أو استعمل الأزرار.")
    return s


def finished_lead(text: str, lang: str) -> str:
    """'✅ Review closed (decision #99). 7 part(s) are now …' → short and human."""
    if not _FINISHED_RX.match(text or ""):
        return text
    m = re.search(r"(\d+) (?:part|جزء)", text)
    n = int(m.group(1)) if m else 0
    info = next((ln for ln in text.split("\n") if ln.startswith("ℹ️")), "")
    return t(f"✅ Checks done — {n} part{'s' if n != 1 else ''} of the existing code are now "
             "the project's code.",
             f"✅ خلصنا التشييك — {guide.ar_count(n, 'part')} من الكود الموجود صاروا كود المشروع.",
             lang) + ("\n" + info if info else "")


def step_card(origin, ini: dict, text: str, state: dict) -> dict:
    f = guide.facts(origin.tenant_id, ini)
    body = "\n\n".join(x for x in (guide.header(_name(ini), guide.tracker(f, origin.lang)),
                                   buttonize(text, origin.lang)) if x)
    return _ui().make(origin, "review_step", body, _walk_buttons(state), {"iid": ini["id"]})


async def start_checks(origin, user: dict, ini: dict, *, lead: str = "",
                       prefix: str = "") -> str:
    from initiatives import corrections, review, store  # noqa: PLC0415
    from initiatives import review_state as rs  # noqa: PLC0415
    ui = _ui()
    await review.open_chat(ctx=ui._ctx(origin), user=user, ini=ini, lang=origin.lang,
                           restart=True)
    ini = store.get(origin.tenant_id, ini["id"]) or ini
    state = review.load_state(ini)
    topics = state.get("topics") or []
    if topics and topics[0].get("kind") == "summary" and int(state.get("idx") or 0) == 0:
        state["idx"] = 1           # the summary was already shown with the inventory
        review.save_state(origin.tenant_id, ini["id"], state)
    _run, report = corrections.overlaid_report(origin.tenant_id, ini["id"])
    text = rs.render_topic(state, report or {}, technical=_technical(user))
    if lead:
        text = lead + "\n\n" + text
    log.info("guide_checks_started", tenant_id=origin.tenant_id, initiative_id=ini["id"],
             topics=len(topics), channel=origin.channel)
    return await ui.present(origin, step_card(origin, ini, text, state), prefix=prefix)


async def walk(here, user: dict, data: dict, key: str) -> str:
    """⏭️ Next / ✅ Finish / ✅ Yes / ❌ No on a check = the same words typed."""
    from initiatives import review, store  # noqa: PLC0415
    ini = store.get(here.tenant_id, data.get("iid") or "")
    if not ini:
        return t("That project isn't there any more.", "هالمشروع ما عاد موجود.", here.lang)
    if key == "details":   # 🔎 the files behind the groups — a reusable page in the thread
        return await _ui().present(here, page_card(here, user, ini, "focus"))
    word = {"next": "next", "done": "done", "yes": "yes", "no": "no",
            "accept_all": "accept all"}.get(key, "next")
    msgs = await review.handle(tenant_id=here.tenant_id, user=user, ini=ini, text=word,
                               lang=here.lang)
    return await show_walk(here, user, ini, msgs)


async def walk_text(here, user: dict, a: dict, key: str, text: str) -> str:
    """✏️ Change one / ❓ Question on the key-items card: the next message.
    change → the same parser as a typed reply («2 ما نلمسه»); question →
    Squad answers from the groups + files (nothing is decided), then the
    SAME card again."""
    from initiatives import corrections, review, store  # noqa: PLC0415
    from initiatives import inventory_focus as ifc  # noqa: PLC0415
    from initiatives import review_state as rs  # noqa: PLC0415
    data = (a.get("subject_json") or {}).get("ui") or {}
    ini = store.get(here.tenant_id, data.get("iid") or "")
    if not ini:
        return t("That project isn't there any more.", "هالمشروع ما عاد موجود.", here.lang)
    if key == "change":
        msgs = await review.handle(tenant_id=here.tenant_id, user=user, ini=ini, text=text,
                                   lang=here.lang)
        return await show_walk(here, user, ini, msgs)
    from initiatives import clarify  # noqa: PLC0415
    state = review.load_state(ini)
    focus = state.get("focus") or {}
    _run, report = corrections.overlaid_report(here.tenant_id, ini["id"])
    card = ifc.render(focus, here.lang, report=report)
    evidence = card + "\n\n" + ifc.details(focus, "en")
    reason = await clarify.explain(evidence, open_question=t(
        "Accept Squad's recommendation for each group of existing code?",
        "نعتمد توصية Squad لكل مجموعة من الكود الموجود؟", here.lang),
        suggestion=t("Accept Squad's recommendations for all", "اعتمد توصيات Squad للكل",
                     here.lang), reply=text, lang=here.lang)
    if not reason:
        reason = t("I couldn't answer that from what I found — the exact files are behind "
                   "🔎 Show details; nothing is decided until you press a button.",
                   "ما قدرت جاوب من اللي لقيته — الملفات بالتفصيل ورا «🔎 التفاصيل»؛ وما في شي "
                   "بينحسم لحتى تضغط زر.", here.lang)
    clarify.log_exchange(tenant_id=here.tenant_id, initiative_id=ini["id"], where="review_focus",
                         open_question="inventory key items", reply=text,
                         intent={"intent": "question", "source": "button"}, reasoning=reason,
                         user_id=user.get("id") or "")
    text_now = rs.render_topic(state, report or {}, technical=_technical(user))
    return await show_walk(here, user, ini, ["💬 " + reason, text_now])


async def show_walk(here, user: dict, ini: dict, msgs: list) -> str:
    """Walk replies → the last one as a check card while the review goes on;
    after 'done' the result + the next step (Squad drafts the plan)."""
    from initiatives import review, store  # noqa: PLC0415
    fresh = store.get(here.tenant_id, ini["id"]) or ini
    state = review.load_state(fresh)
    text = "\n\n".join(m for m in msgs if m)
    await _close_open_decisions(here.tenant_id, here.user_id, ini["id"],
                                t("↓ Continued below.", "↓ كمّلنا تحت.", here.lang),
                                kind="review_step")
    if fresh.get("status") in guide.REVIEW_STATUSES and state.get("stage") == "walk":
        return await _ui().present(here, step_card(here, fresh, text, state))
    return await present_next(here, user, fresh, lead=finished_lead(text, here.lang))


# ── re-showing a waiting gate (sheet / plan / check-in / question) ───────

async def show_gate(here, user: dict, ini: dict, key: str) -> str:
    from chat import actions  # noqa: PLC0415
    from initiatives import question_queue, store  # noqa: PLC0415
    dec = None
    body = counter = ""
    if key == "gate" and question_queue.open_rows(here.tenant_id, ini["id"]):
        key = "arch"   # 2026-10-27: never the plan while a question is open — the question
    if key == "brief":   # 2026-10-31: the Product Brief card again
        from initiatives import discovery as _disc  # noqa: PLC0415
        from initiatives import discovery_flow  # noqa: PLC0415
        dec = discovery_flow.pending_brief(here.tenant_id, ini["id"])
        if dec:
            st = _disc.state_of(ini)
            v = int((dec.get("raci_snapshot") or {}).get("discovery", {}).get("brief_version") or 0)
            entry = next((b for b in st.get("briefs") or [] if b.get("version") == v),
                         _disc.current_brief(st))
            en, ar = discovery_flow.brief_card(_name(ini), st, entry, ini["id"])
            body = ar if (here.lang or "").startswith("ar") else en
    elif key == "sheet":
        dec = store.pending_charter(here.tenant_id, ini["id"])
        if dec:
            from initiatives import charter as ch  # noqa: PLC0415
            versions = (ini.get("charter_json") or {}).get("versions") or []
            body = ch.render(versions[-1], here.lang, technical=_technical(user)) if versions \
                else ""
    elif key == "arch":
        # 2026-10-27 owner: ONE question at a time — the head of the queue only
        h = question_queue.head(here.tenant_id, ini["id"])
        dec = store.get_decision(here.tenant_id, int(h["id"])) if h else None
        if dec:
            if question_queue.is_queued(h) and question_queue._release(here.tenant_id,
                                                                       int(h["id"])):
                from initiatives import escalation  # noqa: PLC0415 — its timer starts now
                escalation.schedule(tenant_id=here.tenant_id, initiative_id=ini["id"],
                                    decision_id=int(h["id"]),
                                    asked_user=(dec.get("raci_snapshot") or {}).get("A") or "",
                                    step=0, key_suffix=":shown")
            from initiatives import approvals  # noqa: PLC0415
            dec = approvals.upgrade_arch_card(here.tenant_id, ini, dec)
            if approvals.short_arch(dec):
                # 2026-10-27 owner: the short card — its own header, no tracker
                en, ar = approvals.arch_card_texts(here.tenant_id, ini["id"], dec)
                body = ar if (here.lang or "").startswith("ar") else en
                ok = await actions.present_here(
                    tenant_id=here.tenant_id, user=user, kind=cards.decision_kind(dec, "A"),
                    body=body, initiative_id=ini["id"], decision_id=int(dec["id"]),
                    lang=here.lang, technical=_technical(user), channel=here.channel,
                    chat_id=here.chat_id, phone=here.phone, tracker=False, details=True)
                return "" if ok else f"📁 *{_name(ini)}*\n{body}"
            q = (dec.get("raci_snapshot") or {}).get("q") or {}
            body = (q.get("ar") if (here.lang or "").startswith("ar") else q.get("en")) or ""
            counter = question_queue.counter_for(here.tenant_id, ini["id"], h, here.lang)
    else:
        from initiatives import gates  # noqa: PLC0415
        dec = gates.pending_gate(here.tenant_id, ini["id"])
    if not dec:
        return await present_next(here, user, ini)
    kind = cards.decision_kind(dec, "A")
    if not body:
        prev = [a for a in repo.open_for_decision(here.tenant_id, int(dec["id"]))
                if (a.get("subject_json") or {}).get("body")]
        body = (prev[0]["subject_json"]["body"] if prev else "") or str(dec.get("title") or "")
    if counter and counter not in body:
        body = f"{counter}\n{body}"
    head = guide.header(_name(ini), guide.tracker_for(here.tenant_id, ini, here.lang))
    ok = await actions.present_here(
        tenant_id=here.tenant_id, user=user, kind=kind, body=f"{head}\n\n{body}",
        initiative_id=ini["id"], decision_id=int(dec["id"]), lang=here.lang,
        technical=_technical(user), channel=here.channel, chat_id=here.chat_id, phone=here.phone)
    if ok:
        return ""
    return f"{head}\n\n{body}"


async def questions_first(tenant_id: str, user: dict, iid: str, *, channel: str, chat_id: str,
                          phone: str, lang: str) -> str:
    """The plan can't be approved yet (2026-10-27 owner): a friendly card —
    how many questions are left + ONE button, 🏗️ Continue the questions (it
    shows the head of the queue). No ids, no typed command."""
    from initiatives import question_queue, store  # noqa: PLC0415
    ui = _ui()
    ini = store.get(tenant_id, iid) or {"id": iid}
    n = question_queue.count_open(tenant_id, iid)
    try:
        line = guide.tracker_for(tenant_id, ini, lang)
    except Exception as e:
        log.debug("guide_questions_first_tracker_failed", error=str(e)[:120])
        line = ""
    body = "\n\n".join(x for x in (guide.header(_name(ini), line),
                                     question_queue.blocking_text(n, lang)) if x)
    here = ui.Origin(tenant_id, user["id"], channel or "web",
                     _channels.registry.session_key(channel or "web", user["id"], phone or user["id"]),
                     chat_id or "", lang or "en")
    p = ui.make(here, "guide", body, [Button("arch", "🏗️ Continue the questions", "primary")],
                {"iid": iid, "stage": "decisions"})
    log.info("guide_questions_first", tenant_id=tenant_id, initiative_id=iid, open=n,
             channel=here.channel)
    return await ui.present(here, p)


# ── pages (long reads) ───────────────────────────────────────────────────

def paginate(text: str, size: int = PAGE_CHARS) -> list:
    """Split at line breaks into pages ≤ size chars. PURE."""
    pages, cur = [], ""
    for line in (text or "").split("\n"):
        while len(line) > size:
            if cur:
                pages.append(cur)
                cur = ""
            pages.append(line[:size])
            line = line[size:]
        if len(cur) + len(line) + 1 > size and cur:
            pages.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    if cur.strip() or not pages:
        pages.append(cur)
    return pages


def _arch_details(tenant_id: str, ini: dict, did: int, lang: str) -> tuple:
    """🔎 of an architecture card (2026-10-27): the full context stored with
    the question (q.details_<lang>); an old-layout question shows its long
    text. Only a question of THIS project."""
    from initiatives import store  # noqa: PLC0415
    title = t("Decision details", "تفاصيل القرار", lang)
    dec = store.get_decision(tenant_id, int(did)) if did else None
    snap = (dec or {}).get("raci_snapshot") or {}
    if not dec or dec.get("initiative_id") not in (None, ini["id"]) \
            or (dec.get("subject_kind") != "architecture" and not snap.get("reuse")):
        return title, t("This decision isn't there any more.", "هالقرار ما عاد موجود.", lang)
    q = (dec.get("raci_snapshot") or {}).get("q") or {}
    ar = (lang or "").startswith("ar")
    text = (q.get("details_ar") if ar else q.get("details_en")) or \
        (q.get("ar") if ar else q.get("en")) or str(dec.get("title") or "")
    return title, text


def _doc_text(tenant_id: str, user: dict, ini: dict, doc: str, lang: str) -> tuple:
    """(title, full text) of a long read."""
    if doc.startswith("arch:"):
        return _arch_details(tenant_id, ini, int(doc[5:] or 0) if doc[5:].isdigit() else 0,
                             lang)
    if doc == "brief":   # 2026-10-31 Discovery: the whole Product Brief as a long read
        from initiatives import discovery as _disc  # noqa: PLC0415
        from initiatives import discovery_flow  # noqa: PLC0415
        st = _disc.state_of(ini)
        return (t("Product Brief", "ملخّص المنتج", lang),
                discovery_flow.render_full(st, lang) + "\n\n🔗 " + _disc.portal_link(ini["id"]))
    if doc == "focus":   # 2026-10-31: the files behind the key-items groups
        from initiatives import inventory_focus as ifc  # noqa: PLC0415
        from initiatives import review  # noqa: PLC0415
        focus = review.load_state(ini).get("focus") or {}
        return (t("The key parts — files", "أهم الأجزاء — الملفات", lang),
                ifc.details(focus, lang) or t("Nothing to show.", "ما في شي.", lang))
    from initiatives import corrections  # noqa: PLC0415
    from initiatives import inventory_report as rep  # noqa: PLC0415
    _run, report = corrections.overlaid_report(tenant_id, ini["id"])
    if not report:
        return t("Inventory", "الجرد", lang), t("No inventory yet.", "ما في جرد لسّا.", lang)
    if lang.startswith("ar") and report.get("capability_label_ar"):
        report["capability_label"] = report["capability_label_ar"]
    if doc.startswith("dec:"):
        topic = next((x for x in guide.open_conflict_topics(report)
                      if x.get("ckey") == doc[4:]), None)
        if not topic:
            return t("Decision", "قرار", lang), t("This decision was already taken.",
                                                   "هالقرار انحسم.", lang)
        view = guide.decision_view(topic, report, lang)
        return (t("Decision details", "تفاصيل القرار", lang),
                f"*{view.question}*\n\n" + guide.decision_details(
                    view, topic, report, technical=_technical(user), lang=lang))
    summary = guide.inventory_summary(report, lang)
    full = rep.render(report, technical=_technical(user), lang=lang)
    return t("Inventory", "الجرد", lang), summary + "\n\n" + full


def page_card(origin, user: dict, ini: dict, doc: str, page: int = 1, *,
              thread: str = "") -> dict:
    lang = origin.lang
    title, text = _doc_text(origin.tenant_id, user, ini, doc, lang)
    text = guide.scrub_ids(text, {ini["id"]: _name(ini)}, origin.tenant_id)
    pages = paginate(text)
    page = max(1, min(int(page or 1), len(pages)))
    head = f"📄 *{title}* — " + t(f"page {page} of {len(pages)}", f"صفحة {page} من {len(pages)}",
                                   lang)
    body = "\n\n".join((f"📁 *{_name(ini)}*", head, pages[page - 1]))
    btns = []
    if page > 1:
        btns.append(Button("prev", "◀️ Previous", "", row=1))
    if page < len(pages):
        btns.append(Button("more", "Next page ▶️", "", row=1))
    btns.append(Button("back", _NEXT_LABEL, "primary", row=2))
    data = {"iid": ini["id"], "doc": doc, "page": page, "pages": len(pages)}
    if thread:   # Slack: the pages stay in the card's thread
        data["thread"] = thread
    return _ui().make(origin, "page", body, btns, data)


# ── a Projects chat killed while its question was open (2026-10-26) ─────

def interrupted_card(origin, hit: dict, text: str) -> dict:
    ini = hit["initiative"]
    body = t(f"⏸ The project chat for “{_name(ini)}” was stopped before your reply. Is this "
             "message your answer for that project, or a new task?",
             f"⏸ محادثة مشروع «{_name(ini)}» توقّفت قبل ردّك. هالرسالة جوابك لهالمشروع، "
             "ولا مهمة جديدة؟", origin.lang)
    btns = [Button("ianswer", "↩️ It's my answer for the project", "primary"),
            Button("itask", "🛠 It's a task")]
    return _ui().make(origin, "guide", body, btns, {
        "iid": ini["id"], "stage": "interrupted", "text": (text or "")[:4000],
        "sid": str((hit.get("session") or {}).get("id") or "")})


async def _interrupted(here, o, user: dict, ini: dict, data: dict, key: str) -> str:
    ui = _ui()
    lang = here.lang
    msg = data.get("text") or ""
    if key == "itask":
        ui.run_task(o, msg)
        return t("🛠 OK — I'll treat it as a task.", "🛠 تمام — رح اعتبرها مهمة.", lang)
    import db  # noqa: PLC0415
    from initiatives import kickoff  # noqa: PLC0415
    sess = db.get_v2_session_by_id(data.get("sid") or "") or {}
    if not sess or sess.get("tenant_id") != here.tenant_id:
        return t("That project chat isn't there any more — type /project.",
                 "محادثة هالمشروع ما عادت موجودة — اكتب /project.", lang)
    sid = kickoff.reopen_killed(sess, ini, user["id"])
    if not sid:
        return t("⚠️ You have an active task; finish or cancel it first.",
                 "⚠️ عندك جلسة شغّالة — خلّصها أو ألغِها أول.", lang)
    log.info("guide_interrupted_resumed", tenant_id=here.tenant_id, initiative_id=ini["id"],
             channel=here.channel)
    ui.run_task(o, msg)    # the re-opened project chat is the active session → it owns it
    return t(f"↩️ Back in the project chat for “{_name(ini)}” — passing your answer on.",
             f"↩️ رجعنا لمحادثة مشروع «{_name(ini)}» — عم مرّر جوابك.", lang)


# ── name collision at creation ───────────────────────────────────────────

def clash_card(origin, slots: dict, old: dict) -> dict:
    lang = origin.lang
    ui = _ui()
    st = ui.status_label(old.get("status") or "", lang)
    when = guide.date_label(old, lang)
    body = t(f"📁 You already have a project called “{old.get('name')}” ({st}"
             f"{', started ' + when if when else ''}). What should I do?",
             f"📁 عندك مشروع اسمه «{old.get('name')}» ({st}"
             f"{'، بلّش ' + when if when else ''}). شو بتحب أعمل؟", lang)
    btns = []
    if (old.get("status") or "") not in guide.ENDED + ("done",):
        btns.append(Button("cont", "▶️ Continue that one", "primary"))
    btns += [Button("replace", "♻️ Replace it", "danger"),
             Button("rename", "✏️ Use a new name", "", True)]
    return ui.make(origin, "name_clash", body, btns, {"slots": slots, "old": old["id"]})


def clash_confirm_card(origin, slots: dict, old: dict) -> dict:
    lang = origin.lang
    ended = (old.get("status") or "") in guide.ENDED + ("done",)
    body = t(f"♻️ Replace “{old.get('name')}”? I'll "
             + ("archive it" if ended else "end it and archive it")
             + " — its decisions and history are kept — then start the new one.",
             f"♻️ نستبدل «{old.get('name')}»؟ "
             + ("رح أأرشفه" if ended else "رح أنهيه وأأرشفه")
             + " — قراراته وتاريخه بيضلّوا محفوظين — وبعدين ببلّش الجديد.", lang)
    if not ended:   # replacing a running project terminates it: its name, typed (2026-10-26)
        body += "\n" + t(f"To be sure, tap ✅ Yes, replace it and type the old project's name: "
                         f"{old.get('name')}",
                         f"للتأكيد، اضغط على زر الاستبدال واكتب اسم المشروع القديم: "
                         f"{old.get('name')}", lang)
    return _ui().make(origin, "clash_confirm", body,
                      [Button("yes", "✅ Yes, replace it", "danger", not ended),
                       Button("no", "↩️ No")],
                      {"slots": slots, "old": old["id"]})


async def check_clash(origin, user: dict, slots: dict) -> Optional[str]:
    """None = no collision (go on); else the clash card was shown."""
    if slots.get("clash_ok") or not (slots.get("name") or "").strip():
        return None
    try:
        hits = guide.similar_projects(origin.tenant_id, slots["name"])
    except Exception as e:
        log.warning("guide_clash_check_failed", error=str(e)[:200])
        return None
    if not hits:
        return None
    log.info("guide_name_clash", tenant_id=origin.tenant_id, n=len(hits), channel=origin.channel)
    return await _ui().present(origin, clash_card(origin, slots, hits[0]))


async def _replace(here, user: dict, data: dict) -> str:
    from initiatives import control, store  # noqa: PLC0415
    lang = here.lang
    old = store.get(here.tenant_id, data.get("old") or "")
    slots = dict(data.get("slots") or {}, clash_ok=True)
    if old and not old.get("archived_at"):
        if not control.may_control(here.tenant_id, old, user):
            return t("Only the old project's decision-maker or a workspace owner can replace it "
                     "— pick ✏️ Use a new name instead.",
                     "بس صاحب القرار بالمشروع القديم أو صاحب المساحة بيقدر يستبدله — اختار "
                     "✏️ اسم جديد بدالها.", lang)
        try:
            if (old.get("status") or "") not in guide.ENDED + ("done",):
                await control.cancel(tenant_id=here.tenant_id, initiative_id=old["id"],
                                     actor=user, reason="replaced by a new project",
                                     source="guide:replace", verb="terminate")
            await control.archive(tenant_id=here.tenant_id, initiative_id=old["id"], actor=user,
                                  reason="replaced by a new project", source="guide:replace")
        except store.StoreError as e:
            log.info("guide_replace_refused", error=str(e)[:160])
            return t("⚠️ I couldn't replace it (it is still running). Stop it first, or pick "
                     "✏️ Use a new name.",
                     "⚠️ ما قدرت استبدله (لسّا شغّال). وقّفه أول، أو اختار ✏️ اسم جديد.",
                     lang)
        log.info("guide_replaced", tenant_id=here.tenant_id, channel=here.channel)
    out = await _ui().proceed_new(here, user, slots)
    return "\n".join(x for x in (t(f"♻️ “{(old or {}).get('name')}” is ended and archived.",
                                   f"♻️ «{(old or {}).get('name')}» انتهى وانأرشف.", lang)
                                 if old else "", out) if x)


# ── clicks / typed text ──────────────────────────────────────────────────

async def do(here, o, user: dict, a: dict, key: str, data: dict) -> str:
    """One click on a guided card (chat/ui.py click → here). Never raises
    past ui.click (it logs and answers 'something went wrong'). A project's
    card answers in that project's thread (2026-10-31)."""
    tok = threads.enter(here.tenant_id, data.get("iid") or "", user=user) \
        if data.get("iid") else None
    try:
        return await _do_card(here, o, user, a, key, data)
    finally:
        threads.leave(tok)


async def _do_card(here, o, user: dict, a: dict, key: str, data: dict) -> str:
    from initiatives import store  # noqa: PLC0415
    kind = a.get("kind")
    ui = _ui()
    lang = here.lang
    if kind in ("name_clash", "clash_confirm"):
        slots = dict(data.get("slots") or {})
        if kind == "clash_confirm":
            if key == "yes":
                return await _replace(here, user, data)
            return t("↩️ OK — nothing changed.", "↩️ تمام — ما تغيّر شي.", lang)
        old = store.get(here.tenant_id, data.get("old") or "")
        if key == "cont" and old:
            from chat import resolver  # noqa: PLC0415
            resolver.remember(here.tenant_id, here.user_id, old["id"])
            if (old.get("status") or "") in ("draft", "kickoff"):
                return await ui.run_op(here, user, old, "continue")
            return await present_next(here, user, old)
        if key == "replace" and old:
            return await ui.present(here, clash_confirm_card(here, slots, old))
        return await ui.proceed_new(here, user, dict(slots, clash_ok=True))
    if kind == "guide" and not data.get("iid"):      # home / ended-projects cards
        acts = data.get("acts") or []
        if key.startswith("a") and key[1:].isdigit() and 1 <= int(key[1:]) <= len(acts):
            iid, step_key = acts[int(key[1:]) - 1]
            ini = store.get(here.tenant_id, iid)
            if not ini:
                return t("That project isn't there any more.", "هالمشروع ما عاد موجود.", lang)
            from chat import resolver  # noqa: PLC0415
            resolver.remember(here.tenant_id, here.user_id, iid)
            return await run_step(here, user, ini, step_key)
        if key == "list":
            return await ui.present(here, ui.projects_card(here))
        if key == "home":
            return await ui.present(here, home_card(here, user))
        if data.get("stage") == "ended_chat":
            msg = data.get("text") or ""
            if key == "newmsg":
                from chat import intents  # noqa: PLC0415
                v = intents.rules(msg)
                slots = v.slots if v.intent == "project_new" else intents.extract_new(msg, msg)
                return await ui.confirm_new(here, _new_slots(msg, slots), msg)
            if key == "restart":
                old = store.get(here.tenant_id, data.get("old") or "")
                if old:
                    return await restart_from(here, user, old)
            if key == "task":
                ui.run_task(o, msg)
                return t("🛠 OK — I'll treat it as a task.", "🛠 تمام — رح اعتبرها مهمة.", lang)
        if key == "ended":
            return await ui.present(here, ended_card(here))
        ids = data.get("ids") or []
        if key.startswith("p") and key[1:].isdigit() and 1 <= int(key[1:]) <= len(ids):
            p = store.get(here.tenant_id, ids[int(key[1:]) - 1])
            if not p:     # archived ones are not visible through store.get filters? try list
                p = next((x for x in store.list_archived(here.tenant_id, limit=50)
                          if x.get("id") == ids[int(key[1:]) - 1]), None)
            if p:
                return await present_next(here, user, p)
        return t("That project isn't there any more.", "هالمشروع ما عاد موجود.", lang)
    ini = store.get(here.tenant_id, data.get("iid") or "")
    if not ini:
        return t("That project isn't there any more.", "هالمشروع ما عاد موجود.", lang)
    from chat import resolver  # noqa: PLC0415
    resolver.remember(here.tenant_id, here.user_id, ini["id"])
    if kind == "inv_decision":
        if key == "details":
            return await ui.present(here, page_card(here, user, ini, "dec:" + (data.get("ckey")
                                                                             or "")))
        return await decide(here, user, a, data, key)
    if kind == "review_step":
        return await walk(here, user, data, key)
    if kind == "page":
        if key in ("prev", "more"):
            pg = int(data.get("page") or 1) + (1 if key == "more" else -1)
            th = str(data.get("thread") or "")   # add-ons that thread replies use it
            return await ui.present(here, page_card(here, user, ini, data.get("doc") or "", pg,
                                                    thread=th), thread_ts=th)
        if (data.get("doc") or "").startswith("dec:"):
            return await present_decisions(here, user, ini)
        return await present_next(here, user, ini)
    if kind == "guide" and data.get("stage") == "interrupted":
        return await _interrupted(here, o, user, ini, data, key)
    return await run_step(here, user, ini, key)


async def run_step(here, user: dict, ini: dict, key: str) -> str:
    """The guide card's one button."""
    ui = _ui()
    if key == "decide":
        return await present_decisions(here, user, ini)
    if key == "checks":
        return await start_checks(here, user, ini)
    if key == "finish":
        from initiatives import review  # noqa: PLC0415
        msg = review.finish_text(tenant_id=here.tenant_id, user=user, ini=ini, lang=here.lang)
        from initiatives import store  # noqa: PLC0415
        return await present_next(here, user, store.get(here.tenant_id, ini["id"]) or ini,
                                  lead=finished_lead(msg, here.lang))
    if key in ("sheet", "gate", "arch", "brief"):
        return await show_gate(here, user, ini, key)
    if key == "skip_discovery":   # 2026-10-31: ⏭️ تخطّى الاستكشاف (initiatives/discovery_flow.py)
        from initiatives import discovery_flow, store  # noqa: PLC0415
        try:
            msg = await discovery_flow.skip(here.tenant_id, ini, user, reason="button",
                                            lang=here.lang)
        except store.StoreError as e:
            log.info("guide_skip_discovery_refused", initiative_id=ini.get("id"), error=str(e)[:80])
            from commands.handlers.project import _refusal  # noqa: PLC0415
            return _refusal("not_accountable", here.lang)
        return await present_next(here, user, store.get(here.tenant_id, ini["id"]) or ini,
                                  lead=msg)
    if key == "repo":
        from initiatives import greenfield  # noqa: PLC0415
        return await greenfield.present_card(here, ini)
    if key == "summary":
        return await ui.present(here, page_card(here, user, ini, "inventory"))
    if key == "list":
        return await ui.present(here, ui.projects_card(here))
    if key == "resume":
        from commands.handlers import project as P  # noqa: PLC0415
        res = await P.cmd_project(ui._ctx(here), f"resume {ini['id']}")
        return res.text
    if key == "continue":
        return await ui.run_op(here, user, ini, "continue")
    if key == "next":
        return await present_next(here, user, ini)
    if key == "replan":   # 🔄 Try again — a plan draft came back empty (2026-10-27)
        from initiatives import gates, store  # noqa: PLC0415
        r = await asyncio.to_thread(gates.retry_plan, here.tenant_id, ini,
                                    user_id=user.get("id") or "")
        lead = t("⏳ On it — preparing the plan again. It comes here as soon as it's ready.",
                 "⏳ تمام — عم نحضّر الخطة من جديد. بتوصلك هون أول ما تجهز.", here.lang) \
            if r.get("queued") or r.get("reason") == "already_queued" else ""
        return await present_next(here, user, store.get(here.tenant_id, ini["id"]) or ini,
                                  lead=lead)
    if key == "restart":
        return await restart_from(here, user, ini)
    if key == "archive":
        from commands.handlers import project_control as PC  # noqa: PLC0415
        return await ui.present(here, PC.confirm_archive_card(here, ini))
    return await ui.run_op(here, user, ini, "status")


async def consume_text(here, user: dict, a: dict, key: str, text: str) -> Optional[str]:
    """The next message after ❓ Ask a question / ✏️ Use a new name. None =
    not ours."""
    data = (a.get("subject_json") or {}).get("ui") or {}
    tok = threads.enter(here.tenant_id, data.get("iid") or "", user=user) \
        if data.get("iid") else None
    try:
        return await _consume_text(here, user, a, key, text)
    finally:
        threads.leave(tok)


async def _consume_text(here, user: dict, a: dict, key: str, text: str) -> Optional[str]:
    kind = a.get("kind")
    data = (a.get("subject_json") or {}).get("ui") or {}
    if kind == "name_clash" and key == "rename":
        if not repo.claim(a["id"], user_id=user["id"], option=key, channel=here.channel):
            return t("This menu was already used — type /project for a fresh one.",
                     "هالقائمة انستعملت — اكتب /project لقائمة جديدة.", here.lang)
        await _close(here.tenant_id, a, "✏️ " + guide.clip(text, 40))
        slots = dict(data.get("slots") or {}, name=guide.clip(text, 120))
        slots.pop("clash_ok", None)
        return await _ui().proceed_new(here, user, slots)
    if kind == "inv_decision" and key == "ask":
        return await answer_question(here, user, data, text)
    if kind == "review_step" and key in ("change", "ask"):   # 2026-10-31 key-items card
        return await walk_text(here, user, a, key, text)
    if kind == "guide" and key == "rename" and data.get("iid"):
        return await _rename_text(here, user, a, data, text)
    return None


async def _rename_text(here, user: dict, a: dict, data: dict, text: str) -> str:
    """✏️ Rename → the next message is the new name (A-only, decision log)."""
    from initiatives import rename, store  # noqa: PLC0415
    lang = here.lang
    if not repo.claim(a["id"], user_id=user["id"], option="rename", channel=here.channel):
        return t("This menu was already used — type /project for a fresh one.",
                 "هالقائمة انستعملت — اكتب /project لقائمة جديدة.", lang)
    await _close(here.tenant_id, a, "✏️ " + guide.clip(text, 40))
    try:
        res = rename.rename(tenant_id=here.tenant_id, initiative_id=data["iid"], new_name=text,
                            user=user, source="card")
    except store.StoreError as e:
        log.info("guide_rename_refused", tenant_id=here.tenant_id, initiative_id=data["iid"],
                 error=str(e)[:80])
        return rename.refusal(str(e), lang)
    ini = store.get(here.tenant_id, data["iid"])
    if not ini:
        return rename.done_text(res, lang)
    return await present_next(here, user, ini, lead=rename.done_text(res, lang))


async def answer_question(here, user: dict, data: dict, text: str) -> str:
    """❓ Ask a question on a decision: Squad answers from what it saw (the
    question stays open, nothing is decided — clarify.py), then the SAME
    decision card again."""
    from initiatives import clarify, store  # noqa: PLC0415
    lang = here.lang
    ini = store.get(here.tenant_id, data.get("iid") or "")
    if not ini:
        return t("That project isn't there any more.", "هالمشروع ما عاد موجود.", lang)
    report = _report(here.tenant_id, ini["id"]) or {}
    topic = next((x for x in guide.open_conflict_topics(report)
                  if x.get("ckey") == data.get("ckey")), None)
    if not topic:
        return await present_decisions(here, user, ini)
    view = guide.decision_view(topic, report, lang)
    lines = [view.question, view.why, view.suggestion,
             guide.decision_details(view, topic, report, technical=True, lang="en")]
    evidence = "\n".join(lines)
    reason = await clarify.explain(evidence, open_question=view.question,
                                   suggestion=view.suggestion, reply=text, lang=lang)
    if not reason:
        reason = clarify.fallback_reason(suggestion=view.suggestion, reply=text,
                                         evidence_lines=lines[3].split("\n"), lang=lang)
    clarify.log_exchange(tenant_id=here.tenant_id, initiative_id=ini["id"], where="guide_card",
                         open_question=view.question, reply=text,
                         intent={"intent": "question", "source": "button"}, reasoning=reason,
                         user_id=user.get("id") or "")
    return await present_decisions(here, user, ini, prefix="💬 " + reason)


# ── outbound (no chat yet: a background event) ───────────────────────────

def push_origin(tenant_id: str, user: dict, lang: str):
    """Where a background card goes: the user's last-used channel + chat."""
    ui = _ui()
    ctx = {}
    try:
        ctx = repo.ctx_get(tenant_id, user["id"]) or {}
    except Exception as e:
        log.debug("guide_push_ctx_failed", error=str(e)[:120])
    ch = ctx.get("last_channel") or ""
    chat = ctx.get("last_chat") or ""
    phone = _channels.registry.session_key(ch, user["id"], user.get("phone") or chat)
    return ui.Origin(tenant_id, user["id"], ch, phone or "", chat, lang)


@threads.scoped(needs_owner=lambda b: threads.needs_owner_kind(b.get("kind") or ""))
async def push(tenant_id: str, user: dict, build, *, lang: str, fallback: str,
               kind: str, initiative_id: str = "") -> dict:
    """Deliver a guided card to a user who isn't in a chat with us right now.
    build(origin) → the card payload. A chat add-on posts it with buttons
    where we know their chat; otherwise the person chain (add-ons, then the
    web outbox). Never raises. {sent, channel, error}."""
    from initiatives import flag  # noqa: PLC0415
    out = {"sent": False, "channel": "", "error": ""}
    if not user or not user.get("id"):
        out["error"] = "no_recipient"
        return out
    if not flag.user_live(tenant_id, user["id"]):
        log.info("guide_push_suppressed", tenant_id=tenant_id, kind=kind,
                 initiative_id=initiative_id)
        out["error"] = "suppressed"
        return out
    ui = _ui()
    origin = push_origin(tenant_id, user, lang)
    try:
        p = build(origin)
    except Exception as e:
        log.warning("guide_push_build_failed", tenant_id=tenant_id, kind=kind, error=str(e)[:200])
        out["error"] = "build_failed"
        return out
    if _channels.registry.has_hook(origin.channel, "present_card") and origin.chat_id and not ui.is_shared_chat(origin):
        try:   # a chat add-on with buttons, in the chat we know
            if await ui.present(origin, p) == "":
                out.update(sent=True, channel=origin.channel)
                log.info("guide_push_sent", tenant_id=tenant_id, kind=kind, channel=origin.channel,
                         initiative_id=initiative_id)
                return out
        except Exception as e:
            log.warning("guide_push_card_post_failed", channel=origin.channel, error=str(e)[:200])
    try:
        d = await _deliver_chain(tenant_id, user, p, fallback, origin.channel)
        out.update(sent=True, channel=d.channel)
        log.info("guide_push_sent", tenant_id=tenant_id, kind=kind, channel=d.channel,
                 initiative_id=initiative_id)
    except Exception as e:
        out["error"] = str(e)[:300]
        repo.supersede(p["action_id"], "expired")
        log.warning("guide_push_failed", tenant_id=tenant_id, kind=kind, error=str(e)[:300])
    return out


async def _deliver_chain(tenant_id: str, user: dict, p: dict, fallback: str, prefer: str):
    from chat import actions  # noqa: PLC0415
    from initiatives import notify  # noqa: PLC0415
    ui = _ui()
    return await actions.send_card_to_person(tenant_id, user, notify._approver(user, tenant_id), ui._card_obj(p),
                                             p["action_id"], ui.plain_text(p, numbered=False) or fallback,
                                             prefer=prefer)


async def push_notice(tenant_id: str, user: dict, initiative_id: str, text: str, *, lang: str,
                      kind: str) -> dict:
    """A Projects notice (initiatives/notify.py) as a guide card: the message
    (tracker on top) + the ONE next action as a button."""
    from initiatives import store  # noqa: PLC0415
    ini = store.get(tenant_id, initiative_id)
    if not ini:
        return {"sent": False, "channel": "", "error": "no_project"}

    def build(origin):
        f = guide.facts(tenant_id, ini)
        step = guide.next_step(f, name=_name(ini), lang=lang, user_id=user.get("id") or "",
                               a_name=_a_name(tenant_id, f))
        return _ui().make(origin, "guide", text, [Button(step.key, step.label, "primary",
                                                         step.key == "new")],
                          {"iid": ini["id"], "stage": step.stage, "notice": kind})
    return await push(tenant_id, user, build, lang=lang, fallback=text, kind=kind,
                      initiative_id=initiative_id)


async def inventory_ready(tenant_id: str, initiative_id: str, result: dict, *,
                          trigger: str = "sweep") -> Optional[dict]:
    """The sweep finished → the A gets ONE message: tracker + what exists (by
    repo / area, counts) + the first decision as buttons (or the next step
    when there is nothing to decide). None = not handled (cards off) → the
    caller sends today's text."""
    from initiatives import store  # noqa: PLC0415
    if not cards.cards_enabled(tenant_id):
        return None
    ini = store.get(tenant_id, initiative_id)
    if not ini:
        return None
    cell = store.resolve_cell(tenant_id, "initiative", initiative_id, "charter_approval")
    a = store.get_user(cell.get("A") or "", tenant_id)
    if not a:
        return None
    lang = guide.lang_for(tenant_id, a, ini)
    report = _report(tenant_id, initiative_id) or {}
    summary = guide.inventory_summary(report, lang)
    topics = guide.open_conflict_topics(report) if report else []
    total = len(report.get("conflicts") or []) + len(report.get("resolved_conflicts") or [])

    def build(origin):
        f = guide.facts(tenant_id, ini)
        if topics:
            n = total - len(topics) + 1
            k = len(topics)
            more = t(f"{k} decision{'s' if k != 1 else ''} need{'s' if k == 1 else ''} you — "
                     + ("here it is 👇" if k == 1 else "here's the first 👇"),
                     f"في {guide.ar_count(k, 'decision')} {'بدّه' if k == 1 else 'بدهن'} ياك — "
                     + ("هيّو 👇" if k == 1 else "هاد أول واحد 👇"), lang)
            return decision_card(origin, ini, report, topics[0], n=n, total=total, f=f,
                                 lead=summary + "\n\n" + more)
        return next_card(origin, a, ini, lead=summary, f=f)

    fallback = guide.header(ini.get("name") or "", guide.tracker_for(tenant_id, ini, lang)) \
        + "\n\n" + summary
    res = await push(tenant_id, a, build, lang=lang, fallback=fallback, kind="inventory_ready",
                     initiative_id=initiative_id)
    if trigger != "sweep":   # e.g. the one-time re-present after the 2026-10-26 deploy
        log.info("guide_represented", tenant_id=tenant_id, initiative_id=initiative_id,
                 actor="system", trigger=trigger, sent=bool(res.get("sent")),
                 channel=res.get("channel"), decisions=len(topics), state_change=False)
    if res.get("error") in ("build_failed",):
        return None
    return res
