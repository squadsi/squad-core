"""v2/pr_body_v2.py — a Squad PR body a non-technical owner understands in 10 seconds.

Owner, 2026-11-24 14:56 UTC: the blocks Squad writes into its PR bodies («⚠️ لماذا ما زال طلب الدمج هذا مسودة…», the
journey table, «🤖 Squad — updates», How to use, acceptance criteria, merge order…) «look very stupid and unreadable».
Measured on acmeapp#150/#151, acmev1#155, sso#64, v1API#468, Studyportal#262: 6–10 KB bodies, the status said
three times in different words (header line, draft block, evidence «لم يُتحقَّق من البناء»), Arabic + English mixed in
one PR, jargon («user-journey check (a local copy…)», NOT_RUN, UNVERIFIED, BR-4, FUNNEL_EDIT.BANNER.ERR_EMPTY), chores
(«verified manually against the checkout», «نزّل الواجهة وأعد بناءها»), «you can still merge it by hand», and stale
lines (sso#64 merged while its header still said «NOT ready — CI failing»).

Here (default on; env > feature_flags row (per tenant) > on; "off" = the body exactly as the legacy writers made it):
every Squad PR body is RENDERED from the current state at each write and by a sweep:

    <!-- sq:pr-v2 … -->        (hidden: language, PR, spec — lets any later writer re-render)
    ### ✅ جاهز للمراجعة | 🔄 Squad يعمل عليه — يبني الآن منذ 14:05 UTC | ❌ متوقف: <one reason>
    **ماذا يغيّر**   2–4 plain bullets in the request's language (MSA for Arabic, English for English)
    **كيف تجرّبه**   ≤ 3 steps (or one «server-only» line)
    <details> 🔧 تفاصيل فنية: one checks table (build / CI / contracts / journeys: ✅ ❌ ⏳ —), files, merge order,
              spec id, requester, and a nested «📄 ملاحظات للمطوّر» with the full How to use / original request /
              per-step notes / journey + visual tables (their <!-- sq:…:start/end --> markers kept, so the writers
              that own them keep updating them in place) </details>

The status line comes ONLY from pr_ready_gate.reasons (the hold rules — sq-why-draft owns them) + the deferred build
state; the hold block, the old header line, the Evidence block and the delivery-status checklist are not rendered any
more (they repeated the status, went stale, carried chores). «ماذا يغيّر / كيف تجرّبه» come from one cached model
summary per PR (made again only when its source changes), else a deterministic extraction; both pass the same
plain-text guard (no code spans, no paths, no English word in an Arabic line except names in the PR title).

PURE: parse / render / status_line / checks_rows / clean / comment_body. I/O: state_for (DB + GitHub reads),
ensure_summary (one model call, cached on the spec), rerender (one PATCH when the body changed), sweep_once (every
10 min, open PRs only). Never raises into a writer.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.pr_body_v2")

_OFF = ("0", "off", "false", "no")
KEY = "pr_body_v2"
SWEEP_EVERY_S = 600
_PR_RE = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")
_API_RE = re.compile(r"api\.github\.com/repos/([^/\s]+/[^/\s]+)/pulls/(\d+)")

MARK_RX = re.compile(r"<!-- sq:pr-v2 ([^>]*?) -->")
TOP_START, TOP_END = "<!-- sq:v2-top:start -->", "<!-- sq:v2-top:end -->"
TECH_START, TECH_END = "<!-- sq:v2-tech:start -->", "<!-- sq:v2-tech:end -->"
DEV_START, DEV_END = "<!-- sq:v2-dev:start -->", "<!-- sq:v2-dev:end -->"
_CLOSE = "</details>"
_BLOCK_RX = re.compile(r"<!-- sq:([a-z0-9][a-z0-9-]*):start -->[\s\S]*?<!-- sq:\1:end -->\n?")
_SINGLE_RX = re.compile(r"<!-- sq:(?!pr-v2 )(?!v2-)[a-z0-9-]+:(?!start -->)(?!end -->)[^>]*?-->\n?")
_OWN_BLOCKS = ("v2-top", "v2-tech", "v2-dev")
_DROP_BLOCKS = ("draft-hold",)                 # re-derived from the hold reasons on every render
_TECH_BLOCKS = ("merge-plan",)

# ── fixed texts (per language) ──────────────────────────────────────────────────────────────────────────────
T = {
    "ar": {
        "ready": "✅ جاهز للمراجعة", "merged": "✅ دُمج", "closed": "⏹️ أُغلق دون دمج",
        "work": "🔄 Squad يعمل عليه — {a}", "since": " منذ {t} UTC",
        "stop": "❌ متوقف: {r}", "stop_ext": "❌ متوقف لسبب خارجي: {r}",
        "unv": "⚠️ لم يُتحقَّق منه: {r}",
        "unvr": {"no_build": "لم يجد Squad أمر بناء أو اختبارات لهذا المستودع، ولا توجد فحوص CI — راجعه يدويًا",
                 "no_ci": "لا توجد فحوص CI على هذا المستودع ولم تُعطِ فحوص Squad نتيجة — راجعه يدويًا"},
        "wait": {"ci": "⏳ بانتظار فحوص GitHub — لم يبدأ أي فحص على هذا الطلب بعد",
                 "checks": "⏳ لم تُعلن فحوص Squad نتيجتها بعد"},
        "what": "**ماذا يغيّر**", "try": "**كيف تجرّبه**",
        "server_only": "تغيير في الخادم فقط، ولا توجد شاشة لتجرّبه مباشرة.",
        "tech": "🔧 تفاصيل فنية", "dev": "📄 ملاحظات للمطوّر",
        "checks_head": "| الفحص | النتيجة |", "files": "**الملفات ({n})**",
        "spec": "**المواصفة:**", "by": "**صاحب الطلب:**", "orig": "## الطلب الأصلي",
        "row": {"build": "بناء Squad", "ci": "فحوص GitHub (CI)", "contracts": "توافق الخدمات",
                "journeys": "مسارات المستخدم"},
        "val": {"ok": "✅ نجح", "fail": "❌ فشل", "run": "⏳ قيد التشغيل", "none": "— لم يُشغَّل",
                "no_ci": "— لا توجد فحوص", "partial": "⚠️ لم يُتحقَّق بالكامل",
                "built": "⚠️ يُبنى، لكن لم يُجرَّب بعد"},
        "act": {"build": "يبني الآن", "autofix": "يصلح فشل البناء", "proof": "يثبت الإصلاح باختبار",
                "journey": "يجرّب مسارات المستخدم", "ci": "ينتظر نتيجة فحوص GitHub", "checks": "يُنهي فحوصه"},
        "stopr": {
            "ci_red": "فشل بناء التعديل", "build_red": "فشل بناء التعديل",
            "unverified": "تعذّر على Squad تجهيز بناء التعديل في بيئته",
            "build_timeout": "لم يكتمل بناء Squad للتعديل ضمن المهلة",
            "tests_unavailable": "تعذّر تشغيل اختبارات المشروع في بيئة Squad",
            "stalled": "توقّفت فحوص Squad قبل أن تكتمل",
            "needs_migration": "ينقصه ملف تغيير قاعدة البيانات",
            "journey_failed": "فشل أحد مسارات المستخدم عند تجربته",
            "visual_regression": "ظهرت مشكلة في شكل الصفحات المعدّلة",
            "contract_mismatch": "التطبيق يستدعي مسارًا غير موجود في الخادم",
            "build_oom": "نفدت ذاكرة بيئة البناء",
            "fix_unproven": "تعذّر إثبات الإصلاح باختبار", "repro_unproven": "تعذّر إثبات الإصلاح باختبار",
            "repair_failed": "إحدى خطوات التعديل لم تكتمل", "jev_false_completion": "إحدى خطوات التعديل لم تكتمل",
            "redgreen_not_built": "الاختبارات لم تختبر التعديل لأنه لا يُبنى",
            "plan_no_structured_plan": "إحدى الخطوات نُفّذت دون خطة",
            "base_break": "الفرع الأساسي نفسه لا يُبنى بسبب تعديل سابق",
            "_": "وجدت فحوص Squad مشكلة في التعديل"},
    },
    "en": {
        "ready": "✅ Ready for review", "merged": "✅ Merged", "closed": "⏹️ Closed without merging",
        "work": "🔄 Squad is working on it — {a}", "since": " since {t} UTC",
        "stop": "❌ Stopped: {r}", "stop_ext": "❌ Stopped for an outside reason: {r}",
        "unv": "⚠️ Not verified: {r}",
        "unvr": {"no_build": "Squad found no build or test command for this repo and it has no CI checks — "
                             "please review it by hand",
                 "no_ci": "this repo has no CI checks and Squad's own checks gave no result — please review it by hand"},
        "wait": {"ci": "⏳ Waiting for GitHub checks — none have started on this PR yet",
                 "checks": "⏳ Squad's checks have not reported a result yet"},
        "what": "**What it changes**", "try": "**How to try it**",
        "server_only": "Server-side change only; there is no screen to try it on directly.",
        "tech": "🔧 Technical details", "dev": "📄 Developer notes",
        "checks_head": "| Check | Result |", "files": "**Files ({n})**",
        "spec": "**Spec:**", "by": "**Requested by:**", "orig": "## Original request",
        "row": {"build": "Squad build", "ci": "GitHub checks (CI)", "contracts": "Service contracts",
                "journeys": "User journeys"},
        "val": {"ok": "✅ passed", "fail": "❌ failed", "run": "⏳ running", "none": "— not run",
                "no_ci": "— no checks", "partial": "⚠️ not fully verified", "built": "⚠️ builds, not tried yet"},
        "act": {"build": "building now", "autofix": "fixing the failing build", "proof": "proving the fix with a test",
                "journey": "trying the user journeys", "ci": "waiting for the GitHub checks",
                "checks": "finishing its checks"},
        "stopr": {
            "ci_red": "the change fails to build", "build_red": "the change fails to build",
            "unverified": "Squad could not set up the build of the change in its sandbox",
            "build_timeout": "Squad's build of the change did not finish in time",
            "tests_unavailable": "the project's tests could not run in Squad's sandbox",
            "stalled": "Squad's checks stopped before they finished",
            "needs_migration": "the database change file is missing",
            "journey_failed": "a user journey failed when tried",
            "visual_regression": "the changed pages show a visual problem",
            "contract_mismatch": "the app calls a server route that does not exist",
            "build_oom": "the build environment ran out of memory",
            "fix_unproven": "the fix could not be proven with a test",
            "repro_unproven": "the fix could not be proven with a test",
            "repair_failed": "one step of the change is incomplete",
            "jev_false_completion": "one step of the change is incomplete",
            "redgreen_not_built": "the tests never tested the change because it does not build",
            "plan_no_structured_plan": "one step ran without a plan",
            "base_break": "the base branch itself does not build because of an earlier change",
            "_": "Squad's checks found a problem in the change"},
    },
}
_EXTERNAL = ("build_oom", "base_break")
_NO_BUILD = ("", "skipped", "toggle_off", "none", "not_run", "no_build")   # sg_build verdicts where no build ran
_WORK_ORDER = ("build", "autofix", "proof", "journey", "ci", "checks")

_SECTIONS = {
    "## How to use": "how", "## Original request": "orig", "## What changed": "changed",
    "## Acceptance criteria — delivery status": "delivery", "## Evidence": "evidence",
}
_DROP_LINES = ("_Generated by Squad._", "_أنشأه Squad._")
_SPEC_RX = re.compile(r"\bSQ-[0-9a-f]{6,12}\b")
_BY_RX = re.compile(r"^\*\*(?:Requested by|صاحب الطلب):\*\*\s*(.+?)\s*$", re.M)
_TECH_SPEC_RX = re.compile(r"(?:\*\*(?:Spec|المواصفة):\*\*)\s*(SQ-[0-9a-f]{6,12})")
_TECH_BY_RX = re.compile(r"\*\*(?:Requested by|صاحب الطلب):\*\*\s*([^·\n]+?)\s*(?:·|$)", re.M)
_FILES_HEAD_RX = re.compile(r"^\*\*(?:Files changed|الملفات المعدّلة) \((\d+)\)\*\*\s*$")
_AR_LETTER = re.compile(r"[\u0600-\u06FF]")
_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_.+-]{2,}")


def _full_on() -> bool:
    """followup-pr-body-full (Alex 2026-11-25, acmeapp#153 / acmev1#156): the summary sees every step and
    never a table row; the build row never reads ✅ alone while the user journeys did not run."""
    try:
        from v2 import followup_pr_body as _fpb  # noqa: PLC0415
        return _fpb.enabled()
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_body_v2.full_flag_failed", error=type(e).__name__)
        return True


def whole_on(tenant_id: str = "") -> bool:
    return "on" not in _OFF


def enabled(tenant_id: str = "") -> bool:
    return True


def norm_url(url: str) -> str:
    m = _PR_RE.search(str(url or "")) or _API_RE.search(str(url or ""))
    return f"https://github.com/{m.group(1)}/pull/{m.group(2)}" if m else ""


def _lg(lang: str) -> str:
    return "ar" if str(lang or "").lower().startswith("ar") else "en"


# ── parsing ─────────────────────────────────────────────────────────────────────────────────────────────────
def _alts(en: str) -> tuple:
    try:
        from v2 import pr_chrome_lang as _pcl  # noqa: PLC0415
        return tuple(_pcl.alts(en))
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_body_v2.alts_failed", error=type(e).__name__)
        return (en,)


def _role(heading: str) -> str:
    h = heading.strip()
    for en, role in _SECTIONS.items():
        if h in _alts(en):
            return role
    if re.match(r"^## (?:Progress|التقدّم|التقدم)\b", h):
        return "progress"
    return ""


def mark_of(body: str) -> dict:
    """PURE. The hidden v2 marker's fields ({} for a legacy body)."""
    m = MARK_RX.search(str(body or ""))
    if not m:
        return {}
    out = {}
    for kv in m.group(1).split():
        k, _, v = kv.partition("=")
        out[k] = v
    return out


def is_squad_body(body: str) -> bool:
    """PURE. A body Squad's PR pipeline wrote (legacy header / spec line / its markers / already v2)."""
    b = str(body or "")
    return bool(MARK_RX.search(b) or "· opened by Squad" in b or "· فتحه Squad" in b
                or "<!-- sq:" in b or re.search(r"\*\*(?:Spec|المواصفة):\*\* SQ-", b))


def _inner(block: str, start: str, end: str) -> str:
    s = block[len(start):] if block.startswith(start) else block
    i = s.rfind(end)
    return s[:i] if i >= 0 else s


def parse(body: str) -> dict:
    """PURE. Any Squad PR body (legacy, v2, or v2 after a legacy writer touched it) → its parts:
    {mark, spec, by, followup, sections{role: text}, other[], blocks{name: text}, singles[], files[], hold}."""
    b = str(body or "").replace("\r\n", "\n")
    out: dict = {"mark": mark_of(b), "spec": "", "by": "", "followup": "", "sections": {}, "other": [],
                 "blocks": {}, "singles": [], "files": [], "hold": ""}
    # own blocks first: tech (spec / requester / follow-up / merge plan) and dev (legacy sections + marker blocks)
    rest = b
    for m in list(_BLOCK_RX.finditer(b)):
        name, blk = m.group(1), m.group(0)
        if name == "v2-top":
            rest = rest.replace(blk, "\n")
        elif name == "v2-tech":
            t = _inner(blk.rstrip("\n"), TECH_START, TECH_END)
            ms, mb = _TECH_SPEC_RX.search(t), _TECH_BY_RX.search(t)
            out["spec"] = ms.group(1) if ms else out["spec"]
            out["by"] = mb.group(1).strip() if mb else out["by"]
            mf = re.search(r"^> (🔁 .+)$", t, re.M)
            out["followup"] = mf.group(1).strip() if mf else out["followup"]
            for mm in _BLOCK_RX.finditer(t):
                out["blocks"][mm.group(1)] = mm.group(0).rstrip("\n")
            rest = rest.replace(blk, "\n")
        elif name == "v2-dev":
            rest = rest.replace(blk, "\n" + _inner(blk.rstrip("\n"), DEV_START, DEV_END) + "\n")
    for m in list(_BLOCK_RX.finditer(rest)):
        name = m.group(1)
        if name in _DROP_BLOCKS:
            out["hold"] = m.group(0)
        elif name not in _OWN_BLOCKS:
            out["blocks"].setdefault(name, m.group(0).rstrip("\n"))
    rest = _BLOCK_RX.sub("", rest)
    for s in _SINGLE_RX.findall(rest):
        out["singles"].append(s.strip())
    rest = _SINGLE_RX.sub("", rest)
    rest = MARK_RX.sub("", rest)
    rest = re.sub(r"(?m)^<details><summary>[^<\n]*</summary>\s*$", "", rest)
    rest = re.sub(r"(?m)^</details>\s*$", "", rest)
    role, buf, header = "", [], []
    fence = False

    def flush() -> None:
        txt = "\n".join(buf).strip("\n")
        if role and role != "_other":
            if txt.strip() and role not in out["sections"]:
                out["sections"][role] = txt
        elif txt.strip():
            out["other"].append(txt)

    for ln in rest.split("\n"):
        if ln.lstrip().startswith("```"):
            fence = not fence
        if not fence and ln.startswith("## "):
            if role:
                flush()
            role, buf = (_role(ln) or "_other"), [ln]
            continue
        if not role:
            header.append(ln)
        else:
            buf.append(ln)
    if role:
        flush()
    hz = "\n".join(header)
    ms = _SPEC_RX.search(hz)
    if ms and not out["spec"]:
        out["spec"] = ms.group(0)
    mb = _BY_RX.search(hz)
    if mb and not out["by"]:
        out["by"] = mb.group(1).strip()
    mf = re.search(r"^> (🔁 .+)$", hz, re.M)
    if mf and not out["followup"]:
        out["followup"] = mf.group(1).strip()
    if not out["sections"] and not out["spec"] and not out["mark"]:
        loose = "\n".join(ln for ln in header).strip()   # a hand-written body: keep it whole for the developer
        if loose:
            out["other"].insert(0, loose)
    ch = out["sections"].get("changed", "")
    files, on = [], False
    for ln in ch.split("\n"):
        if _FILES_HEAD_RX.match(ln.strip()):
            on = True
            continue
        if on:
            m = re.match(r"^- `([^`]+)`", ln.strip())
            if m:
                files.append(m.group(1))
            elif ln.strip():
                on = False
    out["files"] = files
    out["other"] = [o.strip("\n") for o in out["other"] if o.strip() and not _only_drop(o)]
    return out


def _only_drop(txt: str) -> bool:
    lines = [ln.strip() for ln in txt.split("\n") if ln.strip()]
    return all(ln in _DROP_LINES or ln == "---" for ln in lines)


# ── plain-text guard ────────────────────────────────────────────────────────────────────────────────────────
_EN_CONCEPT = (   # English concept word → owner_vocab concept (her own Arabic form replaces it in an Arabic line)
    (re.compile(r"\b(?:the\s+)?order[ -]bumps?\b", re.I), "order_bump"),
    (re.compile(r"\b(?:the\s+)?checkout(?:\s+page)?s?\b", re.I), "checkout"),
    (re.compile(r"\b(?:the\s+)?funnels?\b", re.I), "funnel"),
    (re.compile(r"\b(?:the\s+)?coupons?\b", re.I), "coupon"),
    (re.compile(r"\b(?:the\s+)?dashboards?\b", re.I), "dashboard"),
)


def _owner_terms(t: str, owner: str) -> str:
    """PURE. English concept words in an Arabic line → the owner's own Arabic word for them (only the words she used)."""
    if not owner or not _LATIN_WORD.search(t):
        return t
    try:
        from v2 import owner_vocab as _ov  # noqa: PLC0415
        forms = _ov.owner_forms(owner)
        for rx, concept in _EN_CONCEPT:
            own = forms.get(concept)
            if own:
                t = rx.sub(lambda m, o=own: _ov._render(o, "", m.group(0).lower().startswith("the"),
                                                        m.group(0).lower().rstrip().endswith("s")), t)
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_body_v2.owner_terms_failed", error=type(e).__name__)
    return t


def _holes(t: str, lang: str, allow: tuple) -> bool:
    """PURE. Would cleaning cut something out of the MIDDLE of this line (code span, link, path, quoted literal, an
    English word in an Arabic line)? A bracketed gloss «(…)» is dropped whole and never counts."""
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", str(t or ""))
    s = re.sub(r"\s*\([^()]*\)", "", s) if _lg(lang) == "ar" else s
    s = re.sub(r"\bBR-\d+\b:?", "", s)
    if re.search(r"`[^`]*`|https?://\S+|\b[\w.-]+/[\w./-]+\.\w+\b", s):
        return True
    if _lg(lang) == "ar" and re.search(r"[\"'“‘«]\s*[A-Za-z][^\"'”’»\n]{0,40}[\"'”’»]", s):
        return True       # a quoted English literal («بـ "test"») is a value, never a word an owner reads
    if _lg(lang) == "ar":
        low = {a.lower() for a in allow}
        if any(w.lower() not in low for w in _LATIN_WORD.findall(s)):
            return True
    return False


def clean(s: str, lang: str = "ar", allow: tuple = (), owner: str = "") -> str:
    """PURE. One owner line: no code spans, no markdown markers, no paths / ids; '' when nothing plain is left.
    '' as well when a word would be cut out of the middle of the line (never a broken sentence);
    an English concept word the owner wrote in Arabic becomes her word first (owner = her request text)."""
    t = str(s or "")
    if whole_on():
        if _lg(lang) == "ar":
            t = _owner_terms(t, owner)
        if _holes(t, lang, allow):
            return ""
    t = re.sub(r"`[^`]*`", "", t)
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"\b[\w.-]+/[\w./-]+\.\w+\b", "", t)
    t = re.sub(r"\bBR-\d+\b:?", "", t)
    t = re.sub(r"[*_~]{1,3}", "", t)
    if _lg(lang) == "ar":
        low = {a.lower() for a in allow}
        t = re.sub(r"\s*\([^()]*[A-Za-z][^()]*\)", lambda m: m.group(0) if all(
            w.lower() in low for w in _LATIN_WORD.findall(m.group(0))) and _LATIN_WORD.findall(m.group(0)) else "", t)
        for w in [w for w in _LATIN_WORD.findall(t) if w.lower() not in low]:
            t = re.sub(r"\b" + re.escape(w) + r"\b", "", t)
        t = re.sub(r"\b[A-Za-z]{1,2}\b", lambda m: m.group(0) if m.group(0).lower() in low else "", t)
    t = re.sub(r"\(\s*[,،;:/]*\s*\)", "", t)
    t = re.sub(r"«\s*»|\"\s*\"", "", t)
    t = re.sub(r"\s+([،,.:;؛)])", r"\1", t)
    t = re.sub(r"([،,;؛])(?=[^\s\d])", r"\1 ", t)
    t = re.sub(r"(?:\s*[،,]\s*){2,}", "، " if _lg(lang) == "ar" else ", ", t)
    t = re.sub(r"\s{2,}", " ", t).strip(" -—:،,;؛")
    t = re.sub(r"\s+(?:في|من|إلى|على|عن|و)$", "", t).strip(" -—:،,;؛")
    if _lg(lang) == "ar" and len(_AR_LETTER.findall(t)) < 6:
        return ""
    if len(t.split()) < 3:
        return ""
    return clip(t)


