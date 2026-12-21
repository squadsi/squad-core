"""initiatives/owner_clarity.py — the owner is asked only what only he can decide, in his
language, once (2026-11-03, owner: «طبعا صلح سكواد نفسه»).

What went wrong (one goal of an Arabic project, 7 question cards in 75 min):
  * the cards' stored titles were the English text cut at 300 characters, mid-word;
  * the owner was asked code-level things he can't know — a field name and its values, the
    fixed shape of a step, where the generation code lives, who runs the acceptance checks,
    «which class, endpoint or table holds …»;
  * "I don't know, you decide" was read as "the answer contradicts the plan" → re-plan → a
    new question; "that does not exist" did not drop what the plan expected; "I didn't
    understand" / "why are you asking" produced more questions;
  * a preset option assumed a customer list existed that never did.

Now (, feature_flags tenant > global, then env; default on;
off = the old behaviour everywhere):

  topic_kind()    — what a plan point is about: CODE (field / class / endpoint / table / data
                    format / where code lives / which repo / who runs the tests …) is NEVER an
                    owner question: Squad settles it from its code index and the step's own
                    inventory; when it can't, it keeps the plan's sensible default, records
                    it as decided and tells the owner in ONE plain line («قررت كذا، قلّي إذا
                    بدك غير»). BUSINESS (limits, policy, money rules, who may see what …) is
                    asked, in plain words with concrete options.
  answer_intent() — what the owner's reply means: DELEGATE ("I don't know / you decide")
                    → Squad decides + records (no re-plan, no new question); NONE ("does not
                    exist / there is none") → the plan point is dropped and the steps are told
                    not to rely on it; UNCLEAR ("didn't understand / why are you asking") →
                    a code-level point is decided, a business one is asked ONCE more in
                    simpler words — never a chain.
  caps            — at most MAX_FOLLOWUPS follow-ups per plan point; after that Squad decides.
  headline()      — the stored title of an owner card: the card's own question in the card's
                    language, whole (never a hard slice).
  presupposes()   — a preset option that assumes a list / document / approval exists is
                    rejected unless Squad's records show it.
  reevaluate()    — the project tick (and ops, once, for a live case) re-reads every open /
                    answered plan point with the owner's RECORDED words through these rules.

Everything here is PURE except the DB helpers (settle_row / settle / close_cards / tell /
reevaluate), which never raise.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from typing import Iterable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

MAX_FOLLOWUPS = 2
CODE, BUSINESS, OPEN = "code", "business", "open"
DELEGATE, NONE, UNCLEAR = "delegate", "none", "unclear"
DECIDED, DROPPED = "decided", "dropped"
CLOSE_REASON = "squad_decided"
AUDIT_ACTION = "decision.self_closed"
# re-plan states that hold the owner's own plan diff (shown / approved / applied) — kept
_REPLAN_KEEP = ("approved", "applied", "proposed")


def enabled(tenant_id: str = "") -> bool:
    raw = ""
    try:
        raw = ""
    except Exception as e:  # noqa: BLE001 — flag store down → env
        log.debug("owner_clarity_flag_read_failed", error=str(e)[:120])
    raw = (raw or "on" or "on").strip().lower()
    return raw not in ("off", "false", "0", "no")


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


# ── PURE: what a plan point is about ─────────────────────────────────────

_W = r"(?<![\w])"
_E = r"(?![\w])"
_CODE_EN = re.compile(
    r"\b(field|column|property|attribute)\s+(names?|values?)\b|\bfield\s+names?\b|"
    r"\b(class|classes|interface|endpoint|endpoints|route|routes|table|tables|schema|"
    r"migration|migrations|dto|payload|enum|controller|repository|repo|code\s*(base|index|map)|"
    r"inventory|file\s+path|quer(y|ies)|tenant\s+isolation|webhook\s+handler)\b|"
    r"\bwhere\b.{0,40}\b(code|logic|generation|request|handler)\b.{0,30}\b(lives?|is|sits)\b|"
    r"\b(step|response|data|output|request)\s+(shape|format|structure|contract)\b|"
    r"\bwho\s+runs\b.{0,50}\b(tests?|checks?|acceptance)\b|"
    r"\b(acceptance|test)\s+(numbers|tests|checks|cases|suite)\b.{0,60}\b(run|runs|ran)\b",
    re.I)
_CODE_AR = re.compile(
    _W + r"(اسم\s+الحقل|الحقل|حقل|حقول|كلاس|صنف|الواجهة\s+البرمجية|جدول\s+جديد|الجدول|جداول|"
    r"ترحيل|مخطط\s+البيانات|شكل\s+(الخطوة|الخطوات|الاستجابة|البيانات|الرد)|عقد\s+الخطوة|"
    r"صيغة\s+(الخطوة|الخطوات|الاستجابة|البيانات|الرد)|خريطة\s+الكود|فهرس\s+الكود|خطوة\s+الجرد|"
    r"ملفات|مسارها|مسار\s+الملف|وين\s+الكود|مكان\s+الكود|استعلام|استعلامات|مستودع|عزل\s+المستأجر|"
    r"نموذج\s+(الفانل|البيانات|الحالي)|نقطة\s+(التوليد|النهاية|نهاية|توليد))" + _E +
    r"|(يشغّل|يشغل|بيشغّل|بيشغل|تشغيل)\S*.{0,60}(القبول|(?:ال)?اختبار|(?:ال)?فحص|(?:ال)?فحوص)"
    r"|(القبول|(?:ال)?اختبار|(?:ال)?فحوص)\S*.{0,80}(يشغّل|يشغل|بيشغّل|بيشغل|تشغيل)"
    r"|(موجود|موجودة|موجودان|يعمل|يعملان|تعمل|يبقى|تبقى|يبقيان|يُحسب|تُحسب|يصير|بيصير)\s+"
    r"(\S+\s+){0,3}في\s+[A-Za-z]|" + _W + r"نقطة\s+(\S+\s+){0,4}في\s+[A-Za-z]")
_BIZ = re.compile(
    r"\b(pricing\s+polic(y|ies)|discount|refund|budget|deadline|launch\s+date|limit|maximum|"
    r"minimum|cap\s+on|subscription|plan\s+tier|legal|terms\s+of|privacy|brand|who\s+can\s+"
    r"(see|use|access|edit)|permissions?)\b|"
    + _W + r"(بلا\s+حد|بدون\s+حد|حد\s+أقصى|حد\s+أدنى|الحد\s+الأقصى|الحد\s+الأدنى|سقف|خصم|استرجاع|"
    r"ميزانية|موعد|تاريخ\s+الإطلاق|سياسة|صلاحي\S*|مين\s+بيشوف|مين\s+بيقدر|من\s+يستطيع|اشتراك|"
    r"باقة|قانوني\S*|خصوصية|الهوية\s+البصرية)" + _E, re.I)


def is_code(text: str) -> bool:
    s = text or ""
    return bool(_CODE_EN.search(s) or _CODE_AR.search(s))


def is_business(text: str) -> bool:
    return bool(_BIZ.search(text or ""))


def topic_kind(text: str, check: Optional[dict] = None) -> str:
    """CODE | BUSINESS | OPEN for one plan point. A business choice wins over code words
    (the owner decides the rule, Squad finds the code). PURE."""
    if is_business(text):
        return BUSINESS
    if is_code(text) or (check or {}).get("kind") == "verify":
        return CODE
    return OPEN


# ── PURE: what the owner's reply means ───────────────────────────────────

_NONE_RX = re.compile(
    r"\b(there\s+(is|are)\s+no(ne)?|none\s+(exist|exists|yet)|does(n'?t|\s+not)\s+exist|"
    r"do(n'?t|\s+not)\s+exist|we\s+(have|got)\s+no|no\s+such|never\s+(existed|been\s+(made|"
    r"written|tested|defined)))\b|^\s*none\s*[.!]*\s*$|"
    + _W + r"(لا\s+يوجد|لا\s+توجد|مش\s+موجود\S*|غير\s+موجود\S*|مو\s+موجود\S*|ليس\s+لدينا|"
    r"ما\s+عنا|ما\s+عندنا|مافي\s+(أي|اي)|ما\s+في\s+(أي|اي)|لم\s+يتم\s+\S+\s+من\s+قبل|"
    r"ما\s+في\s+شي|ولا\s+(شي|شيء)\s+(منها|منهم))" + _E, re.I)
_NOT_NONE_RX = re.compile(r"(مشكلة|مانع|داعي|problem|issue)", re.I)
_DELEGATE_RX = re.compile(
    r"\b(you\s+decide|up\s+to\s+you|your\s+call|your\s+choice|i\s+don'?t\s+know|no\s+idea|"
    r"whatever\s+you\s+think|as\s+you\s+see\s+fit|use\s+your\s+judge?ment|the\s+best\s+way|"
    r"(search|check|look\s+(at|in|through))\s+the\s+code)\b|"
    + _W + r"(ما\s?بعرف\S*|ما\s+بعرفش|مش\s+عارف|مو\s+عارف|لا\s+أعرف|لا\s+اعرف|ما\s+عندي\s+فكرة|"
    r"قرر\S*\s+(انت|إنت|أنت)|(انت|إنت|أنت)\s+قرر\S*|(اختار|اختر)\S*\s+(انت|إنت|أنت)|"
    r"(ابني|إبني|ابن|اعمل|إعمل|سوي)\S*\s+(انت|إنت|أنت)|(على|ع)\s+(راحتك|ذوقك|كيفك)|"
    r"(اللي|الي|يلي)\s+بتشوف\S*|كما\s+تراه|حسب\s+ما\s+(تشوف|ترى)|"
    r"(ب\s*)?الطريقة\s+(الافضل|الأفضل|الأنسب|الانسب|المناسبة)|افحص\s+الكود|"
    r"(دوّر|دور)\s+(ب|في)\s?الكود|شوف\s+(ب)?الكود)" + _E, re.I)
_UNCLEAR_RX = re.compile(
    r"\b(why\s+(are|do)\s+you\s+ask|what\s+do\s+you\s+mean|i\s+don'?t\s+understand|"
    r"didn'?t\s+understand|not\s+clear|unclear|what\s+is\s+(needed|required))\b|"
    + _W + r"(ما\s?فهمت|مش\s+فاهم|مو\s+فاهم|لم\s+أفهم|لم\s+افهم|شو\s+(المطلوب|قصدك|يعني)|"
    r"ما\s+المقصود|ماذا\s+تقصد|لماذا\s+تسأل\S*|ليش\s+(عم\s+)?(تسأل|بتسأل|تسألني|سألت)\S*|"
    r"ليش\s+هالسؤال|شو\s+دخلني)" + _E, re.I)


def answer_intent(text: str) -> str:
    """NONE | DELEGATE | UNCLEAR | '' (anything else: the old answer path). PURE."""
    s = " ".join(str(text or "").split())
    if not s:
        return ""
    if _NONE_RX.search(s) and not _NOT_NONE_RX.search(s):
        return NONE
    if _DELEGATE_RX.search(s):
        return DELEGATE
    if _UNCLEAR_RX.search(s):
        return UNCLEAR
    return ""


# ── PURE: presets that assume something exists ───────────────────────────

_PRESUME_RX = re.compile(
    r"\b(current|existing|approved|final|agreed)\s+(\w+\s+){0,3}(list|document|doc|spec|sheet|"
    r"catalog(ue)?|file)\b|\bas\s+(listed|documented)\b|"
    r"(القائمة|الوثيقة|الملف|الكتالوج|المستند)\s+(\S+\s+){0,2}(الحالية|الحالي|المعتمدة|المعتمد|"
    r"النهائية|المتفق\s+عليها)|معتمدة\s+كما\s+هي", re.I)


def presupposes(text: str, known: str = "") -> bool:
    """An option / answer that takes for granted a list, document or approval Squad's
    records don't show. PURE."""
    m = _PRESUME_RX.search(text or "")
    if not m:
        return False
    noun = re.search(r"(list|document|doc|spec|sheet|catalog\w*|file|القائمة|الوثيقة|الملف|"
                     r"الكتالوج|المستند)", m.group(0), re.I)
    return not (noun and known and noun.group(0).lower() in (known or "").lower())


