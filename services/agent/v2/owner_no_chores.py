"""v2/owner_no_chores.py — owner chat never hands the owner a build / test / verify chore.

Owner, 2026-11-24 (Example spec_7df7bf39 · v1API#468): the owner chat card still said
  «ابنيه وجرّب التغيير على بيئة تجريبية (نادِ على الـ API يلّي تغيّر …) قبل الدمج — وخبّرنا شو بتشوف»
  «الـ PR مفتوح للمراجعة، بس لازم يتراجع ويتأكّد إنه بيبني قبل الدمج.»
although Squad builds and tests every PR itself. owner-final-no-build-chore (334bd307),
pr-hold-no-chores (31567e07) and final-ci-gate (9b325a69) fixed the short final, the held-PR lines and the CI
gate — not the result card's recommendation, the success-gate verdict text, nor any other sender.

Two layers (all tenants, all channels; flag default ON, "off" = the previous behaviour):
  1. the product's own templates (result_card recommendation, success_gate verdict text, ci_presence next step,
     owner_minimal action line) say what Squad does — honest status, never a task;
  2. scrub() — a last-mile guard on every owner-bound send (owner_gate.at_send, shared._wa_send_raw, Slack
     chat.postMessage / chat.update payloads, Telegram sendMessage / editMessageText), next to owner-no-internals:
     a sentence that tells the reader to build / compile / test / try / verify / check-by-hand / run CI / turn on
     a build check / «tell us what you see» is removed (en, ar MSA + Levantine, tr, de, fr, es) and ONE fixed honest
     line in the message's language takes the first one's place: Squad builds and tests it itself.
     «quoted» words, code spans and links are never read (a «ابنيه» command word in quotes stays); an explicit
     command the person typed (/ask «how do I test X?») is answered as asked.
PURE except the flag read. Never raises: on any error the text goes out as it came in.
"""
from __future__ import annotations

import re
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.owner_no_chores")

_OFF = ("0", "off", "false", "no")


def on(tenant_id: str = "") -> bool:
    return "on" not in _OFF


# ── the one honest line (fixed per language / dialect; never a model) ─────────────────────────────────────────
STATUS = {
    "en": "🔧 Squad builds and tests this itself — there is nothing you need to build or test.",
    "lev": "🔧 Squad بيبني وبيجرّب هالتعديل لحاله — ما في شي لازم تبنيه أو تجرّبه إنت.",
    "msa": "🔧 يبني Squad هذا التعديل ويختبره بنفسه — لا يلزمك بناء أو اختبار أي شيء.",
    "tr": "🔧 Squad bunu kendisi derleyip test ediyor — sizin derlemeniz veya test etmeniz gereken bir şey yok.",
    "de": "🔧 Squad baut und testet das selbst — Sie müssen nichts bauen oder testen.",
    "fr": "🔧 Squad le compile et le teste lui-même — vous n'avez rien à compiler ni à tester.",
    "es": "🔧 Squad lo compila y lo prueba por sí mismo — no tienes que compilar ni probar nada.",
}
# the message already says what Squad does about the build → no extra line
_ALREADY = re.compile(r"Squad (?:builds|keeps it a draft|baut|bunu kendisi|le compile|lo compila)|منخلّيه مسودة"
                      r"|منخليه مسودة|يُبقيه Squad|يبقيه Squad|Squad بيبني|يبني Squad|Squad مخلّي", re.I)

_DIAC = re.compile(r"[\u064B-\u0652\u0640\u0670]")
_AR_RX = re.compile(r"[\u0600-\u06FF]")
# never read: «quoted» words (command words such as «ابنيه»), code spans, links, emoji codes
_SKIP = re.compile(r"«[^«»\n]*»|\x60[^\x60\n]*\x60|<[^<>\n]+>|https?://\S+|:[a-z0-9_+-]+:|\"[^\"\n]{1,40}\"")
_A = "\u0600-\u06FF"