def clip(s: str, n: int = 170) -> str:
    s = str(s or "").strip()
    if len(s) <= n:
        return s
    cut = s[:n]
    for sep in (". ", "، ", "؛ ", ", ", "; "):
        i = cut.rfind(sep)
        if i > n * 0.5:
            return cut[:i].rstrip(" ،,;؛") + "."
    i = cut.rfind(" ")
    return cut[: i if i > 0 else n].rstrip(" ،,;؛") + "…"


def _title_names(title: str) -> tuple:
    t = re.sub(r"^(?:Follow-up to #\d+:\s*)?Squad · ", "", str(title or ""))
    return tuple(w for w in _LATIN_WORD.findall(t) if w.lower() not in ("squad", "follow-up"))


# ── summary (what / try) ────────────────────────────────────────────────────────────────────────────────────
def _how_parts(how: str) -> dict:
    parts: dict = {"summary": [], "click": [], "check": []}
    cur = "summary"
    full, fence = _full_on(), False
    for ln in str(how or "").split("\n")[1:]:
        s = ln.strip()
        if full and s.startswith("\x60\x60\x60"):
            fence = not fence
            continue
        if full and (fence or s.startswith("|") or re.match(r"^\*\*[^*\n]+\*\* — ", s)):
            continue          # a table row / code / the endpoints legend is never an owner sentence («| الطريقة | …»)
        if not s or s.startswith("<sub>"):
            continue
        if s.startswith("**") and s.endswith("**"):
            low = s.lower()
            cur = ("click" if ("انقر" in s or "click" in low) else
                   "check" if ("تحق" in s or "check it" in low) else "_")
            continue
        if cur in parts:
            if cur == "summary" and s.rstrip().endswith((":", "：")) and whole_on():
                continue      # a label that introduces an example («مثال على الاستجابة:») is never an owner bullet
            parts[cur].append(re.sub(r"^(?:[-*]|\d+[.)])\s+", "", s))
    return parts


