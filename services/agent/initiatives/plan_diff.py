"""initiatives/plan_diff.py — nothing disappears from a plan silently.

Owner audit 2026-10-29 (Acme Funnels forensics §1.3 / §5.2): after a
decision change Squad drafted FOUR plans in 2 min 29 s (#193/#196/#198 auto-
withdrawn), and the approved #199 had silently lost the design-system milestone
(present in the approved #165 and in #193/#196), publish / preview and
edit / delete funnel. Nobody was shown what the replan removed.

Every new / re-drafted plan is compared with what the owner last saw or approved:

  baseline   the last APPROVED (or last SHOWN) plan + every draft written after it
             (withdrawn drafts included — what they promised counts too) + the
             project sheet (scope / decisions / constraints).
  items      a deterministic, language-aware (EN + AR) "capability" extraction from
             every milestone (title, outcome, acceptance criteria, step titles):
             design system, publish, preview, integration, sign-in, isolation, tests
             (object-free) and create / list / edit / delete / generate / compose
             <object> (funnel / step / page …, from the project's own nouns).
  dropped    capabilities of the baseline the new plan no longer has (each with
             where it was: «approved plan» / «a withdrawn draft» / «the sheet»).
  added /    new milestones, and milestones kept under the same name whose
  changed    criteria lost or gained capabilities (shown, no ack needed).

A plan with dropped items gets ONE card BEFORE the plan card («🧾 هاي الشغلات
طارت / انضافت / تغيّرت») — an architecture-style question (subject 'architecture',
key 'plandiff:<plan id>:<n>') in the project's one-at-a-time queue. The owner
decides per item («رجّع 1، 3 · احذف 2 · الباقي احذفه») or drops all (✅ = "drop all
listed"). approve_plan refuses while any dropped item is undecided. Kept items are
written into charter_json.plan_diff.keep and the plan is redrafted on that explicit
owner request; a draft that still misses a kept item fails validation. Dropped
items are remembered (charter_json.plan_diff.dropped) and never asked again.

PURE functions are unit-tested; DB helpers never raise.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

KEY_PREFIX = "plandiff:"
SUBJECT = "architecture"
DTYPE = "technical_approach"
STATE_KEY = "plan_diff"
MAX_ON_CARD = 12


def enabled() -> bool:
    return True


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


# ── words (PURE) ─────────────────────────────────────────────────────────

_AR_PREFIX = ("وال", "بال", "لل", "فال", "كال", "ال", "و", "ب", "ل", "ف")
_AR_SUFFIX = ("اتها", "اتهم", "اتك", "اتي", "ات", "تها", "تك", "ته", "ها", "هم", "كم", "ين", "ون",
              "ة", "ه", "ك", "ي")
_EN_STOP = frozenset("""a an the and or of to in on for with from by your you their its it is are be
can as at into new existing own all only each every this that these those via using""".split())
_AR_STOP = frozenset("""في من على الى إلى عن مع بدون دون بعد قبل كل هذا هذه هاد اللي التي الذي
او أو و ثم لما ما لا مش بس كمان عبر داخل خلال بين حتى إذا اذا تقدر يقدر تشوف يشوف""".split())
# attribute words skipped between an action and its object ("تغيير اسم القمع")
_ATTR = frozenset("""name text title content status order state details اسم نص عنوان محتوى
حال ترتيب تفاصيل""".split())
_PREP = frozenset("""in on from to with by for at into via of في من على عن مع الى إلى عبر داخل لـ
بين""".split())
# AI / tool words are never the object of an action
_TOOL = frozenset("""ai magic block service ذكاء اصطناعي ماجيك""".split())


def norm(word: str) -> str:
    """One normalized token: lower-case, Arabic prefixes / suffixes / diacritics off,
    English plural off. PURE."""
    w = re.sub(r"[\u064b-\u0652\u0640]", "", (word or "").lower())
    w = w.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    if re.match(r"^[\u0600-\u06ff]+$", w):
        for p in _AR_PREFIX:
            if w.startswith(p) and len(w) - len(p) >= 3:
                w = w[len(p):]
                break
        for _ in range(2):
            for s in _AR_SUFFIX:
                if w.endswith(s) and len(w) - len(s) >= 3:
                    w = w[:-len(s)]
                    break
        return w
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def tokens(text: str) -> list:
    """Words (Arabic letters only — «،» / «؛» are punctuation, never part of a word)."""
    return re.findall(r"[A-Za-z][A-Za-z0-9_-]*|[\u0621-\u063a\u0641-\u064a\u064b-\u0652\u0670-\u06d3]+",
                      text or "")


_NEG_RX = re.compile(r"^(not|never|no|cannot|can't|cant|without|won't|doesn't|don't|ما|لا|مش|"
                     r"بدون|دون|ممنوع|غير)$", re.I)


def _act_of(w: str) -> Optional[str]:
    """The action a word names — «وتولّد» / «فتعدّل» / «والحذف» too. PURE."""
    cands = [w]
    for p in ("وال", "فال", "ال", "و", "ف"):
        if w.startswith(p) and len(w) - len(p) >= 3:
            cands.append(w[len(p):])
    for c in cands:
        for a, rx in _ACT.items():
            if rx.match(c):
                return a
    return None


# ── capabilities (PURE) ──────────────────────────────────────────────────

# object-free capabilities: the whole line says it
_FREE = {
    "design": re.compile(
        r"(design[- ]?system|design tokens?|look(s)? (and behave )?like|same (colou?rs|look)|"
        r"colou?rs?,? (and )?fonts|\bbrand(ing)?\b|نظام (ال)?تصميم|تصميم مطابق|الالوان والخطوط|"
        r"الألوان والخطوط|ألوان وخطوط|نفس (ال)?(الوان|ألوان|شكل)|بنفس شكل|نفس الشكل|"
        r"شكل (ال)?صفحات مطابق|مطابق(ة)? (ل)?شكل|الهوية البصرية)", re.I),
    "publish": re.compile(r"(\b(un)?publish\w*|public link|نشر|تنشر|ينشر|منشور|النشر)", re.I),
    "preview": re.compile(r"(\bpreview\w*|معاين\w*|تعاين\w*|يعاين\w*)", re.I),
    "integration": re.compile(
        r"(integrat\w*|embedded? (in|into)|inside the main app|parent (product|projects?)|"
        r"المشاريع الام|المشاريع الأم|المنتج الأم|المنتج الام|المنتج الرئيسي|المنتج الأساسي|"
        r"داخل (ال)?تطبيق(ك)? الرئيسي|مدمج\w*|ندمج|دمج)", re.I),
    "signin": re.compile(r"(sign(s|ing)? in|log ?in|auth server|تسجيل (ال)?دخول|تسجّل دخول|"
                         r"تسجل دخول|تسجّل الدخول|تسجل الدخول)", re.I),
    "isolation": re.compile(r"(isolat\w*|only (their|your) own|another academy|other academ\w*|"
                            r"عزل|معزول\w*|أكاديمية (ثانية|أخرى|اخرى|تانية)|اكاديمية (ثانية|أخرى))",
                            re.I),
    "e2e_test": re.compile(r"(end[- ]to[- ]end|من البداية (لل|إلى ال|الى ال)نهاية|اختبار كامل|"
                           r"الاختبار المستقل|tests? pass|الاختبارات الآلية)", re.I),
}
# actions that take an object
_ACT = {
    "create": re.compile(r"^(create|creat\w*|add|adds|adding|انشاء|إنشاء|تنشئ|ينشئ|نشئ|انشئ|"
                         r"اضافة|إضافة|تضيف|يضيف|نضيف|تبني|بناء)$", re.I),
    "list": re.compile(r"^(list|lists|listing|قائمة|قائمه|قائمت)$", re.I),
    "edit": re.compile(r"^(edit\w*|renam\w*|reorder\w*|updat\w*|modif\w*|تعديل|تعدل|تعدّل|يعدل|"
                       r"يعدّل|تتعدل|تتعدّل|تحرير|تحرر|تغيير|تغير|تغيّر|يغير)$", re.I),
    "delete": re.compile(r"^(delet\w*|remov\w*|حذف|تحذف|يحذف|تتحذف|ينحذف|محذوف|ازالة|إزالة|مسح|"
                         r"تمسح)$", re.I),
    "generate": re.compile(r"^(generat\w*|توليد|تولد|تولّد|يولد|يولّد|مولدة|مولّدة|مولد)$", re.I),
    "compose": re.compile(r"^(compos\w*|تركيب|يركب|يركّب|مركبة)$", re.I),
}
_GENERIC_OBJECTS = {"page": "page", "صفح": "page", "step": "step", "خطو": "step", "form": "form",
                    "نموذج": "form"}
FREE_LABEL = {
    "design": ("🎨 the product's design system (colours, fonts, buttons, forms)",
               "🎨 نظام التصميم تبع المنتج (الألوان والخطوط والأزرار والنماذج)"),
    "publish": ("📢 publish (a public link for visitors)", "📢 النشر (رابط عام للزوار)"),
    "preview": ("👁️ preview as a visitor", "👁️ المعاينة متل ما بيشوفها الزائر"),
    "integration": ("🔗 integration into the parent product", "🔗 الدمج بالمنتج الأم"),
    "signin": ("🔐 sign-in", "🔐 تسجيل الدخول"),
    "isolation": ("🧱 isolation between academies", "🧱 العزل بين الأكمي"),
    "e2e_test": ("🧪 an end-to-end test", "🧪 اختبار كامل من البداية للنهاية"),
}
ACT_LABEL = {"create": ("➕ create", "➕ إنشاء"), "list": ("📋 list of", "📋 قائمة"),
             "edit": ("✏️ edit", "✏️ تعديل"), "delete": ("🗑️ delete", "🗑️ حذف"),
             "generate": ("✨ generate", "✨ توليد"), "compose": ("🧩 compose", "🧩 تركيب")}


def object_vocab(texts: Iterable[str]) -> dict:
    """{normalized noun: surface word} the project talks about: the generic page /
    step / form + the request's own nouns (the goal / name). PURE."""
    out = dict(_GENERIC_OBJECTS)
    for txt in texts or ():
        for w in tokens(txt):
            n = norm(w)
            if len(n) < 3 or n in _EN_STOP or n in _AR_STOP or n in _TOOL or n in _ATTR:
                continue
            if _act_of(w):
                continue
            out.setdefault(n, w)
    return out


