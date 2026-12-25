"""chat/cards.py — the channel-neutral decision card (CHAT-UX-PLAN.md §2.4).

One Card per gate message: a localized body AND localized button labels (both
in the user's language — owner decision 2026-10-26 21:31 UTC, superseding the
2026-10-25 "labels always English"; one EN→AR table, AR_LABELS below) + an
optional typed-command footer for technical roles (typed commands stay English
and keep working). Renderers turn it into Slack Block Kit
(render_slack) or plain text (render_text); WhatsApp / Telegram renderers land
in P2 / P4.

Gate kinds and their buttons (English source labels; Arabic users get the
AR_LABELS form — tests/test_ar_button_labels.py fails on any label without one;
what each button does: chat/actions.py):

  charter         ✅ Approve · ✏️ Change
  plan            ✅ Approve · ✏️ Change
  checkin         ✅ Go · ✏️ Change
  milestone_done  ✅ Done · ✏️ Something missing (+ 🗑️ Delete them (cleanup step) ·
                  📌 Not dead, keep it — when the card lists dead files, 2026-11-02)
  spec_no_pr      ⏭️ Skip · ✏️ Change           (open question on a spec without a PR)
  spec_retry      🔁 Try again · ⏭️ Skip · ✏️ Change (infra retries used up — 2026-10-29)
  spec_fix        🔧 Fix it · ✅ Accept as is · ✏️ Change (the PR broke a binding decision,
                  or the step's bounds — phase 5)
  spec_hold       🔁 Retry the step · ✏️ Re-plan · ⏭️ Skip these too (a skipped / failed
                  step's dependants are held — phase 5, 2026-10-29)
  stale_decision  ✅ Keep · 🗑️ Retire · ✏️ Change
  question        ✏️ Answer                       ("I won't guess" open questions)
  arch            ✅ OK · ✏️ Change it · ❓ Question (architecture decisions — owner
                  2026-10-26: never "Reply 'ok'"; ✅ = Squad's recommendation stands)
  consult         📝 Add a note                   (C, before the A decides)

Escalated decisions get the same card as the original (the kind comes from
the decision itself).

(feature_flags tenant > global, then env): on | off.
Unset → cards only where Projects is fully ON for the tenant (the internal
tenant); shadow tenants (customers) keep today's text messages unless the
flag is set explicitly — zero behaviour change there.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, replace
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

PENDING_TTL_MIN = 30


@dataclass
class Button:
    key: str
    label: str
    style: str = ""          # primary | danger | ""
    needs_text: bool = False  # Change / Answer / Note → the next message is the text
    row: int = 0              # 2026-10-26 guided cards: same row = same keyboard line (0 = auto)


@dataclass
class Card:
    kind: str
    text: str
    actions: list = field(default_factory=list)
    footer: str = ""
    lang: str = "en"

    def options(self) -> list:
        return [asdict(b) for b in self.actions]


_APPROVE = Button("approve", "✅ Approve", "primary")
_CHANGE = Button("change", "✏️ Change", "", True)

BUTTONS: dict = {
    "charter": [_APPROVE, _CHANGE],
    # 2026-10-27 owner: the plan card = ✅ اعتمد / ✏️ عدّل / ❓ سؤال (a question
    # is answered and the SAME plan is asked again — never recorded as a change)
    "plan": [_APPROVE, Button("change", "✏️ Edit", "", True),
             Button("ask", "❓ Question", "", True)],
    "checkin": [Button("approve", "✅ Go", "primary"), _CHANGE],
    "milestone_done": [Button("approve", "✅ Done", "primary"),
                       Button("change", "✏️ Something missing", "", True)],
    "spec_no_pr": [Button("skip", "⏭️ Skip", "primary"), _CHANGE],
    # 2026-10-29: a step stopped by a TRANSIENT infra failure whose automatic
    # retries are used up (initiatives/transient.py) — retry first, never
    # "skip" as the obvious button (skipping drops real work)
    "spec_retry": [Button("retry", "🔁 Try again", "primary"), Button("skip", "⏭️ Skip"),
                   _CHANGE],
    # 2026-10-29: a finished step whose PR breaks a binding decision (initiatives/
    # constraints.py) — NOT done; fix first, an exception only on purpose
    "spec_fix": [Button("retry", "🔧 Fix it", "primary"), Button("accept", "✅ Accept as is"),
                 _CHANGE],
    # 2026-11-02: Squad re-ran its own bounds check on a spec_fix card and the step
    # passes now — the card says so and keeps ONE button (an owner question is
    # closed only by the owner: alembic 105 sq_decision_guard)
    "spec_cleared": [Button("accept", "✅ OK, continue", "primary")],
    # 2026-10-29 phase 5: a skipped / failed step that other steps need — they are held
    # (initiatives/step_bounds.py); nobody builds it implicitly
    # 2026-11-02 B2 (initiatives/env_run.py): the step must run on staging / production data —
    # Squad can't; the team runs it and confirms with the results (needs_owner_run)
    "spec_run": [Button("ran", "✅ Ran it — results OK", "primary", True),
                 Button("nomerge", "⏭️ Mark done without merging"),
                 Button("skip", "⏭️ Skip it"), _CHANGE],
    "spec_hold": [Button("retry", "🔁 Retry the step", "primary"),
                  Button("change", "✏️ Re-plan", "", True), Button("skip", "⏭️ Skip these too")],
    "stale_decision": [Button("keep", "✅ Keep", "primary"), Button("retire", "🗑️ Retire", "danger"),
                       _CHANGE],
    "question": [Button("answer", "✏️ Answer", "primary", True)],
    # 2026-11-03 (owner, card #442): a plain-language question with concrete options —
    # one button per option (built from the card's «اختياراتك» block by build()) + ✏️ free
    # text (initiatives/plain_question.py)
    "qchoice": [Button("answer", "✏️ Other answer", "", True)],
    # 2026-11-03 (owner, card #442): «غيّرت الخطة حسب جوابك» — the plan diff after an answer
    # that contradicted a plan assumption (initiatives/replan_answer.py)
    "replan": [Button("approve", "✅ OK", "primary"), Button("change", "✏️ Edit the plan", "", True)],
    "consult": [Button("note", "📝 Add a note", "", True)],
    # 2026-10-26 owner: an architecture decision is answered with buttons
    # (✅ موافق / ✏️ غيّر / ❓ سؤال), never "Reply 'ok'"
    # 2026-10-27 owner: + 🔎 التفاصيل (the full context lives there — the card is short;
    # no legend line explaining the buttons)
    "arch": [Button("keep", "✅ OK", "primary"), Button("change", "✏️ Change it", "", True),
             Button("ask", "❓ Question", "", True), Button("details", "🔎 Show details")],
    # 2026-10-27 owner (Acme Funnels): the plan / a step would create what
    # already exists in another repo → ♻️ نستعمل الموجود / ➕ نوسّعه / 🆕 نبني من جديد
    "reuse": [Button("reuse", "♻️ Use what exists", "primary"), Button("extend", "➕ Extend it"),
              Button("new", "🆕 Build new"), Button("ask", "❓ Question", "", True),
              Button("details", "🔎 Show details")],
    # 2026-10-31 Discovery (initiatives/discovery.py): the Product Brief card —
    # ✅ اعتمد / ✏️ عدّل / ❓ سؤال (+ the full brief in the portal)
    "brief": [_APPROVE, Button("change", "✏️ Edit", "", True), Button("ask", "❓ Question", "", True),
              Button("details", "🔎 Show details")],
    # a key product decision of the brief: one button per option (the card numbers them)
    "brief_choice": [Button("o1", "1️⃣ Option 1", "primary"), Button("o2", "2️⃣ Option 2"),
                     Button("o3", "3️⃣ Option 3"),
                     Button("change", "✏️ Other", "", True), Button("ask", "❓ Question", "", True)],
    # the end-of-phase demo: the next phase starts only on the owner's word
    "phase_next": [Button("approve", "▶️ Start the next phase", "primary"),
                   Button("change", "✏️ Change the brief first", "", True)],
}
# 2026-10-27: a decided architecture card keeps ONE button — reopen it
# (initiatives/decision_change.py; chat/ui kind 'decision_change')
CHANGE_DECISION_BUTTON = Button("reopen", "🔁 Change decision")
# 🔎 on an architecture question without a recommendation (kind 'question')
DETAILS_BUTTON = Button("details", "🔎 Show details")
# 2026-11-02 (owner, Alex — decision 417): the goal card LISTS the dead files
# (step_bounds.dead_list_lines, marked DEAD_MARK) and offers to delete them in a
# cleanup step or to keep them («مش ميت» excludes them from this project's hygiene)
DEAD_BUTTONS = [Button("dead_rm", "🗑️ Delete them (cleanup step)", "danger"),
                Button("dead_keep", "📌 Not dead, keep it")]
# While a card waits for the clicker's text (✏️ Answer / Change / Question)
# its buttons are replaced by this one (2026-10-26: a pressed button must
# visibly change the card — the old card kept its buttons + a small grey line)
CANCEL_BUTTON = Button("cancel", "↩️ Cancel")
GATE_KINDS = tuple(BUTTONS)
REDRAFT_LABEL = "🔄 Redraft sheet"
# Kinds decided by the RACI A (consult is a C note — no decision).
A_KINDS = tuple(k for k in GATE_KINDS if k != "consult")


def cards_enabled(tenant_id: str) -> bool:
    """chat-cards explicit on/off wins; else on only where Projects is ON."""
    if not tenant_id:
        return False
    raw = ""
    try:
        raw = ""
    except Exception as e:  # flag store down → env
        log.debug("chat_cards_flag_read_failed", error=repr(e))
    raw = (raw or "" or "").strip().lower()
    if raw in ("on", "true", "1", "yes"):
        return True
    if raw in ("off", "false", "0", "no"):
        return False
    try:
        from initiatives import flag  # noqa: PLC0415
        return flag.is_on(tenant_id)
    except Exception as e:
        log.debug("chat_cards_projects_flag_failed", error=repr(e))
        return False
NUMBERED_TTL_H = 24
PICK_TTL_MIN = 30


def wa_buttons_enabled(tenant_id: str) -> bool:
    """chat-buttons-wa (feature_flags tenant > global, then env): on | off.
    Default OFF — WhatsApp numbered/interactive cards, typed replies
    ('1', 'approve', …) and WhatsApp follow-ups only where explicitly turned
    on (the internal tenant). Always needs cards too."""
    if not tenant_id:
        return False
    raw = ""
    try:
        raw = ""
    except Exception as e:  # flag store down → env
        log.debug("chat_wa_flag_read_failed", error=repr(e))
    raw = (raw or "on" or "").strip().lower()
    if raw not in ("on", "true", "1", "yes"):
        return False
    return cards_enabled(tenant_id)


def decision_kind(dec: dict, role: str = "A") -> str:
    """Gate kind of a decision_log row (+ who is asked). '' = not a card."""
    if (role or "A") == "C":
        return "consult"
    src = str(dec.get("source") or "")
    if src.startswith("question:"):
        sk = dec.get("subject_kind") or ""
        snap0 = dec.get("raci_snapshot") or {}
        if isinstance(snap0, dict) and snap0.get("replan_diff"):
            return "replan"     # 2026-11-03: the plan diff after a contradicting answer
        if isinstance(snap0, dict) and ((snap0.get("plain_q") or {}).get("buttons")):
            return "qchoice"    # 2026-11-03: plain question with option buttons
        if isinstance(snap0, dict) and (snap0.get("reuse") or (snap0.get("arch") or {}).get(
                "reuse")):
            return "reuse"      # ♻️ / ➕ / 🆕 (plan overlap or a held step)
        if sk == "epic_spec":
            if isinstance(snap0, dict) and snap0.get("infra_retry"):
                return "spec_retry"
            if isinstance(snap0, dict) and snap0.get("owner_run"):
                return "spec_run"
            if isinstance(snap0, dict) and isinstance(snap0.get("bounds_hold"), dict) and \
                    ((snap0["bounds_hold"].get("recheck") or {}).get("ok")):
                return "spec_cleared"
            if isinstance(snap0, dict) and (snap0.get("constraint_hold")
                                            or snap0.get("bounds_hold")):
                return "spec_fix"
            if isinstance(snap0, dict) and snap0.get("dependants_hold"):
                return "spec_hold"
            return "spec_no_pr"
        if sk == "decision_stale":
            return "stale_decision"
        if sk == "discovery":   # 2026-10-31: a key product decision of the brief / an intent slot
            return "brief_choice" if str(dec.get("subject_key") or "").startswith("dec:") \
                else "question"
        if sk == "architecture":
            # buttons only when Squad has a recommendation (✅ = it stands);
            # without one: ✏️ Answer (Squad won't guess)
            snap = dec.get("raci_snapshot") or {}
            snap = snap if isinstance(snap, dict) else {}
            return "arch" if (snap.get("arch") or {}).get("recommended") else "question"
        return "question"
    if dec.get("subject_kind") == "discovery" and src.startswith("discovery:"):
        return "phase_next" if src == "discovery:phase" else "brief"
    return {"charter_approval": "charter", "plan_approval": "plan",
            "milestone_checkin": "checkin",
            "milestone_done": "milestone_done"}.get(dec.get("decision_type") or "", "")


def typed_hint(kind: str, iid: str, did: int) -> str:
    """The typed-command equivalent (technical roles; English commands)."""
    if kind in ("charter", "plan", "milestone_done", "brief", "phase_next"):
        return f"Or type: /project approve {iid} · /project change {iid} <what to change>"
    if kind == "brief_choice":
        return f"Or type: /project answer {iid} {did} <1 | 2 | 3 | your answer>"
    if kind == "checkin":
        return f"Or type: /project go {iid} · /project change {iid} <what changed>"
    if kind in ("spec_no_pr", "spec_retry", "spec_fix", "spec_cleared", "spec_hold", "spec_run",
                "stale_decision", "question", "arch", "reuse", "qchoice", "replan"):
        return f"Or type: /project answer {iid} {did} <your answer>"
    if kind == "consult":
        return f"Or type: /project comment {iid} <your note>"
    return ""


# 2026-10-26 (owner, supersedes the 2026-10-25 "labels always English"): every
# button label follows the user's language. One table, applied wherever a card
# is made (cards.build, chat/ui.make) — keys never change, only the labels.
AR_LABELS = {
    "✅ Approve": "✅ اعتمد", "✏️ Change": "✏️ تعديل", "✅ Go": "✅ يلا", "✅ Done": "✅ خلص",
    "✏️ Something missing": "✏️ في شي ناقص", "⏭️ Skip": "⏭️ تخطّى", "✅ Keep": "✅ خلّيه",
    "🗑️ Retire": "🗑️ ألغيه", "✏️ Answer": "✏️ جاوب", "📝 Add a note": "📝 ضيف ملاحظة",
    "🔄 Redraft sheet": "🔄 أعد كتابة الورقة",
    "✅ Ran it — results OK": "✅ شغّلتها والنتايج تمام", "⏭️ Skip it": "⏭️ تخطّاها",
    "🧪 I tested it myself and it works": "🧪 جرّبته بنفسي وزابط",
    "⏭️ Mark done without merging": "⏭️ اعتبرها خلصت بلا merge",
    # guided flow
    "💬 Continue": "💬 كمّل", "📄 Open the sheet": "📄 افتح ورقة المشروع",
    "📊 Project status": "📊 وضع المشروع", "🗳 Decide": "🗳 قرّر",
    "▶️ Start the checks": "▶️ بلّش التشييك", "✅ Looks right — make the plan":
    "✅ مزبوط — اعمل الخطة", "📦 Repo steps": "📦 خطوات الريبو", "📋 Open it": "📋 افتحه",
    "▶️ Resume": "▶️ كمّل المشروع", "🆕 New project": "🆕 مشروع جديد",
    "📂 All projects": "📂 كل المشاريع", "📂 My projects": "📂 مشاريعي",
    "❓ Ask a question": "❓ اسأل سؤال", "🔎 Show details": "🔎 التفاصيل",
    "✅ Yes, save it": "✅ إي، احفظه", "❌ No": "❌ لا",
    "✅ Finish — make the plan": "✅ خلصنا — اعمل الخطة", "⏭️ Next": "⏭️ التالي",
    "✅ Finish review": "✅ خلّص المراجعة", "◀️ Previous": "◀️ السابق",
    "✅ Accept Squad's recommendations for all": "✅ اعتمد توصيات Squad للكل",
    "✏️ Change one": "✏️ غيّر واحد",
    "Next page ▶️": "الصفحة الجاية ▶️", "⬅️ Back to next step": "↩️ رجوع للخطوة الجاية",
    "▶️ Continue that one": "▶️ كمّل بهداك", "♻️ Replace it": "♻️ استبدله",
    "✏️ Use a new name": "✏️ اسم جديد", "✏️ Rename": "✏️ غيّر الاسم",
    "↩️ It's my answer for the project": "↩️ هاد جوابي للمشروع", "✅ Yes, replace it": "✅ إي، استبدله",
    "↩️ No": "↩️ لا", "🔀 Both are used": "🔀 الاثنين مستعملين",
    "🔀 All are used": "🔀 كلهم مستعملين", "➕ Start again from this": "➕ ابدأ من جديد منه",
    "🗄 Archive": "🗄 أرشفه", "➕ Start a new project": "➕ ابدأ مشروع جديد",
    "🗂 Ended projects": "🗂 المشاريع المنتهية", "➕ New project": "➕ مشروع جديد",
    "➕ Start a new project with this message": "➕ مشروع جديد بهالرسالة",
    "♻️ Start again from the ended one": "♻️ ابدأ من جديد من المنتهي",
    # menus / pickers / control
    "📂 Other…": "📂 غيره…", "🆕 Start it as a new project": "🆕 ابدأه كمشروع جديد",
    "📊 Status": "📊 الوضع", "✅ Start": "✅ بلّش", "🛠 It's a task": "🛠 هي مهمة",
    "📁 Start a project": "📁 بلّش مشروع", "🔁 Existing code": "🔁 كود موجود",
    "🧱 New build": "🧱 بناء جديد", "✅ Use selected": "✅ استعمل المختار",
    "🔎 All repos — let Squad find what's related":
    "🔎 كل الريبوهات — Squad بيلاقي اللي إله علاقة", "🆕 No repo yet": "🆕 ما في ريبو لسّا",
    "✏️ Type names": "✏️ اكتب الأسماء",
    "🔎 All repos": "🔎 كل الريبوهات",
    "📦 Yes, archive it": "📦 إي، أرشفه",
    "↩️ Keep it": "↩️ خلّيه", "🛑 Yes, terminate it": "🛑 إي، أنهيه",
    "🛑 Terminate…": "🛑 أنهيه…",
    "⏸️ Stop": "⏸️ وقّف", "🛑 Terminate": "🛑 أنهي", "📦 Archive": "📦 أرشفه",
    "📤 Unarchive": "📤 رجّعه", "🧱 Switch to new build": "🧱 حوّله لبناء جديد",
    "🔁 Switch to existing code": "🔁 حوّله لكود موجود",
    # greenfield repo card · timeline card · progress (PR) card
    "🔄 I created it — check again": "🔄 عملته — شيّك مرة تانية",
    "✏️ Use another repo": "✏️ ريبو تاني", "🚧 Blockers": "🚧 شو معلّق",
    "🔀 Open PR": "🔀 افتح الـPR",
    # architecture decision card + the waiting-for-text state (2026-10-26)
    "✅ OK": "✅ موافق", "✏️ Change it": "✏️ غيّر", "❓ Question": "❓ سؤال",
    "↩️ Cancel": "↩️ إلغاء", "🏗️ Decide the architecture": "🏗️ احسم المعمارية",
    # one question at a time / the plan waits for the answers (2026-10-27)
    "🏗️ Continue the questions": "🏗️ كمّل الأسئلة",
    # the plan card + a plan draft that failed (2026-10-27)
    "✏️ Edit": "✏️ عدّل", "🔄 Try again": "🔄 جرّب مرة تانية",
    # a step stopped by a transient infra failure (2026-10-29)
    "🔁 Try again": "🔁 جرّب مرة تانية", "🔧 Fix it": "🔧 صلّحها",
    "🔁 Retry the step": "🔁 جرّب الخطوة مرة تانية", "✏️ Re-plan": "✏️ أعد التخطيط",
    "⏭️ Skip these too": "⏭️ تخطّاهم كمان",
    "✅ Accept as is": "✅ مقبولة هيك", "✅ OK, continue": "✅ تمام، كمّل",
    # existing code first + changing an approved decision (2026-10-27)
    "♻️ Use what exists": "♻️ نستعمل الموجود", "➕ Extend it": "➕ نوسّعه",
    # Discovery (2026-10-31)
    "✏️ Other": "✏️ غير هيك", "1️⃣ Option 1": "1️⃣ الخيار 1",
    "2️⃣ Option 2": "2️⃣ الخيار 2", "3️⃣ Option 3": "3️⃣ الخيار 3", "▶️ Start the next phase": "▶️ بلّش المرحلة الجاية",
    "✏️ Change the brief first": "✏️ عدّل الملخّص أول", "⏭️ Skip discovery": "⏭️ تخطّى الاستكشاف",
    "📋 Open the brief": "📋 افتح الملخّص",
    "🆕 Build new": "🆕 نبني من جديد", "🔁 Change decision": "🔁 غيّر قرار",
    "🔁 Change a decision": "🔁 غيّر قرار",
    # the goal card's dead-file list (2026-11-02)
    "🗑️ Delete them (cleanup step)": "🗑️ احذفهم (خطوة تنظيف)",
    "📌 Not dead, keep it": "📌 مش ميت، خلّيه",
    # plain-language question card (2026-11-03)
    "✏️ Other answer": "✏️ جواب تاني",
    # plan-diff card + step PR actions (2026-11-03)
    "✏️ Edit the plan": "✏️ تعديل",
    "🔁 Redo the step with my note": "🔁 أعد الخطوة مع ملاحظتي",
    "⛔ Pause the goal": "⛔ وقّف الهدف",
    # owner self-serve (2026-11-03): 🧹 remove tests from a PR / 🗑️ remove a planned step
    "🧹 Remove the tests": "🧹 شيل الـtests",
    "🗑️ Remove a step…": "🗑️ شيل خطوة…",
    "✅ Yes": "✅ نعم",
    "✖️ No": "✖️ لا",
}
_AR_PATTERNS = (
    (re.compile(r"^✅ Use the (\d+) suggested$"), r"✅ استعمل اللي اقترحته (\1)"),
    (re.compile(r"^((?:⭐ )?✅ )(.+) is current$"), r"\1\2 هي المستعملة"),
    (re.compile(r"^((?:⭐ )?✅ )(.+) is the main one$"), r"\1\2 هو الأساسي"),
)


def localize_label(label: str, lang: str) -> str:
    """A button label in the user's language (unknown labels stay as they are). PURE."""
    if not (lang or "en").startswith("ar") or not label:
        return label
    if label in AR_LABELS:
        return AR_LABELS[label]
    for rx, repl in _AR_PATTERNS:
        if rx.match(label):
            return rx.sub(repl, label)
    return label


