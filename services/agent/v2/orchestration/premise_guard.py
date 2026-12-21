"""premise_guard.py — step briefs and planner questions must not rest on
artefacts that do not exist (Example Slack 2026-10-29, spec_982def7f6bd94e14).

Incident (session c164936f, «جدول محتوى الدورة في البانل القديمة»):

  09:45  spec v1 (S-4BB73Z) — DRAFT, never built: todo 0 «إضافة تقرير جديد في
         ReportsController يعيد جميع الدورات…», todo 1 «جدول في الصفحة الرئيسية».
  09:50  Alex revised: «نعم ولكن موقع هذا الجدول يكون في صفحة الدورة…».
  09:51  revise prompt = original request + CURRENT DRAFT block ("apply the
         feedback as a DELTA … modify or remove only what it names"). The model
         wrote the new todos as DIFFS AGAINST THE DRAFT:
           todo 0 «تعديل التقرير المقترح … (بدل إعادة جميع الدورات دفعة واحدة)»
           todo 1 «نقل مكان الجدول من الصفحة الرئيسية إلى صفحة الدورة…»
         The draft was never built, so "the proposed report" and "the table on
         the main page" exist nowhere in the code.
  09:54/55  both planners (in PARALLEL: the locked contract's producer→consumer
         edge was dropped by contract_dag_parallel) could not find them and BOTH
         asked Alex, plus two "⏸ waiting" banners.

Deterministic halves of the fix:

* find_phantom_premises    todo text framing work as "modify/move the proposed
                           X" / "instead of …" while the customer never said so
* corrective_directive     the one-shot re-generation instruction
* annotate_creates         last resort + contract check: a brief whose artefact
                           is still to be CREATED says so (producer: create it;
                           consumer: it is created by step N of this request)
* PLANNER_QUESTION_RULES   planner input block: ask only in terms of the
                           customer's original request
* question_invents_premise Ops signal when a question still does
* DRAFT_NEVER_BUILT_RULE   the revise-prompt rule (revise_guard)

Pure functions, no I/O. Never raises.
"""
from __future__ import annotations

import re
from typing import Any

from observability.logging import get_logger

_log = get_logger("squadcode.premise_guard")

__all__ = [
    "DRAFT_NEVER_BUILT_RULE", "PLANNER_QUESTION_RULES",
    "find_phantom_premises", "corrective_directive", "annotate_creates",
    "question_invents_premise", "with_question_rules",
]

DRAFT_NEVER_BUILT_RULE = (
    "IMPORTANT: this draft was NEVER built — nothing in it exists in the code.\n"
    "Write every todo as a STANDALONE instruction against the CURRENT code: use "
    "'create/add' (أنشئ/أضف) for anything the draft introduced (reports, endpoints, tables, pages).\n"
    "NEVER write 'modify/move/replace the proposed/new …' (تعديل/نقل … المقترح) about a draft "
    "item, and never describe a change relative to the draft (e.g. 'instead of all courses')."
)

PLANNER_QUESTION_RULES = (
    "## Questions to the customer (binding)\n"
    "- The customer only knows their ORIGINAL request above. Ask (ASK_USER) only in its "
    "terms; never ask them to name or locate something this plan itself introduced.\n"
    "- If this step names a report/endpoint/table/page that does not exist in the code, "
    "it is yours to CREATE in this step — that is not a question.\n"
    "- Never assume something must be moved, renamed or replaced unless the original "
    "request says so."
)

# (pattern, customer words that legitimise it): a phrase is a phantom premise
# only when the customer's own text does not contain any trigger.
_PATTERNS: tuple[tuple[re.Pattern, tuple[str, ...]], ...] = (
    (re.compile(r"\S*\s?(?:ال)?مقترح[ةه]?"), ("مقترح",)),
    (re.compile(r"(?:^|\s)(?:ب|و)?نقل(?:ه|ها)?(?=[\s؟?.,،]|$)(?:\s+\S+){0,2}"), ("نقل", "انقل", "ينقل")),
    (re.compile(r"بدل(?:اً|ا)?\s+(?:من\s+)?\S+(?:\s+\S+)?"), ("بدل",)),
    (re.compile(r"\bthe\s+proposed\s+\w+", re.I), ("proposed",)),
    (re.compile(r"\bmove\s+(?:the|it|this)\b[\w ]{0,30}", re.I), ("move",)),
    (re.compile(r"\b(?:modify|change|update|adjust)\s+the\s+(?:new|proposed|planned)\s+\w+", re.I),
     ("modify", "change", "update", "adjust")),
    (re.compile(r"\binstead\s+of\s+(?:returning|showing|all)\b[\w ]{0,30}", re.I), ("instead",)),
)

_CREATE_WORDS = re.compile(
    r"(أنشئ|إنشاء|انشاء|أضف|إضافة|اضافة|جديد|\bcreat|\badd\b|\bnew\b|\bbuild\b|\bimplement)", re.I)
_AR = re.compile(r"[\u0600-\u06FF]")