def _canon_obj(n: str) -> str:
    return _GENERIC_OBJECTS.get(n, n)


def caps_of(text: str, vocab: dict) -> dict:
    """{cap key: surface} of ONE line. Object actions take the FIRST content word
    after the verb (attribute words like «اسم» skipped) and only when it is a
    project noun — «حذف قاعدة القمعات» is about a database, never «delete funnel».
    PURE."""
    out: dict = {}
    for cap, rx in _FREE.items():
        if rx.search(text or ""):
            out[cap] = cap
    toks = tokens(text)
    for i, w in enumerate(toks):
        act = _act_of(w)
        if not act:
            continue
        if any(_NEG_RX.match(x) for x in toks[max(0, i - 4):i]):
            continue    # «أكاديمية ثانية ما تقدر تعدّل القمعة» is NOT an edit feature
        for nxt in toks[i + 1:i + 4]:
            n = norm(nxt)
            if nxt.lower() in _PREP:
                break       # «الصفحة المولدة في القمع» — after a preposition it's a place
            if n in _ATTR or n in _EN_STOP or n in _AR_STOP or len(n) < 2:
                continue
            if n in vocab and n not in _TOOL and not (act == "list" and n in _GENERIC_OBJECTS):
                out[f"{act}:{_canon_obj(n)}"] = nxt
            break
    return out


