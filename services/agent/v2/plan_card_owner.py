"""v2/plan_card_owner.py — the plan card reads like one person talking to the owner.

Owner, 2026-11-24/25 (Acme follow-up plan spec_79a55c5f7c6e454f): the plan card mixed Modern Standard
Arabic and Levantine in one message, and carried Squad's own internals:
  «(التطبيق الرئيسي والخلفية V1 هما أفضل تخمين من الاستكشاف ويحتاجان تأكيداً)»   <- discovery's routing doubt
  «أنا متأكد تقريباً من هذا.»                                                       <- the model's self-confidence
  «Main App: … / V1: …»                                                             <- project jargon in step titles
  «:arrow_right_hook: من رقم المرجع: …»                                             <- «↪ from reference:» translated
  «بيحسب كـ 4 طلبات الدمج (8 خطوات، قاعدتين كود). ما في PR، وما في أي رسوم.»       <- «No PR, no charge.» translated
The fixed English lines were machine-translated one by one (the same «Heads up» came back twice, differently), and
the Arabic slots the planner wrote (titles, «done when», order notes) went out as written, in MSA, next to dialect.

Rules (all tenants, all channels; flag default ON, "off" = the previous card byte for byte):
  1. no internals: a parenthesis / sentence about guesses, exploration, confirming the target or how sure Squad is
     is dropped from the intent and every step field (scrub_internal); no confidence line at all;
  2. a step title is a plain outcome sentence: a leading «Main App:» / «[V1]» project prefix is dropped
     (plain_title); the project name stays only as the small «— Project» tag, and only when the plan touches more
     than one project;
  3. the reference goal joins «done when» (no «from reference» label); a reference to another project says
     «Same as in <project>:»;
  4. the size line is a plain honest sentence pair: «📦 Size: Large — 8 steps across 2 projects. It counts as 4
     PRs on your plan; if no PR comes out of it, nothing is counted.» (no «No PR, no charge»);
  5. one register per card: for an Arabic reader every fixed sentence comes from a fixed per-dialect template
     (render), and every Arabic slot the planner wrote goes through card_sentences' register pass (MSA → the
     reader's dialect, one model call per card) — never through the English translator.
PURE helpers; never raise (on any error the text goes out as it came in).
"""
from __future__ import annotations

import re
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.plan_card_owner")

_OFF = ("0", "off", "false", "no")
_AR = "\u0600-\u06FF"
_AR_RX = re.compile(f"[{_AR}]")


def on(tenant_id: str = "") -> bool:
    return "on" not in _OFF


# ── 1. internals ──────────────────────────────────────────────────────────────
# Conservative on purpose: an owner request may itself talk about «confirmation» or an «explore» page — only Squad's
# own routing-doubt words (best guess / from exploration) and its self-confidence sentences count.
_EN_INTERNAL = re.compile(
    r"best[- ]guess|from (?:the )?(?:exploration|discovery)|discovery'?s guess"
    r"|I'?m (?:fairly|not|less|quite|pretty|almost) (?:sure|certain|confident)", re.I)
_AR_INTERNAL = re.compile(
    "أفضل تخمين|تخمين من|من الاستكشاف|حسب الاستكشاف|بحسب الاستكشاف|"
    "متأكدة? تقريب|متأكدة? نوعاً ما|غير متأكد من هذا|درجة الثقة|نسبة الثقة")
_PAREN = re.compile(r"\s*[(（]([^()（）\n]{1,400})[)）]")
_SENT = re.compile(r"(?<=[.!?؟؛;])\s+")


def _internal(s: str) -> bool:
    return bool(_EN_INTERNAL.search(s or "") or _AR_INTERNAL.search(s or ""))


def scrub_internal(text: Optional[str]) -> str:
    """PURE. text without the parentheses / sentences that talk about Squad's guesses, exploration, confirming the
    target or its own confidence. '' when nothing else is left."""
    if not text or not isinstance(text, str):
        return text or ""
    try:
        s = _PAREN.sub(lambda m: "" if _internal(m.group(1)) else m.group(0), text)
        parts = [p for p in _SENT.split(s) if p.strip()]
        kept = [p for p in parts if not _internal(p)]
        out = " ".join(kept).strip()
        out = re.sub(r"\s+([.،,؛;:!?؟])", r"\1", out)
        out = re.sub(r"[ \t]{2,}", " ", out)
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("plan_card_owner.scrub_failed", error=type(e).__name__)
        return text