def _delivery_items(txt: str) -> list:
    out = []
    for ln in str(txt or "").split("\n"):
        m = re.match(r"^\s*- \[[ xX]\]\s+(.+)$", ln)
        if m:
            out.append(re.sub(r"\s+—\s+_.*_\s*$", "", m.group(1)).strip())
    return out


_DEV_TRY = re.compile(r"(?i)\b(?:GET|POST|PUT|PATCH|DELETE|curl|devtools|network|console|dotnet|npm|ng build|"
                      r"migration|sql|swagger|postman|endpoint|API)\b|أدوات المطور|تبويب شبكة|نقطة النهاية|"
                      r"نقطة الاستعلام|ترحيل|انشر|أعد النشر|أعد بناء|نزّل|استدعِ|استدع")


_CODEY = re.compile(r"\u0060|⚠️")


def _allow(title: str, owner: str = "") -> tuple:
    """English words allowed in an Arabic owner line: names in the PR title and the English
    words the owner wrote herself (a brand like «Stripe»)."""
    a = _title_names(title)
    if owner and whole_on():
        a = a + tuple(dict.fromkeys(w for w in _LATIN_WORD.findall(owner)
                                    if w[:1].isupper() and not re.search(r"[._/]", w) and w not in a))
    return a


def fallback_summary(parts: dict, lang: str, title: str = "", owner: str = "") -> dict:
    """PURE. what (≤ 4) / try (≤ 3) lines without a model, from the PR's own sections."""
    lg = _lg(lang)
    allow = _allow(title, owner)
    sec = parts.get("sections") or {}
    hp = _how_parts(sec.get("how", ""))
    what: list = []
    for p in hp["summary"]:
        for sent in re.split(r"(?<=[.!؟?])\s+|:\s+", p):
            if _CODEY.search(sent):
                continue
            c = clean(sent, lg, allow, owner)
            if c and c not in what:
                what.append(c)
        if len(what) >= 2:
            break
    for src in re.findall(r"(?m)^### (?:[^—\n]*—\s*)?(.+)$", sec.get("changed", "")):
        if len(what) >= 2:
            break
        c = clean(src.split(":", 1)[-1], lg, allow, owner)
        if c and c not in what:
            what.append(c)
    tries: list = []
    for src in hp["click"] + hp["check"]:
        if _DEV_TRY.search(src) or _CODEY.search(src):
            continue
        c = clean(src, lg, allow, owner)
        if c and c not in tries:
            tries.append(c)
        if len(tries) >= 3:
            break
    return {"what": what[:4], "try": tries[:3]}