def milestone_lines(m: dict) -> list:
    return [str(x) for x in ([m.get("title"), m.get("outcome")] + list(m.get("acceptance") or [])
                             + [s.get("title") for s in m.get("specs") or []]) if x]


def plan_milestones(plan: dict) -> list:
    return [m for f in (plan or {}).get("features") or [] for m in f.get("milestones") or []]


def plan_caps(plan: dict, vocab: dict) -> dict:
    """{cap: {"surface", "milestones": [titles], "lines"}} over every milestone. PURE."""
    out: dict = {}
    for m in plan_milestones(plan):
        for ln in milestone_lines(m):
            for cap, surf in caps_of(ln, vocab).items():
                d = out.setdefault(cap, {"surface": surf, "milestones": [], "lines": []})
                t = str(m.get("title") or "")[:160]
                if t and t not in d["milestones"]:
                    d["milestones"].append(t)
                if ln[:200] not in d["lines"] and len(d["lines"]) < 3:
                    d["lines"].append(ln[:200])
    return out


def sheet_lines(charter: dict) -> list:
    c = charter or {}
    return [str(x) for k in ("scope_in", "decisions", "constraints") for x in (c.get(k) or [])
            if x]


def _jac(a: str, b: str) -> float:
    ta = {norm(w) for w in tokens(a)} - _AR_STOP - _EN_STOP
    tb = {norm(w) for w in tokens(b)} - _AR_STOP - _EN_STOP
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def cap_label(cap: str, surface: str, lang: str) -> str:
    if cap in FREE_LABEL:
        en, ar = FREE_LABEL[cap]
        return _t(en, ar, lang)
    act = cap.partition(":")[0]
    en, ar = ACT_LABEL.get(act, (act, act))
    return f"{_t(en, ar, lang)} {surface}".strip()