def localize_buttons(buttons: list, lang: str) -> list:
    if not (lang or "en").startswith("ar"):
        return list(buttons)
    return [Button(b.key, localize_label(b.label, lang), b.style, b.needs_text, b.row)
            for b in buttons]


def build(kind: str, text: str, *, iid: str = "", did: int = 0, lang: str = "en",
          technical: bool = True, project_kind: str = "", details: bool = False) -> Optional[Card]:
    if kind not in BUTTONS:
        return None
    # 2026-10-27 owner: no ids and no typed commands in user-facing copy — the
    # old technical footer ("Or type: /project approve ini_… · decision #12",
    # English only) is gone; the buttons are the action.
    footer = ""
    actions = list(BUTTONS[kind])
    if kind == "qchoice":    # the option buttons = the card's own «اختياراتك» lines
        opts = qchoice_buttons(text)
        actions = opts + [replace(b, row=len(opts) + 1) for b in actions]
    if kind == "brief_choice":   # only the options the card lists (2 or 3)
        nums = {"o1": "1️⃣", "o2": "2️⃣", "o3": "3️⃣"}
        actions = [b for b in actions if b.key not in nums or nums[b.key] in (text or "")]
    if details and not any(b.key == DETAILS_BUTTON.key for b in actions):
        actions.append(DETAILS_BUTTON)
    if kind == "charter" and project_kind in ("new", "continuation"):
        # 2026-10-26: switch new <-> continuation from the sheet card (the A)
        from initiatives.kind_switch import button_label  # noqa: PLC0415
        actions.append(Button("kind", button_label(project_kind)))
    if kind == "milestone_done" and _has_dead_list(text):
        actions += DEAD_BUTTONS
    actions = __import__("v2.done_honesty", fromlist=["_"]).done_actions(kind, text, actions)
    if kind == "charter":
        # 2026-10-26: rewrite the sheet from the whole kickoff chat (a NEW
        # version for the A — never approved by the click itself)
        actions.append(Button("redraft", REDRAFT_LABEL))
    buttons = localize_buttons(actions, lang)
    # 2026-11-02 (owner): ONE layout for every decision card — title, context,
    # «شو صار», «💡 توصيتي», «اختياراتك» (the buttons, one per line); chat/card_layout.py
    from chat import card_layout  # noqa: PLC0415
    try:
        text = card_layout.finalize(text, kind, buttons, lang)
    except Exception as e:  # noqa: BLE001 — a card is never lost over its layout
        log.warning("chat_card_layout_failed", kind=kind, error=str(e)[:200])
    return Card(kind=kind, text=text, actions=buttons, footer=footer, lang=lang)