# ── chore sentences ──────────────────────────────────────────────────────────────────────────────────────────
_EN = re.compile(
    r"\b(?:build|compile|rebuild)\s+(?:it|this|them|the\s+(?:branch|change|code|project|pr|pull request))\b"
    r"(?!\s+(?:for you|itself))"
    r"|\b(?:build|test|try|check|verify|open|review|run|look at|walk)\w*\s+(?:\w+\s+){0,4}?(?:yourself|by hand"
    r"|manually|locally|on (?:a|your) (?:test|staging) (?:environment|server|site))\b"
    r"|\b(?:you(?:'ll| will)?\s+(?:should|need to|must|have to)|must be|needs? to be|has to be|should be)\s+"
    r"(?:\w+\s+){0,2}?(?:built|tested|checked|verified|tried|compiled)\b"
    r"|\b(?:try|test|check|open)\s+(?:the\s+)?(?:real|changed|actual|live)\s+(?:page|feature|screen|api|endpoint)"
    r"|\btry the change\b|\bcall the api\b|\buse the feature that depends on it\b"
    r"|\b(?:tell|let) us (?:know )?(?:what you see|whether it is a real problem|if it works)"
    r"|\breply (?:with what you see|whether it is a real problem)"
    r"|\b(?:turn on|enable|switch on)\s+(?:squad's\s+|the\s+)?build check"
    r"|\bmake the repository's ci\b|\badd a ci workflow\b|\brun (?:the |its )?(?:tests|ci|build)\b"
    r"|\b(?:make sure|confirm|verify|check)\s+(?:that\s+)?(?:it|the (?:pr|change|code|branch))\s+(?:still\s+)?"
    r"(?:builds|compiles|works|runs)\b"
    r"|\bbuild and test it\b|\bbuilt and tested\b|\bcheck the logs manually\b|\breview manually\b"
    r"|\bflagged for (?:a human|manual review)|\bfor a human to (?:verify|review|check)",
    re.I)
_AR = re.compile(
    rf"(?<![{_A}])و?(?:ابنيه|ابنيها|ابنيهم|ابنه|ابنها|ابني الفرع|ابن الفرع|ابني التعديل|ابن التعديل|قم ببنائه)(?![{_A}])"
    rf"|(?<![{_A}])و?(?:جربه|جربها|جربهم|جربوه|اختبره|اختبرها|اختبروه)(?![{_A}])"
    rf"|(?<![{_A}])و?(?:جرب|اختبر|افتح)\s+(?:ال)?(?:صفحه|صفحة|تغيير|تعديل|تعديلات|بناء|ميزه|ميزة|فرع|API|الـ\s*API)"
    rf"|(?<![{_A}])و?(?:ت[اأ]كد|ات[اأ]كد|جرب|اختبر|راجع|ابن|ابني|شغل|افحص|ضيف|اضف|أضف|افتح|تحقق)\S*\s+(?:\S+\s+){{0,3}}?"
    rf"(?:بنفسك|بايدك|بإيدك|يدوي(?:ا|اً|ًا)?(?![{_A}]))"
    rf"|(?:بنفسك|بايدك|بإيدك)\s+(?:قبل\s+الدمج|وجرب|واختبر)"
    r"|(?:لازم|يجب|بده|محتاج)\s+(?:انه\s+|إنه\s+|أن\s+)?(?:يتبنى|يتجرب|يتراجع|يبنى|يختبر|بناؤه|اختباره|مراجعته|التحقق)"
    r"|يتراجع\s+ويت[اأ]كد"
    r"|(?:ت[اأ]كد|ات[اأ]كد|تحقق)\s+(?:من\s+)?(?:انه|إنه|أنه|ان|أن)\s+(?:ال\S+\s+)?(?:بيبني|يبني|يبنى|بينبنى|ينبني"
    r"|بيشتغل|يشتغل|يعمل)"
    r"|(?:شغل|فعل)\s+(?:فحص\s+البناء|ال\s*اختبارات|الاختبارات|الـ\s*CI|ال\s*CI)"
    r"|(?:خبرنا|ابعتلنا|قلنا|اخبرنا|أخبرنا)\s+(?:شو|بما|ما)\s+(?:بتشوف|تراه|تشوفه|يظهر|بيطلعلك)"
    r"|(?<![\u0600-\u06FF])و?رد\s+(?:بشو\s+بتشوف|[اإ]ذا\s+هي\s+مشكل[ةه])"
    r"|(?:على|في)\s+بيئة\s+تجريبية|ناد\s+على\s+ال|(?:لل|ل)?مراجعة\s+(?:ال)?يدوية",
    re.I)
