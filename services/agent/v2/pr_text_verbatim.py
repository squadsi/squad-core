"""v2/pr_text_verbatim.py — server error strings, commands and code stay VERBATIM in translated text
.

fusha3-squad (owner 2026-11-18, acmeapp#135): the Arabic draft-hold notice on the PR started in
English («Pull request `acmeapp#135` يبقى …») and half-translated the server's error string —
«HTTP 400: A non-empty request نص الرسالة is مطلوب.; أمر». The English source carried the error as plain
prose, the model kept it, and the leftover-word patcher (translate_polish.patch_leftovers) then swapped
single words of it. Rule: Arabic PR text (draft notice, hold text, journey section) is wholly Modern
Standard Arabic; server error strings, commands, ids and code are wrapped in code spans BEFORE translation
and restored verbatim afterwards — never translated, fully or partly.

  protect_detail(s)      PURE  wrap the error tail («HTTP 400: …», «error TS2304: …»), API calls and
                               ids (kebab / snake / dotted keys / paths) of one detail string in code spans
  restore(src, out)      PURE  put the source's code spans back verbatim (same count, any drift)
  msa_terms(out)         PURE  English product terms the layer leaves («pull request») → MSA, outside code
  problems(src, out)     PURE  post-check: Arabic inside a code span, a changed / lost span, a fragment of
                               an error string outside code, a run of ≥3 English words in Arabic prose
  translate_verbatim()   I/O   translate → restore → MSA terms → post-check → fallback when it fails
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.pr_text_verbatim")

_OFF = ("0", "off", "false", "no")


def enabled(tenant_id: str = "") -> bool:
    return True


_AR = "\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF"
_AR_CHAR = re.compile(f"[{_AR}]")
_SPAN = re.compile(r"`([^`\n]+)`")

# the error tail: everything from «HTTP 400» / «error TS2304:» / «XxxException:» to the end of the detail
_ERR_TAIL = re.compile(r"\bHTTP \d{3}\b|\berror (?:TS|CS|NU|MSB)\d+\b|\b[A-Z]\w*(?:Error|Exception)\b:")
_API = re.compile(r"\b(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) /[^\s`]*")
_PR = re.compile(r"(?<![\w`/])[\w.-]+#\d+\b")
# ids: kebab / snake ("owner-setup-funnel", "setup_add_step"), dotted keys ("FUNNEL_RUNNER.BACK"),
# paths and file names ("src/app/x.ts"), calls ("getHomeUrl()")
_ID = re.compile(r"(?<![\w`/.-])(?:"
                 r"[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)+(?:\.[A-Za-z0-9_-]+)*"
                 r"|[A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*)+(?:\(\))?"
                 r"|(?:[\w.-]+/)+[\w.-]+(?::\d+)?"
                 r"|[A-Za-z_]\w*\(\)"
                 r")(?![\w`/-])")
_TRAIL = ".,;:"


def _unbalanced_close(s: str) -> int:
    """Index of the first ')' that closes a '(' opened BEFORE s (-1 when none)."""
    depth = 0
    for i, ch in enumerate(s):
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                return i
            depth -= 1
    return -1


def _wrap(t: str) -> str:
    core = t.rstrip(_TRAIL)
    return "`" + core + "`" + t[len(core):]


# sq-e2e r9 (acmeapp#135 f19): the hold read «a `logged-out` visitor to http://127.0.0.1:`47766/f/academy-thanks-test`» —
# a URL is one code span as a whole (never its tail from the port on), and a plain English compound
# ("logged-out", "thank-you": one hyphen, lower-case letters only) is prose, not an id.
_URL = re.compile(r"\bhttps?://[^\s`<>()\[\]]+")
_COMPOUND = re.compile(r"^[a-z]{2,}-[a-z]{2,}$")


def _url_span(m: "re.Match") -> str:
    t = m.group(0)
    core = t.rstrip(_TRAIL + "'\"")
    return "`" + core + "`" + t[len(core):]


def _id_span(m: "re.Match") -> str:
    return m.group(0) if _COMPOUND.match(m.group(0)) else _wrap(m.group(0))


def _ids(text: str) -> str:
    text = _URL.sub(_url_span, text)
    parts = text.split("`")
    for i in range(0, len(parts), 2):
        parts[i] = _API.sub(lambda m: _wrap(m.group(0)), parts[i])
    parts = "`".join(parts).split("`")
    for i in range(0, len(parts), 2):
        parts[i] = _PR.sub(lambda m: _wrap(m.group(0)), parts[i])
        parts[i] = _ID.sub(_id_span, parts[i])
    return "`".join(parts)


def protect_detail(s: Any) -> str:
    """PURE. One detail string (a failed step, a server answer, a contract call) with its error tail,
    API calls and ids in inline code. Existing code spans are kept; an unbalanced backtick becomes '."""
    s = str(s or "")
    if not s.strip():
        return s
    parts = s.split("`")
    if len(parts) % 2 == 0:            # an unbalanced backtick: all of it is prose
        parts = [s.replace("`", "'")]
    out = []
    for i, p in enumerate(parts):
        if i % 2:
            out.append("`" + p + "`")
            continue
        m = _ERR_TAIL.search(p)
        if not m:
            out.append(_ids(p))
            continue
        head, tail = p[:m.start()], p[m.start():]
        cut = _unbalanced_close(tail)
        rest = ""
        if cut >= 0:
            tail, rest = tail[:cut], tail[cut:]
        core = tail.rstrip()
        ws = tail[len(core):]
        out.append(_ids(head) + ("`" + core + "`" if core else "") + ws + rest)
    return "".join(out)