# ── 2. step titles ────────────────────────────────────────────────────────────
_PREFIX = re.compile(r"^\s*(?:\[(?P<b>[^\]\n]{1,30})\]\s*[:：\-–—]?|(?P<p>[A-Za-z][A-Za-z0-9 ._/&+-]{0,28}?)\s*[:：])\s*")


def plain_title(title: Optional[str], names: tuple = ()) -> str:
    """PURE. «Main App: إنشاء طلب الدفع …» → «إنشاء طلب الدفع …»; «[V1] Add coupons» → «Add coupons». A prefix is
    dropped only when it is a project name / short Latin label (≤ 4 words) and a real sentence is left."""
    t = (title or "").strip()
    if not t:
        return t
    try:
        m = _PREFIX.match(t)
        if not m:
            return t
        pre = (m.group("b") or m.group("p") or "").strip()
        rest = t[m.end():].strip()
        low = {n.lower() for n in names or () if n}
        is_name = pre.lower() in low or any(pre.lower() in n for n in low)
        latin_label = not _AR_RX.search(pre) and len(pre.split()) <= 4
        if not rest or len(rest.split()) < 2 or not (is_name or latin_label):
            return t
        if not _AR_RX.search(rest[:1]) and rest[:1].islower():
            rest = rest[:1].upper() + rest[1:]
        return rest
    except Exception as e:  # noqa: BLE001
        _log.debug("plan_card_owner.title_failed", error=type(e).__name__)
        return t