_TR = re.compile(
    r"\b(?:kendiniz|kendin|elle|manuel(?:\s+olarak)?)\s+(?:\w+\s+){0,2}(?:derle|test|dene|kontrol|incele)\w*"
    r"|birleştirmeden önce\s+(?:\w+\s+){0,2}(?:derle|test edin|test et|dene|kontrol)\w*"
    r"|\bderley(?:in|ip)\b|\btest edin\b|ne gördüğünüzü\s+(?:bize\s+)?(?:söyleyin|yazın|bildirin)"
    r"|derleme kontrolünü\s+(?:açın|etkinleştirin)|gerçek sayfayı\s+deneyin",
    re.I)
_DE = re.compile(
    r"\b(?:selbst|manuell|von hand|lokal)\s+(?:\w+\s+){0,3}(?:bauen|testen|prüfen|ausprobieren|kompilieren)"
    r"|\b(?:bauen|kompilieren|testen|prüfen)\s+sie\b|\bvor dem (?:mergen|zusammenführen)\s+(?:\w+\s+){0,4}?"
    r"(?:bauen|testen|prüfen|ausprobieren)|sagen sie uns,? was sie sehen|build-prüfung\s+(?:ein|an)schalten"
    r"|probieren sie die (?:echte|geänderte) seite",
    re.I)
_FR = re.compile(
    r"\b(?:compilez|testez|essayez|vérifiez)(?:-(?:le|la|les))?\b.{0,40}?(?:vous-même|à la main|manuellement"
    r"|avant de fusionner)|dites-nous ce que vous voyez|\bcompilez-le\b|\btestez-le\b",
    re.I)
_ES = re.compile(
    r"\b(?:compílalo|pruébalo|compílelo|pruébelo|verifícalo|verifíquelo)\b|\b(?:tú mismo|usted mismo|a mano"
    r"|manualmente)\b.{0,20}?(?:compil|prueb|verific)|antes de fusionar.{0,30}?(?:compil|prueb|verific)"
    r"|dinos lo que ves",
    re.I)
_CHORE = (_EN, _AR, _TR, _DE, _FR, _ES)
# the subject is Squad / us → status, not a chore («Squad builds it itself», «منبنيه عنا»)
_SQUAD_SUBJ = re.compile(r"\bSquad\b(?!'s build check)|\bwe(?:'ll| will| are| keep)\b|\bI(?:'ll| will)\b"
                         rf"|(?<![{_A}])(?:منبني|منجرب|منختبر|بنبنيه|رح نبني|رح نجرب|عنا|لحالنا|نحن|سنبني|سنختبر)"
                         r"|\bwir\b|\bbiz\b|\bnous\b|\bnosotros\b", re.I)
_LABEL = re.compile(r"^\s*(?:[•*\-]\s+|\d+[.)]\s+)?(?:[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]+\s*)?"
                    r"(?:[*_]{0,2}(?:What you need to do|Next|Recommendation|What to do|To do|شو لازم تعمل|المطلوب منك"
                    r"|الخطوة الجاية|التوصية|توصيتي|Yapmanız gereken|Was Sie tun müssen)\s*:\s*[*_]{0,2}\s*)?", re.I)
_LABEL_ONLY = re.compile(r"^\s*(?:[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]+\s*)?[*_]{0,2}[\w\u0600-\u06FF' ]{2,40}:"
                         r"[*_]{0,2}\s*$")