def spans(text: Any) -> list:
    return _SPAN.findall(str(text or ""))


def prose(text: Any) -> str:
    """Text outside code spans (each span → a neutral mark)."""
    return _SPAN.sub(" \u27e8\u27e9 ", str(text or ""))


def has_arabic(s: Any) -> bool:
    return bool(_AR_CHAR.search(str(s or "")))


def restore(src: str, out: str) -> str:
    """PURE. The source's code spans back in the output verbatim. Same number of spans → each output
    span that is not a source span takes the source span at its position; otherwise unchanged."""
    s_sp, o_sp = spans(src), spans(out)
    if not s_sp or not o_sp or len(s_sp) != len(o_sp) or sorted(s_sp) == sorted(o_sp):
        return out
    it = iter(range(len(o_sp)))

    def put(m: "re.Match") -> str:
        i = next(it)
        return "`" + (m.group(1) if m.group(1) in s_sp else s_sp[i]) + "`"
    return _SPAN.sub(put, out)


_TERMS = ((re.compile(r"\bpull requests\b", re.I), "طلبات الدمج"),
          (re.compile(r"\bpull request\b", re.I), "طلب الدمج"),
          (re.compile(r"\bthe journey table\b", re.I), "جدول المسارات"))
_TERM_AFTER_THIS = re.compile(r"(هذه|هذا) (طلب الدمج|طلبات الدمج)")