def summary_source(parts: dict, title: str = "") -> str:
    sec = parts.get("sections") or {}
    hp = _how_parts(sec.get("how", ""))
    chunks = [f"TITLE: {title}"]
    if sec.get("orig"):
        chunks.append("REQUEST:\n" + re.sub(r"(?m)^>\s?", "", sec["orig"].split("\n", 1)[-1])[:1200])
    if hp["summary"]:
        chunks.append("SUMMARY:\n" + "\n".join(hp["summary"])[:900])
    if hp["click"]:
        chunks.append("WHERE TO CLICK:\n" + "\n".join("- " + x for x in hp["click"][:8])[:1200])
    if hp["check"]:
        chunks.append("CHECKS:\n" + "\n".join("- " + x for x in hp["check"][:8])[:1200])
    steps = re.findall(r"(?m)^### (.+)$", sec.get("changed", ""))
    if steps:   # a follow-up PR's later steps (coupons page, VAT) count too
        chunks.append("STEPS:\n" + "\n".join("- " + s for s in steps[:(12 if _full_on() else 6)]))
    if len(chunks) == 1 and parts.get("other"):
        chunks.append("DESCRIPTION:\n" + "\n".join(parts["other"])[:2500])
    return "\n\n".join(chunks)[:5000]


def digest(src: str) -> str:
    return hashlib.sha256(str(src or "").encode("utf-8", "ignore")).hexdigest()[:12]


SYSTEM = (
    "You explain one pull request to the business owner who asked for it. The owner is not technical and must "
    "understand it in 10 seconds. Return ONLY JSON {\"what\": [...], \"try\": [...]}.\n"
    "what: 2 to 4 short bullets (max 18 words each): what the owner or their users can now do or see, or what is "
    "fixed. Business words only.\n"
    "try: up to 3 short steps the owner can do in the product's own screens to see the change (open which page, "
    "click what, what they should see). If the change has no screen (server/API only), return [].\n"
    "Never: code, file names, field or variable names, API paths, HTTP verbs, ids like BR-1, build / deploy / test "
    "instructions, tasks for the owner, developer tools, the words pull request / PR / merge / draft.\n"
    "Language: {lang}. Arabic = Modern Standard Arabic (فصحى) only, no dialect, no English words except product or "
    "brand names that appear in TITLE."
)


def _valid(got: Any, lang: str, title: str, owner: str = "") -> Optional[dict]:
    if not isinstance(got, dict):
        return None
    allow = _allow(title, owner)
    out: dict = {}
    for k, lim in (("what", 4), ("try", 3)):
        items = got.get(k) if isinstance(got.get(k), list) else []
        cl = []
        for x in items[:lim]:
            c = clean(str(x or ""), lang, allow, owner)
            if c and c not in cl:
                cl.append(c)
        out[k] = cl
    return out if out["what"] else None


def _default_llm(system: str, user: str) -> str:
    from claude_runner import _get_litellm_model, model_out_limit, quick_llm  # noqa: PLC0415
    model, _ = _get_litellm_model("metadata")
    # 1200 tokens answered '' for an Arabic 4-bullet JSON (acmev1#159); 4000 fits it
    budget = 4000 if whole_on() else 1200
    return quick_llm(messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                     task_type="metadata", max_tokens=min(budget, model_out_limit(model)))


def model_summary(parts: dict, lang: str, title: str = "", *, llm: Optional[Callable] = None,
                  owner: str = "") -> Optional[dict]:
    """One model call → validated {what, try} or None.
    Never raises."""
    try:
        lg = _lg(lang)
        tries = 2 if whole_on() else 1
        for i in range(tries):
            raw = (llm or _default_llm)(SYSTEM.replace("{lang}", "Arabic" if lg == "ar" else "English"),
                                        summary_source(parts, title))
            m = re.search(r"\{.*\}", str(raw or ""), re.S)
            if m or i == tries - 1:
                break
            _log.info("pr_body_v2.summary_empty_retry")
        return _valid(json.loads(m.group(0)) if m else None, lg, title, owner)
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_body_v2.summary_failed", error=type(e).__name__)
        return None


# ── status / checks ─────────────────────────────────────────────────────────────────────────────────────────
def _hhmm(ts: Any) -> str:
    try:
        if isinstance(ts, (int, float)) or re.fullmatch(r"\d+(\.\d+)?", str(ts or "")):
            v = float(ts)
            return time.strftime("%H:%M", time.gmtime(v)) if v > 0 else ""
        from datetime import datetime, timezone  # noqa: PLC0415
        d = datetime.fromisoformat(str(ts)) if ts else None
        if d is None:
            return ""
        if d.tzinfo is not None:
            d = d.astimezone(timezone.utc)
        return d.strftime("%H:%M")
    except (TypeError, ValueError) as e:
        _log.debug("pr_body_v2.bad_time", error=type(e).__name__)
        return ""