def _todo_text(t: Any) -> str:
    if not isinstance(t, dict):
        return ""
    d = t.get("data") if isinstance(t.get("data"), dict) else {}
    return " ".join(str(x or "") for x in (t.get("title") or d.get("title"), t.get("description")))


def find_phantom_premises(todos: list, customer_text: str) -> list[dict]:
    """[{idx, phrase}] for todo text resting on a premise the customer never
    stated. customer_text = original request + every customer revise/answer."""
    said = (customer_text or "").lower()
    out: list[dict] = []
    for i, t in enumerate(todos or []):
        text = _todo_text(t)
        for pat, triggers in _PATTERNS:
            if any(tr in said for tr in triggers):
                continue
            m = pat.search(text)
            if m:
                out.append({"idx": i, "phrase": m.group(0).strip()[:80]})
                break
    return out


def corrective_directive(violations: list[dict]) -> str:
    phrases = "; ".join(f"todo {v['idx'] + 1}: «{v['phrase']}»" for v in violations[:6])
    return (
        "\n\nPREMISE CHECK FAILED — these todos rely on things that do not exist in the "
        f"code (they only existed in the unbuilt draft): {phrases}. Rewrite them as "
        "standalone instructions against the CURRENT code: say CREATE/ADD for the new "
        "report/endpoint/table, place things where the customer asked, and do not say "
        "modify/move/proposed/instead-of about draft items. " + DRAFT_NEVER_BUILT_RULE
    )


def _note(desc: str, kind: str, step: int = 0, what: str = "") -> str:
    ar = bool(_AR.search(desc or ""))
    if kind == "create":
        return (" (ملاحظة: هذا العنصر غير موجود في الكود بعد — هذه الخطوة تُنشئه من الصفر.)" if ar
                else " (Note: this does not exist in the code yet — this step CREATES it.)")
    return (f" (ملاحظة: {what} تُنشئه الخطوة {step} من هذا الطلب — غير موجود حالياً، لا تبحث عنه في الكود.)"
            if ar else
            f" (Note: {what} is created by step {step} of this request — it does not exist yet.)")


def annotate_creates(todos: list, contracts: list | None,
                     violations: list[dict] | None = None) -> int:
    """Mutate todo descriptions so every brief tells the truth about what exists.

    * a todo flagged by find_phantom_premises gets the "create it" note;
    * a contract whose endpoint this request still has to CREATE
      (producer_creates stamped True by spec-gen _ground_contracts): the producer
      brief must say create, each consumer brief says which step creates it.
    Returns the number of todos changed. Idempotent."""
    changed = 0
    todos = todos or []

    def _append(i: int, note: str) -> None:
        nonlocal changed
        t = todos[i] if 0 <= i < len(todos) else None
        if not isinstance(t, dict) or not note:
            return
        desc = str(t.get("description") or "")
        if note.strip() in desc:
            return
        t["description"] = (desc.rstrip() + note).strip()
        changed += 1

    for v in violations or []:
        i = int(v.get("idx", -1))
        if 0 <= i < len(todos) and isinstance(todos[i], dict):
            _append(i, _note(str(todos[i].get("description") or ""), "create"))
    for c in contracts or []:
        # only endpoints spec-gen PROVED new (no producer route in the atlas and
        # a sibling todo creates it) — an existing endpoint never gets a note.
        if not isinstance(c, dict) or c.get("producer_creates") is not True:
            continue
        prod = c.get("producer") if isinstance(c.get("producer"), dict) else {}
        try:
            pi = int(prod.get("todo_idx", -1))
        except (TypeError, ValueError) as e:
            _log.warning("premise_guard.bad_producer_idx", contract=str(c.get("id"))[:40], error=str(e)[:80])
            continue
        if not (0 <= pi < len(todos)) or not isinstance(todos[pi], dict):
            continue
        ep = c.get("endpoint") if isinstance(c.get("endpoint"), dict) else {}
        what = f"{ep.get('method', '')} {ep.get('path', '')}".strip() or str(c.get("id") or "")
        if not _CREATE_WORDS.search(_todo_text(todos[pi])):
            _append(pi, _note(str(todos[pi].get("description") or ""), "create"))
        for cons in c.get("consumers") or []:
            try:
                ci = int((cons or {}).get("todo_idx", -1))
            except (TypeError, ValueError, AttributeError) as e:
                _log.warning("premise_guard.bad_consumer_idx", contract=str(c.get("id"))[:40], error=str(e)[:80])
                continue
            if 0 <= ci < len(todos) and ci != pi and isinstance(todos[ci], dict):
                _append(ci, _note(str(todos[ci].get("description") or ""), "consume", pi + 1, what))
    if changed:
        _log.info("premise_guard.annotated", todos_changed=changed, phantom=len(violations or []))
    return changed


def question_invents_premise(question: str, customer_text: str) -> str:
    """The phantom phrase a customer-facing question rests on, or ""."""
    v = find_phantom_premises([{"description": question or ""}], customer_text)
    return v[0]["phrase"] if v else ""


def with_question_rules(user_message: str) -> str:
    """Planner input = the request + the binding question rules."""
    um = (user_message or "").strip()
    return f"{um}\n\n{PLANNER_QUESTION_RULES}" if um else um