# sq-e2e r7 (acmeapp#135 How-to-use): the language layer left «أرجع PR», «هذا PR», «في الـ الفرق» and
# «0 الإعداد(s)» in the Arabic PR body. Outside code, in Arabic prose only.
_FIX = ((re.compile(r"(?:أرجِع|أرجع|ارجع|رجّع|رجع)\s+(?:هذا\s+)?(?:الـ\s?)?(?:PR|pull request|طلب الدمج)(?![\w#])(?:\s+هذا)?", re.I),
         "تراجَع عن طلب الدمج هذا"),
        (re.compile(r"(?:هالـ\s?|الـ\s?)PR(?![\w#])"), "طلب الدمج"),
        (re.compile(r"\bهذا\s+PR(?![\w#])"), "طلب الدمج هذا"),
        (re.compile(r"(?<![\w#/.'-])PR(?![\w#'’])"), "طلب الدمج"),
        (re.compile(r"الـ\s*(ال[\u0600-\u06FF])"), r"\1"),
        (re.compile(r"([\u0600-\u06FF])\s?\((?:s|es)\)"), r"\1"),
        # r7 (#135 f15 hold): «تبقى **draft**», «لهذا workspace», «(build check)» / «(journey table)» glosses
        (re.compile(r"\*{0,2}\bdraft\b\*{0,2}", re.I), "مسودة"),
        (re.compile(r"(?:هذا|هذه)\s+workspace\b", re.I), "مساحة العمل هذه"),
        (re.compile(r"\bworkspace\b", re.I), "مساحة العمل"),
        (re.compile(r"(?<=[\u0600-\u06FF])\s*\((?:[A-Za-z][A-Za-z\-]*)(?: [A-Za-z][A-Za-z\-]*){0,3}\)"), ""),
        (re.compile(r"(?<![\u0600-\u06FF])الفانل(?![\u0600-\u06FF])"), "القمع"),
        (re.compile(r"(?<![\u0600-\u06FF])فانل(?![\u0600-\u06FF])"), "قمع"),
        # r9 (#135 f20 hold): «عنصر تحكم UI لـ …», «فحص CI يعمل …», «الـ repository»
        (re.compile(r"عنصر(?:\s+تحكم)?\s+(?:في\s+)?(?:الـ\s?)?UI(?![\w])"), "عنصر تحكم في الواجهة"),
        (re.compile(r"فحص\s+(?:الـ\s?)?CI(?![\w])"), "فحص التكامل المستمر"),
        (re.compile(r"(?<![\w/`])(?:الـ\s?)?CI(?![\w)`])"), "التكامل المستمر"),   # r12: «(CI يعمل …»
        # r12 (#135 f25 hold): «فحص **إصدار تحقق** معطّل» (the build check), «لا حاجة إلى migrations»
        (re.compile(r"فحص\s+\*{0,2}إصدار\s+(?:ال)?تحقق\*{0,2}"), "فحص البناء"),
        # «ملف migration» → «ملف ملف تغيير قاعدة البيانات» (v2#42, 2026-11-25): the word «file» before it is eaten
        (re.compile(r"(?:ملفات\s+)?(?:الـ\s?)?\bmigrations\b", re.I), "ملفات تغيير قاعدة البيانات"),
        (re.compile(r"(?:ملف\s+)?(?:الـ\s?)?\bmigration\b", re.I), "ملف تغيير قاعدة البيانات"),
        (re.compile(r"(?<![\u0600-\u06FF])(ملفات|ملف)\s+\1\s+(?=تغيير قاعدة البيانات)"), r"\1 "),
        (re.compile(r"فحص بناء(?![\u0600-\u06FF])"), "فحص البناء"),
        (re.compile(r"(طلب الدمج(?:\s+`[^`]+`)?\s+)تبقى"), r"\1يبقى"),
        (re.compile(r"(?:الـ\s?)?\brepository\b", re.I), "المستودع"),
        # r10 (#135 f24 hold): «لا يوجد UI للعنصر "X"» (no UI control for X), a bare «UI» in Arabic prose
        (re.compile(r"(?:الـ\s?)?UI\s+(?:لل|ل)?عنصر(?:\s+التحكم)?\s*(?=[\"«“])"), "عنصر تحكم في الواجهة لـ "),
        (re.compile(r"(?:الـ\s?)?UI\s+(?:لل|ل)عنصر(?:\s+التحكم)?(?![\u0600-\u06FF])"), "عنصر تحكم في الواجهة"),
        (re.compile(r"(الواجهة|واجهة المستخدم)\s+(?:الـ\s?)?UI(?![\w])"), r"\1"),
        (re.compile(r"(?<![\w/`])(?:الـ\s?)?UI(?![\w)`])"), "الواجهة"))

# r10 (#135 f24 hold «يبقى مسودة (مسودة)», How-to-use «الجذر (الجذر)», «الواجهة الأمامية (الأمام النهاية)»): a short
# all-Arabic parenthesis right after Arabic words that only repeats them (same word, or a word that shares their
# stem) is a machine-translation gloss — collapsed to the words.
_AR_W = r"[\u0621-\u064A\u0671-\u06D3\u064B-\u0652]"
_GLOSS_PR = re.compile(rf"((?:{_AR_W}+\s+)?{_AR_W}+)\s*\(({_AR_W}+(?:\s+{_AR_W}+){{0,2}})\)")


def _ar_n(w: str) -> str:
    w = re.sub(r"[\u064B-\u0652\u0640]", "", w or "").strip()
    w = re.sub(r"^(?:وال|بال|فال|كال|لل|ال)", "", w)
    return w.translate(str.maketrans("أإآة", "اااه"))