def classify(r: dict, gate_status: str = "") -> tuple:
    """PURE. One hold reason → ("work", activity) | ("stop", reason key)."""
    k = str((r or {}).get("kind") or "")
    if k == "journey_running":
        return "work", "journey"
    if k == "awaiting_ci":
        return "work", "ci"
    if k == "checks_pending":
        return "work", "checks"
    if k in ("fix_unproven", "repro_unproven"):
        # «working» only while a proof attempt is fresh; an old unproven record is a stop, never a stale «working»
        return ("work", "proof") if (r.get("fresh") and not r.get("exhausted")) else ("stop", k)
    if k == "unverified":
        st = str(r.get("build_state") or "")
        if st == "running":
            return "work", "build"
        if str(r.get("build") or "") == "tests_unavailable":
            return "stop", "tests_unavailable"
        if st == "done" and "time" in str(r.get("build_why") or "").lower():
            return "stop", "build_timeout"
        b = str(r.get("build") or "").lower()
        if b in _NO_BUILD:
            # no build ran (none detected / build check off): «not verified», never «could not build»
            return "unv", "no_build"
        if b == "red":
            return "stop", "build_red"
        if b == "timeout":
            return "stop", "build_timeout"
        if b in ("setup_failure", "red_tests"):
            return "stop", "unverified" if b == "setup_failure" else "_"
        return "unv", "no_ci"
    if k == "ci_red" and gate_status == "ci_autofix_running":
        return "work", "autofix"
    if "base_break" in k or k.startswith("base_"):
        return "stop", "base_break"
    return "stop", k


def _active(act: str, ck: dict) -> bool:
    """PURE. Is something really running for this «working» activity (GitHub / Squad check states now)?"""
    if act == "ci":
        return ck.get("ci") == "run"
    if act == "checks":
        return "run" in (ck.get("build"), ck.get("ci"), ck.get("journeys"), ck.get("contracts"))
    if act == "journey":
        return ck.get("journeys") in ("run", None, "")
    return True


def status_line(state: dict, lang: str) -> str:
    """PURE. The ONE status line from the current state."""
    t = T[_lg(lang)]
    st = state or {}
    if st.get("merged"):
        return t["merged"]
    if st.get("closed"):
        return t["closed"]
    rs = [r for r in (st.get("reasons") or []) if isinstance(r, dict)]
    if not rs:
        return t["ready"]
    gs = str(st.get("gate_status") or "")
    ck = st.get("checks") if isinstance(st.get("checks"), dict) else None
    work, stop, unv, wait = [], [], [], []
    for r in rs:
        kind, what = classify(r, gs)
        if kind == "work" and ck is not None and not _active(what, ck):
            # «working» only with a check really running now — never stale; nothing running is
            # «waiting» (no check started yet), never «stopped» (first live PR, 2026-12-21)
            kind, what = "wait", ("ci" if what == "ci" and ck.get("ci") in ("no_ci", "none", None, "")
                                  else "checks")
        {"work": work, "unv": unv, "wait": wait}.get(kind, stop).append((what, r))
    if stop:
        key = stop[0][0]
        reason = t["stopr"].get(key) or t["stopr"]["_"]
        return (t["stop_ext"] if key in _EXTERNAL else t["stop"]).format(r=reason)
    if not work and unv:
        return t["unv"].format(r=t["unvr"].get(unv[0][0]) or t["unvr"]["no_ci"])
    if not work and wait:
        wait.sort(key=lambda w: 0 if w[0] == "ci" else 1)
        return t["wait"][wait[0][0]]
    work.sort(key=lambda w: _WORK_ORDER.index(w[0]) if w[0] in _WORK_ORDER else 99)
    act, r = work[0]
    since = ""
    if act == "build":
        since = _hhmm(r.get("build_since"))
    elif act == "journey":
        since = _hhmm(st.get("journey_at"))
    elif st.get("since"):
        since = _hhmm(st.get("since"))
    return t["work"].format(a=t["act"][act]) + (t["since"].format(t=since) if since else "")


def checks_rows(state: dict, lang: str) -> list:
    t = T[_lg(lang)]
    c = (state or {}).get("checks") or {}
    rows = [t["checks_head"], "|---|---|"]
    for k in ("build", "ci", "contracts", "journeys"):
        v = str(c.get(k) or "none")
        rows.append(f"| {t['row'][k]} | {t['val'].get(v) or t['val']['none']} |")
    return rows


# ── render ──────────────────────────────────────────────────────────────────────────────────────────────────
def _safe(v: str) -> str:
    return re.sub(r"[\s>]+", "_", str(v or "").replace("--", "-"))[:120]


def render(body: str, *, pr_url: str = "", state: Optional[dict] = None, lang: str = "",
           summary: Optional[dict] = None, title: str = "", spec_id: str = "") -> str:
    """PURE. The v2 body for any Squad body + the current state. Idempotent: render(render(b)) == render(b)."""
    p = parse(body)
    mk = p["mark"]
    lg = _lg(lang or (state or {}).get("lang") or mk.get("lang") or _guess_lang(body))
    t = T[lg]
    url = norm_url(pr_url) or mk.get("pr", "")
    sid = spec_id or (state or {}).get("spec_id") or mk.get("spec", "")
    st = dict(state or {})
    if state is None:      # no live state: read the hold block back (never «ready» while a hold is written)
        st = {"reasons": [{"kind": "checks_pending"}] if p["hold"] else []}
    sm = summary if (summary and summary.get("what")) else fallback_summary(p, lg, title,
                                                                            str(st.get("owner_text") or ""))
    lines = [f"<!-- sq:pr-v2 lang={lg} pr={_safe(url)} spec={_safe(sid)} -->", TOP_START,
             f"### {status_line(st, lg)}", ""]
    if sm.get("what"):
        lines += [t["what"]] + [f"- {x}" for x in sm["what"][:4]] + [""]
    tries = sm.get("try") or []
    lines += [t["try"]] + ([f"{i}. {x}" for i, x in enumerate(tries[:3], 1)] if tries else [t["server_only"]])
    lines += ["", TOP_END, "", f"<details><summary>{t['tech']}</summary>", "", TECH_START, ""]
    ck = st.get("checks") if isinstance(st.get("checks"), dict) else {}
    if (_full_on() and ck.get("build") == "ok" and ck.get("journeys") != "ok"
            and (p["blocks"].get("journey") or ck.get("build_tests") == "unavailable")):
        st = {**st, "checks": {**ck, "build": "built"}}     # built, but nothing tried it: never a bare ✅
    lines += checks_rows(st, lg) + [""]
    if p["files"]:
        lines += [t["files"].format(n=len(p["files"]))] + [f"- `{f}`" for f in p["files"][:40]] + [""]
    for name in _TECH_BLOCKS:
        if p["blocks"].get(name):
            lines += [_block_lang(p["blocks"][name], lg), ""]
    ident = ([f"{t['spec']} {p['spec']}"] if p["spec"] else []) + ([f"{t['by']} {p['by']}"] if p["by"] else [])
    if ident:
        lines += [" · ".join(ident), ""]
    if p["followup"]:
        lines += [f"> {p['followup']}", ""]
    lines += [TECH_END, ""]
    sec = p["sections"]
    dev: list = []
    if sec.get("how"):
        dev += [_unv_fix(_dev_how(sec["how"]), lg), ""]
    # a «## …» heading always follows «How to use» (its refresher replaces up to the next one)
    dev += [sec.get("orig") or t["orig"], ""]
    if sec.get("changed"):
        dev += [sec["changed"], ""]
    if sec.get("progress"):
        dev += [sec["progress"], ""]
    for name, blk in p["blocks"].items():
        if name not in _TECH_BLOCKS and name not in _DROP_BLOCKS:
            dev += [blk, ""]
    for o in p["other"]:
        dev += [o, ""]
    lines += [f"<details><summary>{t['dev']}</summary>", "", DEV_START, ""] + dev + [DEV_END, "", _CLOSE, "", _CLOSE]
    out = "\n".join(lines)
    if p["singles"]:
        out += "\n" + "\n".join(dict.fromkeys(p["singles"]))
    return re.sub(r"\n{3,}", "\n\n", out).strip("\n") + "\n"


def _unv_fix(how: str, lg: str) -> str:
    """the grounding mark the translator garbled («⚠️ _(ليس in ال الفرق)_») in fixed MSA."""
    if lg != "ar" or "⚠️" not in how or not _full_on():
        return how
    try:
        from v2 import pr_chrome_lang as _pcl  # noqa: PLC0415
        return _pcl._UNV_GARBLED.sub("⚠️ _(غير موجود في الفرق)_", how)
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_body_v2.unv_fix_failed", error=type(e).__name__)
        return how


def _block_lang(block: str, lg: str) -> str:
    """the merge-plan section of an Arabic body in fixed MSA on every render (the sweep too)."""
    if lg != "ar":
        return block
    try:
        from v2 import pr_chrome_lang as _pcl  # noqa: PLC0415
        return _pcl.localize(block, "ar") if _pcl.enabled() else block
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_body_v2.block_lang_failed", error=type(e).__name__)
        return block