def diff(new_plan: dict, baseline: list, *, charter: Optional[dict] = None,
         vocab_texts: Iterable[str] = (), decided: Iterable[str] = ()) -> dict:
    """PURE. baseline = [{"id", "kind": approved|shown|withdrawn|draft, "plan", "at",
    "reason"}]. → {dropped: [{n, cap, surface, sources:[{kind, id, milestone, line}]}],
    added: [...], changed: [...], withdrawn: [...]}. decided = cap keys the owner
    already decided to drop (never listed again)."""
    vocab = object_vocab(list(vocab_texts))
    new_caps = plan_caps(new_plan, vocab)
    skip = set(decided or ())
    dropped: dict = {}
    order = sorted(baseline, key=lambda b: (b.get("kind") not in ("approved", "shown"),
                                            -int(b.get("id") or 0)))
    for b in order:
        for cap, d in plan_caps(b.get("plan") or {}, vocab).items():
            if cap in new_caps or cap in skip:
                continue
            e = dropped.setdefault(cap, {"cap": cap, "surface": d["surface"], "sources": []})
            e["sources"].append({"kind": b.get("kind") or "draft", "id": int(b.get("id") or 0),
                                 "milestone": (d["milestones"] or [""])[0],
                                 "line": (d["lines"] or [""])[0]})
    for ln in sheet_lines(charter or {}):
        for cap, surf in caps_of(ln, vocab).items():
            if cap in new_caps or cap in skip:
                continue
            e = dropped.setdefault(cap, {"cap": cap, "surface": surf, "sources": []})
            e["sources"].append({"kind": "sheet", "id": 0, "milestone": "", "line": ln[:200]})
    # object-free capabilities first (design / publish / …), then by how many plans had it
    items = sorted(dropped.values(), key=lambda e: (e["cap"] not in _FREE, -len(e["sources"]),
                                                     e["cap"]))
    for i, e in enumerate(items, 1):
        e["n"] = i
    ref = next((b for b in order if b.get("kind") in ("approved", "shown")), None) or \
        (order[0] if order else None)
    added, changed = [], []
    if ref:
        old_ms = plan_milestones(ref.get("plan") or {})
        for m in plan_milestones(new_plan):
            best = max(old_ms, key=lambda o: _jac(o.get("title") or "", m.get("title") or ""),
                       default=None)
            score = _jac(best.get("title") or "", m.get("title") or "") if best else 0.0
            if score < 0.34:
                added.append({"milestone": str(m.get("title") or "")[:160]})
                continue
            a0 = {c for ln in milestone_lines(best) for c in caps_of(ln, vocab)}
            a1 = {c for ln in milestone_lines(m) for c in caps_of(ln, vocab)}
            if a0 != a1:
                changed.append({"milestone": str(m.get("title") or "")[:160],
                                "lost": sorted(a0 - a1), "gained": sorted(a1 - a0)})
    return {"dropped": items, "added": added, "changed": changed,
            "withdrawn": [{"id": int(b.get("id") or 0), "at": b.get("at"),
                           "reason": b.get("reason") or ""}
                          for b in baseline if b.get("kind") == "withdrawn"]}


# ── the card (PURE) ──────────────────────────────────────────────────────

_SRC = {"approved": ("the approved plan", "الخطة المعتمدة"),
        "shown": ("the plan you were shown", "الخطة اللي انعرضت عليك"),
        "withdrawn": ("a withdrawn draft", "مسودة انسحبت"),
        "draft": ("an earlier draft", "مسودة قبل"),
        "sheet": ("the project sheet", "ورقة المشروع")}


def _src_line(e: dict, lang: str) -> str:
    seen, parts = set(), []
    for s in e["sources"]:
        k = s["kind"]
        if k in seen:
            continue
        seen.add(k)
        en, ar = _SRC.get(k, (k, k))
        where = s.get("milestone") or s.get("line") or ""
        parts.append(_t(en, ar, lang) + (f" «{where[:90]}»" if where else ""))
    n_w = sum(1 for s in e["sources"] if s["kind"] == "withdrawn")
    tail = _t(f" (+{n_w - 1} more drafts)", f" (+{n_w - 1} مسودات كمان)", lang) if n_w > 1 else ""
    return " · ".join(parts) + tail


_REASONS = (
    ("before the architecture answers", "written before your answers to the open questions",
     "انكتبت قبل أجوبتك على الأسئلة المفتوحة"),
    ("architecture answered", "you answered the architecture questions",
     "جاوبت على أسئلة المعمارية"),
    ("start check answered", "you answered the start cards", "جاوبت على كروت البداية"),
    ("a decision changed", "you changed a decision", "غيّرت قرار"),
    ("replaced by a newer draft", "replaced by a newer draft", "إجت مسودة أحدث بدالها"),
    ("kept dropped items", "you asked to keep items it had dropped",
     "طلبت ترجّع شغلات كانت طايرة منها"),
)


def reason_text(reason: str, lang: str) -> str:
    r = (reason or "").lower()
    for key, en, ar in _REASONS:
        if key in r:
            return _t(en, ar, lang)
    return (reason or "")[:120] or _t("withdrawn by Squad", "سحبتها Squad", lang)