QCHOICE_MARKS = ("1️⃣", "2️⃣", "3️⃣", "4️⃣", "✅ OK, go with your recommendations",
                 "✅ ماشي بتوصياتك")


def qchoice_buttons(text: str) -> list:
    """o1..o4 from the option lines of a plain question card (the recommended one
    primary). Lines that are not options (✏️ …) are never buttons. PURE."""
    from chat import card_layout  # noqa: PLC0415
    p = card_layout.parse(text or "")
    rec = p.get("rec") or ""
    out = []
    for o in p.get("options") or []:
        label = (o.get("label") or "").strip()
        if not label.startswith(QCHOICE_MARKS) or len(out) >= 4:
            continue
        style = "primary" if label[:3] and rec.startswith(label.split(" ", 1)[0]) else ""
        # one option per keyboard line (long labels stay readable on Telegram)
        out.append(Button(f"o{len(out) + 1}", label, style, False, len(out) + 1))
    return out


def _has_dead_list(text: str) -> bool:
    from initiatives.dead_conventions import DEAD_MARK  # noqa: PLC0415
    return DEAD_MARK in (text or "")


def option(options: list, key: str) -> Optional[dict]:
    for o in options or []:
        if (o or {}).get("key") == key:
            return o
    return None


# ── localized one-liners (body language = the user's) ────────────────────

