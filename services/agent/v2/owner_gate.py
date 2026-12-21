"""v2/owner_gate.py — the LAST check on every owner-facing chat message.

Owner, 2026-11-19 (the «Advisor» request: superagent#57 · v1API#452 · Studyportal#256): one
Slack thread mixed Levantine, MSA and English («Pull request يبقى…», «لا تعمل merge»), carried
machine-translation garbage («سوبر وكيل», «git سجل», «ذيل -100», «خطأ(s)», «انشر (نشر)»), raw
shell / python heredocs under «ما الذي فشل», «? بيخدمه» service names, and the same warning twice.
Each of those had a fix at its source (a085ed82, b1784e2e …), but nothing checked the text that
actually leaves Squad — so every new path could bring the same faults back. This module is that
check. It runs in shared.wa_send right after customer_outbound.prepare (the text is final: rendered
in the reader's language) and before the channel split, for every tenant and channel.

Deterministic first:
  1. internal commands never reach the owner: script / shell / heredoc spans and lines, and their
     translated garbage («git سجل», «ذيل -100», «خطأ(s)») — the sentence that carried one is dropped;
  2. no «?» in place of a service name — that line (or its numbered item) is dropped;
  3. machine-translation glosses «انشر (نشر)», «العقود (العقود)» collapse to the word;
  4. Arabic: English workflow words in prose become Arabic («لا تعمل merge لـ X» → «لا تدمج X»,
     «pull request» → «طلب الدمج», «Deploy» → «نشر») — code spans, links and names untouched;
  5. the same line twice in one message is kept once; the same warning (same text, or the same
     ≥2 endpoints) to the same chat within 15 minutes is not sent again;
  6. conflicting counts for the same thing in one message ("13 issues" / "11 mismatches") are logged.
Then ONE language-layer pass, only when needed: lines in the other register (MSA inside a Levantine
message or the reverse) and plain English sentences inside a non-English message are rewritten in
the reader's register (SQ_AR_DIALECT; Levantine when none is stored — the product's fixed Arabic
lines are Levantine). A line the model can't fix is kept: the owner never gets silence.
Never raises; on any error the text goes out as it came in.
"""
from __future__ import annotations

import asyncio
import difflib
import functools
import json
import re
import time
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.owner_gate")
_OFF = ("0", "off", "false", "no")
def enabled() -> bool:
    return True


# ── shared patterns ───────────────────────────────────────────────────────────
_AR = r"\u0600-\u06FF"
_AR_RX = re.compile(f"[{_AR}]")
_BIDI = re.compile(r"[\u200e\u200f\u2066-\u2069\u202a-\u202e\u2060-\u2064]")
_TOKEN = "\u27e6{}\u27e7"                       # ⟦n⟧
_TOKEN_RX = re.compile(r"\u27e6(\d+)\u27e7")
_CMD = "\u27eaCMD\u27eb"                        # ⟪CMD⟫

# a code span / fence (single- or multi-line)
_SPAN_RX = re.compile(r"\x60\x60\x60[\s\S]*?\x60\x60\x60|\x60[^\x60]{1,2000}\x60")
# what makes a span an INTERNAL command / script rather than a name, route or path
_SCRIPTY = re.compile(
    r"<<-?\s*['\"]?[A-Za-z_]\w*['\"]?"                       # heredoc
    r"|(?:^|[\s;&|(])git\s+(?:log|diff|show|status|rev-parse|blame|ls-files|grep|stash|reset|checkout)\b"
    r"|(?:^|[\s;&|(])python3?\s+(?:-\s|-c\b|-m\s+pip)"
    r"|(?:^|\s)cd\s+[/~.\w-]+\s*(?:;|&&)"
    r"|\|\s*(?:tail|head|grep|sed|awk|xargs|wc|sort)\b"
    r"|&&|2>&1|>\s*/dev/null|;\s*(?:cd|git|python3?|npm|dotnet|ls|cat)\b"
    r"|\bopen\([^)]*encoding\s*="
    r"|(?:^|\n)\s*(?:[a-z_]\w*\s*=\s*['\"\[{(]|import\s+\w|from\s+\w+\s+import|def\s+\w+\(|print\()",
    re.M)
# command text that escaped backticks, and what a translator makes of it
_LOOSE_CMD = re.compile(
    r"(?<![\w-])(?:git|cd|python3?|pip3?|npm|npx|pnpm|yarn|dotnet|bash|tail|grep|sed|awk|curl)\s+[^\n]*?"
    r"(?:;|\|\s|&&|>\s*/dev/null|<<)[^\n]*"
    rf"|(?<![\w-])git\s+[{_AR}]+(?:\s+-{{1,2}}[\w-]+)*"            # «git سجل --oneline»
    rf"|(?<![\w{_AR}])(?:ذيل|رأس)\s+-\d+"                           # «ذيل -100» (tail -100)
    r"|\b\d+\s+(?:Error|Warning|خطأ|تحذير)\s*\(s\)"                 # «0 خطأ(s)» / "0 Error(s)"
    rf"|[{_AR}]+\(s\)")
_SENT_SPLIT = re.compile(r"(?<=[.!؟?])\s+")
_FAIL_LABEL = re.compile(r"^\W*(?:what failed|ما الذي فشل|شو (?:اللي )?فشل|اللي فشل)\s*:?\s*$", re.I)
# «?» standing where a service name belongs: "بين: ? بيخدمه", "? calls GET /x", "أضف X لـ ?" — never a
# sentence-final question mark ("Continuer ?" in French typography stays).
_QMARK_NAME = re.compile(r"(?:^|[\s:(\u2066-\u2069])\?[\s\u2066-\u2069]+(?=[\u0600-\u06FFa-z])"
                         r"|(?:لـ|ل|to|for|on)\s*\?(?=[\s.،,\u2066-\u2069]|$)")