_SEG_SPLIT = re.compile(r"(\s+[—–]\s+|(?<=[!?؟;؛])\s+|(?<=[^\d.][.])\s+)")
# Matched with fullmatch() on the text trimmed of leading/trailing non-word characters (_trim_nonword): a
# «^\W*…\W*$» pattern backtracks polynomially on long runs of punctuation (CodeQL py/polynomial-redos).
_TRIVIAL = re.compile(r"(?:details (?:are )?on the (?:pr|pull request)|التفاصيل\s*(?:بال|في|على)\s*\S+"
                      r"|see the (?:pr|pull request)|and we fix from that|ومنصلّح على هالأساس|ومنصلح على هالأساس"
                      r"|(?:and )?it gets fixed from that|وبينصلّح على هالأساس|وبينصلح على هالأساس)",
                      re.I)


def _trim_nonword(s: str) -> str:
    """s without leading / trailing non-word characters (what \\W matches), in linear time."""
    def word(c: str) -> bool:
        return c.isalnum() or c == "_"
    i, j = 0, len(s)
    while i < j and not word(s[i]):
        i += 1
    while j > i and not word(s[j - 1]):
        j -= 1
    return s[i:j]


def _norm(s: str) -> str:
    return _DIAC.sub("", _SKIP.sub(" ", s or ""))