def _dev_how(how: str) -> str:
    """The full How to use for a developer — minus its own audit footnote."""
    return "\n".join(ln for ln in how.split("\n") if not ln.strip().startswith("<sub>")).strip("\n")


def _guess_lang(body: str) -> str:
    b = str(body or "")
    try:
        from v2 import pr_chrome_lang as _pcl  # noqa: PLC0415
        lg = _pcl.lang_of(b)
        if lg:
            return lg
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_body_v2.lang_of_failed", error=type(e).__name__)
    prose = re.sub(r"```[\s\S]*?```|`[^`]*`", "", b)
    ar = len(_AR_LETTER.findall(prose))
    lat = len(re.findall(r"[A-Za-z]", prose))
    return "ar" if ar > 0.35 * (ar + lat) else "en"


def visible(body: str) -> str:
    """PURE. What GitHub shows without opening any <details> (tests and the audit)."""
    b = str(body or "")
    i = b.find("<details>")
    return re.sub(r"<!--[\s\S]*?-->", "", b if i < 0 else b[:i]).strip()


# ── live state (I/O) ────────────────────────────────────────────────────────────────────────────────────────
_CACHE: dict = {}
_CACHE_S = 20.0


def _an(spec: Optional[dict]) -> dict:
    a = (spec or {}).get("analysis")
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError as e:
            _log.debug("pr_body_v2.bad_analysis", error=type(e).__name__)
            a = {}
    return a if isinstance(a, dict) else {}


def _gh_hdr(repo: str) -> Optional[dict]:
    from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
    return _prg._gh(repo)


_RED = ("failure", "timed_out", "cancelled", "action_required", "startup_failure")


def _ci_and_contracts(repo: str, sha: str, hdr: dict, http: Any) -> tuple:
    """GitHub truth for the PR head: (ci, contracts), each ok / fail / run / no_ci / none / partial."""
    ci, ctr = "no_ci", "none"
    try:
        runs = (http.get(f"https://api.github.com/repos/{repo}/commits/{sha}/check-runs?per_page=100",
                         headers=hdr, timeout=15).json() or {}).get("check_runs") or []
        st = http.get(f"https://api.github.com/repos/{repo}/commits/{sha}/status", headers=hdr, timeout=15).json() or {}
        states = []
        for r in runs:
            name = str(r.get("name") or "").lower()
            if name.startswith((__import__("branding").CHECK_RUN_NAME, "squadcode contracts")):
                cc = str(r.get("conclusion") or "")
                ctr = ("run" if r.get("status") != "completed" else "ok" if cc == "success"
                       else "fail" if cc in _RED else "partial")
                continue
            if __import__("branding").is_own_context(name):
                continue
            states.append("run" if r.get("status") != "completed" else
                          "fail" if str(r.get("conclusion") or "") in _RED else "ok")
        for s in st.get("statuses") or []:
            if __import__("branding").is_own_context(str(s.get("context") or "")):
                continue
            states.append({"success": "ok", "pending": "run"}.get(str(s.get("state") or ""), "fail"))
        if states:
            ci = "fail" if "fail" in states else "run" if "run" in states else "ok"
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_body_v2.checks_read_failed", error=type(e).__name__)
        ci, ctr = "none", "none"
    return ci, ctr


def _journey(an: dict) -> tuple:
    j = an.get("journey") if isinstance(an.get("journey"), dict) else {}
    s = str(j.get("status") or "").lower()
    if s == "running":
        from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
        return ("run" if _prg._fresh(j.get("at")) else "none"), j.get("at")
    if s in ("passed", "pass", "green", "ok", "success", "done"):
        return "ok", j.get("at")
    if s in ("failed", "fail", "red", "failure"):
        return "fail", j.get("at")
    return "none", j.get("at")


def _build(an: dict, pid: str, reasons: list) -> str:
    from v2.orchestration import success_gate as _sg  # noqa: PLC0415
    if any(str(r.get("build_state") or "") == "running" for r in reasons if isinstance(r, dict)):
        return "run"
    try:
        from v2.orchestration import hold_build_state as _hbs  # noqa: PLC0415
        if pid and _hbs.of(an, pid).get("build_state") == "running":
            return "run"
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_body_v2.hbs_failed", error=type(e).__name__)
    v = str((_sg.builds_of(an).get(pid) or {}).get("verdict") or "") if pid else ""
    if v in ("green", "green_build", "tests_unavailable"):
        return "ok"
    if v in ("red", "red_tests", "timeout"):
        return "fail"
    return "none"


def _build_tests(an: dict, pid: str) -> str:
    """'unavailable' when Squad's build passed with no tests to run (it compiled; nothing exercised it)."""
    try:
        from v2.orchestration import success_gate as _sg  # noqa: PLC0415
        v = str((_sg.builds_of(an).get(pid) or {}).get("verdict") or "") if pid else ""
        return "unavailable" if v == "tests_unavailable" else ""
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_body_v2.build_tests_failed", error=type(e).__name__)
        return ""


def _repro_fresh(an: dict, now: Optional[float] = None, window_s: float = 90 * 60) -> bool:
    """A reproduction / re-proof recorded in the last 90 min (Squad may still be proving the fix)."""
    rv = an.get("reproduce_verify") if isinstance(an.get("reproduce_verify"), dict) else {}
    from datetime import datetime  # noqa: PLC0415
    for k in ("reproved_at", "at", "started_at"):
        v = rv.get(k)
        if not v:
            continue
        try:
            t = float(v) if re.fullmatch(r"\d+(\.\d+)?", str(v)) else datetime.fromisoformat(str(v)).timestamp()
            return ((now or time.time()) - t) < window_s
        except (TypeError, ValueError) as e:
            _log.debug("pr_body_v2.bad_repro_time", error=type(e).__name__)
            continue
    return False


def spec_lang(an: dict, spec: Optional[dict] = None) -> str:
    g = an.get("success_gate") if isinstance(an.get("success_gate"), dict) else {}
    data = (spec or {}).get("data") if isinstance((spec or {}).get("data"), dict) else {}
    fnw = an.get("final_nowait") if isinstance(an.get("final_nowait"), dict) else {}
    for v in (g.get("lang"), an.get("request_lang"), data.get("request_lang"), fnw.get("lang")):
        if v:
            return _lg(str(v))
    return ""


def owner_text_of_spec(spec: Optional[dict]) -> str:
    """The owner's own request words for a spec (the session's full original text, else the spec's request). Never
    raises. the PR body speaks her words («الفانل», not «القمع»)."""
    try:
        if spec and spec.get("id") and not (spec.get("session_id") or spec.get("user_message")):
            from v2.spec import get_spec  # noqa: PLC0415 — spec_for_pr returns {id, tenant_id, analysis, project_id}
            spec = get_spec(str(spec["id"])) or spec
        txt = str((spec or {}).get("user_message") or "")
        sid = str((spec or {}).get("session_id") or "")
        if sid:
            import db  # noqa: PLC0415
            from v2.owner_vocab import owner_text_of  # noqa: PLC0415
            s = db.get_v2_session_by_id(sid) or {}
            full = owner_text_of(s)
            if len(full) > len(txt):
                txt = full
        return txt[:8000]
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_body_v2.owner_text_failed", error=type(e).__name__)
        return ""


def _retitle(url: str, title: str, st: dict) -> str:
    """The new title of an open Squad PR still titled with the cut-off request ('' = keep). Never raises."""
    try:
        from v2.orchestration import pr_title_clean as _ptc  # noqa: PLC0415
        req = str((st or {}).get("owner_text") or "")
        bad = _ptc.no_greeting_on() and _ptc.is_bad_title(title, req)    # pr-title-no-greeting
        if not bad and not title.rstrip().rstrip(")").rstrip().endswith("…") and "…" not in title:
            return ""
        if not bad and not _ptc.is_cut_request(title, req):
            return ""
        m = re.search(r" \(([^()]*)\)\s*$", title)
        proj = m.group(1) if m else ""
        import db  # noqa: PLC0415
        rows = db.fetch_all("SELECT id FROM milestones WHERE lower(rtrim(pr_url, '/')) = lower(%s) ORDER BY added_at",
                            (url,)) or []
        from v2.orchestration.pr_how_to_use import plan_steps  # noqa: PLC0415
        steps = plan_steps([r["id"] for r in rows][:12])
        nt = _ptc.retitle(title, req, steps, proj)
        return owner_words(nt, st) if nt else ""
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_body_v2.retitle_failed", error=type(e).__name__)
        return ""