_ITEM_HEAD = re.compile(r"^\W*\d+\.\s")
_GLOSS = re.compile(rf"([{_AR}][{_AR}\u064B-\u0652]+)\s*\(([{_AR}][{_AR}\u064B-\u0652 ]{{1,30}})\)")
_URL_RX = re.compile(r"<[^<>\n]+>|https?://\S+")
_REF_RX = re.compile(r"\b[\w.-]+#\d+\b")
_ENDPOINT_RX = re.compile(r"\b(?:GET|POST|PUT|DELETE|PATCH)\s+/[\w/{}.:-]+")
_LATIN_RUN = re.compile(r"(?:[A-Za-z][A-Za-z'\u2019-]*[\s,]+){4,}[A-Za-z][A-Za-z'\u2019-]*")
_IDENT = re.compile(r"\b(?:[a-z]+[A-Z]\w*|[A-Z]{2,}\w*|\w+[_./]\w+[\w./]*)\b")

# register markers (whole words / phrases)
_MSA = ("لا يمكن", "يمكن", "يجب", "سوف", "لقد", "الذي", "التي", "لم يتم", "تم ", "إذ إن", "لا يزال",
        "لا تقم", "لم نتمكن", "ليست", "ليس ", "هناك", "الخاص به", "لذلك", "حيث", "يبقى", "قيد التنفيذ",
        "إضافةً", "بعد ذلك", "هذا ", "هذه ", "ذلك ", "أيضاً", "أيضا", "عبر ", "لكي ")
_MSA_STRONG = ("الذي", "التي", "يستدعي", "لم يتم", "سوف", "لقد", "يجب")
_LEV = ("بدها", "بدك", "بدّك", "هلق", "هلأ", "لسا", "لسّا", "شو ", "ليش", "هيك", "هاد", "هاي", "هال",
        "بيخدم", "بينادي", "ما في", "مش ", "عم ", "رح ", "خلّي", "خلي ", "ضيف", "اعمل", "منصلّح", "ابعتلي",
        "الجاية", "كمان", "بتستاهل", "انعمل", "خلص", "ما قدرنا", "منقدر", "بيقرأ", "بيبعت", "تأكّد", "خبّرنا",
        "موجودين", "تغيّرت", "ما تأكدنا", "بس ", "لحتى", "منيح", "يعني ", "وين")
_COUNT_RX = re.compile(r"(?:\((\d+)\)|(\d+))\s*(?:\(\d+\))?\s*(?:من\s+)?(?:مشاكل|مشكلة|مشكلات|حالة عدم تطابق|حالات عدم تطابق"
                       r"|issues?|problems?|contract mismatch(?:es)?)"
                       r"|(?:مشاكل|مشكلات)\s+[^\n(]{0,40}\((\d+)\)")

# Arabic prose: English workflow words → Arabic (order matters: phrases before words)
_AR_TERMS = [
    (r"(?:ال|الـ\s*)?merge\s+و\s*(?:ال|الـ\s*)?deploy", "الدمج والنشر"),
    (r"(?:ملف\s+)?migrations?\s+(?:لـ?\s*)?(?:ال)?قاعدة\s+(?:ال)?بيانات", "ملف تغيير قاعدة البيانات"),
    (r"(?:لا|ما)\s+تعمل(?:ي)?\s+(?:له\s+|لها\s+)?merge\s+(?:لـ\s*|ل(?=\S))?", "لا تدمج "),
    (r"اعمل(?:ي)?\s+merge\s+(?:لـ\s*|ل(?=\S))?", "ادمج "),
    (r"تعمل(?:ي)?\s+(?:له\s+|لها\s+)?merge\s+(?:لـ\s*|ل(?=\S))?", "تدمج "),
    (r"متعمل\s+(?:له|لها)\s+merge", "مدموج"),
    (r"(?:انعمل|عملنا|عملت)\s+(?:له\s+|لها\s+)?merge", "اندمج"),
    (r"اعمل(?:ي)?\s+deploy\s+(?:لـ\s*|ل(?=\S))?", "انشر "),
    (r"تعمل(?:ي)?\s+(?:له\s+|لها\s+)?deploy\s+(?:لـ\s*|ل(?=\S))?", "تنشر "),
    (r"(?:ال|الـ\s*)merge", "الدمج"),
    (r"(?:ال|الـ\s*)deploy", "النشر"),
    (r"(?:ب|في\s+)(?:هذا|هاد|هالـ\s*|ها\s*ال)\s*pull\s+request", "بطلب الدمج {this}"),
    (r"(?:ب|بال|بالـ\s*)pull\s+request", "بطلب الدمج"),
    (r"(?:هاد|هذا|هالـ\s*|ها\s*ال)\s*pull\s+request", "طلب الدمج {this}"),
    (r"(?:ال|الـ\s*)?pull\s+requests", "طلبات الدمج"),
    (r"(?:ال|الـ\s*)?pull\s+request", "طلب الدمج"),
    (r"(?:ال|الـ\s*)PRs\b", "طلبات الدمج"),
    (r"(?<![\w#])PRs\b(?!\s*[\w.-]+#)", "طلبات الدمج"),
    (r"(?:ملف\s+)?قاعدة\s+(?:ال)?بيانات\s+migrations?(?![\w/.-])", "ملف تغيير قاعدة البيانات"),
    (r"(?:ملف\s+)?(?:database\s+)?migrations?(?![\w/.-])", "ملف تغيير قاعدة البيانات"),
    (r"(?<![\w-])merge(?![\w-])", "دمج"),
    (r"(?<![\w-])deploy(?![\w-])", "نشر"),
]
_AR_TERMS_RX = [(re.compile(p, re.I), r) for p, r in _AR_TERMS]