def is_chore(segment: str) -> bool:
    """PURE. Does this sentence / clause hand the reader a build / test / verify chore?"""
    t = _norm(segment)
    if not t.strip() or not any(rx.search(t) for rx in _CHORE):
        return False
    body = _LABEL.sub("", t, count=1)
    m = _SQUAD_SUBJ.search(body)
    # «Squad keeps it a draft until its own build passes» — Squad is the one who builds / tests
    return not (m and m.start() < max(16, len(body) // 3))


def lang_of(text: str, lang: str = "") -> str:
    """PURE (+dialect setting). en | lev | msa | tr | de | fr | es — the request's language when known, else the text's."""
    lg = str(lang or "").lower()
    t = _SKIP.sub(" ", text or "")
    if lg.startswith("ar") or lg == "msa" or (not lg and len(_AR_RX.findall(t)) > len(re.findall(r"[A-Za-z]", t))):
        if lg in ("ar-msa", "msa"):
            return "msa"
        try:
            from v2 import owner_gate as _og  # noqa: PLC0415
            lev, msa = _og._score(t, _og._LEV), _og._score(t, _og._MSA) + _og._score(t, _og._MSA_WORDS)
            if lev == 0 and msa >= 1:
                return "msa"
            return "msa" if (lev == 0 and _og._dialect() == "msa") else "lev"
        except Exception as e:  # noqa: BLE001
            _log.debug("owner_no_chores.dialect_failed", error=type(e).__name__)
            return "lev"
    for code in ("tr", "de", "fr", "es"):
        if lg.startswith(code):
            return code
    if lg.startswith("en"):
        return "en"
    low = f" {t.lower()} "
    if re.search(r"[ğşı]|\b(?:ve|bir|bu|için|değil)\b", low):
        return "tr"
    if re.search(r"ß|\b(?:und|nicht|der|die|das|ist|sie)\b", low):
        return "de"
    if re.search(r"\b(?:les|est|vous|pas|une)\b", low):
        return "fr"
    if re.search(r"ñ|¿|[áíóú]|\b(?:los|las|está|una|para|antes)\b", low):
        return "es"
    return "en"


def status_line(text: str = "", lang: str = "") -> str:
    return STATUS.get(lang_of(text, lang), STATUS["en"])


def _scrub_line(line: str) -> tuple:
    """(kept line or None, n chore clauses). Separators are kept between the clauses that stay."""
    parts = _SEG_SPLIT.split(line)
    segs, seps = parts[0::2], parts[1::2]
    keep = [not is_chore(s) for s in segs]
    n = keep.count(False)
    if not n:
        return line, 0
    out = ""
    for i, s in enumerate(segs):
        if not keep[i]:
            continue
        if out:
            out += seps[i - 1] if keep[i - 1] else " "
        out += s
    rest = out.rstrip()
    lm = _LABEL.match(rest)
    body = rest[lm.end():] if lm else rest
    if not body.strip() or _TRIVIAL.fullmatch(_trim_nonword(body)) or len(re.findall(rf"[\w{_A}]+", body)) < 3:
        return None, n
    if rest[-1] not in ".!?؟…:)»*_":
        rest += "."
    return rest, n


def scrub(text: Optional[str], lang: str = "") -> tuple:
    """PURE. (text, n_chores_removed). Chore sentences out; ONE honest status line where the first one was."""
    if not text or not str(text).strip():
        return text, 0
    try:
        lines = str(text).split("\n")
        rows: list = []          # (original, new line or None = dropped, n chores)
        total = 0
        in_fence = False
        for ln in lines:
            fence = ln.strip().startswith("\x60\x60\x60")
            if fence:
                in_fence = not in_fence
            if in_fence or fence:
                rows.append((ln, ln, 0))
                continue
            new, n = _scrub_line(ln)
            total += n
            rows.append((ln, new, n))
        if not total:
            return text, 0
        status = status_line(text, lang)
        # the status goes where the owner looked for the action: under a «💡 Recommendation:» label when a chore line
        # sat right under it, else where the first chore was; a label left with nothing under it goes
        chore_at = [i for i, r in enumerate(rows) if r[2]]
        under = [i for i in chore_at if rows[i][1] is None and i > 0 and _LABEL_ONLY.match(rows[i - 1][0])]
        at = None if _ALREADY.search(text) else (under[0] if under else chore_at[0])
        out: list = []
        for i, (orig, new, n) in enumerate(rows):
            if _LABEL_ONLY.match(orig) and i + 1 < len(rows) and rows[i + 1][2] and rows[i + 1][1] is None \
                    and (at != i + 1) and not (i + 2 < len(rows) and rows[i + 2][1] and rows[i + 2][1].strip()
                                               and not rows[i + 2][2]):
                continue
            if new is not None:
                out.append(new)
            if i == at:
                lead = re.match(r"^\s*(?:[•\-]\s+)?", orig).group(0) if new is None else ""
                out.append(lead + status)
        res = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip("\n")
        return (res if res.strip() else status), total
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_no_chores.scrub_failed", error=type(e).__name__)
        return text, 0


def count(text: Optional[str]) -> int:
    """PURE. Chore clauses in a text (replay / metrics)."""
    n = 0
    for ln in str(text or "").split("\n"):
        n += sum(1 for s in _SEG_SPLIT.split(ln)[0::2] if is_chore(s))
    return n


def _asked_command() -> bool:
    try:
        from v2 import owner_internals as _oi  # noqa: PLC0415
        return _oi._asked_command()
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_no_chores.command_ctx_failed", error=type(e).__name__)
        return False


def guard(text: Optional[str], lang: str = "", tenant_id: str = "") -> Optional[str]:
    """The outbound hook (flag + /ask exemption). Never raises."""
    if not text or not isinstance(text, str):
        return text
    try:
        if not on(tenant_id) or _asked_command():
            return text
        out, n = scrub(text, lang)
        if n:
            _log.info("owner_no_chores.scrubbed", chores=n, chars_in=len(text), chars_out=len(out or ""))
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_no_chores.guard_failed", error=type(e).__name__)
        return text


_TEXT_KEYS = ("text", "fallback", "pretext", "caption", "message")
_TAG = re.compile(r"</?(b|i|u|s|a|em|strong|code|pre|span|blockquote|tg-spoiler)(?:s[^<>]*)?>", re.I)


def _one(s: str) -> str:
    out, n = scrub(s)
    if not n or (_unbalanced(out) and not _unbalanced(s)):   # a Telegram HTML tag cut in half → the API refuses it
        return s
    return out


def _unbalanced(s: str) -> bool:
    st: list = []
    for m in _TAG.finditer(s):
        name = m.group(1).lower()
        if m.group(0).startswith("</"):
            if not st or st.pop() != name:
                return True
        elif not m.group(0).endswith("/>") and name not in ("br",):
            st.append(name)
    return bool(st)


def payload(body):
    """Slack chat.postMessage / chat.update and Telegram sendMessage / editMessageText bodies: every message string
    (blocks included) scrubbed. Never raises; a body that would break its markup goes out unchanged."""
    if not isinstance(body, dict):
        return body
    try:
        if not on() or _asked_command():
            return body

        def walk(v, key: str = ""):
            if isinstance(v, str):
                return _one(v) if key in _TEXT_KEYS and len(v) > 12 else v
            if isinstance(v, dict):
                if v.get("type") in ("plain_text",) and key in ("text",) and len(str(v.get("text") or "")) < 80:
                    return v          # button / option labels
                return {k: walk(x, k) for k, x in v.items()}
            if isinstance(v, list):
                return [walk(x, key) for x in v]
            return v
        return walk(body)
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_no_chores.payload_failed", error=type(e).__name__)
        return body


# ── fixed product templates (layer 1): what Squad does, never a task ──────────────────────────────────────────
REC = {   # result_card recommendation for a held / do-not-merge verdict
    "review": ("Squad builds and tests it itself and keeps the pull request a draft until that passes — the "
               "result comes here.",
               "Squad بيبني وبيجرّب التعديل لحاله، وبيضلّ طلب الدمج مسودة لحد ما ينجح — والنتيجة بتوصلك هون."),
    "journey": ("Squad fixes the ❌ journey row itself and walks the journeys again — the result comes here.",
                "Squad بيصلّح صف الـ ❌ بجدول الرحلات لحاله وبيرجع يجرّب الرحلات — والنتيجة بتوصلك هون."),
    "dnm": ("Don't merge it yet: Squad keeps it a draft and works on it — the result comes here.",
            "لا تدمجه هلّق: Squad مخلّيه مسودة وعم يشتغل عليه — والنتيجة بتوصلك هون."),
}
SG_TAIL = {   # success_gate.customer_message: the last line under a held verdict
    "blocked": ("Squad keeps the pull request a draft and builds and checks it itself before it is ready.",
                "Squad مخلّي طلب الدمج مسودة وبيبنيه وبيفحصه لحاله قبل ما يصير جاهز."),
    "dnm": ("Squad's check judged that the requested change was not delivered in the code; Squad keeps it a draft and "
            "works on it.",
            "فحص Squad شايف إن المطلوب ما تسلّم بالكود؛ Squad مخلّيه مسودة وعم يشتغل عليه."),
    "unverified": ("The PR is open; Squad builds and tests it itself and keeps it a draft until that passes.",
                   "الـ PR مفتوح؛ Squad بيبنيه وبيجرّبه لحاله وبيضلّ مسودة لحد ما ينجح."),
}


CHECK_LINE = {   # result_card warning lines: the check did not prove the change yet → Squad keeps checking
    "unverified": ("Squad's check could not confirm yet that the change fixes the reported issue — Squad keeps checking it "
                   "itself.",
                   "فحص Squad لسّا ما أكّد إن التعديل بيحل المشكلة المذكورة — Squad عم يكمّل الفحص لحاله."),
    "critic": ("Squad's check could not prove yet that the change meets the request — Squad keeps checking it itself.",
               "فحص Squad لسّا ما أثبت إن التعديل حقّق المطلوب — Squad عم يكمّل الفحص لحاله."),
}


def rec(kind: str, ar: bool) -> str:
    return REC.get(kind, REC["review"])[1 if ar else 0]


def sg_tail(kind: str, ar: bool) -> str:
    return SG_TAIL.get(kind, SG_TAIL["blocked"])[1 if ar else 0]


__all__ = ["CHECK_LINE", "REC", "SG_TAIL", "STATUS", "count", "guard", "is_chore", "lang_of", "on", "payload", "rec", "scrub",
           "sg_tail", "status_line"]