# ── PURE: text helpers ───────────────────────────────────────────────────

def headline(text: str, lang: str = "en") -> str:
    """The stored title of an owner card: its own question line, whole («السؤال:» /
    «The question:» line when there is one), else the full text without the bidi marks —
    never a hard slice. PURE."""
    from chat import card_layout as cl  # noqa: PLC0415
    s = str(text or "")
    for ch in getattr(cl, "BIDI", ()):
        s = s.replace(ch, "")
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        if ln.rstrip(":：") in ("السؤال", "The question") and i + 1 < len(lines):
            return f"❓ {lines[i + 1]}"
    return "\n".join(lines)


def no_cut(s: str, n: int, full: bool) -> str:
    """s[:n] for the old behaviour, the whole text under the flag. PURE."""
    s = str(s or "")
    return s if full else s[:n]


def _clause(title: str) -> str:
    s = re.sub(r"\s*\([^)]*\)", "", " ".join(str(title or "").split()))
    return re.split(r"[،,:؛;.]\s", s, maxsplit=1)[0].strip(" .،")


def topic_line(title: str, lang: str) -> str:
    """A short plain name of the plan point for the owner, or '' when the planner's wording
    is too internal / too long / in the other language. PURE."""
    from initiatives import plain_question as pq  # noqa: PLC0415
    c = _clause(title)
    if not c or len(c) > 110 or pq.jargon(c) or is_code(c):
        return ""
    if (lang or "en").startswith("ar") != bool(re.search(r"[\u0600-\u06FF]", c)):
        return ""
    return c