# owner-gate-words (owner 2026-11-19): ONE English workflow word inside Arabic prose is caught
# too, not only runs of 5+ English words («عشان اللي بيحتاجه يكون live أول شي», «ادمج … على main»).
# The deterministic words first; a branch name becomes code; any other workflow word left gets the
# one rewrite pass.
_AR_WORDS = [
    (r"(?<![\w\x60-])(?:main|master)(?![\w\x60-])", lambda m: "\x60" + m.group(0) + "\x60"),
    (r"(?<![\w-])(?:live|deployed)(?![\w-])", "منشور"),
    (r"(?<![\w-])merged(?![\w-])", "مدموج"),
    (r"(?<![\w-])drafts?(?![\w-])", "مسودة"),
    (r"(?<![\w-])ready(?![\w-])", "جاهز"),
]
_AR_WORDS_RX = [(re.compile(p), r) for p, r in _AR_WORDS]
# «بعد ما تعمل merge لـ X» / «قبل ما …» is «after / before you merge X», not the negation «لا تدمج»
# (the live re-render read «بعد لا تدمج superagent#57»): the conjunction keeps «ما».
_AR_CONJ_RX = re.compile(r"(?<![\u0600-\u06FF])(بعد|قبل|لحتى|لما|لمّا|من)\s+ما\s+(ت?)عمل(?:ي)?\s+(?:له\s+|لها\s+)?"
                         r"(merge|deploy)\s+(?:لـ\s*|ل(?=\S))?", re.I)


_AL_TATWEEL_RX = re.compile(r"(?<![\u0600-\u06FF])(و|ب|ل|ف)?الـ\s+(?=[\u0600-\u06FF])")   # «الـ دمج» → «الدمج»
_INTO_BRANCH_RX = re.compile(r"(?<![\u0600-\u06FF])(?:داخل|إلى|الى)\s+(?=\x60(?:main|master)\x60|\u27e6)")
_LEV_THIS = ((re.compile(r"(?<![\u0600-\u06FF])(ب|و|ف)?هذا(?![\u0600-\u06FF])"), r"\1هاد"),
             (re.compile(r"(?<![\u0600-\u06FF])(ب|و|ف)?هذه(?![\u0600-\u06FF])"), r"\1هاي"))


_THIS_PR_RX = re.compile(r"(?<![\u0600-\u06FF])(?:ب|في\s+)(?:هاد|هذا)\s*([\u2066-\u2069]*)طلب الدمج([\u2066-\u2069]*)"
                         r"(?![\u0600-\u06FF])")


def _fixed_on() -> bool:
    """card-fixed-sentences (sq-output-root3, default on)."""
    try:
        from v2 import fixed_sentences as _fx  # noqa: PLC0415
        return _fx.enabled()
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_gate.fixed_flag_failed", error=type(e).__name__)
        return True


def _conj(m: re.Match) -> str:
    return f"{m.group(1)} ما {'تدمج' if m.group(3).lower() == 'merge' else 'تنشر'} "   # lower-case only: «Main» / «Live» in a name stay
_AR_WORKFLOW_LEFT = re.compile(r"(?<![\w-])(?:live|deploy\w*|merge\w*|draft\w*|ready|build|commit\w*|push|branch|"
                               r"review\w*|staging|production|release|rollback|approve\w*|rebase|checkout|"
                               r"pipeline|workflow)(?![\w-])", re.I)
# owner-card-register (owner 2026-11-21, superagent#58 · v1API#461): the card mixed Levantine with MSA
# lines the gate never saw — «تُجرَّب رحلة المستخدم … يُضاف جدول» (passive), «أصبح بإمكان المستشار الآن …»,
# «لا حاجة لـ …»: none of them carried a word of _MSA. More MSA signals, and short lines count.
_MSA_MORE = ("الآن", "أصبح", "أصبحت", "بإمكان", "لا حاجة", "إلى ", "لدى", "حالياً", "حاليًا", "فقط", "عندما",
             "ثم ", "لم ", "لن ", "ليس", "يتم", "سيتم", "كما ", "ضمن", "بحيث", "ما زال", "ما زالت", "قيد ")
# owner-register-whole-words (sq-card-1121b, owner 2026-11-21): the How-to-use bullet «إذا لم توجد دورة مطابقة
# تمامًا يقترح أقرب الدورات … إلا إذا كانت القائمة فارغة» passed both register passes — the Levantine marker «رح »
# matched INSIDE «يقترح » (substring), so the line looked spoken. Markers now match only at the start of a word
# (an optional و / ف / ب / ل before it), text quoted in «» never counts (it is what the product literally says),
# and these MSA signals count too.
_MSA_WORDS = ("إلا إذا", "إذا كانت", "إذا كان ", "لا توجد", "لا يوجد", "توجد", "يوجد", "يقترح", "يقوم", "تمامًا",
              "تماماً", "التالية", "لا يقول", "فارغة")
_QUOTED = re.compile(r"«[^«»\n]*»")


def whole_words_on() -> bool:
    return True