# ── 3/4. the English source sentences (one slot each) ─────────────────────────
def _pl(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def things_line(n: int) -> str:
    return f"I'll do {_pl(n, 'thing')}:"


DONE_WHEN = "Done when:"
ORDER = "Order:"
def heads_up(n: int) -> str:
    """Names its step: two identical lines in one card are one line after owner_gate.dedupe_lines."""
    return f"⚠️ Heads up: step {n} is more sensitive than the others."


REPLY = "Reply ✅ to go, 📝 to tweak, or ❌ to cancel."
WILL_CHANGE = "Will change:"


def same_as_in(name: str) -> str:
    return f"Same as in {name}:"


def touches_line(names: list) -> str:
    return f"Touches {_pl(len(names), 'project')}: {', '.join(names)}."


TOUCHES_RX = re.compile(r"Touches \d+ projects?: .+\.")


def size_lines(sz: dict, *, left: Optional[int] = None, comped: bool = False, overage_usd: float = 0.0) -> list:
    """The plan card's size sentences (English source): honest, no «No PR, no charge»."""
    prs = int(sz.get("prs") or 1)
    steps = int(sz.get("steps") or 0)
    cbs = int(sz.get("codebases") or 1)
    out = [f"📦 *Size: {sz.get('name', 'Small')}* — {_pl(steps, 'step')} across {_pl(cbs, 'project')}.",
           f"It counts as {_pl(prs, 'PR')} on your plan; if no PR comes out of it, nothing is counted."]
    if comped:
        return out
    if left is not None and left >= 0:
        out.append(f"You have {_pl(left, 'PR')} left.")
        if left < prs and overage_usd:
            out.append(f"Extra PRs are billed at ${overage_usd:g} each on your monthly invoice.")
        elif left < prs:
            out.append("That's not enough for this build — raise the budget in the Admin UI: " + __import__("branding").admin_url() + "/costs")
    return out


# ── 5. fixed per-dialect templates ────────────────────────────────────────────
def _count(n: int, one: str, two: str, few: str, many: str) -> str:
    if n == 1:
        return one
    if n == 2:
        return two
    if 3 <= n <= 10:
        return few.format(n=n)
    return many.format(n=n)


_T = {
    "levantine": {
        "will": "رح يتغيّر:",
        "things": ("رح أعمل شغلة وحدة:", "رح أعمل شغلتين:", "رح أعمل {n} شغلات:", "رح أعمل {n} شغلة:"),
        "done": "بتكون جاهزة لما:", "order": "الترتيب:", "same": "متل ما في {name}:",
        "heads": "⚠️ انتبه: الخطوة {n} حساسة أكتر من غيرها.",
        "reply": "ردّ بـ ✅ لنبلّش، أو 📝 لتعدّل، أو ❌ لتلغي.",
        "touches": "بيشمل {proj}: {names}.",
        "proj": ("مشروع واحد", "مشروعين", "{n} مشاريع", "{n} مشروع"),
        "steps": ("خطوة وحدة", "خطوتين", "{n} خطوات", "{n} خطوة"),
        "prs": ("طلب دمج واحد", "طلبين دمج", "{n} طلبات دمج", "{n} طلب دمج"),
        "size1": "📦 *الحجم: {size}* — {steps} على {proj}.",
        "size2": "بينحسب {prs} من باقتك، وإذا ما طلع ولا طلب دمج ما بينحسب شي.",
        "left": "باقي معك {prs}.", "left0": "ما باقي معك ولا طلب دمج.",
    },
    "msa": {
        "will": "سيتغيّر:",
        "things": ("سأنفّذ مهمة واحدة:", "سأنفّذ مهمتين:", "سأنفّذ {n} مهام:", "سأنفّذ {n} مهمة:"),
        "done": "تكتمل عندما:", "order": "الترتيب:", "same": "كما في {name}:",
        "heads": "⚠️ تنبيه: الخطوة {n} أكثر حساسية من غيرها.",
        "reply": "ردّ بـ ✅ للبدء، أو 📝 للتعديل، أو ❌ للإلغاء.",
        "touches": "يشمل {proj}: {names}.",
        "proj": ("مشروعاً واحداً", "مشروعين", "{n} مشاريع", "{n} مشروعاً"),
        "steps": ("خطوة واحدة", "خطوتان", "{n} خطوات", "{n} خطوة"),
        "prs": ("طلب دمج واحد", "طلبَي دمج", "{n} طلبات دمج", "{n} طلب دمج"),
        "size1": "📦 *الحجم: {size}* — {steps} في {proj}.",
        "size2": "يُحتسب {prs} من باقتك، وإذا لم ينتج أي طلب دمج فلن يُحتسب شيء.",
        "left": "يتبقى لديك {prs}.", "left0": "لم يتبقَّ لديك أي طلب دمج.",
    },
    "egyptian": {
        "will": "هيتغيّر:",
        "things": ("هعمل حاجة واحدة:", "هعمل حاجتين:", "هعمل {n} حاجات:", "هعمل {n} حاجة:"),
        "done": "تبقى خلصانة لما:", "order": "الترتيب:", "same": "زي ما في {name}:",
        "heads": "⚠️ خلّي بالك: الخطوة {n} حساسة أكتر من غيرها.",
        "reply": "رد بـ ✅ عشان نبدأ، أو 📝 عشان تعدّل، أو ❌ عشان تلغي.",
        "touches": "بيشمل {proj}: {names}.",
        "proj": ("مشروع واحد", "مشروعين", "{n} مشاريع", "{n} مشروع"),
        "steps": ("خطوة واحدة", "خطوتين", "{n} خطوات", "{n} خطوة"),
        "prs": ("طلب دمج واحد", "طلبين دمج", "{n} طلبات دمج", "{n} طلب دمج"),
        "size1": "📦 *الحجم: {size}* — {steps} على {proj}.",
        "size2": "بيتحسب {prs} من باقتك، ولو مطلعش ولا طلب دمج مش هيتحسب حاجة.",
        "left": "فاضل معاك {prs}.", "left0": "مفيش طلبات دمج فاضلة معاك.",
    },
    "gulf": {
        "will": "بيتغيّر:",
        "things": ("بسوي شي واحد:", "بسوي شيئين:", "بسوي {n} أشياء:", "بسوي {n} شي:"),
        "done": "تكون جاهزة لمّا:", "order": "الترتيب:", "same": "مثل ما في {name}:",
        "heads": "⚠️ انتبه: الخطوة {n} حساسة أكثر من غيرها.",
        "reply": "رد بـ ✅ عشان نبدأ، أو 📝 عشان تعدّل، أو ❌ عشان تلغي.",
        "touches": "يشمل {proj}: {names}.",
        "proj": ("مشروع واحد", "مشروعين", "{n} مشاريع", "{n} مشروع"),
        "steps": ("خطوة وحدة", "خطوتين", "{n} خطوات", "{n} خطوة"),
        "prs": ("طلب دمج واحد", "طلبين دمج", "{n} طلبات دمج", "{n} طلب دمج"),
        "size1": "📦 *الحجم: {size}* — {steps} على {proj}.",
        "size2": "ينحسب {prs} من باقتك، وإذا ما طلع ولا طلب دمج ما ينحسب شي.",
        "left": "باقي عندك {prs}.", "left0": "ما باقي عندك ولا طلب دمج.",
    },
}
_SIZES = {"small": "صغير", "medium": "متوسط", "large": "كبير"}

_HEADS_RX = re.compile(r"^⚠️ Heads up: step (?P<n>\d+) is more sensitive than the others\.$")
_THINGS_RX = re.compile(r"^I'll do (?P<n>\d+) things?:$")
_SAME_RX = re.compile(r"^Same as in (?P<name>[^\n:]{1,80}):$")
_TOUCH_RX = re.compile(r"^Touches (?P<n>\d+) projects?: (?P<names>.+)\.$")
_SIZE1_RX = re.compile(r"^📦 \*Size: (?P<size>[A-Za-z]+)\* — (?P<s>\d+) steps? across (?P<p>\d+) projects?\.$")
_SIZE2_RX = re.compile(r"^It counts as (?P<n>\d+) PRs? on your plan; if no PR comes out of it, nothing is counted\.$")
_LEFT_RX = re.compile(r"^You have (?P<n>\d+) PRs? left\.$")


def render(src: str, lang: str, dialect: str = "") -> Optional[str]:
    """PURE. The fixed text of one plan-card source sentence for an Arabic reader in `dialect`, or None (→ the
    model, as before)."""
    try:
        L = str(lang or "").strip().lower().replace("_", "-").split("-")[0]
        t = _T.get(str(dialect or "").strip().lower())
        s = (src or "").strip()
        if L != "ar" or not t or not s or not on():
            return None
        if s == DONE_WHEN:
            return t["done"]
        if s == ORDER:
            return t["order"]
        if s == REPLY:
            return t["reply"]
        if s == WILL_CHANGE:
            return t["will"]
        m = _HEADS_RX.match(s)
        if m:
            return t["heads"].format(n=m.group("n"))
        m = _THINGS_RX.match(s)
        if m:
            return _count(int(m.group("n")), *t["things"])
        m = _SAME_RX.match(s)
        if m:
            return t["same"].format(name=m.group("name"))
        m = _TOUCH_RX.match(s)
        if m:
            names = "، ".join(x.strip() for x in m.group("names").split(",") if x.strip())
            return t["touches"].format(proj=_count(int(m.group("n")), *t["proj"]), names=names)
        m = _SIZE1_RX.match(s)
        if m and m.group("size").lower() in _SIZES:
            return t["size1"].format(size=_SIZES[m.group("size").lower()],
                                     steps=_count(int(m.group("s")), *t["steps"]),
                                     proj=_count(int(m.group("p")), *t["proj"]))
        m = _SIZE2_RX.match(s)
        if m:
            return t["size2"].format(prs=_count(int(m.group("n")), *t["prs"]))
        m = _LEFT_RX.match(s)
        if m:
            n = int(m.group("n"))
            return t["left0"] if n == 0 else t["left"].format(prs=_count(n, *t["prs"]))
        return None
    except Exception as e:  # noqa: BLE001
        _log.debug("plan_card_owner.render_failed", error=type(e).__name__)
        return None


def in_target_script(seg: str, lang: str) -> bool:
    """An Arabic slot for an Arabic reader: it needs the register pass, never the English translator."""
    L = str(lang or "").strip().lower().split("-")[0]
    if L != "ar" or not seg:
        return False
    return len(_AR_RX.findall(seg)) > len(re.findall(r"[A-Za-z]", seg))


# ── last-mile defence (owner_vocab.align): the same internals in an already-rendered Arabic line ────────────
_AR_SURE_SENT = re.compile(r"(?:^|(?<=[.!؟] ))\s*(?:أنا\s+)?(?:متأكدة?|واثقة?)\s+(?:تقريباً|تقريبا|نوعاً ما|نوعا ما|من هذا|من هاد)"
                           r"[^.!؟\n]*[.!؟]?\s*")
_REF_LABEL = re.compile(r"(?::arrow_right_hook:|↪️?)?\s*من (?:رقم )?المرجع\s*:\s*")


def scrub_line(line: str) -> str:
    """PURE. One Arabic owner line without guess / confidence internals and the «من رقم المرجع:» label."""
    if not line or not on():
        return line
    try:
        s = _PAREN.sub(lambda m: "" if _internal(m.group(1)) else m.group(0), line)
        s = _AR_SURE_SENT.sub("", s)
        s = _REF_LABEL.sub(" ", s)
        s = re.sub(r"\s+([.،؛!؟])", r"\1", s)
        s = re.sub(r"(?<=\S)[ \t]{2,}", " ", s).rstrip()
        return s
    except Exception as e:  # noqa: BLE001
        _log.debug("plan_card_owner.scrub_line_failed", error=type(e).__name__)
        return line


__all__ = ["DONE_WHEN", "heads_up", "ORDER", "REPLY", "TOUCHES_RX", "in_target_script", "on", "plain_title",
           "WILL_CHANGE", "render", "same_as_in", "scrub_internal", "scrub_line", "size_lines", "things_line", "touches_line"]