PHRASE_SYSTEM = (
    "Squad (a software-building assistant) settled ONE point of a project's plan by itself "
    "instead of asking the owner. Write ONE short plain line for the owner (a busy business "
    "person) saying what Squad decided and will do. Arabic in a friendly Levantine register, "
    "English in simple words. No code names: no field / class / endpoint / table / file / "
    "repository names, no internal words (plan, assumption, milestone, step or goal numbers). "
    "No question. At most 140 characters each. Return ONLY JSON {\"ar\": \"...\", \"en\": \"...\"}")
_HOW_TXT = {CODE: "it is a technical detail Squad checks in the code itself and goes with what "
                  "exists",
            DELEGATE: "the owner left it to Squad: Squad goes with what fits the existing code best",
            NONE: "the owner said it does not exist, so Squad removed it from the plan and will "
                  "not wait for it; Squad's own checks cover that part"}
ASK_BACK = ("Tell me if you want something else.", "قلّي إذا بدك غير.")


def phrase_ok(d: dict) -> bool:
    """A usable LLM line pair: Arabic / English, short, plain, no question. PURE."""
    from initiatives import plain_question as pq  # noqa: PLC0415
    if not isinstance(d, dict):
        return False
    ar, en = str(d.get("ar") or "").strip(), str(d.get("en") or "").strip()
    if not ar or not en or len(ar) > 160 or len(en) > 160:
        return False
    if not re.search(r"[\u0600-\u06FF]", ar) or re.search(r"[\u0600-\u06FF]", en):
        return False
    return not any(pq.jargon(s) or is_code(s) or "?" in s or "؟" in s for s in (ar, en))