# «رح بيقول» → «رح يقول»: a future / modal particle takes the bare verb (the rewrite model over-applies بـ)
_FUT_B = re.compile(rf"(?<![{_AR}])((?:ما\s+)?(?:رح|لازم|بدّه|بده|بدها|بدّها)\s+)ب(?=[يتن][{_AR}]{{2,}})")


def spoken_fix(line: str) -> str:
    """Deterministic spoken-Levantine touch-ups on a line the model rewrote."""
    return _FUT_B.sub(r"\1", line) if line and whole_words_on() else line


@functools.lru_cache(maxsize=1024)
def _word_rx(w: str) -> re.Pattern:
    return re.compile(rf"(?<![{_AR}A-Za-z])[وفبل]?{re.escape(w)}")
_PASSIVE = re.compile(r"(?<![؀-ۿ])[وفل]?[يت]ُ[؀-ۿ]")    # يُضاف، تُجرَّب، ويُرسل


def register_on() -> bool:
    return True


def _msa_more(plain: str) -> int:
    if not register_on():
        return 0
    return _score(plain, _MSA_MORE) + len(_PASSIVE.findall(plain)) + (_score(plain, _MSA_WORDS) if whole_words_on() else 0)


def needs_register(text: str, dialect: str) -> bool:
    """An Arabic sentence of the owner card written in MSA while the reader reads a dialect (no dialect marker)."""
    if not text or dialect in ("", "msa") or not register_on():
        return False
    plain = _IDENT.sub(" ", _URL_RX.sub(" ", _SPAN_RX.sub(" ", _BIDI.sub("", text))))
    if len(re.findall(rf"[{_AR}]+", plain)) < 3 or len(_AR_RX.findall(plain)) <= len(re.findall(r"[A-Za-z]", plain)):
        return False
    from v2 import product_register as _pr  # noqa: PLC0415 — its dialect markers
    return not _pr.is_dialect(plain) and _score(plain, _LEV) == 0


async def to_register(lines: list, dialect: str, *, rewrite=None, names: tuple = ()) -> dict:
    """{line: the same line in the reader's register} — ONE model pass, every name / code / link / number kept
    (validated as fix_register does). Lines that fail validation are left out. Never raises."""
    out: dict = {}
    if not lines:
        return out
    try:
        masked = [_mask(x, names) for x in lines]
        src = [m[0] for m in masked]
        got = (rewrite or (lambda ls, lb: _llm_rewrite(ls, lb)))
        new = await asyncio.get_running_loop().run_in_executor(None, got, src, _target_label("ar", dialect))
        for (m, toks), orig, n in zip(masked, lines, new or []):
            if isinstance(n, str) and _valid(m, n, "ar"):
                out[orig] = _unmask(spoken_fix(n) if dialect == "levantine" else n, toks)
        again = [x for x in lines if needs_register(out.get(x, x), dialect)]   # came back still MSA: one more pass
        if again and rewrite is None:
            src2 = [_mask(out.get(x, x), names) for x in again]
            new2 = await asyncio.get_running_loop().run_in_executor(None, got, [m for m, _t in src2],
                                                                    _target_label("ar", dialect))
            for (m, toks), orig, n in zip(src2, again, new2 or []):
                if isinstance(n, str) and _valid(m, n, "ar"):
                    out[orig] = _unmask(spoken_fix(n) if dialect == "levantine" else n, toks)
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_gate.to_register_failed", error=type(e).__name__)
    return out


def _is_ar(lang: str) -> bool:
    return str(lang or "").lower().startswith("ar")


def _norm_line(s: str) -> str:
    s = _BIDI.sub("", s or "")
    s = re.sub(r"[\W_]+", " ", s, flags=re.U)
    return re.sub(r"\s+", " ", s).strip().lower()


def _ar_norm(w: str) -> str:
    w = re.sub(r"[\u064B-\u0652\u0640]", "", w or "").strip()
    w = re.sub(r"^(?:وال|بال|فال|كال|لل|ال)", "", w)
    return w.translate(str.maketrans("أإآة", "اااه"))


# ── masking: what the gate must never change ──────────────────────────────────
def _mask(text: str, names: tuple = ()) -> tuple:
    toks: list = []

    def keep(m: re.Match) -> str:
        toks.append(m.group(0))
        return _TOKEN.format(len(toks) - 1)

    t = _SPAN_RX.sub(keep, text)
    t = _URL_RX.sub(keep, t)
    for n in sorted({x for x in names if x and re.search(r"[A-Za-z]", x) and len(x) >= 3}, key=len, reverse=True):
        t = re.sub(r"(?<![\w])" + re.escape(n) + r"(?![\w])", keep, t)
    t = _REF_RX.sub(keep, t)
    t = _ENDPOINT_RX.sub(keep, t)
    return t, toks


def _unmask(text: str, toks: list) -> str:
    for _ in range(3):
        new = _TOKEN_RX.sub(lambda m: toks[int(m.group(1))] if int(m.group(1)) < len(toks) else m.group(0), text)
        if new == text:
            break
        text = new
    return text