def withdrawn_lines(rows: list, lang: str) -> list:
    """«↩️ قبل هالخطة انسحبت N مسودات — السبب: …» (never silent). PURE."""
    if not rows:
        return []
    reasons: list = []
    for r in rows:
        why = reason_text(r.get("reason") or "", lang)
        if why not in reasons:
            reasons.append(why)
    n = len(rows)
    ar_n = "مسودة وحدة" if n == 1 else "مسودتين" if n == 2 else f"{n} مسودات"
    return [_t(f"↩️ {n} earlier draft(s) were withdrawn before this plan — why: "
               + "; ".join(reasons[:3]),
               f"↩️ قبل هالخطة انسحبت {ar_n} — السبب: " + "؛ ".join(reasons[:3]), lang)]


def card(d: dict, lang: str, *, name: str = "") -> dict:
    """The «🧾 هاي الشغلات طارت / انضافت / تغيّرت» card. PURE."""
    items = d["dropped"]
    lines = [_t(f"🧾 Project '{name}': the new plan DROPS {len(items)} thing(s) — decide each one",
                f"🧾 مشروع «{name}»: هاي الشغلات طارت من الخطة الجديدة ({len(items)}) — قرّر بكل وحدة",
                lang)]
    for e in items[:MAX_ON_CARD]:
        lab = e.get("_label") or cap_label(e["cap"], e["surface"], lang)
        lines.append(f"{e['n']}. {lab} — " + _t("was in: ", "كانت ب", lang) + _src_line(e, lang))
    if len(items) > MAX_ON_CARD:
        lines.append(_t(f"… +{len(items) - MAX_ON_CARD} more (🔎 details)",
                        f"… +{len(items) - MAX_ON_CARD} كمان (🔎 التفاصيل)", lang))
    if d.get("added"):
        lines.append(_t("➕ Added: ", "➕ انضافت: ", lang)
                     + " · ".join(f"«{a['milestone'][:70]}»" for a in d["added"][:4]))
    if d.get("changed"):
        lines.append(_t("🔁 Changed: ", "🔁 تغيّرت: ", lang)
                     + " · ".join(f"«{c['milestone'][:70]}»" for c in d["changed"][:4]))
    lines += withdrawn_lines(d.get("withdrawn") or [], lang)
    lines.append(_t("💡 ✅ OK = drop all the listed items on purpose. ✏️ Change = say which to keep "
                    "(e.g. «keep 1, 3, drop the rest») — I'll redraft the plan with them.",
                    "💡 ✅ موافق = كلهم بيطيروا عن قصد. ✏️ غيّر = قلّي شو بدك نرجّع (مثلاً «رجّع 1 و3 "
                    "والباقي احذفه») — وبعيد كتابة الخطة فيهن.", lang))
    det = []
    for e in items:
        det.append(f"{e['n']}. " + (e.get("_label") or cap_label(e["cap"], e["surface"], lang)))
        for s in e["sources"][:6]:
            en, ar = _SRC.get(s["kind"], (s["kind"], s["kind"]))
            det.append(f"   - {_t(en, ar, lang)}: {s.get('milestone') or ''} — "
                       f"{s.get('line') or ''}")
    for c in d.get("changed") or []:
        det.append(f"🔁 {c['milestone']}: -{', '.join(c['lost']) or '∅'} "
                   f"+{', '.join(c['gained']) or '∅'}")
    return {"text": "\n".join(lines), "details": "\n".join(det)[:12000],
            "label": _t("🧾 Plan changes", "🧾 تغييرات الخطة", lang)}


# ── the owner's answer (PURE) ────────────────────────────────────────────

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
_KEEP_RX = re.compile(r"(keep|restore|bring back|put back|رجّع|رجع|ارجع|إرجاع|خلّي|خلي|ابقي|أبقي|"
                      r"بدي)", re.I)
_DROP_RX = re.compile(r"(drop|remove|delete|احذف|إحذف|شيل|طيّر|طير|ما بدي|مش لازم|بلاها)", re.I)
_ALL_RX = re.compile(r"(\ball\b|everything|the rest|الكل|كلهم|كلها|الباقي|الباقيين|الباقين)",
                     re.I)