def _phrase_call(messages: list) -> str:
    from initiatives import plain_question as pq  # noqa: PLC0415
    return pq._llm(messages)


def phrase(how: str, title: str, words: list, *, call=None) -> dict:
    """{en, ar} — the decision in the owner's words by one cheap-model pass; {} = use the
    fixed line. Never raises."""
    try:
        msgs = [{"role": "system", "content": PHRASE_SYSTEM},
                {"role": "user", "content": f"THE PLAN POINT (internal wording): {title}\n"
                                            f"WHAT HAPPENED: {_HOW_TXT.get(how, _HOW_TXT[CODE])}\n"
                                            f"THE OWNER'S WORDS: {json.dumps(words[-3:], ensure_ascii=False)}"}]
        raw = (call or _phrase_call)(msgs) or ""
        a, b = raw.find("{"), raw.rfind("}")
        d = json.loads(raw[a:b + 1]) if 0 <= a < b else {}
        return {"en": d["en"].strip(), "ar": d["ar"].strip()} if phrase_ok(d) else {}
    except Exception as e:  # noqa: BLE001 — the fixed line goes out
        log.info("owner_clarity_phrase_unusable", error=str(e)[:160])
        return {}


def decision_lines(how: str, title: str, topic: Optional[dict] = None,
                   said: Optional[dict] = None) -> tuple:
    """(en, ar) — ONE plain line per plan point Squad settled itself: said = the model's
    plain sentence (+ «قلّي إذا بدك غير»), else a fixed line naming the topic the owner saw
    on the card ({en, ar}) or a short clause of the plan text. PURE."""
    if said and phrase_ok(said):
        return (f"{said['en'].rstrip('. ')}. {ASK_BACK[0]}",
                f"{said['ar'].rstrip('.، ')}. {ASK_BACK[1]}")
    out = []
    for lang in ("en", "ar"):
        tp = str((topic or {}).get(lang) or "").strip() or topic_line(title, lang)
        q = f" «{tp}»" if tp else ""
        if how == NONE:
            out.append(_t(f"You said it doesn't exist, so I took it out of the plan{q} — I won't "
                          "wait for it, and my own checks cover that part. Tell me if you want "
                          "something else.",
                          f"قلت إنه مش موجود، فشلته من الخطة{q} — ما رح إستنّاه، وفحوصاتي "
                          "بتغطّي هالجزء. قلّي إذا بدك غير.", lang))
        elif how == DELEGATE:
            out.append(_t(f"As you asked, I decided it myself{q} — I'm going with what fits the "
                          "existing code best. Tell me if you want something else.",
                          f"متل ما طلبت، قررتها أنا{q} — رح إمشي بالأنسب حسب الكود الموجود. "
                          "قلّي إذا بدك غير.", lang))
        else:
            out.append(_t(f"I decided a technical detail myself instead of asking you{q} — I "
                          "check it in the code and follow what's there. Tell me if you want "
                          "something else.",
                          f"قررت تفصيلة تقنية لحالي بدل ما إسألك{q} — بتأكد منها من الكود "
                          "وبمشي باللي موجود. قلّي إذا بدك غير.", lang))
    return out[0], out[1]


def brief_line(how: str, title: str, words: list, evidence: Optional[list] = None) -> str:
    """The planner-facing line on the planned steps of the goal (English). PURE."""
    said = "; ".join(f"«{w}»" for w in (words or [])[-3:] if w)
    ev = "; ".join(evidence or [])
    if how == NONE:
        return ("\n\nPlan point DROPPED (the decision-maker says it does not exist"
                + (f": {said}" if said else "") + f"): «{title}». Do not rely on it, do not wait "
                "for it and do not ask about it; any acceptance item that depended on it is "
                "shown by this step's own tests instead. Earlier lines on this brief about this "
                "point are void.")
    head = ("the decision-maker left it to Squad" if how == DELEGATE else
            "a technical detail — never an owner question")
    return (f"\n\nPlan point DECIDED by Squad ({head}): «{title}». Resolve it yourself from the "
            "code index and this step's own inventory of the repository, follow what exists in "
            "the code and keep the plan's approach where the code is silent; do not stop to ask "
            "the owner or to report back first."
            + (f" Code check: {ev}." if ev else "")
            + (f" The decision-maker's words on it: {said} — binding only where they name "
               "something concrete." if said and how != DELEGATE else "")
            + " Earlier lines on this brief about this point that assume a list, document or "
              "approval exists, or that ask to wait / report back, are void.")