# ── 1. commands ───────────────────────────────────────────────────────────────
def strip_commands(text: str) -> tuple:
    """(text, n): internal command spans / lines and their translated garbage removed with the
    sentence that carried them; a failure label left with nothing after it goes too."""
    n = [0]

    def span(m: re.Match) -> str:
        body = m.group(0).strip("\x60")
        if _SCRIPTY.search(body) or _LOOSE_CMD.search(body):
            n[0] += 1
            return _CMD
        return m.group(0)

    t = _SPAN_RX.sub(span, text)

    def loose(m: re.Match) -> str:
        n[0] += 1
        return _CMD

    # never inside a remaining (harmless) code span
    parts = re.split(r"(\x60[^\x60\n]*\x60)", t)
    t = "".join(p if p.startswith("\x60") else _LOOSE_CMD.sub(loose, p) for p in parts)
    if not n[0]:
        return text, 0
    out = []
    for line in t.split("\n"):
        if _CMD not in line:
            out.append(line)
            continue
        lead = re.match(r"^(\s*(?:[•*\-]|\d+\.)?\s*)", line).group(1)
        sents = [s for s in _SENT_SPLIT.split(line[len(lead):]) if _CMD not in s]
        rest = " ".join(s.strip() for s in sents).strip()
        if not rest or _FAIL_LABEL.match(rest) or not re.search(rf"[{_AR}A-Za-z]", rest):
            continue
        out.append(lead + rest)
    return "\n".join(out), n[0]


# ── 2. «?» service names ──────────────────────────────────────────────────────
def drop_unknown_names(text: str) -> tuple:
    paras = re.split(r"(\n\s*\n)", text)
    dropped = 0
    out = []
    for p in paras:
        if not p.strip() or "?" not in p:
            out.append(p)
            continue
        lines = p.split("\n")
        clean = [ln for ln in lines if not _QMARK_NAME.search(_SPAN_RX.sub("", _URL_RX.sub("", ln)))]
        if len(clean) == len(lines):
            out.append(p)
            continue
        first = next((ln for ln in lines if ln.strip()), "")
        dropped += 1
        if _ITEM_HEAD.match(_BIDI.sub("", first)):
            continue                                    # the whole numbered item
        out.append("\n".join(clean))
    t = "".join(out)
    return re.sub(r"\n{3,}", "\n\n", t), dropped


# ── 3. glosses ────────────────────────────────────────────────────────────────
def collapse_glosses(text: str) -> tuple:
    n = [0]

    def sub(m: re.Match) -> str:
        a, b = _ar_norm(m.group(1)), _ar_norm(m.group(2))
        if a and b and (a == b or a in b or b in a or difflib.SequenceMatcher(None, a, b).ratio() >= 0.6):
            n[0] += 1
            return m.group(1)
        return m.group(0)

    return _GLOSS.sub(sub, text), n[0]


# ── 4. Arabic workflow words ──────────────────────────────────────────────────
def arabic_terms(text: str, names: tuple = (), dialect: str = "levantine") -> tuple:
    masked, toks = _mask(text, names)
    this = "هذا" if dialect == "msa" else "هاد"
    n = 0
    out_lines = []
    for line in masked.split("\n"):
        if _AR_RX.search(line):
            line, k = _AR_CONJ_RX.subn(_conj, line)
            n += k
            for rx, rep in _AR_TERMS_RX:
                line, k = rx.subn(rep.replace("{this}", this), line)
                n += k
            # «طلبات الدمج الثلاثة PRs» / «في طلب الدمج pull request» → the term once
            line, k = re.subn(r"(طلب(?:ات)? الدمج)((?:\s+[\u0600-\u06FF]+)?)[\s\u2066-\u2069]+طلب(?:ات)? الدمج(?![\u0600-\u06FF])",
                              r"\1\2", line)
            n += k
            # «3. Merge X» rendered as the noun «3. دمج X» → the imperative
            line, k = re.subn(r"^(\W*\d+\.\s+)دمج\s+(?=\u27e6)", r"\1ادمج ", line)
            n += k
            for rx, rep in _AR_WORDS_RX:
                line, k = rx.subn(rep, line)
                n += k
            line, k = _AL_TATWEEL_RX.subn(lambda m: (m.group(1) or "") + "ال", line)
            n += k
            if re.match(r"^\W*(?:\d+\.\s+)?ادمج\s", line):     # «ادمج X داخل main» → «على main»
                line, k = _INTO_BRANCH_RX.subn("على ", line)
                n += k
            if dialect != "msa" and _score(line, _LEV) >= 1:   # one register per line: «موجودين بهذا»
                for rx, rep in _LEV_THIS:
                    line, k = rx.subn(rep, line)
                    n += k
            if _fixed_on():   # «بهاد طلب الدمج» (demonstrative before a bare noun) → «بطلب الدمج هاد»
                line, k = _THIS_PR_RX.subn(lambda m: ("في " if dialect == "msa" else "ب") + m.group(1) + "طلب الدمج"
                                           + m.group(2) + " " + ("هذا" if dialect == "msa" else this), line)
                n += k
            line = re.sub(r"[ \t]{2,}", " ", line)
        out_lines.append(line)
    return (_unmask("\n".join(out_lines), toks), n) if n else (text, 0)


# ── 5. duplicates ─────────────────────────────────────────────────────────────
def dedupe_lines(text: str) -> tuple:
    seen, out, n = set(), [], 0
    for line in text.split("\n"):
        k = _norm_line(line)
        if len(k) >= 25 and k in seen:
            n += 1
            continue
        if len(k) >= 25:
            seen.add(k)
        out.append(line)
    return "\n".join(out), n


_RECENT: dict = {}
_WINDOW_S = 15 * 60


def _is_warning(text: str) -> bool:
    head = _BIDI.sub("", text or "").lstrip()
    return head.startswith(("⚠", "⛔", "ℹ", ":warning:", ":no_entry:", "*⚠", "*⛔", "*ℹ"))