def parse_answer(answer: str, numbers: Iterable[int]) -> dict:
    """{keep: [n], drop: [n], undecided: [n]} from the owner's words. ✅ (an 'ok'
    answer) = drop all. «رجّع 1 و3 والباقي احذفه» / «keep 2, drop 1 and 3» /
    «keep all». PURE."""
    nums = [int(n) for n in numbers]
    from initiatives import architecture  # noqa: PLC0415
    if architecture.accepted(answer or ""):
        return {"keep": [], "drop": nums, "undecided": []}
    text = (answer or "").translate(_AR_DIGITS)
    text = re.sub(r"\s+(?:و|and|but|بس)\s*(?=(?:ال)?(?:باقي|رجّع|رجع|احذف|شيل|keep|drop|the rest|"
                  r"rest)\b)", " ؛ ", text)
    text = re.sub(r"\s+و(?=(?:ال)?باقي)", " ؛ ", text)
    keep, drop = set(), set()
    rest_to, mode = "", ""
    for cl in re.split(r"[.؛;\n]|،|,(?!\s*\d)", text):
        if not cl or not cl.strip():
            continue
        k, d = bool(_KEEP_RX.search(cl)), bool(_DROP_RX.search(cl))
        if k and not d:
            mode = "keep"
        elif d and not k:
            mode = "drop"
        ns = {int(x) for x in re.findall(r"(?<!\d)(\d{1,2})(?!\d)", cl)} & set(nums)
        if _ALL_RX.search(cl) and not ns and mode:
            rest_to = mode
            continue
        if mode == "keep":
            keep |= ns
        elif mode == "drop":
            drop |= ns
    drop -= keep
    if rest_to:
        for n in nums:
            if n not in keep and n not in drop:
                (keep if rest_to == "keep" else drop).add(n)
    return {"keep": sorted(keep), "drop": sorted(drop),
            "undecided": [n for n in nums if n not in keep and n not in drop]}


def keep_problems(plan: dict, keep: dict, vocab_texts: Iterable[str] = ()) -> list:
    """Validation: every item the owner KEPT must be in the plan. PURE."""
    if not keep:
        return []
    have = plan_caps(plan, object_vocab(list(vocab_texts)))
    return [f"the decision-maker asked to KEEP «{v.get('label') or k}» (an earlier draft had "
            f"dropped it) — the plan must include it" for k, v in keep.items() if k not in have]


def redraft_note(kept: list) -> str:
    return ("The decision-maker reviewed what the previous draft DROPPED and asked to KEEP these "
            "(binding — the plan must include each one): " + "; ".join(
                f"{e.get('label')} (was in: {e.get('where')})" for e in kept))[:2000]


# ── DB (never raise) ─────────────────────────────────────────────────────

def _db():
    from initiatives import store  # noqa: PLC0415
    return store._db()


def _load(v):
    from initiatives import store  # noqa: PLC0415
    return store._load(v)


def state(ini: dict) -> dict:
    cj = (ini or {}).get("charter_json") or {}
    cj = cj if isinstance(cj, dict) else (_load(cj) or {})
    st = cj.get(STATE_KEY) if isinstance(cj, dict) else None
    return dict(st) if isinstance(st, dict) else {}


def _save_state(tenant_id: str, iid: str, st: dict) -> None:
    from initiatives import store  # noqa: PLC0415
    store.save_charter_key(tenant_id, iid, STATE_KEY, st)


def plan_rows(tenant_id: str, iid: str) -> list:
    """Every plan_approval row of the project, oldest first."""
    rows = _db().fetch_all(
        "SELECT id, status, outcome, decided_by, decided_at, created_at, body, raci_snapshot "
        "FROM decision_log WHERE tenant_id = %s AND initiative_id = %s AND "
        "decision_type = 'plan_approval' ORDER BY id", (tenant_id, iid)) or []
    for r in rows:
        r["body_json"] = _load(r.get("body")) or {}
        r["raci_snapshot"] = _load(r.get("raci_snapshot")) or {}
    return rows


def classify_row(r: dict) -> str:
    """approved | shown | withdrawn | draft (PURE)."""
    if r.get("decided_by") and r.get("decided_at") and r.get("status") in ("active", "superseded"):
        return "approved"
    snap = r.get("raci_snapshot") or {}
    if (snap.get("asked") or {}).get("sent") or snap.get("plan_shown"):
        return "shown"
    if str(r.get("outcome") or "").startswith("withdrawn by system"):
        return "withdrawn"
    return "draft"


def baseline_from(rows: list, new_id: int) -> list:
    """PURE: the last approved / shown plan before new_id + every draft after it."""
    prev = [r for r in rows if int(r["id"]) < int(new_id)]
    ref_idx = None
    for i, r in enumerate(prev):
        if classify_row(r) in ("approved", "shown"):
            ref_idx = i
    out = []
    for r in prev[ref_idx if ref_idx is not None else 0:]:
        oc = str(r.get("outcome") or "")
        out.append({"id": int(r["id"]), "kind": classify_row(r),
                    "plan": (r.get("body_json") or {}).get("plan") or {},
                    "at": str(r.get("created_at") or "")[:19],
                    "reason": oc[len("withdrawn by system: "):]
                    if oc.startswith("withdrawn by system") else ""})
    return out