def plan_for_answer(title: str, check: Optional[dict], answer: str, *, asks: int = 1) -> str:
    """What to do with an owner reply to a plan-point card: NONE (drop) | DELEGATE / CODE
    (Squad decides) | 'reask' (ONE simpler question) | '' (the old path). PURE."""
    intent = answer_intent(answer)
    if intent == NONE:
        return NONE
    if intent == DELEGATE:
        return DELEGATE
    if intent == UNCLEAR:
        if topic_kind(title, check) != BUSINESS or asks >= 1 + MAX_FOLLOWUPS:
            return CODE
        return "reask"
    return ""


def verdict(title: str, check: Optional[dict], words: list, *, ac_state: str = "",
            replan_state: str = "") -> str:
    """Re-reading a plan point with the owner's recorded words: NONE | DELEGATE | CODE |
    '' (leave it). PURE."""
    if ac_state in (DECIDED, DROPPED) or replan_state in _REPLAN_KEEP:
        return ""
    intents = [answer_intent(w) for w in words]
    if NONE in intents:
        return NONE
    if DELEGATE in intents:
        return DELEGATE
    if topic_kind(title, check) == CODE:
        return CODE
    if UNCLEAR in intents and len(words) >= 1 + MAX_FOLLOWUPS:
        return CODE
    return ""


# ── the plain-question pass: extra rules + checks under the flag ─────────

SYSTEM_EXTRA = """

More rules (the owner is not a programmer):
- NEVER ask the owner about code: field names or their values, data formats or the shape \
of a step / response, which class / endpoint / table / file / repository holds something, \
where code lives, which service does what, migrations, or who runs tests / checks. Squad \
settles those itself from its code index — put them in "settled" (plain words) instead.
- Ask ONLY a business choice the owner can answer from his knowledge of his product and \
customers, in plain words, with concrete options.
- If nothing really needs the owner, return "questions": [] and \
"decide": {"ar": "one plain line: what Squad decided", "en": "...", "answer": "one English \
sentence for the build team"}.
- An option must never take for granted that a list, document, file or approval exists \
unless KNOWN or DECIDED shows it; offer "Squad builds it from what already exists" instead.
- Write the Arabic texts fully in Arabic (product names may stay Latin)."""


def validate_extra(spec: dict, known: str = "") -> list:
    """The flag's extra checks on a plain-question spec. PURE."""
    errs: list = []
    if not isinstance(spec, dict):
        return errs
    qs = spec.get("questions") or []
    for qi, q in enumerate(qs if isinstance(qs, list) else []):
        if not isinstance(q, dict):
            continue
        qq = q.get("q") or {}
        for lang in ("ar", "en"):
            s = str((qq.get(lang) if isinstance(qq, dict) else qq) or "")
            if is_code(s) and not is_business(s):
                errs.append(f"questions[{qi}].q.{lang} asks the owner a code-level thing "
                            "(field / format / class / endpoint / table / where code lives / "
                            "who runs tests) — settle it yourself instead")
        for oi, o in enumerate(q.get("options") or []):
            lab = (o or {}).get("label") or {}
            txt = (" ".join([str(lab.get("ar") or ""), str(lab.get("en") or ""),
                             str((o or {}).get("answer") or "")]) if isinstance(lab, dict)
                   else f"{lab} {(o or {}).get('answer') or ''}")
            if presupposes(txt, known):
                errs.append(f"questions[{qi}].options[{oi}] takes for granted a list / document "
                            "/ approval that Squad's records don't show")
    return errs


def decide_spec_ok(spec: dict) -> bool:
    """A spec that says 'nothing needs the owner': questions [] + a usable decide. PURE."""
    if not isinstance(spec, dict) or spec.get("questions"):
        return False
    d = spec.get("decide") or {}
    ar, en = str(d.get("ar") or "").strip(), str(d.get("en") or "").strip()
    return bool(ar and en and re.search(r"[\u0600-\u06FF]", ar)
                and not re.search(r"[\u0600-\u06FF]", en))


def reask_raw(raw: str, answer: str) -> str:
    """The plain-question input for the ONE simpler re-ask after "I didn't understand"."""
    return (f"{raw}\n\nThe owner did not understand the previous card (his words: «{answer}»). "
            "Ask the SAME business choice again in much simpler everyday words, with 2-3 "
            "concrete options; if it is not a business choice, return questions [] + decide.")