def t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


_DONE_EN = {"approve": "✅ Approved", "skip": "⏭️ Skipped", "keep": "✅ Kept",
            "retry": "🔁 Retrying", "accept": "✅ Accepted as an exception",
            "retire": "🗑️ Retired", "change": "✏️ Change requested", "answer": "✏️ Answered",
            "note": "📝 Note added", "kind": "🔁 Project kind switched",
            "redraft": "🔄 Sheet redraft requested",
            "dead_rm": "🗑️ Cleanup step added for the dead code",
            "ran": "✅ Ran by the team — results recorded",
            "attest": "🧪 Confirmed done — tested by the owner",
            "nomerge": "⏭️ Done without merge — confirm on the next card",
            "o1": "✅ Option 1", "o2": "✅ Option 2", "o3": "✅ Option 3", "o4": "✅ Option 4"}
_DONE_AR = {"approve": "✅ انعتمد", "skip": "⏭️ انتخطّى", "keep": "✅ بقي",
            "retry": "🔁 عم تنعاد المحاولة", "accept": "✅ انقبلت كاستثناء",
            "retire": "🗑️ انلغى", "change": "✏️ انطلب تعديل", "answer": "✏️ انجاوب",
            "note": "📝 انضافت ملاحظة", "kind": "🔁 تغيّر نوع المشروع",
            "redraft": "🔄 انطلبت إعادة كتابة الورقة",
            "dead_rm": "🗑️ انضافت خطوة تنظيف للكود الميت",
            "ran": "✅ انشغّلت منكم — النتايج انسجّلت",
            "attest": "🧪 تأكد إنو خلص — جرّبه صاحب المشروع",
            "nomerge": "⏭️ بلا merge — أكّد عالبطاقة الجاية",
            "o1": "✅ الخيار 1", "o2": "✅ الخيار 2", "o3": "✅ الخيار 3", "o4": "✅ الخيار 4"}