def _shared_repeat(key: str, norm: str, eps: frozenset) -> bool:
    """Cross-process (agent + worker): claim the warning's text key and, with ≥2 endpoints, its endpoint
    key for 15 minutes in Redis (utils.once; in-process fallback when Redis is down). True = a repeat."""
    import hashlib  # noqa: PLC0415

    from utils import once as _once  # noqa: PLC0415
    who = hashlib.sha1(key.encode()).hexdigest()[:16]
    t_new = _once.claim_once(f"owner_gate:{who}:t:{hashlib.sha1(norm.encode()).hexdigest()[:20]}", _WINDOW_S)
    e_new = True
    if len(eps) >= 2:
        e_new = _once.claim_once(
            f"owner_gate:{who}:e:{hashlib.sha1('|'.join(sorted(eps)).encode()).hexdigest()[:20]}", _WINDOW_S)
    return not (t_new and e_new)


def repeated_warning(text: str, key: str, memo: Optional[dict] = None, now: Optional[float] = None) -> bool:
    """True when the same warning (same text, or the same ≥2 endpoints) already went to this chat
    within 15 minutes. Records the message either way. memo=None in production: shared across the agent
    and worker processes through Redis; a memo dict keeps it local (replays)."""
    norm = _norm_line(re.sub(r"\d+", "#", text))
    eps = frozenset(re.sub(r"\{[^}]*\}", "{}", e) for e in _ENDPOINT_RX.findall(text))
    warn = _is_warning(text)
    if memo is None and now is None:
        if not warn:
            return False
        try:
            return _shared_repeat(key, norm, eps)
        except Exception as e:  # noqa: BLE001 — the per-process memory below
            _log.debug("owner_gate.shared_dedupe_failed", error=type(e).__name__)
    memo = _RECENT if memo is None else memo
    now = time.time() if now is None else now
    hist = [h for h in memo.get(key, []) if now - h[0] < _WINDOW_S]
    dup = warn and any(h[1] == norm or (len(eps) >= 2 and h[3] and h[2] == eps) for h in hist)
    if not dup:
        hist.append((now, norm, eps, warn))
    memo[key] = hist[-20:]
    if len(memo) > 5000:
        memo.clear()
    return dup


# ── 6. counts ─────────────────────────────────────────────────────────────────
def count_conflict(text: str) -> list:
    nums = []
    for m in _COUNT_RX.finditer(text or ""):
        v = next((g for g in m.groups() if g), None)
        if v is not None:
            nums.append(int(v))
    return sorted(set(nums)) if len(set(nums)) > 1 else []


# ── register / English lines (one language-layer pass) ───────────────────────
def _score(line: str, words: tuple) -> int:
    s = " " + _BIDI.sub("", line) + " "
    if not whole_words_on():
        return sum(1 for w in words if w in s)
    s = _QUOTED.sub(" ", s)               # «لا توجد دورات»: the product's own words, quoted — not the line's register
    return sum(1 for w in words if _word_rx(w).search(s))


def off_register_lines(masked: str, lang: str, dialect: str) -> list:
    """Indices of lines to re-render: plain English sentences in a non-English message, and (ar)
    lines written in the other register."""
    idx = []
    lines = masked.split("\n")
    for i, line in enumerate(lines):
        plain = _TOKEN_RX.sub(" ", line)
        plain = _IDENT.sub(" ", plain)
        if str(lang or "en")[:2] != "en" and _LATIN_RUN.search(plain):
            idx.append(i)
            continue
        if _is_ar(lang) and _AR_RX.search(plain) and _AR_WORKFLOW_LEFT.search(plain):
            idx.append(i)                 # one English workflow word left in Arabic prose
            continue
        if _is_ar(lang) and _stray_latin(line):
            idx.append(i)                 # «… from there» — any English word in Arabic prose
            continue
        more = _msa_more(plain) if _is_ar(lang) and dialect != "msa" else 0
        if not _is_ar(lang) or len(re.findall(rf"[{_AR}]+", plain)) < (2 if more else 4):
            continue
        msa, lev = _score(plain, _MSA) + more, _score(plain, _LEV)
        if dialect != "msa" and msa >= 1 and (lev == 0 or _score(plain, _MSA_STRONG) and msa >= lev):
            idx.append(i)                 # «يستدعي …، والذي يضيفه» next to one Levantine-looking substring
        elif dialect != "msa" and msa >= 1 and lev == 0:
            idx.append(i)
        elif dialect == "msa" and lev >= 2 and msa == 0:
            idx.append(i)
    return idx


def _stray_latin(masked_line: str) -> bool:
    try:
        from v2 import owner_dialect_guard as _dg  # noqa: PLC0415
        return _dg.on() and bool(_dg.leak_words(masked_line))
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_gate.stray_latin_failed", error=type(e).__name__)
        return False


def _dialect() -> str:
    try:
        from v2 import translate_polish as _tp  # noqa: PLC0415
        return _tp.arabic_dialect()
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_gate.dialect_failed", error=type(e).__name__)
        return "levantine"


def _target_label(lang: str, dialect: str) -> str:
    if _is_ar(lang):
        from v2 import translate_polish as _tp  # noqa: PLC0415
        return _tp.DIALECTS.get(dialect, _tp.DIALECTS["levantine"])
    names = {"tr": "Turkish", "de": "German", "fr": "French", "es": "Spanish", "fa": "Persian", "pt": "Portuguese"}
    return names.get(str(lang)[:2], str(lang))