# ── DB helpers (never raise) ─────────────────────────────────────────────

def _db():
    from initiatives import store  # noqa: PLC0415
    return store._db()


def _load(v) -> dict:
    if isinstance(v, dict):
        return v
    try:
        return json.loads(v) if v else {}
    except Exception as e:  # noqa: BLE001
        log.debug("owner_clarity_load_failed", error=str(e)[:120])
        return {}


_CLOSE_SQL = (
    "UPDATE decision_log SET raci_snapshot = (COALESCE(raci_snapshot, '{}'::jsonb) - 'queued') "
    "|| jsonb_build_object('self_closed', %s::jsonb), "
    "outcome = COALESCE(NULLIF(outcome, ''), %s), updated_at = now() "
    "WHERE id = %s AND tenant_id = %s AND status = 'proposed' AND decided_by IS NULL "
    "AND NOT COALESCE(raci_snapshot ? 'self_closed', false) RETURNING id, initiative_id")


def open_cards_for(tenant_id: str, iid: str, did: int) -> list:
    """Open owner cards about this plan point: its own question and every follow-up."""
    try:
        rows = _db().fetch_all(
            "SELECT id FROM decision_log WHERE tenant_id = %s AND initiative_id = %s AND "
            "status = 'proposed' AND NOT COALESCE(raci_snapshot ? 'self_closed', false) AND "
            "((subject_kind = 'assumption' AND subject_key = %s) OR (subject_kind = 'replan' "
            "AND subject_key LIKE %s)) ORDER BY id", (tenant_id, iid, str(did), f"{did}:%")) or []
        return [int(r["id"]) for r in rows]
    except Exception as e:  # noqa: BLE001
        log.warning("owner_clarity_open_cards_failed", error=str(e)[:200])
        return []


async def close_cards(tenant_id: str, iid: str, dids: list, line_en: str, line_ar: str) -> list:
    """Resolve these open owner cards in place (Squad settled the point): the row reads
    closed everywhere (raci_snapshot.self_closed + outcome — the status column is the
    owner's and stays), every copy of the card is edited to the note, the escalation timer
    stops. Returns the ids closed."""
    done: list = []
    for did in dids or []:
        try:
            payload = {"actor": "system", "reason": CLOSE_REASON, "check": "owner_clarity",
                       "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            row = _db().fetch_one(_CLOSE_SQL, (json.dumps(payload, ensure_ascii=False),
                                               "closed by Squad — " + line_en, int(did),
                                               tenant_id))
            if not row:
                continue
            from security import audit  # noqa: PLC0415
            audit.record(AUDIT_ACTION, tenant_id=tenant_id, actor="system", actor_name="squad",
                         target=str(did), project_id=iid, channel="system",
                         details={"reason": CLOSE_REASON})
            try:
                from initiatives import escalation  # noqa: PLC0415
                escalation.cancel_for_decision(tenant_id, int(did), reason=CLOSE_REASON)
            except Exception as e:  # noqa: BLE001
                log.debug("owner_clarity_escalation_failed", error=str(e)[:120])
            try:
                from initiatives import step_watch  # noqa: PLC0415
                await step_watch.close_cards(tenant_id, [int(did)], line_en, line_ar)
            except Exception as e:  # noqa: BLE001
                log.warning("owner_clarity_card_edit_failed", decision_id=did, error=str(e)[:160])
            done.append(int(did))
        except Exception as e:  # noqa: BLE001
            log.warning("owner_clarity_close_failed", decision_id=did, error=str(e)[:200])
    return done


def _append_brief(tenant_id: str, iid: str, mids: list, line: str) -> int:
    if not mids:
        return 0
    try:
        from security.secret_redactor import redact_text  # noqa: PLC0415
        rows = _db().fetch_all(
            "UPDATE epic_specs s SET brief = COALESCE(s.brief, '') || %s, updated_at = now() "
            "FROM epics e WHERE e.id = s.epic_id AND e.tenant_id = %s AND e.initiative_id = %s "
            "AND s.phase_id = ANY(%s) AND s.status = 'planned' RETURNING s.id",
            (redact_text(line), tenant_id, iid, [int(m) for m in mids])) or []
        return len(rows)
    except Exception as e:  # noqa: BLE001
        log.warning("owner_clarity_brief_failed", error=str(e)[:200])
        return 0


def card_topic(tenant_id: str, row: dict) -> dict:
    """{en, ar} — the plain step name the owner saw on the plan point's card (plain_q)."""
    try:
        from initiatives import store  # noqa: PLC0415
        ac = (_load(row.get("raci_snapshot")).get("acheck") or {})
        qid = int(ac.get("question_id") or 0)
        if not qid:
            return {}
        q = store.get_decision(tenant_id, qid) or {}
        step = ((_load(q.get("raci_snapshot")).get("plain_q") or {}).get("spec") or {}).get(
            "step") or {}
        return {k: str(step.get(k) or "").strip() for k in ("en", "ar")} if isinstance(
            step, dict) else {}
    except Exception as e:  # noqa: BLE001
        log.debug("owner_clarity_topic_failed", error=str(e)[:120])
        return {}