def vocab_texts(ini: dict, charter: Optional[dict] = None) -> list:
    return [ini.get("goal") or "", ini.get("name") or "", (charter or {}).get("goal") or ""]


def compute(tenant_id: str, ini: dict, plan: dict, decision_id: int,
            charter: Optional[dict] = None) -> dict:
    """The diff of a NEW draft against the baseline. {} on error / disabled."""
    try:
        base = baseline_from(plan_rows(tenant_id, ini["id"]), decision_id)
        decided = set((state(ini).get("dropped") or {}).keys())
        return diff(plan, base, charter=charter or {}, vocab_texts=vocab_texts(ini, charter),
                    decided=decided)
    except Exception as e:
        log.warning("plan_diff_compute_failed", initiative_id=ini.get("id"), error=str(e)[:300])
        return {}


def open_for(tenant_id: str, iid: str) -> list:
    try:
        return _db().fetch_all(
            "SELECT id, subject_key FROM decision_log WHERE tenant_id = %s AND initiative_id = %s "
            "AND status = 'proposed' AND subject_kind = %s AND subject_key LIKE %s",
            (tenant_id, iid, SUBJECT, KEY_PREFIX + "%")) or []
    except Exception as e:
        log.warning("plan_diff_open_failed", error=str(e)[:200])
        return []


def pending_for_plan(ini: dict, decision_id: int) -> list:
    """Dropped items of this plan the owner has not decided yet."""
    st = state(ini)
    p = st.get("pending") or {}
    if int(p.get("plan") or 0) != int(decision_id or 0):
        return []
    done = set((st.get("dropped") or {}).keys()) | set((st.get("keep") or {}).keys())
    return [e for e in p.get("items") or [] if e.get("cap") not in done]


def approval_problems(tenant_id: str, iid: str, decision_id: int, plan: dict) -> list:
    """approve_plan: dropped items still undecided, or a kept item still missing."""
    try:
        from initiatives import store  # noqa: PLC0415
        ini = store.get(tenant_id, iid) or {}
        out = []
        if open_for(tenant_id, iid) or pending_for_plan(ini, decision_id):
            out.append("plan_drops_open")
        out += keep_problems(plan, state(ini).get("keep") or {}, vocab_texts(ini))
        return out
    except Exception as e:
        log.warning("plan_diff_approval_failed", initiative_id=iid, error=str(e)[:200])
        return []


def validation_problems(ini: dict, plan: dict) -> list:
    try:
        return keep_problems(plan, state(ini).get("keep") or {}, vocab_texts(ini))
    except Exception as e:
        log.debug("plan_diff_validation_failed", error=str(e)[:160])
        return []


def summary_lines(d: dict, lang: str, decided: Optional[dict] = None) -> list:
    """For the plan card itself: what the owner agreed to drop, the withdrawn
    drafts, what is new. PURE."""
    out = []
    if decided:
        out.append(_t("🧾 Dropped on purpose (your decision): ",
                      "🧾 طارت عن قصد (قرارك): ", lang)
                   + " · ".join(str(v.get("label") or k) for k, v in list(decided.items())[:6]))
    out += withdrawn_lines((d or {}).get("withdrawn") or [], lang)
    if (d or {}).get("added"):
        out.append(_t("➕ New in this plan: ", "➕ جديد بهالخطة: ", lang)
                   + " · ".join(f"«{a['milestone'][:60]}»" for a in d["added"][:4]))
    return out


async def ask(tenant_id: str, ini: dict, decision_id: int, d: dict, *, lang: str) -> int:
    """Store the pending items and ask the ONE card (queued behind any question
    on screen). Returns the question id (0 = nothing to ask)."""
    items = list(d.get("dropped") or [])
    if not items:
        return 0
    try:
        from initiatives import approvals  # noqa: PLC0415
        st = state(ini)
        st["pending"] = {"plan": int(decision_id),
                         "items": [{"n": e["n"], "cap": e["cap"],
                                    "label": e.get("_label_en") or cap_label(e["cap"],
                                                                             e["surface"], "en"),
                                    "label_ar": e.get("_label_ar") or cap_label(
                                        e["cap"], e["surface"], "ar"),
                                    "where": _src_line(e, "en")[:300],
                                    "where_ar": _src_line(e, "ar")[:300]} for e in items]}
        _save_state(tenant_id, ini["id"], st)
        name = ini.get("name") or ini["id"]
        en = card({**d, "dropped": [{**e, "_label": e.get("_label_en")} for e in items]}, "en",
                  name=name)
        ar = card({**d, "dropped": [{**e, "_label": e.get("_label_ar")} for e in items]}, "ar",
                  name=name)
        snap = {"arch": {"cat": "plandiff", "texts": [en["text"][:600]], "evidence": [],
                         "idx": [], "forced": False, "stage": "plan",
                         "recommended": "drop all the listed items on purpose",
                         "plandiff": {"plan": int(decision_id)}},
                "q": {"en": en["text"][:6000], "ar": ar["text"][:6000], "lang": lang, "v": 2,
                      "label_en": en["label"], "label_ar": ar["label"],
                      "details_en": en["details"], "details_ar": ar["details"]}}
        qid = await approvals.ask_open_question(
            tenant_id=tenant_id, initiative=ini, question=en["text"], question_ar=ar["text"],
            decision_type=DTYPE, asked_by="squad", lang=lang, subject_kind=SUBJECT,
            subject_key=f"{KEY_PREFIX}{int(decision_id)}:{len(items)}", snapshot_extra=snap)
        log.info("plan_diff_asked", tenant_id=tenant_id, initiative_id=ini["id"],
                 decision_id=decision_id, question_id=qid, dropped=len(items),
                 caps=[e["cap"] for e in items][:20])
        return int(qid or 0)
    except Exception as e:
        log.warning("plan_diff_ask_failed", initiative_id=ini.get("id"), error=str(e)[:300])
        return 0