# lines that are Modern Standard Arabic must come back spoken, not polished MSA
_SPOKEN_HINT = ("Lines written in Modern Standard Arabic must come back as spoken Levantine: ما / مش instead of "
                "لا / لم / ليس, هلق instead of الآن, صار instead of أصبح, فيه instead of بإمكانه, بس instead of فقط, "
                "ما في instead of لا توجد / لم توجد, فاضية instead of فارغة; a he/she verb in the present keeps its "
                "person and takes بـ (يقترح → بيقترح, يقول → بيقول, تعرض → بتعرض, never بقترح) — but never after رح / "
                "ما رح / لازم / بدّه (رح يقول, never رح بيقول); "
                "keep text inside «» quotes as it is; never swap a noun for one with another meaning (نموذج "
                "البيانات stays نموذج, never فورم). ")


def _rewrite_prompt(label: str) -> str:
    return (f"You fix lines of a chat message a software assistant sends to a business owner. Rewrite every "
            f"line you get entirely in {label}: plain words, the same meaning, nothing added or dropped. "
            "Symbols such as \u27e60\u27e7 stand for names, code, links or routes: copy each one unchanged. "
            "Keep numbers, emoji and markdown markers (*, _, •, numbering). Never write English sentences. "
            "Arabic words to use: pull request = طلب الدمج, merge = دمج, deploy = نشر, "
            "migration = ملف تغيير قاعدة البيانات. "
            + (_SPOKEN_HINT if "Levantine" in label else "")
            + 'Answer with JSON only: {"lines": ["…", "…"]} — the same number of lines, in the same order.')


def _valid(orig: str, new: str, lang: str) -> bool:
    if not new or not new.strip():
        return False
    if sorted(_TOKEN_RX.findall(orig)) != sorted(_TOKEN_RX.findall(new)):
        return False
    if re.findall(r"\d+", _TOKEN_RX.sub("", orig)) and sorted(re.findall(r"\d+", _TOKEN_RX.sub("", orig))) != \
            sorted(re.findall(r"\d+", _TOKEN_RX.sub("", new))):
        return False
    if not (0.4 <= len(new) / max(len(orig), 1) <= 2.5):
        return False
    if _is_ar(lang):
        plain = _TOKEN_RX.sub("", new)
        return len(_AR_RX.findall(plain)) > len(re.findall(r"[A-Za-z]", plain))
    return not _LATIN_RUN.search(_IDENT.sub(" ", _TOKEN_RX.sub(" ", new))) or str(lang)[:2] == "en"


def _llm_rewrite(lines: list, label: str) -> list:
    from claude_runner import _get_litellm_model, model_out_limit, quick_llm  # noqa: PLC0415
    model, _ = _get_litellm_model("metadata")
    raw = quick_llm(messages=[{"role": "system", "content": _rewrite_prompt(label)},
                              {"role": "user", "content": json.dumps({"lines": lines}, ensure_ascii=False)}],
                    task_type="metadata", max_tokens=model_out_limit(model), cost_stage="owner_gate")
    m = re.search(r"\{[\s\S]*\}", raw or "")
    got = (json.loads(m.group(0)) or {}).get("lines") if m else None
    return got if isinstance(got, list) and len(got) == len(lines) else []


async def fix_register(text: str, lang: str, names: tuple = (), *, rewrite=None) -> tuple:
    """(text, n_fixed, n_left): off-register / English lines re-rendered once."""
    if str(lang or "en")[:2] == "en":
        return text, 0, 0
    dialect = _dialect() if _is_ar(lang) else ""
    masked, toks = _mask(text, names)
    idx = off_register_lines(masked, lang, dialect)
    if not idx:
        return text, 0, 0
    lines = masked.split("\n")
    src = [lines[i] for i in idx]
    try:
        got = (rewrite or (lambda ls, lb: _llm_rewrite(ls, lb)))
        new = await asyncio.get_running_loop().run_in_executor(None, got, src, _target_label(lang, dialect))
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_gate.rewrite_failed", error=type(e).__name__)
        new = []
    fixed = 0
    lev = _is_ar(lang) and dialect == "levantine"
    for i, n in zip(idx, new or []):
        if isinstance(n, str) and _valid(lines[i], n, lang):
            lines[i] = spoken_fix(n) if lev else n
            fixed += 1
    if _is_ar(lang) and whole_words_on() and rewrite is None:
        # sq-card-1121b: a line the model gave back still in the other register gets one more pass
        again = [i for i in idx if i in off_register_lines("\n".join(lines), lang, dialect)]
        if again:
            try:
                new2 = await asyncio.get_running_loop().run_in_executor(None, got, [lines[i] for i in again],
                                                                        _target_label(lang, dialect))
            except Exception as e:  # noqa: BLE001
                _log.warning("owner_gate.rewrite_again_failed", error=type(e).__name__)
                new2 = []
            for i, n in zip(again, new2 or []):
                if isinstance(n, str) and _valid(lines[i], n, lang):
                    lines[i] = spoken_fix(n) if lev else n
            still = set(off_register_lines("\n".join(lines), lang, dialect))
            fixed = sum(1 for i in idx if i not in still)
    return _unmask("\n".join(lines), toks), fixed, len(idx) - fixed