def owner_words(text: str, state: Optional[dict]) -> str:
    """The rendered body / title in the owner's own words. Never raises."""
    try:
        ot = str((state or {}).get("owner_text") or "")
        if not ot or not text:
            return text
        from v2 import owner_vocab as _ov  # noqa: PLC0415
        if not _ov.pr_on(str((state or {}).get("tenant_id") or "")):
            return text
        return _ov.align_prose(text, ot) or text
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_body_v2.owner_words_failed", error=type(e).__name__)
        return text


def invalidate(pr_url: str = "") -> None:
    """Drop the cached state (one PR, or all): the gate / journey just moved. Second live PR (2026-12-21): the
    ready flip wrote the header from a 15-s-old cached state («trying the user journeys» on a verified PR)."""
    if pr_url:
        _CACHE.pop(norm_url(pr_url), None)
    else:
        _CACHE.clear()


def state_for(pr_url: str, *, pr: Optional[dict] = None, spec: Optional[dict] = None, http: Any = None,
              find: Optional[Callable] = None) -> Optional[dict]:
    """The PR's current state: hold reasons (pr_ready_gate.reasons — the hold rules' own output), the checks table,
    language, merged / closed. None when the PR has no Squad request. Never raises."""
    url = norm_url(pr_url)
    if not url:
        return None
    hit = _CACHE.get(url)
    if hit and pr is None and spec is None and time.time() - hit[0] < _CACHE_S:
        return hit[1]
    try:
        if http is None:
            import httpx as http  # noqa: PLC0415
        if spec is None:
            from approval.legacy_ready import spec_for_pr  # noqa: PLC0415
            spec = (find or spec_for_pr)(url)
        if not spec:
            return None
        an = _an(spec)
        pid = str(spec.get("project_id") or "")
        from v2.orchestration import pr_ready_gate as _prg  # noqa: PLC0415
        from v2.orchestration import success_gate as _sg  # noqa: PLC0415
        rs = [dict(r) for r in _prg.reasons(an, pr_url=url, project_id=pid) if isinstance(r, dict)]
        fresh = _repro_fresh(an)
        for r in rs:
            if r.get("kind") in ("fix_unproven", "repro_unproven"):
                r["fresh"] = fresh
        g = an.get(_sg.GATE_KEY) if isinstance(an.get(_sg.GATE_KEY), dict) else {}
        m = _PR_RE.search(url)
        repo, num = m.group(1), m.group(2)
        hdr = _gh_hdr(repo)
        if pr is None and hdr:
            pr = http.get(f"https://api.github.com/repos/{repo}/pulls/{num}", headers=hdr, timeout=15).json() or {}
        pr = pr or {}
        sha = str((pr.get("head") or {}).get("sha") or "")
        ci, ctr = _ci_and_contracts(repo, sha, hdr, http) if (sha and hdr) else ("none", "none")
        if ci in ("none", "no_ci") and g:
            row = _prg._pr_row(g, url)
            if str(row.get("ci") or "") not in ("none", ""):
                ci = {"green": "ok", "red": "fail", "pending": "run"}.get(str(row.get("verdict") or ""), ci)
        jr, jat = _journey(an)
        summ = (an.get(KEY) or {}).get(url) if isinstance(an.get(KEY), dict) else None
        st = {"spec_id": str(spec.get("id") or ""), "tenant_id": str(spec.get("tenant_id") or ""),
              "project_id": pid, "reasons": rs, "gate_status": str(g.get("status") or ""),
              "lang": spec_lang(an, spec), "journey_at": jat,
              "merged": bool(pr.get("merged")), "closed": pr.get("state") == "closed" and not pr.get("merged"),
              "draft": pr.get("draft"), "title": str(pr.get("title") or ""),
              "checks": {"build": _build(an, pid, rs), "ci": ci, "contracts": ctr, "journeys": jr,
                         "build_tests": _build_tests(an, pid)},
              "summary": summ if isinstance(summ, dict) else None, "owner_text": owner_text_of_spec(spec)}
        _CACHE[url] = (time.time(), st)
        return st
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_body_v2.state_failed", pr=url[-60:], error=type(e).__name__)
        return None


def for_write(body: str, lang: str = "", pr_url: str = "", tenant_id: str = "", *, state: Optional[dict] = None,
              title: str = "") -> str:
    """The body a writer PATCHes, rendered in the v2 layout from the current state. Unchanged when the flag is off,
    the body is not Squad's, or no state can be read (a writer never loses its write). Never raises."""
    try:
        b = str(body or "")
        if not b or not is_squad_body(b):
            return body
        url = norm_url(pr_url) or mark_of(b).get("pr", "")
        if not enabled(tenant_id):
            return body
        st = state if state is not None else (state_for(url) if url else None)
        if st is None or not enabled(str(st.get("tenant_id") or "")):
            return body
        ttl = title or str(st.get("title") or "")
        cached = st.get("summary") if isinstance(st.get("summary"), dict) else None
        h = digest(summary_source(parse(b), ttl))
        summ = cached if (cached and cached.get("h") == h) else None
        return owner_words(render(b, pr_url=url, state=st, lang=str(st.get("lang") or "") or lang, summary=summ,
                                  title=ttl, spec_id=str(st.get("spec_id") or "")), st)
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_body_v2.render_failed", error=type(e).__name__)
        return body


def ensure_summary(pr_url: str, body: str, state: dict, *, llm: Optional[Callable] = None,
                   get_spec: Optional[Callable] = None, update_spec: Optional[Callable] = None) -> Optional[dict]:
    """The cached owner summary of this PR, made once per source change (one model call). Never raises."""
    try:
        url = norm_url(pr_url)
        sid = str((state or {}).get("spec_id") or "")
        if not url or not sid:
            return None
        title = str(state.get("title") or "")
        parts = parse(body)
        h = digest(summary_source(parts, title))
        cur = state.get("summary") if isinstance(state.get("summary"), dict) else None
        if cur and cur.get("h") == h:
            return cur
        lg = _lg(state.get("lang") or mark_of(body).get("lang") or _guess_lang(body))
        got = model_summary(parts, lg, title, llm=llm, owner=str(state.get("owner_text") or ""))
        if not got:
            return None
        rec = {"h": h, "lang": lg, "what": got["what"], "try": got["try"], "at": int(time.time())}
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        allrec = dict(_an(get_spec(sid) or {}).get(KEY) or {})
        allrec[url] = rec
        update_spec(sid, analysis={KEY: allrec})
        state["summary"] = rec
        return rec
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_body_v2.ensure_summary_failed", error=type(e).__name__)
        return None


def rerender(pr_url: str, *, http: Any = None, llm: Optional[Callable] = None, summarize: bool = True,
             dry_run: bool = False, closed_ok: bool = False) -> dict:
    """SYNC. Fetch the PR, render its body from the current state, PATCH when it changed. Merged / closed PRs (unless
    closed_ok: the ONE re-render at the merge itself, rerender_closed) and bodies Squad did not write are never
    touched. Never raises."""
    res: dict = {"url": norm_url(pr_url), "patched": False, "skipped": ""}
    try:
        url = res["url"]
        if not url:
            res["skipped"] = "url"
            return res
        if http is None:
            import httpx as http  # noqa: PLC0415
        m = _PR_RE.search(url)
        repo, num = m.group(1), m.group(2)
        hdr = _gh_hdr(repo)
        if not hdr:
            res["skipped"] = "token"
            return res
        api = f"https://api.github.com/repos/{repo}/pulls/{num}"
        pr = http.get(api, headers=hdr, timeout=20).json() or {}
        if (pr.get("merged") or pr.get("state") != "open") and not closed_ok:
            res["skipped"] = "not_open"
            return res
        body = str(pr.get("body") or "")
        if not is_squad_body(body):
            res["skipped"] = "not_squad"
            return res
        st = state_for(url, pr=pr, http=http)
        if st is None:
            res["skipped"] = "no_state"
            return res
        if not enabled(str(st.get("tenant_id") or "")):
            res["skipped"] = "flag_off"
            return res
        if summarize:
            ensure_summary(url, body, st, llm=llm, **({"update_spec": lambda *a, **k: None} if dry_run else {}))
        new = for_write(body, str(st.get("lang") or ""), url, state=st, title=str(pr.get("title") or ""))
        res["old"], res["new"] = body, new
        if new.strip() != body.strip() and not dry_run:
            r = http.patch(api, headers=hdr, json={"body": new}, timeout=20)
            res["patched"] = getattr(r, "status_code", 500) < 300
            _CACHE.pop(url, None)
        nt = "" if closed_ok and pr.get("state") != "open" else \
            _retitle(url, str(pr.get("title") or ""), st)       # never the cut-off request
        if nt:
            res["retitled"] = nt
            if not dry_run:
                r = http.patch(api, headers=hdr, json={"title": nt}, timeout=20)
                res["retitled_ok"] = getattr(r, "status_code", 500) < 300
        return res
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_body_v2.rerender_failed", pr=str(pr_url)[-60:], error=type(e).__name__)
        res["skipped"] = "error:" + type(e).__name__
        return res


