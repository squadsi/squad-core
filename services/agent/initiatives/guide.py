"""initiatives/guide.py — the GUIDED Projects flow: where a project is, and the
ONE thing that is needed next (owner 2026-10-26: "the UX like this is very bad").

Before: "Project 'X': I've taken stock of what already exists (266 relevant
parts, 2 things that need your decision). Read it: /project show ini_… inventory"
— and the owner had to ask what to do next. Now every project message carries

  * a STAGE TRACKER — "✓ Kickoff → ✓ Project sheet → ✓ Inventory →
    ▶ *Decisions (2)* → Questions → Plan → Build" (current stage bold);
  * the ONE next action as buttons (WhatsApp: numbered replies) — commands
    stay a fallback, internal ids are never shown (names only).

This module is the state + copy layer (no transport): stage facts, the
tracker line, the next step, the plain inventory summary, the inventory
decisions as cards (question, why it matters, options, Squad's suggestion),
id scrubbing and the name-collision check. chat/guide_cards.py turns it into
cards, clicks and deliveries.

Stages (the real order of the product):
  continuation  kickoff → sheet → inventory → decisions → questions → plan → build
  new build     kickoff → sheet → (repo) → plan → build
'questions' = the inventory review's checks (parts that look unused / Squad is
unsure about / should be confirmed) — review_state.build_topics.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

STAGES_CONTINUATION = ("kickoff", "sheet", "inventory", "decisions", "questions", "plan", "build")
STAGES_NEW = ("kickoff", "sheet", "repo", "plan", "build")
LABELS = {"kickoff": ("Kickoff", "البداية"), "sheet": ("Project sheet", "ورقة المشروع"),
          "inventory": ("Inventory", "الجرد"), "decisions": ("Decisions", "القرارات"),
          "questions": ("Questions", "الأسئلة"), "repo": ("Repo", "الريبو"),
          "plan": ("Plan", "الخطة"), "build": ("Build", "التنفيذ"),
          "discovery": ("Discovery", "الاستكشاف")}
REVIEW_STATUSES = ("inventory_review", "correction")
ENDED = ("cancelled", "archived")
NOT_ACTIVE = ENDED + ("done",)     # never the default project for "what's next"


def is_active(p: dict) -> bool:
    return (p.get("status") or "") not in NOT_ACTIVE and not p.get("archived_at")
# 2026-10-31: an id inside a portal link (…/projects/ini_…) is the link, never scrubbed
_ID_RX = re.compile(r"(?<!/projects/)\bini_[A-Za-z0-9]{6,40}\b")


def t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


# Arabic counted nouns read naturally only with the dual / plural forms.
AR_NOUNS = {"file": ("ملف", "ملفين", "ملفات"), "decision": ("قرار", "قرارين", "قرارات"),
            "version": ("نسخة", "نسختين", "نسخ"), "place": ("مكان", "مكانين", "أماكن"),
            "part": ("جزء", "جزأين", "أجزاء"), "question": ("سؤال", "سؤالين", "أسئلة")}


def ar_count(n: int, noun: str) -> str:
    """'ملف واحد' · 'ملفين' · '3 ملفات' · '11 ملف'. PURE."""
    one, two, few = AR_NOUNS[noun]
    if n == 1:
        return f"{one} واحد" if noun != "version" else "نسخة وحدة"
    if n == 2:
        return two
    if 3 <= n % 100 <= 10:
        return f"{n} {few}"
    return f"{n} {one}"


# ── facts (what the tracker and the next step are computed from) ─────────

@dataclass
class Facts:
    status: str = ""
    kind: str = ""
    archived: bool = False
    sheet_pending: Optional[dict] = None      # the proposed charter decision
    gate: Optional[dict] = None               # plan / check-in / goal-done / question
    conflicts_open: int = 0
    conflicts_total: int = 0
    questions: int = 0                        # review checks still to go through
    review_started: bool = False
    repo_waiting: bool = False
    paused_from: str = ""                     # status before a pause
    a_user: str = ""                          # who decides (charter_approval A)
    arch_open: int = 0                        # open architecture decisions (blocking)
    plan_failed: bool = False                 # the last plan draft came back empty
    discovery: str = ""                       # 2026-10-31: '' | open stage | approved | skipped
    brief_pending: bool = False               # the Product Brief card waits for the A
    disc_questions: int = 0                   # open Discovery cards (intent / decisions)
    extra: dict = field(default_factory=dict)


def _review_counts(tenant_id: str, iid: str) -> tuple:
    """(open conflicts, all conflicts, check steps still to go). A check step
    is one review topic (≤ 8 parts) — 174 unsure parts are a handful of
    steps, never "174 questions"."""
    from initiatives import corrections  # noqa: PLC0415
    from initiatives import review_state as rs  # noqa: PLC0415
    _run, report = corrections.overlaid_report(tenant_id, iid)
    if not report:
        return 0, 0, 0
    topics = rs.build_topics(report)
    sc = rs.section_counts(topics)
    total = len(report.get("conflicts") or []) + len(report.get("resolved_conflicts") or [])
    steps = sum(1 for x in topics if x.get("kind") in ("dead", "uncertain", "band"))
    return sc["conflict"], total, steps


def facts(tenant_id: str, ini: dict) -> Facts:
    """Read-only. Every part fails soft (a tracker is never worth an error)."""
    f = Facts(status=ini.get("status") or "", kind=ini.get("kind") or "",
              archived=bool(ini.get("archived_at")))
    iid = ini.get("id") or ""
    from initiatives import store  # noqa: PLC0415
    try:
        f.a_user = store.resolve_cell(tenant_id, "initiative", iid, "charter_approval").get(
            "A") or ""
    except Exception as e:
        log.debug("guide_a_failed", error=str(e)[:160])
    status = f.status
    if status == "paused":
        try:
            from initiatives import control  # noqa: PLC0415
            f.paused_from = control.last_pause(tenant_id, iid).get("status_before") or ""
        except Exception as e:
            log.debug("guide_pause_failed", error=str(e)[:160])
        status = f.paused_from or status
    if status in ("draft", "kickoff"):
        try:
            f.sheet_pending = store.pending_charter(tenant_id, iid)
        except Exception as e:
            log.debug("guide_sheet_failed", error=str(e)[:160])
    if status in REVIEW_STATUSES:
        try:
            f.conflicts_open, f.conflicts_total, f.questions = _review_counts(tenant_id, iid)
        except Exception as e:
            log.warning("guide_review_counts_failed", initiative_id=iid, error=str(e)[:200])
        cj = ini.get("charter_json") or {}
        f.review_started = isinstance(cj, dict) and (cj.get("review") or {}).get("stage") == "walk"
    if status in ("planning", "executing"):
        try:
            from initiatives import gates  # noqa: PLC0415
            f.gate = gates.pending_gate(tenant_id, iid)
            f.plan_failed = status == "planning" and bool(gates.plan_failed(ini))
        except Exception as e:
            log.debug("guide_gate_failed", error=str(e)[:160])
    if status in ("inventory", "planning") + REVIEW_STATUSES:
        # 2026-10-26 owner: a stage with an open BLOCKING decision is never ✓
        try:
            from initiatives import architecture  # noqa: PLC0415
            f.arch_open = len(architecture.open_questions(tenant_id, iid))
        except Exception as e:
            log.debug("guide_arch_failed", error=str(e)[:160])
    try:   # 2026-10-31: the Discovery stage (initiatives/discovery.py)
        from initiatives import discovery  # noqa: PLC0415
        dst = discovery.state_of(ini)
        if dst.get("required"):
            f.discovery = str(dst.get("stage") or "")
        if status == discovery.STATUS:
            from initiatives import discovery_flow  # noqa: PLC0415
            f.brief_pending = bool(discovery_flow.pending_brief(tenant_id, iid))
            f.disc_questions = len(discovery_flow._open_rows(tenant_id, iid, ""))
    except Exception as e:
        log.debug("guide_discovery_failed", error=str(e)[:160])
    if f.kind == "new":
        try:
            from initiatives import greenfield  # noqa: PLC0415
            f.repo_waiting = greenfield.waiting(ini)
        except Exception as e:
            log.debug("guide_greenfield_failed", error=str(e)[:160])
    return f


def stages_for(f: Facts) -> tuple:
    if f.kind != "new":
        st = STAGES_CONTINUATION
    else:
        st = STAGES_NEW if f.repo_waiting else tuple(s for s in STAGES_NEW if s != "repo")
        if f.arch_open:   # a new build's architecture decisions come before repo / plan
            st = st[:2] + ("decisions",) + st[2:]
    if f.discovery and f.discovery != "skipped":   # 2026-10-31: right after the sheet
        st = st[:2] + ("discovery",) + st[2:]
    return st


def current_stage(f: Facts) -> str:
    """PURE. The stage the project is in ('' = ended / done)."""
    st = f.paused_from if f.status == "paused" and f.paused_from else f.status
    if st in ("draft", "kickoff"):
        return "sheet" if f.sheet_pending else "kickoff"
    if st == "discovery":
        return "discovery"
    if f.arch_open and st in ("inventory", "planning") + REVIEW_STATUSES:
        return "decisions"   # architecture first — before checks, plan and build
    if st == "inventory":
        return "inventory"
    if st in REVIEW_STATUSES:
        return "decisions" if f.conflicts_open else "questions"
    if st == "planning":
        return "repo" if f.kind == "new" and f.repo_waiting else "plan"
    if st == "executing":
        return "build"
    return ""


def tracker(f: Facts, lang: str) -> str:
    """The stage of a project in ONE short line (2026-11-02, owner: the full
    '✓ Kickoff → ✓ Project sheet → ▶ *Build*' breadcrumb made the cards unreadable
    and its '*' leaked raw on plain channels): 'Stage: Build (8/8)' /
    «المرحلة: التنفيذ (8/8)». Never on a decision card (chat/card_layout.py). PURE."""
    ar = (lang or "en").startswith("ar")
    if f.status in ENDED:
        return "🛑 " + t("Ended", "منتهي", lang) + (" · 📦 " + t("archived", "مؤرشف", lang)
                                                   if f.archived else "")
    stages = list(stages_for(f))
    cur = current_stage(f)
    done_all = f.status == "done"
    if done_all:
        line = "🎉 " + t(f"Done ({len(stages)}/{len(stages)})",
                         f"خلص ({len(stages)}/{len(stages)})", lang)
    elif cur in stages:
        label = LABELS[cur][1 if ar else 0]
        if cur == "decisions" and (f.conflicts_open + f.arch_open):
            label += f" — {f.conflicts_open + f.arch_open} " + t("open", "مفتوحة", lang)
        elif cur == "questions" and f.questions:
            label += f" — {f.questions} " + t("left", "باقيين", lang)
        line = t("Stage: ", "المرحلة: ", lang) + f"{label} ({stages.index(cur) + 1}/{len(stages)})"
    else:
        line = tracker_full(f, lang)
    if f.status == "paused":
        line = "⏸️ " + t("Paused", "موقّف", lang) + " · " + line
    if f.archived:
        line += " · 📦 " + t("archived", "مؤرشف", lang)
    return line


def tracker_full(f: Facts, lang: str) -> str:
    """The old full breadcrumb (no Markdown) — only where no single stage is current."""
    ar = (lang or "en").startswith("ar")
    if f.status in ENDED:
        return "🛑 " + t("Ended", "منتهي", lang) + (" · 📦 " + t("archived", "مؤرشف", lang)
                                                   if f.archived else "")
    stages = list(stages_for(f))
    cur = current_stage(f)
    done_all = f.status == "done"
    ci = stages.index(cur) if cur in stages else (len(stages) if done_all else -1)
    parts = []
    running = _inventory_running(f)
    for i, s in enumerate(stages):
        label = LABELS[s][1 if ar else 0]
        if s == "decisions" and (f.conflicts_open + f.arch_open):
            label += f" ({f.conflicts_open + f.arch_open})"
        elif s == "questions" and i == ci and f.questions:
            label += f" ({f.questions})"
        if i < ci and s == "inventory" and running:
            parts.append("⏳ " + label)        # still running — never ✓
        elif i < ci:
            parts.append("✓ " + label)
        elif i == ci:
            parts.append(f"▶ {label}")
        else:
            parts.append(label)
    line = (" ← " if ar else " → ").join(parts)
    if f.status == "paused":
        line = "⏸️ " + t("Paused", "موقّف", lang) + " · " + line
    elif done_all:
        line = "🎉 " + line
    if f.archived:
        line += " · 📦 " + t("archived", "مؤرشف", lang)
    return line


def tracker_items(f: Facts, lang: str) -> list:
    """The tracker as data (portal): [{key, label, state: done|current|todo,
    count}]. PURE."""
    ar = (lang or "en").startswith("ar")
    stages = list(stages_for(f))
    cur = current_stage(f)
    ci = stages.index(cur) if cur in stages else (len(stages) if f.status == "done" else -1)
    out = []
    running = _inventory_running(f)
    for i, s in enumerate(stages):
        count = (f.conflicts_open + f.arch_open) if s == "decisions" else (
            f.questions if s == "questions" else 0)
        state = "done" if i < ci else ("current" if i == ci else "todo")
        if state == "done" and s == "inventory" and running:
            state = "current"
        out.append({"key": s, "label": LABELS[s][1 if ar else 0], "state": state,
                    "count": count or 0})
    return out


def _inventory_running(f: Facts) -> bool:
    st = f.paused_from if f.status == "paused" and f.paused_from else f.status
    return st == "inventory"


_PORTAL_TAB = {"decide": "overview", "sheet": "overview", "continue": "overview",
               "repo": "overview", "resume": "overview", "gate": "timeline",
               "status": "timeline", "checks": "inventory", "finish": "inventory", "list": "",
               "brief": "brief", "skip_discovery": "brief"}


def portal_view(tenant_id: str, ini: dict, user: dict, lang: str) -> dict:
    """The portal's guide panel: the tracker, the one next step (+ the tab it
    lives on) and — in the decisions stage, for the decision-maker — every
    open inventory decision with its options."""
    f = facts(tenant_id, ini)
    a_name = ""
    if f.a_user:
        try:
            from initiatives import store  # noqa: PLC0415
            a_name = (store.get_user(f.a_user, tenant_id) or {}).get("name") or ""
        except Exception as e:
            log.debug("guide_portal_a_failed", error=str(e)[:120])
    step = next_step(f, name=ini.get("name") or "", lang=lang, user_id=(user or {}).get("id")
                     or "", a_name=a_name)
    decisions = []
    if step.key == "decide":
        try:
            from initiatives import corrections  # noqa: PLC0415
            _run, report = corrections.overlaid_report(tenant_id, ini["id"])
            topics = open_conflict_topics(report) if report else []
            total = len((report or {}).get("conflicts") or []) + len(
                (report or {}).get("resolved_conflicts") or [])
            for i, tp in enumerate(topics):
                v = decision_view(tp, report, lang)
                decisions.append({"ckey": v.ckey, "n": total - len(topics) + 1 + i,
                                  "total": total, "question": v.question, "why": v.why,
                                  "suggestion": v.suggestion,
                                  "choices": [{"key": c.key, "label": _loc(c.label, lang),
                                               "recommended": c.recommended}
                                              for c in v.choices]})
        except Exception as e:
            log.warning("guide_portal_decisions_failed", initiative_id=ini.get("id"),
                        error=str(e)[:200])
    return {"tracker": tracker_items(f, lang), "tracker_text": tracker(f, lang),
            "next": {"stage": step.stage, "text": step.text, "action": step.key,
                     "label": _loc(step.label, lang), "needs_you": step.needs_you,
                     "tab": _PORTAL_TAB.get(step.key, "")},
            "decisions": decisions}


def _loc(label: str, lang: str) -> str:
    from chat.cards import localize_label  # noqa: PLC0415
    return localize_label(label, lang)


def decide_conflict(tenant_id: str, ini: dict, user: dict, ckey: str, key: str,
                    *, source: str) -> dict:
    """Record the decision-maker's answer to one inventory decision (portal /
    any non-chat caller). Raises store.StoreError (not_accountable /
    already_decided / bad_option)."""
    from initiatives import corrections, store  # noqa: PLC0415
    if not corrections.is_accountable(tenant_id, ini["id"], (user or {}).get("id") or ""):
        raise store.StoreError("not_accountable")
    _run, report = corrections.overlaid_report(tenant_id, ini["id"])
    topic = next((x for x in open_conflict_topics(report or {}) if x.get("ckey") == ckey), None)
    if topic is None:
        raise store.StoreError("already_decided")
    choice = next((c for c in decision_view(topic, report, "en").choices if c.key == key), None)
    if choice is None:
        raise store.StoreError("bad_option")
    ids = corrections.record(tenant_id=tenant_id, initiative_id=ini["id"],
                             corrections=[correction_for(topic, choice, note=f"chosen on {source}")],
                             actor_id=user["id"], source=f"guide:{source}", active=True,
                             report=report)
    log.info("guide_decision_taken", tenant_id=tenant_id, initiative_id=ini["id"], key=key,
             resolution=choice.resolution, recommended=choice.recommended, channel=source)
    return {"decision_ids": ids, "resolution": choice.resolution}


def tracker_for(tenant_id: str, ini: dict, lang: str) -> str:
    try:
        return tracker(facts(tenant_id, ini), lang)
    except Exception as e:
        log.warning("guide_tracker_failed", initiative_id=ini.get("id"), error=str(e)[:200])
        return ""


def header(name: str, line: str) -> str:
    """The card head: '📁 *Name*' + the tracker line."""
    return "\n".join(x for x in (f"📁 *{name}*" if name else "", line) if x)


# ── the ONE next step ────────────────────────────────────────────────────

@dataclass
class Step:
    stage: str
    text: str
    key: str            # the one action (chat/guide_cards.py runs it)
    label: str          # its button label
    needs_you: bool = True


def next_step(f: Facts, *, name: str, lang: str, user_id: str = "",
              a_name: str = "") -> Step:
    """PURE. What is needed now, in plain words + the one button."""
    you = not f.a_user or f.a_user == user_id
    who = a_name or t("the decision-maker", "صاحب القرار", lang)
    if f.status in ENDED:
        return Step("", t(f"“{name}” has ended. You can start again from it — same goal, repos "
                          "and kickoff answers — or archive it.",
                          f"مشروع «{name}» انتهى. فيك تبدأ من جديد منه — بنفس الهدف والريبوهات "
                          "وأجوبة نقاش البداية — أو تأرشفه.", lang),
                    "restart", "➕ Start again from this", False)
    if f.status == "done":
        return Step("", t(f"🎉 “{name}” is done — every goal is finished.",
                          f"🎉 مشروع «{name}» خلص — كل الأهداف خلصت.", lang),
                    "status", "📊 Project status", False)
    if f.status == "paused":
        return Step(current_stage(f), t("⏸️ This project is paused — nothing moves until it's "
                                        "resumed.",
                                        "⏸️ هالمشروع موقّف — ما في شي بيتحرّك لحتى يرجع يكمّل.",
                                        lang), "resume", "▶️ Resume", you)
    stage = current_stage(f)
    if stage == "kickoff":
        return Step(stage, t("We're still agreeing on what the project is — I have a few "
                             "questions for you.",
                             "لسّا عم نتفق شو هو المشروع — عندي كم سؤال إلك.", lang),
                    "continue", "💬 Continue", True)
    if stage == "sheet":
        if not you:
            return _waiting_for(stage, who, lang)
        return Step(stage, t("The project sheet is ready — read it, then approve it or tell me "
                             "what to change.",
                             "ورقة المشروع جاهزة — اقراها، وبعدين اعتمدها أو قلّي شو بدك تغيّر.",
                             lang), "sheet", "📄 Open the sheet", True)
    if stage == "discovery":   # 2026-10-31
        if f.brief_pending:
            if not you:
                return _waiting_for(stage, who, lang)
            return Step(stage, t("The Product Brief is ready — read it, then approve it or tell me "
                                 "what to change. Only then the architecture and the plan.",
                                 "ملخّص المنتج جاهز — اقراه، وبعدين اعتمده أو قلّي شو بدك تغيّر. "
                                 "بعدها بس المعمارية والخطة.", lang),
                        "brief", "📋 Open the brief", True)
        if f.disc_questions:
            if not you:
                return _waiting_for(stage, who, lang)
            return Step(stage, t("Discovery has a question for you — one tap or one line.",
                                 "الاستكشاف عنده سؤال إلك — كبسة أو سطر.", lang),
                        "arch", "🏗️ Continue the questions", True)
        return Step(stage, t("Discovery is running: competitors, what already exists, then the "
                             "Product Brief. Nothing needed from you now — or skip it.",
                             "الاستكشاف شغّال: المنافسين، الموجود أصلاً، وبعدين ملخّص المنتج. ما "
                             "في شي مطلوب منك هلّق — أو فيك تتخطّاه.", lang),
                    "skip_discovery", "⏭️ Skip discovery", False)
    if stage == "inventory":
        return Step(stage, t("I'm taking stock of the code that already exists. I'll message you "
                             "as soon as it's ready — nothing needed from you now.",
                             "عم جرد الكود الموجود. ببعتلك أول ما يخلص — ما في شي مطلوب منك "
                             "هلّق.", lang), "status", "📊 Project status", False)
    if stage == "decisions" and f.arch_open:
        if not you:
            return _waiting_for(stage, who, lang)
        n = f.arch_open
        return Step(stage, t(f"{n} architecture decision{'s' if n != 1 else ''} (language, "
                             "database, where the new code lives) need"
                             f"{'s' if n == 1 else ''} you first — before I check the existing "
                             "code or draft the plan. One tap each.",
                             f"في {ar_count(n, 'decision')} معماري (اللغة، قاعدة البيانات، وين "
                             "بيعيش الكود الجديد) لازم تحسمهم أول — قبل ما شيّك الكود الموجود أو "
                             "جهّز الخطة. كبسة وحدة لكل واحد.", lang),
                    "arch", "🏗️ Decide the architecture", True)
    if stage == "decisions":
        if not you:
            return _waiting_for(stage, who, lang)
        n = f.conflicts_open
        return Step(stage, t(f"{n} decision{'s' if n != 1 else ''} about the existing code "
                             f"need{'s' if n == 1 else ''} you — one tap each.",
                             f"في {ar_count(n, 'decision')} عن الكود الموجود "
                             f"{'بدّه' if n == 1 else 'بدهن'} ياك — كبسة وحدة لكل واحد.", lang),
                    "decide", "🗳 Decide", True)
    if stage == "questions":
        if not you:
            return _waiting_for(stage, who, lang)
        if f.questions:
            n = f.questions
            return Step(stage, t(f"{n} quick check{'s' if n != 1 else ''} about parts of the code "
                                 "I'm not sure about — tell me which are still used.",
                                 f"عندي {ar_count(n, 'question')} "
                                 f"{ {1: 'سريع', 2: 'سريعين'}.get(n, 'سريعة') } عن "
                                 "أجزاء من الكود مش متأكد منها — قلّي شو لسّا مستعمل.", lang),
                        "checks", "▶️ Start the checks", True)
        return Step(stage, t("Everything is checked. If the list looks right, I'll make the plan.",
                             "كل شي تشيّك. إذا القائمة مزبوطة، بعمل الخطة.", lang),
                    "finish", "✅ Looks right — make the plan", True)
    if stage == "repo":
        return Step(stage, t("The project needs its repo on GitHub — I'll walk you through "
                             "creating an empty one.",
                             "المشروع بدّه ريبو على GitHub — بمشّيك خطوة خطوة لتعمل واحد فاضي.",
                             lang), "repo", "📦 Repo steps", you)
    if stage in ("plan", "build"):
        g = f.gate or {}
        if g:
            if not you:
                return _waiting_for(stage, who, lang)
            what = {"plan_approval": t("The plan is ready for your OK.",
                                       "الخطة جاهزة لموافقتك.", lang),
                    "milestone_checkin": t("The next goal is ready to start — a quick check-in "
                                           "first.", "الهدف الجاي جاهز — بس خلّينا نتشاور "
                                           "شوي أول.", lang),
                    "milestone_done": t("A goal looks done — please confirm.",
                                        "في هدف شكله خلص — أكّدلي.", lang)}.get(
                g.get("decision_type") or "", t("A question is waiting for your answer.",
                                                "في سؤال ناطر جوابك.", lang))
            return Step(stage, what, "gate", "📋 Open it", True)
        if stage == "plan" and f.plan_failed:
            # 2026-10-27 owner: a failed draft is said plainly + ONE way forward
            return Step(stage, t("I couldn't prepare the plan — retrying now.",
                                 "ما قدرت حضّر الخطة، عم نعيد المحاولة.", lang),
                        "replan", "🔄 Try again", True)
        if stage == "plan":
            return Step(stage, t("I'm drafting the plan and will send it for your OK — nothing "
                                 "needed from you now.",
                                 "عم جهّز الخطة وببعتلك ياها لتوافق — ما في شي مطلوب منك هلّق.",
                                 lang), "status", "📊 Project status", False)
        return Step(stage, t("Squad is building. I'll tell you when something needs you.",
                             "Squad عم يبني. بخبّرك لما يحتاج شي منك.", lang),
                    "status", "📊 Project status", False)
    return Step(stage, t("Here's where the project stands.", "هاد وضع المشروع.", lang),
                "status", "📊 Project status", False)


def _waiting_for(stage: str, who: str, lang: str) -> Step:
    return Step(stage, t(f"Waiting for {who} to decide — nothing needed from you.",
                         f"ناطرين {who} يقرّر — ما في شي مطلوب منك.", lang),
                "status", "📊 Project status", False)


# ── plain inventory summary (grouped by repo / area, counts) ─────────────

# role → (English plural, Arabic, English singular)
AREA = {"integration": ("connections to outside services", "ربط مع خدمات برّا",
                        "connection to an outside service"),
        "webhook": ("incoming notifications", "إشعارات واردة", "incoming notification"),
        "checkout_ui": ("screens", "شاشات", "screen"),
        "admin_config": ("admin & settings", "إدارة وإعدادات", "admin & settings"),
        "data_model": ("data & tables", "بيانات وجداول", "data & tables"),
        "reporting": ("reports", "تقارير", "report"), "test": ("tests", "اختبارات", "test"),
        "migration": ("database changes", "تعديلات عالداتابيز", "database change"),
        "config": ("configuration", "إعدادات تشغيل", "configuration"),
        "docs": ("docs", "توثيق", "doc"), "other": ("other code", "كود تاني", "other code")}
RLM = "\u200f"   # keeps a Latin repo name from flipping an Arabic line (bidi)


def _area(role: str, n: int, ar: bool) -> str:
    if ar:
        return f"{n} {AREA[role][1]}"
    return f"{n} {AREA[role][2] if n == 1 else AREA[role][0]}"


def _relevant_files(report: dict) -> list:
    thr = float((report.get("summary") or {}).get("threshold") or 0.5)
    out = []
    for i in report.get("items") or []:
        if i.get("level") != "file" or i.get("excluded"):
            continue
        r = i.get("relevance")
        if i.get("confirmed") or (r is not None and float(r) >= thr):
            out.append(i)
    return out


def summary_groups(report: dict) -> list:
    """PURE. [{app, count, areas: [(role, n)], working, unused, unsure}] biggest first."""
    by: dict = {}
    for i in _relevant_files(report):
        app = i.get("repo_title") or i.get("repo_label") or i.get("repo") or "?"
        g = by.setdefault(app, {"app": app, "count": 0, "areas": {}, "working": 0, "unused": 0,
                                "unsure": 0})
        g["count"] += 1
        role = i.get("role") if i.get("role") in AREA else "other"
        g["areas"][role] = g["areas"].get(role, 0) + 1
        h = i.get("health") or "uncertain"
        g[{"working": "working", "partial": "working", "dead": "unused"}.get(h, "unsure")] += 1
    out = sorted(by.values(), key=lambda g: (-g["count"], g["app"]))
    for g in out:
        g["areas"] = sorted(g["areas"].items(), key=lambda kv: (kv[0] == "other", -kv[1], kv[0]))
    return out


def inventory_summary(report: dict, lang: str, *, max_apps: int = 6) -> str:
    """PURE. 'What already exists' in plain words: per repo, what kind of code
    and how much, how healthy — never paths, ids or confidence numbers."""
    ar = (lang or "en").startswith("ar")
    cap = (report.get("capability_label_ar") if ar else None) or report.get(
        "capability_label") or ""
    groups = summary_groups(report)
    total = sum(g["count"] for g in groups)
    if not groups:
        return t("📦 I looked through the code and found nothing that already does this — "
                 "we'll build it fresh.",
                 "📦 مرقت عالكود وما لقيت شي بيعمل هالشي — رح نبنيه من جديد.", lang)
    lines = [t(f"📦 Here's what already exists{' for ' + cap if cap else ''}:",
               f"📦 هاد الموجود حالياً{' عن ' + cap if cap else ''}:", lang)]
    for g in groups[:max_apps]:
        areas = ("، " if ar else ", ").join(_area(r, n, ar) for r, n in g["areas"][:4])
        lines.append(t(f"• {g['app']} — {g['count']} file{'s' if g['count'] != 1 else ''}: "
                       f"{areas}",
                       f"• {RLM}{g['app']}{RLM} — {ar_count(g['count'], 'file')}: {areas}",
                       lang))
    if len(groups) > max_apps:
        rest = sum(g["count"] for g in groups[max_apps:])
        lines.append(t(f"• +{len(groups) - max_apps} more repos ({rest} files)",
                       f"• +{len(groups) - max_apps} ريبو كمان ({ar_count(rest, 'file')})", lang))
    working = sum(g["working"] for g in groups)
    unused = sum(g["unused"] for g in groups)
    unsure = sum(g["unsure"] for g in groups)
    health = [t(f"{working} of {total} look in use", f"{working} من {total} شكلهم مستعملين",
                lang)]
    if unused:
        health.append(t(f"{unused} look unused", f"{unused} شكلهم مش مستعملين", lang))
    if unsure:
        health.append(t(f"{unsure} I'm not sure about", f"{unsure} مش متأكد منهم", lang))
    lines.append(("، " if ar else ", ").join(health) + ".")
    if unused or unsure:
        lines.append(t("We'll check those together — nothing gets deleted.",
                       "رح نشيّكهم سوا — ما في شي بينحذف.", lang))
    return "\n".join(lines)


# ── inventory decisions (conflicts) as cards ─────────────────────────────

_WHY = {
    "multiple_versions": (
        "Squad builds on the one in use and leaves the old one alone — picking wrong means "
        "changing code nobody runs.",
        "Squad بيبني عاللي مستعمل وبيترك القديم — إذا اخترنا غلط منكون عم نعدّل كود ما حدا "
        "بيشغّله."),
    "multiple_webhook_receivers": (
        "If both are live, the same payment could be handled twice.",
        "إذا الاثنين شغّالين، نفس الدفعة ممكن تنحسب مرتين."),
    "duplicate_implementation": (
        "Squad needs to know which one to change — otherwise every change is made twice.",
        "Squad لازم يعرف أيّا واحد يعدّل — وإلا كل تعديل بينعمل مرتين."),
    "cloned_code": (
        "Every change would have to be made in each copy.",
        "كل تعديل لازم ينعمل بكل نسخة."),
    "settings_two_backends": (
        "Changes must go to the right place, or they won't take effect.",
        "التعديلات لازم تروح عالمكان الصح، وإلا ما رح تمشي."),
}
_V_RX = re.compile(r"V(\d{1,2})(?=[A-Z_]|$)")


def place_name(place: str) -> str:
    """'repo/path/File.cs:402 (CreateFunnelV2Command)' → 'CreateFunnelV2Command';
    no symbol → the file name. PURE."""
    m = re.search(r"\(([^()]+)\)\s*$", place or "")
    if m:
        return m.group(1).strip()
    f = re.sub(r":\d+$", "", (place or "").strip())
    return f.rsplit("/", 1)[-1] or place or "?"


def place_app(place: str) -> str:
    return (place or "").split("/", 1)[0]


def _version(name: str) -> int:
    m = _V_RX.search(name or "")
    return int(m.group(1)) if m else 1


def clip(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", (s or "").strip())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


@dataclass
class Choice:
    key: str            # o1..o3 | keep
    label: str
    resolution: str     # primary | keep_all
    primary: int = 0    # 1-based place number
    recommended: bool = False


@dataclass
class DecisionView:
    ckey: str
    question: str
    why: str
    choices: list
    suggestion: str
    places: list        # [(n, name, app, place)]


def _labels(report: dict) -> dict:
    return {r.get("repo_name"): r.get("label") or r.get("repo_name")
            for r in report.get("repos") or []}


def _question(rule: str, places: list, apps: str, prov: str, lang: str) -> str:
    if rule == "multiple_versions":
        names = (f"{RLM}، " if (lang or "").startswith("ar") else ", ").join(
            n for _k, n, _a, _p in places[:4])
        return t(f"There are {len(places)} versions of the same code in {apps}: {names}. "
                 "Which one is in use today?",
                 f"في {ar_count(len(places), 'version')} من نفس الكود بـ{apps}: {names}. أيّا "
                 "وحدة المستعملة هلّق؟", lang)
    if rule == "multiple_webhook_receivers":
        return t(f"{len(places)} places receive {prov} notifications ({apps}). Are they for "
                 "different purposes, or is one of them old?",
                 f"في {ar_count(len(places), 'place')} بتستقبل إشعارات {prov} ({apps}). إلهن "
                 "أغراض مختلفة، ولا واحد منهن قديم؟", lang)
    if rule == "duplicate_implementation":
        return t(f"{prov} is built twice — in {apps}. Are both used, or is one the main one?",
                 f"{prov} مبني مرتين — بـ{apps}. الاثنين مستعملين، ولا في واحد هو الأساسي؟",
                 lang)
    if rule == "cloned_code":
        return t(f"The same code is copied in {apps}. Are both copies used, or is one the main "
                 "one?",
                 f"نفس الكود منسوخ بـ{apps}. النسختين مستعملين، ولا وحدة هي الأساسية؟", lang)
    if rule == "settings_two_backends":
        return t(f"Payment settings are managed in {apps}. Which one is the source of truth?",
                 f"إعدادات الدفع بتنظبط من {apps}. مين المرجع؟", lang)
    return t(f"Something in {apps} needs your call.", f"في شي بـ{apps} بدّه قرارك.", lang)


def decision_view(topic: dict, report: dict, lang: str) -> DecisionView:
    """PURE. One inventory conflict (review_state topic) → the card content."""
    ar = (lang or "en").startswith("ar")
    rule = topic.get("rule") or ""
    labels = _labels(report)
    places = [(p["n"], place_name(p.get("place") or ""), place_app(p.get("place") or ""),
               p.get("place") or "") for p in topic.get("places") or []]
    apps = ", ".join(labels.get(r, r) for r in topic.get("repos") or []) or "?"
    health = place_health(topic, report)
    from initiatives import inventory_report as rep  # noqa: PLC0415
    prov = rep.PROVIDER_NAMES.get(topic.get("provider") or "", topic.get("provider") or "")
    question = _question(rule, places, apps, prov, lang)
    why = _WHY.get(rule, ("Squad needs your call before it plans.",
                          "Squad بدّه قرارك قبل ما يخطّط."))[1 if ar else 0]
    multi_app = len({a for _n, _nm, a, _p in places}) > 1
    ranked = sorted(places, key=lambda p: (-_version(p[1]), p[0])) if rule == "multiple_versions" \
        else list(places)
    rec_n = _recommend(rule, ranked, health)
    current = rule == "multiple_versions"
    choices = []   # English here; cards.localize_label turns them Arabic for Arabic users
    for i, (n, nm, app, _pl) in enumerate(ranked[:3], start=1):
        short = clip(nm, 26) + (f" ({clip(labels.get(app, app), 14)})" if multi_app else "")
        lab = f"{short} is current" if current else f"{short} is the main one"
        choices.append(Choice(f"o{i}", "✅ " + lab, "primary", n, rec_n == n))
    two = len(places) == 2
    choices.append(Choice("keep", "🔀 Both are used" if two else "🔀 All are used",
                          "keep_all", 0, rec_n == 0))
    for c in choices:
        if c.recommended:
            c.label = "⭐ " + c.label
    suggestion = _suggestion_text(rec_n, places, health, lang)
    return DecisionView(topic.get("ckey") or "", question, why, choices, suggestion, places)


def place_health(topic: dict, report: dict) -> dict:
    """{place n: 'working'|'dead'|'partial'|'uncertain'|''} from the report items."""
    by_key = {i.get("key"): i for i in report.get("items") or []}
    out = {}
    for p in topic.get("places") or []:
        hs = [by_key[k].get("health") for k in p.get("keys") or [] if k in by_key]
        out[p["n"]] = hs[0] if hs else ""
    return out


def _recommend(rule: str, ranked: list, health: dict) -> int:
    """Place n Squad suggests as the current one; 0 = 'keep all'. PURE."""
    alive = [p[0] for p in ranked if health.get(p[0]) in ("working", "partial")]
    dead = [p[0] for p in ranked if health.get(p[0]) == "dead"]
    if len(alive) == 1 and dead:
        return alive[0]
    if rule == "multiple_versions" and ranked and _version(ranked[0][1]) > _version(
            ranked[-1][1]):
        return ranked[0][0]
    return 0


def _suggestion_text(rec_n: int, places: list, health: dict, lang: str) -> str:
    if rec_n:
        nm = next((p[1] for p in places if p[0] == rec_n), "")
        if health.get(rec_n) in ("working", "partial") and any(
                h == "dead" for n, h in health.items() if n != rec_n):
            return t(f"⭐ Squad suggests: {nm} — it's the one still in use; the other looks "
                     "unused.",
                     f"⭐ اقتراح Squad: {nm} — هي اللي لسّا مستعملة؛ التانية شكلها مش "
                     "مستعملة.", lang)
        return t(f"⭐ Squad suggests: {nm} — it's the newest version.",
                 f"⭐ اقتراح Squad: {nm} — هي أحدث نسخة.", lang)
    return t("⭐ Squad suggests: keep them as they are — nothing changes, and you can tell me "
             "more later.",
             "⭐ اقتراح Squad: نخلّيهم متل ما هنّي — ما بيتغيّر شي، وفيك تقلّي أكتر بعدين.", lang)


def decision_text(view: DecisionView, *, n: int, total: int, name: str, line: str,
                  lang: str) -> str:
    """The decision card body. PURE."""
    count = t(f"🗳 Decision {n} of {total}", f"🗳 القرار {n} من {total}", lang)
    why = t(f"Why it matters: {view.why}", f"ليش مهم: {view.why}", lang)
    return "\n\n".join(x for x in (header(name, line), f"{count}\n*{view.question}*", why,
                                   view.suggestion) if x)


def decision_details(view: DecisionView, topic: dict, report: dict, *, technical: bool,
                     lang: str) -> str:
    """'Show details' — where Squad saw it (plain: names + apps; technical:
    file:line) and how each place looks. PURE."""
    hw = {"working": t("in use", "مستعمل", lang), "partial": t("partly used", "مستعمل جزئياً",
                                                               lang),
          "dead": t("looks unused", "شكله مش مستعمل", lang), "": t("not sure", "مش متأكد", lang)}
    health = place_health(topic, report)
    labels = _labels(report)
    lines = [t("🔎 Where I saw it:", "🔎 وين شفته:", lang)]
    for n, nm, app, pl in view.places:
        where = pl if technical else f"{nm} — {labels.get(app, app)}"
        lines.append(f"{n}. {where} · {hw.get(health.get(n) or '', hw[''])}")
    lines += ["", t(f"Why I'm asking: {view.why}", f"ليش عم إسأل: {view.why}", lang)]
    return "\n".join(lines)


def correction_for(topic: dict, choice: Choice, note: str = "") -> dict:
    from initiatives import review_state as rs  # noqa: PLC0415
    if choice.resolution == "primary":
        return rs.conflict_correction(topic, "primary", primary=choice.primary, note=note)
    return rs.conflict_correction(topic, "keep_all", note=note)


def open_conflict_topics(report: dict) -> list:
    from initiatives import review_state as rs  # noqa: PLC0415
    return [x for x in rs.build_topics(report) if x.get("kind") == "conflict"]


# ── names: never ids; collisions ─────────────────────────────────────────

def scrub_ids(text: str, names: Optional[dict] = None, tenant_id: str = "",
              lang: str = "en") -> str:
    """Replace internal 'ini_…' ids with the project's name (ids are never
    shown to users). names = {id: name}; unknown ids are looked up in the
    tenant, else become 'this project' (Arabic text: 'هالمشروع')."""
    if not text or "ini_" not in text:
        return text or ""
    names = dict(names or {})

    def name_of(iid: str) -> str:
        if iid not in names and tenant_id:
            try:
                from initiatives import store  # noqa: PLC0415
                names[iid] = (store.get(tenant_id, iid) or {}).get("name") or ""
            except Exception as e:
                log.debug("guide_scrub_lookup_failed", error=str(e)[:120])
                names[iid] = ""
        return names.get(iid) or ""

    def repl(m) -> str:
        return name_of(m.group(0)) or t("this project", "هالمشروع", lang)
    return _ID_RX.sub(repl, text)


def same_name(a: str, b: str, ratio: float = 0.9) -> bool:
    """The same project name, give or take case, punctuation, Arabic letter
    forms, filler words ('the', 'in', 'ال…') or a small typo. 'Payments v2'
    vs 'Payments' is NOT the same (an extra word = a deliberate new name). PURE."""
    import difflib  # noqa: PLC0415

    from chat import resolver  # noqa: PLC0415
    ta, tb = resolver._tokens(a), resolver._tokens(b)
    if not ta or not tb:
        return bool(a and b and resolver._norm(a) == resolver._norm(b))
    if ta == tb:
        return True
    if len(ta) != len(tb):
        return False
    return difflib.SequenceMatcher(None, " ".join(ta), " ".join(tb)).ratio() >= ratio


def similar_projects(tenant_id: str, name: str, *, projects: Optional[list] = None) -> list:
    """Projects in the tenant (not archived) with the same or a very similar
    name, in list order (newest first)."""
    if projects is None:
        from initiatives import store  # noqa: PLC0415
        projects = store.list_for_tenant(tenant_id, limit=50)
    want = (name or "").strip()
    if not want:
        return []
    # ended (terminated / archived) projects never block a name — they can be
    # started again from their own card (➕ Start again from this)
    return [p for p in projects or [] if (p.get("status") or "") not in ENDED
            and not p.get("archived_at") and same_name(want, p.get("name") or "")]


# ── start again from an ended project ────────────────────────────────────

_SEED_KEYS = ("slots", "resolved", "decisions", "assumptions", "risks", "unsure", "facts",
              "summary", "raw_slots", "context_repos", "stacks", "alternatives", "challenges")


def restart_slots(tenant_id: str, old: dict) -> dict:
    """The new project's slots: the old name, goal (latest sheet), target repos
    and kind. Read-only."""
    from initiatives import store  # noqa: PLC0415
    cj = old.get("charter_json") or {}
    versions = (cj.get("versions") or []) if isinstance(cj, dict) else []
    goal = ((versions[-1] if versions else {}) or {}).get("goal") or old.get("goal") or ""
    try:
        repos = [r["project_id"] for r in store.initiative_repos(tenant_id, old["id"])]
    except Exception as e:
        log.warning("guide_restart_repos_failed", error=str(e)[:160])
        repos = []
    return {"name": old.get("name") or "", "goal": goal, "repos": repos, "repo_ids": None,
            "kind": old.get("kind") or ("continuation" if repos else "new"),
            "restart_from": old["id"], "clash_ok": True}


def restart_seed(old: dict, *, kind: str, lang: str, has_repos: bool) -> dict:
    """The new kickoff state, prefilled with the old kickoff's answers (the
    chat transcript itself is not copied). PURE."""
    from initiatives import kickoff_state as ks  # noqa: PLC0415
    cj = old.get("charter_json") or {}
    prev = (cj.get("kickoff") or {}) if isinstance(cj, dict) else {}
    st = ks.new_state(kind=kind, lang=lang, idea="")
    for k in _SEED_KEYS:
        if prev.get(k):
            st[k] = prev[k]
    st["stage"] = "discuss" if has_repos or kind == "new" else "repos"
    st["restarted_from"] = old.get("id")
    return st


def link_restart(tenant_id: str, new: dict, old: dict, user: dict, *, seeded: list) -> None:
    """Both projects' decision logs say where the new one came from. Never raises."""
    from initiatives import store  # noqa: PLC0415
    try:
        with store._db().get_cursor() as cur:
            store.insert_decision(
                cur, tenant_id=tenant_id, initiative_id=new["id"],
                decision_type="project_restart",
                title=f"Started again from '{old.get('name')}'",
                body={"from": old["id"], "copied": seeded}, source="guide:restart",
                status="active", decided_by=user.get("id"), outcome="started again")
            store.insert_decision(
                cur, tenant_id=tenant_id, initiative_id=old["id"],
                decision_type="project_restart",
                title=f"Started again as a new project: '{new.get('name')}'",
                body={"to": new["id"]}, source="guide:restart", status="active",
                decided_by=user.get("id"), outcome="started again")
        log.info("guide_project_restarted", tenant_id=tenant_id, initiative_id=new["id"],
                 restarted_from=old["id"], copied=len(seeded))
    except Exception as e:
        log.warning("guide_restart_link_failed", tenant_id=tenant_id, error=str(e)[:200])


_AR_MONTHS = ("كانون الثاني", "شباط", "آذار", "نيسان", "أيار", "حزيران", "تموز", "آب", "أيلول",
              "تشرين الأول", "تشرين الثاني", "كانون الأول")


def date_label(p: dict, lang: str) -> str:
    v = p.get("created_at")
    try:
        d = v if hasattr(v, "strftime") else None
        if d is None and v:
            from datetime import datetime  # noqa: PLC0415
            d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        if d is None:
            return ""
        return (f"{d.day} {_AR_MONTHS[d.month - 1]}" if (lang or "").startswith("ar")
                else f"{d.day} {d.strftime('%b')}")
    except Exception as e:
        log.debug("guide_date_label_failed", error=str(e)[:120])
        return ""


# ── language: preferred → project → last-used (initiatives/lang.py) ───────

def lang_for(tenant_id: str, user: Optional[dict], ini: Optional[dict] = None,
             fallback: str = "") -> str:
    """The ONE Projects language rule (initiatives/lang.resolve): users.lang
    when explicitly non-default; else the project's language; else the
    language the user last wrote in; else fallback / 'en'."""
    from initiatives import lang as ilang  # noqa: PLC0415
    return ilang.resolve(tenant_id, user, ini, hint=fallback)