_KIND_APPROVE_EN = {"checkin": "✅ Go", "milestone_done": "✅ Confirmed done"}
_CLEARED_EN, _CLEARED_AR = "✅ Re-checked and continued", "✅ انفحصت مرة تانية وكمّل الشغل"
_KIND_APPROVE_AR = {"checkin": "✅ يلا", "milestone_done": "✅ تأكد إنو خلص"}
_ARCH_DONE_EN = {"keep": "✅ OK — recommendation kept", "change": "✏️ Changed",
                 "reuse": "♻️ Use what exists", "extend": "➕ Extend it", "new": "🆕 Build new"}
_ARCH_DONE_AR = {"keep": "✅ موافق — مشي الشغل بالتوصية", "change": "✏️ تغيّر",
                 "reuse": "♻️ نستعمل الموجود", "extend": "➕ نوسّعه", "new": "🆕 نبني من جديد"}


def _channel_label(channel: str) -> str:
    """Where a button was pressed, as people call it (the adapter's label)."""
    if not channel:
        return ""
    import channels as _channels  # noqa: PLC0415
    return _channels.label(channel)


def outcome_line(kind: str, key: str, who: str, channel: str, at: str, lang: str) -> str:
    ar = (lang or "en").startswith("ar")
    if kind == "spec_cleared":
        label = _CLEARED_AR if ar else _CLEARED_EN
        by = "من" if ar else "by"
        return " · ".join([f"{label} {by} {who}" if who else label] + [x for x in (
            _channel_label(channel),
            at) if x])
    label = ((_KIND_APPROVE_AR if ar else _KIND_APPROVE_EN).get(kind) if key == "approve"
             else None) or ((_ARCH_DONE_AR if ar else _ARCH_DONE_EN).get(key)
                            if kind in ("arch", "reuse") else None) or (
        _DONE_AR if ar else _DONE_EN).get(key, "✅")
    by = "من" if ar else "by"
    ch = _channel_label(channel)
    parts = [f"{label} {by} {who}" if who else label]
    if ch:
        parts.append(ch)
    if at:
        parts.append(at)
    return " · ".join(parts)