# ── the gate ──────────────────────────────────────────────────────────────────
async def review(text: Optional[str], *, lang: str = "", recipient: str = "", memo: Optional[dict] = None,
                 names: tuple = (), rewrite=None) -> tuple:
    """(text_or_None, findings). None = a repeat of a warning this chat just got (not sent)."""
    if not text or not text.strip() or not enabled():
        return text, []
    findings: list = []
    orig = text
    try:
        t, n = strip_commands(text)
        if n:
            findings.append(f"commands:{n}")
        t, n = drop_unknown_names(t)
        if n:
            findings.append(f"unknown_names:{n}")
        if _is_ar(lang):
            t, n = collapse_glosses(t)
            if n:
                findings.append(f"glosses:{n}")
        dialect = _dialect() if _is_ar(lang) else ""
        terms = 0
        if _is_ar(lang):
            t, terms = arabic_terms(t, names, dialect)
        t, n, left = await fix_register(t, lang, names, rewrite=rewrite)
        if n or left:
            findings.append(f"register:{n}" + (f"/left:{left}" if left else ""))
        if _is_ar(lang):
            t, k = arabic_terms(t, names, dialect)   # anything the rewrite brought back
            terms += k
            if terms:
                findings.append(f"en_terms:{terms}")
        t, n = dedupe_lines(t)
        if n:
            findings.append(f"dup_lines:{n}")
        cc = count_conflict(t)
        if cc:
            findings.append("count_conflict:" + "/".join(map(str, cc)))
        t = re.sub(r"\n{3,}", "\n\n", t).strip("\n")
        if len(re.sub(r"\s", "", t)) < 0.25 * len(re.sub(r"\s", "", orig)) and len(orig) > 200:
            findings.append("fallback")
            t = strip_commands(orig)[0] or orig
        if recipient and repeated_warning(t, recipient, memo):
            findings.append("repeat_warning")
            _log.info("owner_gate.suppressed_repeat", chars=len(t))
            return None, findings
        if findings:
            _log.info("owner_gate.reviewed", findings=",".join(findings), chars_in=len(orig), chars_out=len(t))
        return t, findings
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_gate.failed", error=type(e).__name__)
        return orig, findings + ["error"]


def _final_kind() -> bool:
    """final-hold-cap (default on, owner 2026-11-22): a request's final / merge line is never dropped as a
    «repeat warning» — two requests in one Slack DM finishing within 15 min on the same repo give the same
    digit-normalised «⚠️ … repo#N» text, and the second requester got nothing while the spec was stamped sent."""
    try:
        from v2 import owner_minimal as _om  # noqa: PLC0415
        from v2.orchestration import result_settle as _rs  # noqa: PLC0415
        return _om._kind.get() in (_om.FINAL, _om.MERGED) and _rs.hold_cap_on()
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_gate.final_kind_failed", error=type(e).__name__)
        return False


async def at_send(message: Optional[str], prepared, *, recipient: str, channel: str, chat_id: Optional[str]):
    """shared.wa_send hook: the reviewed text, or None when it must not be sent. Never raises."""
    import channels as _channels  # noqa: PLC0415
    if not message or (channel and not _channels.capability(channel.lower(), "person_chat")):
        return message
    try:
        # owner-no-internals (owner 2026-11-23): Squad's internal reasoning ([evidence …], file paths, line
        # numbers, method / class names) never reaches the owner — the whole message, before the channel split.
        from v2 import owner_internals as _oi  # noqa: PLC0415
        _names = ()
        try:
            from v2 import customer_outbound as _co  # noqa: PLC0415
            _names = _co._project_names(str((getattr(prepared, "session", None) or {}).get("tenant_id") or ""))
        except Exception as e:  # noqa: BLE001
            _log.debug("owner_gate.internals_names_failed", error=type(e).__name__)
        message = _oi.sanitize(message, tuple(_names or ()) + _oi.session_terms(getattr(prepared, "session", None)))
        # owner-no-chores (owner 2026-11-24): no build / test / verify chore for the owner — Squad does it
        from v2 import owner_no_chores as _nc  # noqa: PLC0415
        message = _nc.guard(message, getattr(prepared, "lang", "") or "",
                            str((getattr(prepared, "session", None) or {}).get("tenant_id") or ""))
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_gate.internals_failed", error=type(e).__name__)
    if not message or not enabled():
        return message
    try:
        from v2 import audience as _aud  # noqa: PLC0415
        if _aud._APPROVER_RE.search(message):
            return message
        lang = getattr(prepared, "lang", "") or ""
        if not lang:
            from v2.language_layer import detect_language  # noqa: PLC0415
            lang = detect_language(message)
        names: tuple = ()
        try:
            from v2 import customer_outbound as _co  # noqa: PLC0415
            _tid = str((getattr(prepared, "session", None) or {}).get("tenant_id") or "")
            names = _co._project_names(_tid)
            from v2 import owner_dialect_guard as _dgn  # noqa: PLC0415 — repo short names are names, not English
            names = tuple(names) + _dgn.names_for(_tid)
        except Exception as e:  # noqa: BLE001
            _log.debug("owner_gate.names_failed", error=type(e).__name__)
        key = "" if _final_kind() else f"{channel}:{chat_id or recipient}"
        out, _f = await review(message, lang=lang, recipient=key, names=names)
        if out and _is_ar(lang):   # no English word left in Arabic prose, no broken italics
            from v2 import owner_dialect_guard as _dg  # noqa: PLC0415
            out = await _dg.guard(out, lang=lang, names=names)
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_gate.at_send_failed", error=type(e).__name__)
        return message


__all__ = ["enabled", "review", "at_send", "strip_commands", "drop_unknown_names", "collapse_glosses",
           "arabic_terms", "dedupe_lines", "repeated_warning", "count_conflict", "off_register_lines",
           "fix_register"]