def settle_row(tenant_id: str, iid: str, row: dict, *, how: str, words: list,
               evidence: Optional[list] = None, topic: Optional[dict] = None,
               phrase_call=None) -> dict:
    """Record ONE plan point as decided by Squad (how = code | delegate) or dropped
    (how = none): the row (acheck + outcome), a line on the goal's planned steps, an open
    re-plan hold released. {did, state, how, line_en, line_ar}. Never raises."""
    try:
        from initiatives import assumption_check as ac_mod  # noqa: PLC0415
        from initiatives import replan_answer as ra  # noqa: PLC0415
        from initiatives import store  # noqa: PLC0415
        did = int(row["id"])
        fresh = store.get_decision(tenant_id, did) or row
        snap = _load(fresh.get("raci_snapshot"))
        ac = dict(snap.get("acheck") or {})
        if ac.get("state") in (DECIDED, DROPPED):
            return {}
        state = DROPPED if how == NONE else DECIDED
        title = str(fresh.get("title") or row.get("title") or "")
        words = [str(w)[:400] for w in words or [] if w]
        said: dict = {}
        try:
            from cost.context import project_scope  # noqa: PLC0415 — the line's LLM cost
            with project_scope(tenant_id=tenant_id, initiative_id=iid,
                               project_stage="execution"):
                said = phrase(how, title, words, call=phrase_call)
        except Exception as e:  # noqa: BLE001
            log.debug("owner_clarity_phrase_scope_failed", error=str(e)[:120])
        en, ar = decision_lines(how, title, topic if topic is not None else
                                card_topic(tenant_id, fresh), said)
        ac.update(state=state, how=how, by="squad", words=words[-4:],
                  decision={"en": en, "ar": ar}, settled_at=time.time())
        if evidence:
            ac["evidence"] = list(evidence)[:6]
        if how == NONE:
            outcome = "dropped — the decision-maker says it does not exist: " + "; ".join(
                words[-2:])
        else:
            outcome = ("decided by Squad (" + ("left to Squad by the decision-maker" if
                                               how == DELEGATE else "technical detail, not an "
                                               "owner question") + ")"
                       + ("; the decision-maker said: " + "; ".join(words[-2:]) if words else ""))
        ac_mod._set(tenant_id, did, ac, outcome)
        mids = [int(x) for x in ac.get("milestone_ids") or []]
        n = _append_brief(tenant_id, iid, mids, brief_line(how, title, words, evidence))
        st = dict(snap.get(ra.SNAP) or {})
        if st and st.get("state") not in _REPLAN_KEEP:
            if st.get("held"):
                ra._release(tenant_id, iid, st, f"owner_clarity:{how}")
            st.update(state="resolved", resolved_how=how, resolved_at=time.time())
            store.update_snapshot(tenant_id, did, {ra.SNAP: st})
        log.warning("project_plan_point_settled", tenant_id=tenant_id, initiative_id=iid,
                    assumption=did, how=how, state=state, steps=n)
        return {"did": did, "state": state, "how": how, "line_en": en, "line_ar": ar}
    except Exception as e:  # noqa: BLE001
        log.warning("owner_clarity_settle_failed", error=str(e)[:300])
        return {}


async def tell(tenant_id: str, ini: dict, settled: list) -> int:
    """ONE short message to the project's A, one line per settled plan point."""
    lines = [s for s in settled or [] if s.get("line_ar")]
    if not lines or not ini:
        return 0
    try:
        from initiatives import step_watch  # noqa: PLC0415
        en = "\n".join(f"• {s['line_en']}" for s in lines)
        ar = "\n".join(f"• {s['line_ar']}" for s in lines)
        return await step_watch.notice(tenant_id, ini, en, ar)
    except Exception as e:  # noqa: BLE001
        log.warning("owner_clarity_tell_failed", error=str(e)[:200])
        return 0


def _tick(tenant_id: str, iid: str, key: str) -> None:
    try:
        from initiatives import execution  # noqa: PLC0415
        execution.schedule_tick(tenant_id, iid, key=key)
    except Exception as e:  # noqa: BLE001
        log.debug("owner_clarity_tick_failed", error=str(e)[:120])