def superseded_line(lang: str, status: str = "") -> str:
    if status and status != "proposed":
        return t(f"This was already decided ({status}).", f"هالقرار انحسم من قبل ({status}).",
                 lang)
    return t("This card is out of date — a newer one replaced it.",
             "هالبطاقة قديمة — في وحدة أحدث منها.", lang)


_WAIT_EN = {"change": "✏️ {who} is writing the change", "answer": "✏️ {who} is answering",
            "note": "📝 {who} is writing a note", "ask": "❓ {who} is asking a question",
            "ran": "✅ {who} is sending the results"}
_WAIT_AR = {"change": "✏️ {who} عم يكتب التعديل", "answer": "✏️ {who} عم يجاوب",
            "note": "📝 {who} عم يكتب ملاحظة", "ask": "❓ {who} عم يسأل سؤال",
            "ran": "✅ {who} عم يبعت النتايج"}


def waiting_line(key: str, who: str, channel: str, at: str, lang: str) -> str:
    """The status a card shows right after a text button was pressed (buttons
    replaced by ↩️ Cancel): who pressed what, where, when + what to do. PURE."""
    ar = (lang or "en").startswith("ar")
    head = ((_WAIT_AR if ar else _WAIT_EN).get(key) or (_WAIT_AR if ar else _WAIT_EN)["answer"]
            ).format(who=who or ("انت" if ar else "you"))
    ch = _channel_label(channel)
    parts = [head] + [x for x in (ch, at) if x]
    tail = t("send it as your next message (here or on any channel), or press ↩️ Cancel.",
             "ابعته برسالتك الجاية (هون أو من أي قناة)، أو اكبس ↩️ إلغاء.", lang)
    return " · ".join(parts) + " — " + tail


def working_line(label: str, who: str, channel: str, at: str, lang: str) -> str:
    """Shown the moment a deciding button is pressed (buttons gone) until the
    outcome line replaces it. PURE."""
    ch = _channel_label(channel)
    head = t(f"⏳ {who} pressed {label}", f"⏳ {who} كبس {label}", lang)
    return " · ".join([head] + [x for x in (ch, at) if x]) + t(" — working on it…",
                                                                " — عم يشتغل عليه Squad…", lang)