def _same_stem(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    s, t = (a, b) if len(a) <= len(b) else (b, a)
    return len(s) >= 3 and t.startswith(s)


def gloss_on() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store down -> default on
        _log.debug("pr_text_verbatim.gloss_flag_failed", error=type(e).__name__)
        return True


def collapse_glosses(text: str) -> str:
    """PURE. «يبقى مسودة (مسودة)» → «يبقى مسودة»; «الواجهة الأمامية (الأمام النهاية)» → «الواجهة الأمامية».
    Kept: a parenthesis that adds words («(عنوان الصفحة الخاص بهذا السجل)»), Latin / digits / code inside."""
    def sub(m: "re.Match") -> str:
        before = [_ar_n(w) for w in m.group(1).split()]
        gloss = [_ar_n(w) for w in m.group(2).split()]
        if " ".join(gloss) == " ".join(before) or " ".join(gloss) == before[-1]:
            return m.group(1)
        hit = sum(1 for g in gloss if any(_same_stem(g, b) for b in before))
        return m.group(1) if hit * 2 >= len(gloss) else m.group(0)
    return _GLOSS_PR.sub(sub, str(text or ""))


def _fix_line(ln: str) -> str:
    for rx, ar in _FIX:
        ln = rx.sub(ar, ln)
    return ln


def fixups_on() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store down -> default on
        _log.debug("pr_text_verbatim.fixups_flag_failed", error=type(e).__name__)
        return True


def msa_terms(out: str) -> str:
    """PURE. English product terms the language layer leaves in Arabic prose → MSA (outside code)."""
    parts = str(out or "").split("`")
    fix = fixups_on() and has_arabic(out)
    for i in range(0, len(parts), 2):
        p = parts[i]
        if fix:
            p = "\n".join(_fix_line(ln) if has_arabic(ln) else ln for ln in p.split("\n"))
            if gloss_on():
                p = collapse_glosses(p)
        for rx, ar in _TERMS:
            p = rx.sub(ar, p)
        # «على هذه pull request» → «على طلب الدمج هذا»
        p = _TERM_AFTER_THIS.sub(lambda m: m.group(2) + (" هذا" if m.group(2) == "طلب الدمج" else " هذه"), p)
        parts[i] = p
    return "`".join(parts)


# r12 (#135 f25: «فهمت - Got it» -> «فهمت - فهمت it»): a «…» quote in the English source is a label read off a page
# (a button, a link) - it stays verbatim in the translation.
_QUOTE = re.compile(r"«([^«»\n]{0,160})»")


def restore_quotes(src: Any, out: Any) -> str:
    """PURE. Same number of «…» quotes in source and output -> each output quote takes the source quote at its
    position; otherwise the output unchanged."""
    s_q, o_q = _QUOTE.findall(str(src or "")), _QUOTE.findall(str(out or ""))
    if not s_q or len(s_q) != len(o_q) or s_q == o_q or not fixups_on():
        return str(out or "")
    it = iter(s_q)
    return _QUOTE.sub(lambda m: "«" + next(it) + "»", str(out or ""))


_LATIN_RUN = re.compile(r"[A-Za-z][A-Za-z0-9'\u2019\-]*(?:[ \t]+[A-Za-z][A-Za-z0-9'\u2019\-]*){2,}")
_WORD = re.compile(r"[A-Za-z][A-Za-z'\u2019\-]+")


def problems(src: str, out: str, lang: str = "ar", *, prose_check: bool = True) -> list:
    """PURE. Post-check of a translated text against its English source → [problem codes] ([] = ok).
      arabic_in_code   an inline-code span holds Arabic (an error / command was translated)
      span_lost        a source span is missing from the output (changed or dropped)
      error_fragment   two consecutive words of a source span appear outside code (half-translated)
      english_run      Arabic prose with a run of ≥3 English words outside code (mixed sentence)"""
    out_s = str(out or "")
    found: list = []
    o_sp = spans(out_s)
    if any(has_arabic(x) for x in o_sp):
        found.append("arabic_in_code")
    if any(x not in o_sp for x in spans(src)):
        found.append("span_lost")
    low = " " + re.sub(r"\s+", " ", prose(out_s).lower()) + " "
    for x in spans(src):
        ws = _WORD.findall(x)
        if any(f" {a.lower()} {b.lower()} " in low for a, b in zip(ws, ws[1:])):
            found.append("error_fragment")
            break
    pr = prose(out_s)
    if prose_check and str(lang or "").lower().startswith("ar") and has_arabic(pr) and _LATIN_RUN.search(pr):
        found.append("english_run")
    return found


async def translate_verbatim(en: str, lang: str, *, translate: Optional[Callable] = None,
                             fallback: Optional[Callable[[], str]] = None, where: str = "",
                             prose_check: bool = True) -> str:
    """Translate English PR text whose errors / code are already in code spans; restore the spans,
    fix leftover product terms (Arabic → MSA), post-check, and return fallback() (or '' = English only)
    when the check fails. prose_check=False (owner chat) checks only the verbatim spans. Never raises."""
    if not en or str(lang or "en").lower()[:2] == "en":
        return en
    out = ""
    try:
        if translate is None:
            from v2.language_layer import translate_from_english as translate  # noqa: PLC0415
        out = await translate(en, lang) or ""
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_text_verbatim.translate_failed", where=where, error=type(e).__name__)
        out = ""
    ar = str(lang).lower().startswith("ar")
    if out and out.strip() != en.strip():
        out = restore(en, out)
        if ar:
            out = restore_quotes(en, msa_terms(out))
        bad = problems(en, out, lang, prose_check=prose_check)
        if not bad:
            return out
        _log.info("pr_text_verbatim.check_failed", where=where, problems=",".join(bad))
    try:
        return (fallback() if fallback else "") or ""
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_text_verbatim.fallback_failed", where=where, error=type(e).__name__)
        return ""


__all__ = ["enabled", "protect_detail", "spans", "prose", "has_arabic", "restore", "restore_quotes", "msa_terms",
           "problems", "translate_verbatim"]