def on_answer(tenant_id: str, question: dict, answer: str, user_id: str = "") -> dict:
    """Record the owner's per-item decision (architecture.on_answer → here)."""
    try:
        from initiatives import store  # noqa: PLC0415
        from initiatives.kickoff_state import now_iso  # noqa: PLC0415
        iid = question.get("initiative_id") or ""
        ini = store.get(tenant_id, iid) or {}
        st = state(ini)
        p = st.get("pending") or {}
        left = {int(e["n"]): e for e in pending_for_plan(ini, int(p.get("plan") or 0))}
        res = parse_answer(answer, left.keys())
        dropped, keep = dict(st.get("dropped") or {}), dict(st.get("keep") or {})
        q = int(question.get("id") or 0)
        for n in res["drop"]:
            e = left[n]
            dropped[e["cap"]] = {"label": e["label"], "label_ar": e.get("label_ar"),
                                 "at": now_iso(), "by": user_id, "question": q,
                                 "plan": p.get("plan")}
        for n in res["keep"]:
            e = left[n]
            keep[e["cap"]] = {"label": e["label"], "label_ar": e.get("label_ar"),
                              "where": e.get("where"), "at": now_iso(), "by": user_id,
                              "question": q, "plan": p.get("plan")}
        st.update(dropped=dropped, keep=keep)
        st["last"] = {"plan": p.get("plan"), "keep": res["keep"], "drop": res["drop"],
                      "undecided": res["undecided"]}
        _save_state(tenant_id, iid, st)
        log.info("plan_diff_answered", tenant_id=tenant_id, initiative_id=iid,
                 keep=res["keep"], drop=res["drop"], undecided=res["undecided"])
        return {"plandiff": res}
    except Exception as e:
        log.warning("plan_diff_answer_failed", error=str(e)[:300])
        return {}


async def follow_up(tenant_id: str, iid: str, user_id: str) -> None:
    """After the card: undecided items → asked again (only those); kept items →
    the draft is withdrawn (shown, with the reason) and redrafted on the owner's
    explicit request; all decided as dropped → the held plan card goes out.
    Never raises."""
    try:
        from initiatives import gates, plan_store, question_queue, store  # noqa: PLC0415
        from initiatives.architecture import project_lang  # noqa: PLC0415
        if open_for(tenant_id, iid) or question_queue.open_rows(tenant_id, iid):
            return
        ini = store.get(tenant_id, iid) or {}
        lang = project_lang(ini)
        st = state(ini)
        did = int((st.get("pending") or {}).get("plan") or 0)
        still = plan_store.pending(tenant_id, iid, ("plan_approval",))
        if not still or int(still["id"]) != did:
            return
        left = pending_for_plan(ini, did)
        if left:     # the owner decided some: ask again for the rest only
            d = {"dropped": [{"n": i + 1, "cap": e["cap"], "surface": "",
                              "_label_en": e.get("label"), "_label_ar": e.get("label_ar"),
                              "sources": []} for i, e in enumerate(left)]}
            await ask(tenant_id, ini, did, d, lang=lang)
            return
        kept = [v for v in (st.get("keep") or {}).values() if int(v.get("plan") or 0) == did]
        if kept:
            await gates.withdraw_plan(tenant_id, iid, did, reason="kept dropped items",
                                      lang=lang)
            gates.schedule_plan(tenant_id, iid, requested_by=user_id, note=redraft_note(kept),
                                key=f"keep:{did}", trigger="owner")
            return
        await gates.present_plan(tenant_id, iid, did)
    except Exception as e:
        log.warning("plan_diff_follow_up_failed", initiative_id=iid, error=str(e)[:300])