def rerender_closed(pr_url: str, *, http: Any = None, render_one: Optional[Callable] = None) -> dict:
    """SYNC. sa-fixes2: at the merge / close of a Squad PR its
    header is rendered once more from the same state, so a merged PR never keeps «❌ متوقف» (acmev1#174 / #175,
    v2#48 were merged under that header). Called from the merge webhook only — PRs merged before it never change.
    No summary call (the cached one is reused). Never raises."""
    try:
        from v2.orchestration import spec_status as _ss  # noqa: PLC0415
        if not _ss.on():
            return {"url": norm_url(pr_url), "patched": False, "skipped": "flag_off"}
        return (render_one or rerender)(pr_url, http=http, summarize=False, closed_ok=True)
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_body_v2.rerender_closed_failed", pr=str(pr_url)[-60:], error=type(e).__name__)
        return {"url": norm_url(pr_url), "patched": False, "skipped": "error"}


async def rerender_spec(spec_id: str, *, get_spec: Optional[Callable] = None,
                        render_one: Optional[Callable] = None) -> int:
    """Every open PR of one request, rendered again (after a state change). Never raises."""
    import asyncio  # noqa: PLC0415
    n = 0
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        from v2 import owner_minimal as _om  # noqa: PLC0415
        for u in _om.pr_urls_of(get_spec(spec_id) or {}):
            r = await asyncio.to_thread(render_one or rerender, u)
            n += bool((r or {}).get("patched"))
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_body_v2.rerender_spec_failed", error=type(e).__name__)
    return n


_SQL_OPEN = ("SELECT DISTINCT ON (lower(rtrim(m.pr_url, '/'))) m.pr_url FROM milestones m "
             "JOIN todos t ON t.id = m.todo_id JOIN specs s ON s.id = t.spec_id "
             "WHERE m.pr_url IS NOT NULL AND m.pr_url <> '' AND s.updated_at > NOW() - INTERVAL '3 days' "
             "ORDER BY lower(rtrim(m.pr_url, '/')), s.updated_at DESC LIMIT 40")
_last_sweep = [0.0]


async def sweep_once(*, fetch_rows: Optional[Callable] = None, now: Optional[float] = None,
                     render_one: Optional[Callable] = None) -> dict:
    """success_gate_sweep (every 2 min; works every SWEEP_EVERY_S): the open PRs of requests touched in the last 3
    days are rendered again, so a status that changed without a body write (a build that started, CI that ended)
    never stays stale. rerender skips merged / closed PRs. Never raises."""
    import asyncio  # noqa: PLC0415
    out = {"scanned": 0, "patched": 0}
    try:
        now = time.time() if now is None else now
        if now - _last_sweep[0] < SWEEP_EVERY_S or not enabled():
            return out
        _last_sweep[0] = now
        if fetch_rows is None:
            import db  # noqa: PLC0415

            def fetch_rows():
                return db.fetch_all(_SQL_OPEN) or []
        for r in fetch_rows():
            out["scanned"] += 1
            res = await asyncio.to_thread(render_one or rerender, str(r.get("pr_url") or ""))
            out["patched"] += bool((res or {}).get("patched"))
        if render_one is None:       # Squad's own untracked duplicate PRs (own cadence, own flag)
            out["dupclose"] = await __import__("v2.pr_dup_close", fromlist=["_"]).sweep_once()
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_body_v2.sweep_failed", error=type(e).__name__)
    return out


# ── «🤖 Squad — updates» comment ────────────────────────────────────────────────────────────────────────────
UPD = {
    "ar": {"head": "### 🤖 Squad — آخر التحديثات", "older": "التحديثات السابقة ({n})",
           "kind": {"result": "أُرسلت النتيجة إلى صاحب الطلب",
                    "result_pending": "النتيجة الكاملة هنا؛ يصل الحكم النهائي إلى صاحب الطلب عند انتهاء الفحوص",
                    "result_unsent": "تعذّر إيصال النتيجة إلى صاحب الطلب", "progress": "تحديث على سير العمل",
                    "chat": "رسالة من Squad", "question": "سؤال من Squad", "_": "تحديث من Squad"}},
    "en": {"head": "### 🤖 Squad — latest updates", "older": "Earlier updates ({n})",
           "kind": {"result": "Result sent to the requester",
                    "result_pending": "Full result here; the final verdict goes to the requester when the checks finish",
                    "result_unsent": "The result could not be delivered to the requester", "progress": "Progress update",
                    "chat": "Message from Squad", "question": "Question from Squad", "_": "Update from Squad"}},
}


def entry_line(e: dict, lang: str) -> str:
    """PURE. One dated line for one update: «**24-11 14:05** — <first plain line>»."""
    lg = _lg(lang)
    at = str((e or {}).get("at") or "")
    m = re.match(r"(\d{4})-(\d{2})-(\d{2}) (\d{2}:\d{2})", at)
    when = f"{m.group(3)}-{m.group(2)} {m.group(4)} UTC" if m else at[:16]
    txt = ""
    for ln in str((e or {}).get("text") or "").split("\n"):
        s = re.sub(r"[\u200b-\u200f\u2060-\u2064\ufeff]", "", ln)          # invisible marks of the chat card
        s = re.sub(r"^[>\s•*-]+", "", s).strip()
        s = re.sub(r"[*_`]", "", s).strip()
        if s:
            txt = s
            break
    lat = len(re.findall(r"[A-Za-z]", re.sub(r"https?://\S+|\b[\w.-]+#\d+\b", "", txt)))
    ok = bool(txt) and ((lg == "ar" and len(_AR_LETTER.findall(txt)) >= max(4, lat))
                        or (lg == "en" and not _AR_LETTER.search(txt)))
    if str((e or {}).get("where") or "") in ("result", "result_pending", "result_unsent"):
        ok = False                               # the result card itself lives in the chat; here one fixed line
    if ok and lg == "ar" and _dialect(txt):
        ok = False                               # the chat card's dialect never reaches the PR (MSA only)
    if not ok:
        w = str((e or {}).get("where") or "")
        lead = re.match(r"^([^\w\s«»'\"(]{1,3})\s", txt or "")
        txt = (lead.group(1) + " " if lead else "") + (UPD[lg]["kind"].get(w) or UPD[lg]["kind"]["_"])
    return f"- **{when}** — {clip(txt, 140)}"


def _dialect(txt: str) -> bool:
    try:
        from v2.product_register import is_dialect  # noqa: PLC0415
        return bool(is_dialect(txt))
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_body_v2.dialect_check_failed", error=type(e).__name__)
        return False


def comment_body(entries: list, lang: str, mark: str) -> str:
    """PURE. The updates comment: newest first, the last 3 visible, the rest collapsed."""
    lg = _lg(lang)
    es = list(reversed([e for e in entries or [] if isinstance(e, dict)]))
    lines = [mark, UPD[lg]["head"], ""] + [entry_line(e, lg) for e in es[:3]]
    if len(es) > 3:
        lines += ["", f"<details><summary>{UPD[lg]['older'].format(n=len(es) - 3)}</summary>", ""]
        lines += [entry_line(e, lg) for e in es[3:]] + ["", "</details>"]
    return "\n".join(lines)[:60000]


__all__ = ["KEY", "T", "enabled", "parse", "render", "status_line", "checks_rows", "classify", "clean",
           "fallback_summary", "model_summary", "state_for", "for_write", "ensure_summary", "rerender",
           "rerender_spec", "sweep_once", "visible", "comment_body", "entry_line", "is_squad_body", "mark_of",
           "norm_url"]