async def settle(tenant_id: str, ini: dict, row: dict, *, how: str, words: list,
                 evidence: Optional[list] = None, send: bool = True,
                 notify: bool = True) -> dict:
    """settle_row + the plan point's open cards closed in place + one line to the owner
    + a project tick. Never raises."""
    import asyncio  # noqa: PLC0415
    try:
        iid = ini["id"]
        res = await asyncio.to_thread(settle_row, tenant_id, iid, row, how=how, words=words,
                                      evidence=evidence)
        if not res:
            return {}
        if send:
            open_ids = await asyncio.to_thread(open_cards_for, tenant_id, iid, int(row["id"]))
            if open_ids:
                res["closed"] = await close_cards(
                    tenant_id, iid, open_ids,
                    "✅ Squad settled this itself — no answer needed. " + res["line_en"],
                    "✅ حسمتها لحالي — ما في داعي تجاوب. " + res["line_ar"])
            if notify:
                res["told"] = await tell(tenant_id, ini, [res])
        _tick(tenant_id, iid, f"clarity:{row['id']}:{how}")
        return res
    except Exception as e:  # noqa: BLE001
        log.warning("owner_clarity_settle_async_failed", error=str(e)[:300])
        return {}


def owner_words(tenant_id: str, row: dict) -> list:
    """Every reply the owner gave about this plan point, oldest first: the plan-point card,
    the re-plan answer + notes and the answered follow-up cards (the product's records)."""
    snap = _load(row.get("raci_snapshot"))
    ac, st = snap.get("acheck") or {}, snap.get("replan") or {}
    words: list = []
    for w in [ac.get("answer"), st.get("answer"), *(st.get("notes") or [])]:
        w = " ".join(str(w or "").split())
        if w and w not in words:
            words.append(w)
    try:
        rows = _db().fetch_all(
            "SELECT outcome FROM decision_log WHERE tenant_id = %s AND initiative_id = %s AND "
            "status = 'active' AND subject_kind = 'replan' AND subject_key LIKE %s ORDER BY id",
            (tenant_id, row.get("initiative_id") or "", f"{int(row['id'])}:%")) or []
        for r in rows:
            o = str(r.get("outcome") or "")
            if o.startswith("answer: "):
                w = " ".join(o[len("answer: "):].split())
                if w and w not in words:
                    words.append(w)
    except Exception as e:  # noqa: BLE001
        log.debug("owner_clarity_words_failed", error=str(e)[:160])
    return words


def _rows(tenant_id: str, iid: str) -> list:
    return _db().fetch_all(
        "SELECT id, initiative_id, title, raci_snapshot FROM decision_log WHERE tenant_id = %s "
        "AND initiative_id = %s AND decision_type = 'plan_assumption' AND status = 'active' "
        "AND raci_snapshot ? 'acheck' ORDER BY id", (tenant_id, iid)) or []


async def reevaluate(tenant_id: str, ini: dict, *, settled: bool = False, send: bool = True,
                     only: Optional[Iterable[int]] = None) -> dict:
    """The project's plan points re-read through these rules with the owner's RECORDED
    words. settled=False (every tick): only points still waiting on the owner (asked, or a
    re-plan follow-up / given-up chain); settled=True (ops, once, for a live case): the
    answered ones too. ONE message to the owner for all of them. Never raises."""
    import asyncio  # noqa: PLC0415
    out: dict = {"settled": []}
    try:
        if not enabled(tenant_id):
            return out
        rows = await asyncio.to_thread(_rows, tenant_id, ini["id"])
        keep = {int(x) for x in only or []}
        done = []
        for r in rows:
            if keep and int(r["id"]) not in keep:
                continue
            snap = _load(r.get("raci_snapshot"))
            ac, st = snap.get("acheck") or {}, snap.get("replan") or {}
            waiting = ac.get("state") == "asked" or st.get("state") in ("followup", "gave_up")
            if not (waiting or (settled and ac.get("state") == "answered")):
                continue
            words = await asyncio.to_thread(owner_words, tenant_id, r)
            v = verdict(str(r.get("title") or ""), ac.get("check"), words,
                        ac_state=ac.get("state") or "", replan_state=st.get("state") or "")
            if not v:
                continue
            res = await settle(tenant_id, ini, r, how=v, words=words, send=send, notify=False)
            if res:
                done.append(res)
        if done and send:
            out["told"] = await tell(tenant_id, ini, done)
        out["settled"] = [{k: x.get(k) for k in ("did", "state", "how", "closed")} for x in done]
    except Exception as e:  # noqa: BLE001
        log.warning("owner_clarity_reevaluate_failed", initiative_id=(ini or {}).get("id"),
                    error=str(e)[:300])
    return out


__all__ = ["BUSINESS", "CODE", "DELEGATE", "MAX_FOLLOWUPS", "NONE", "OPEN", "SYSTEM_EXTRA",
           "UNCLEAR", "answer_intent", "brief_line", "card_topic", "close_cards", "decide_spec_ok",
           "decision_lines", "enabled", "headline", "phrase", "phrase_ok", "is_business", "is_code", "no_cut",
           "owner_words", "plan_for_answer", "presupposes", "reask_raw", "reevaluate", "settle",
           "settle_row", "tell", "topic_kind", "validate_extra", "verdict"]
