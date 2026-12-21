"""v2/owner_internals.py — owner-facing chat text never carries Squad's internal reasoning.

Owner, 2026-11-23 09:31 UTC (spec_a5ce0bf1ac914697, sso#60): step 2 of her request needed no edit, and the chat
got the executor's raw NO_CHANGES_NEEDED justification, translated, in italics:

  «_(ما في داعي لأي تغيير في Auth Server: الـ refresh token cookie متحطة أصلاً في CreateAcademy عن طريق الـ helper
  method TryIssueOwnerSessionForNewAcademyAsync على السطر 1271، والـ refresh token منشال من الـ response body على السطر
  1268، … [evidence:  Controllers/AuthenticationController.cs::1268-1271])_»

Source: claude_runner emitted preflight_status «_(no changes needed in <project>: <reason>)_» with the model's
reason (clipped at 300 chars, mid-word) and spec_pipeline._make_execution_callback passed it straight to the chat.

Rules (all tenants, all channels; flag default ON, "off" = the previous behaviour):
  1. a skipped / no-change step is told in ONE plain line («We didn't need to change X — it already does this.»,
     rendered once by the language layer); the reason with its evidence goes to the request's PR
     (owner_minimal.divert: the «Squad — updates» comment, buffered on the spec until the PR exists);
  2. strip() — the last check on every outbound chat text (shared.wa_send via owner_gate.at_send, and
     shared._wa_send_raw for the senders that bypass wa_send): [evidence …] tags (closed or cut off),
     file paths, path::line / «line 1271» / «على السطر 1271» references and code identifiers
     (TryIssueOwnerSessionForNewAcademyAsync, AIFunnelController, estimatedCostUsd, get_funnel_cost,
     foo.bar()) never reach the owner. A parenthesis holding only such names is removed; a line that still
     carries one keeps the clauses BEFORE it (ending on a full stop, never cut mid-sentence) or, when the
     first clause already carries one, the line is dropped — the message never goes out empty.
     URLs, emoji codes, PR refs (repo#N), «quoted» words, project names and code spans (names only) are kept.

PURE except to_pr (I/O, never raises). strip() never raises: on any error the text goes out as it came in.
"""
from __future__ import annotations

import re
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.owner_internals")

_OFF = ("0", "off", "false", "no")
EMPTY_LINE = "ℹ️ The details are on the pull request."


def enabled(tenant_id: str = "") -> bool:
    return "on" not in _OFF


# ── the owner line for a step / project that needed no change ──────────────────
def no_change_line(project_name: str = "") -> str:
    """ONE plain line (English; the outbound language layer renders it in the owner's language once)."""
    p = str(project_name or "").strip()
    return (f"ℹ️ We didn't need to change *{p}* — it already does this." if p
            else "ℹ️ No change was needed here — it already does this.")


def pr_detail(project_name: str, reason: str) -> str:
    """The full no-change reason with its evidence, for the request's PR (never the chat)."""
    p = str(project_name or "").strip() or "this project"
    r = " ".join(str(reason or "").split())
    return f"No change was needed in {p}: {r}" if r else f"No change was needed in {p}."


def clip_reason(reason: str) -> str:
    """claude_runner: the stored NO_CHANGES_NEEDED reason — sentence-clipped at 1000 (flag off: the old [:300])."""
    return clip_sentence(reason, 1000) if enabled() else str(reason or "")[:300]


def no_change_event(project_name: str, reason: str) -> dict:
    """claude_runner preflight_status payload for a no-change step: ONE plain chat line + the reason for the PR.
    Flag off: the previous «_(no changes needed in X: reason)_» line."""
    if not enabled():
        return {"msg": f"_(no changes needed in {project_name}: {reason})_"}
    return {"msg": no_change_line(project_name), "pr_detail": pr_detail(project_name, reason)}


def clip_sentence(text: str, limit: int = 1000) -> str:
    """PURE. text cut to limit chars at the last sentence end (never mid-word / mid-sentence)."""
    t = " ".join(str(text or "").split())
    if len(t) <= limit:
        return t
    head = t[:limit]
    m = list(re.finditer(r"[.!?؟](?=\s|$)", head))
    if m and m[-1].end() >= limit // 3:
        return head[: m[-1].end()]
    return head.rsplit(" ", 1)[0].rstrip(" ,،;:—-") + "…"


# ── patterns ───────────────────────────────────────────────────────────────────
_AR = "\u0600-\u06FF"
_TOK = "\u27e6{}\u27e7"
_TOK_RX = re.compile("\u27e6(\\d+)\u27e7")

_EVIDENCE = re.compile(r"[\[(]\s*evidence\b[^\])\n]*(?:[\])]|$)", re.I)
_CODE_EXT = ("cs|csx|cshtml|razor|csproj|sln|ts|tsx|js|jsx|mjs|cjs|py|go|java|kt|kts|rb|php|vue|svelte|html|htm|"
             "scss|sass|less|css|sql|ya?ml|json|xml|sh|dart|swift|rs|cpp|cc|hpp|gradle|toml|ini")
_TECH_JS = re.compile(r"(?i)^(?:next|node|vue|nuxt|express|three|chart|d3|react|angular|ember|backbone)\.js$")
_LN = r"(?:\s*:{1,2}\s*L?\d+(?:\s*[-–]\s*L?\d*)?)?"
_PATH = re.compile(
    rf"(?<![\w/.@-])(?:[\w.@-]+/)+[\w@-][\w.@-]*\.(?:{_CODE_EXT})(?![\w]){_LN}"
    rf"|(?<![\w/.@-])[\w@-]+(?:\.[\w-]+)*\.(?:{_CODE_EXT})(?![\w/]){_LN}"
    r"|(?<![\w/.@-])[\w-]+\.(?:component|service|module|controller|guard|pipe|directive|resolver|interceptor|"
    r"dto|entity|handler|repository)(?:\.\w+)?(?![\w])",
    re.I)
_LINE_REF = re.compile(
    r"(?<![\w])(?:(?:on|at|in)\s+)?lines?\s+\d+(?:\s*(?:[-–]|to|and)\s*\d+)?(?![\w])"
    r"|(?<![\w])L\d+(?:\s*[-–]\s*L?\d+)?(?![\w])"
    r"|(?<![\w])(?:Zeilen?|satır(?:lar)?(?:ı|ında|da)?|lignes?|líneas?|linhas?)\s+\d+(?:\s*[-–]\s*\d+)?(?![\w])"
    r"|(?<![\w])\d+(?:\s*[-–]\s*\d+)?\.\s*satır(?:lar)?(?:ı|ında|da)?(?![\w])"
    rf"|(?<![{_AR}])(?:(?:على|في|عند|ب)\s*)?(?:ال)?(?:سطر|سطرين|أسطر|اسطر|سطور)\s+(?:رقم\s+)?\d+"
    r"(?:\s*(?:[-–]|و|إلى|الى)\s*\d+)?",
    re.I)
_SUFFIX = ("Controller|Service|Handler|Component|Repository|Async|Helper|Manager|Provider|Middleware|Factory|Dto|DTO|"
           "Exception|Resolver|Interceptor|Context|Builder|Validator|Serializer|Mapper|Adapter|Reducer|Utils?")
_IDENT = re.compile(
    r"(?<![\w.#/@-])(?:"
    r"[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]*){2,}"                        # TryIssueOwnerSessionForNewAcademyAsync
    rf"|[A-Z]{{2,}}[a-z0-9]+(?:[A-Z][a-z0-9]*)*?(?:{_SUFFIX})"     # AIFunnelController
    rf"|[A-Z][a-z0-9]+(?:{_SUFFIX})"                                # AuthService
    r"|[a-z][a-z0-9]*(?:[A-Z][a-z0-9]*){2,}"                        # estimatedCostUsd (academyDomain stays)
    r"|_?[a-z][a-z0-9]*(?:_[a-z0-9]+)+"                             # get_funnel_cost
    r"|[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\(\)?"                        # foo.bar() / ctx.Users.Where(
    r"|[A-Za-z_]\w*\(\)"                                            # setTokenCookie()
    r")(?![\w-])")
_CODE_WORDS = re.compile(r"(?i)(?<![\w])(?:the\s+)?(?:helper\s+)?(?:method|function|class|helper)(?![\w])"
                         rf"|(?<![{_AR}])(?:الـ?\s*)?(?:دالة|الدالة|ميثود|الميثود|الكلاس|كلاس)(?![{_AR}])")

# «helper method TryIssue…», «the function get_cost», «الدالة X»: the sentence explains code, not the product
_CODE_TALK = re.compile(r"(?:(?<![\w])(?i:(?:helper\s+)?(?:method|function|class|helper))"
                        rf"|(?<![{_AR}])(?:الـ?\s*)?(?:دالة|الدالة|ميثود|الميثود|الكلاس|كلاس))"
                        r"\s+\x60?(?:" + _IDENT.pattern + r")")

# never touched: links, emoji codes, PR refs, «quoted» words
_KEEP = re.compile(r"<[^<>\n]+>|https?://\S+|:[a-z0-9_+-]+:|\b[\w.-]+#\d+\b|«[^«»\n]*»")
_SPAN = re.compile(r"\x60[^\x60\n]{1,400}\x60")
_CLAUSE = re.compile(r"(?<=[!?؟؛;:،,])\s+|(?<=[^\d]\.)\s+|\s+[—–]\s+")      # «1271. satırda» stays one clause
_LEAD = re.compile(r"^(\s*(?:(?:[•*\-]|\d+[.)])\s+)?(?:[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]+\s*|:[a-z0-9_+-]+:\s*)?)")
_PAREN = re.compile(r"\s?\(([^()\n]{1,240})\)")
_SEP_ONLY = re.compile(r"^[\s/,،;:|+&\-–—.]*(?:(?:and|or|و|أو)[\s/,،;:|+&\-–—.]*)*$")


def _mask(line: str, names: tuple) -> tuple:
    toks: list = []

    def keep(m: re.Match) -> str:
        toks.append(m.group(0))
        return _TOK.format(len(toks) - 1)

    t = _KEEP.sub(keep, line)
    for n in sorted({x for x in names if x and len(x) >= 3}, key=len, reverse=True):
        t = re.sub(r"(?<![\w])" + re.escape(n) + r"(?![\w])", keep, t)
    return t, toks


def _unmask(text: str, toks: list) -> str:
    return _TOK_RX.sub(lambda m: toks[int(m.group(1))] if int(m.group(1)) < len(toks) else m.group(0), text)


def _hard(s: str) -> bool:
    """Internal reasoning: an evidence tag, a file path, a line reference, or «the helper method X» — never in owner
    text, even inside a code span. The clause carrying one is cut (see _clean_line)."""
    return bool(_EVIDENCE.search(s) or _LINE_REF.search(s) or _CODE_TALK.search(_SPAN.sub(" ", s))
                or any(not _TECH_JS.match(m.group(0)) for m in _PATH.finditer(s)))


def _has_marker(s: str) -> bool:
    if _hard(s):
        return True
    return bool(_IDENT.search(_SPAN.sub(" ", s)))      # names inside code spans are deliberate


def _strip_parens(s: str) -> str:
    def sub(m: re.Match) -> str:
        inner = m.group(1)
        if not _has_marker(inner):
            return m.group(0)
        rest = _EVIDENCE.sub(" ", inner)
        rest = _LINE_REF.sub(" ", rest)
        rest = _PATH.sub(" ", rest)
        rest = _IDENT.sub(" ", _SPAN.sub(" ", rest))
        rest = _CODE_WORDS.sub(" ", rest)
        return "" if _SEP_ONLY.match(rest) else m.group(0)

    return _PAREN.sub(sub, s)


def _unwrap(body: str) -> str:
    """«_(text)_» / «_(text» / «(text)» left by a cut → the plain text."""
    b = body.strip()
    for o, c in (("_(", ")_"), ("*(", ")*"), ("(", ")")):
        if b.startswith(o):
            inner = b[len(o):]
            if inner.endswith(c):
                return inner[: -len(c)].strip()
            if inner.count("(") >= inner.count(")"):
                return inner.strip()
    if (b.startswith("_") and not b.endswith("_")) or (b.startswith("*") and not b.endswith("*")):
        b = b[1:].lstrip()
    return b


def _finish(clause_text: str) -> str:
    t = clause_text.rstrip(" \t:،,;؛—–-").rstrip("_*").rstrip(" \t:،,;؛—–-")
    if t.count("(") > t.count(")"):
        t = t[: t.rfind("(")].rstrip(" :،,;؛—–-")
    if not t:
        return ""
    return t if t[-1] in ".!?؟…" else t + "."


# a lead-in that only introduces what follows («Here's my plan for:», «هاي خطتي لـ:») — not a statement («… in Auth Server:»)
_LABEL_END = re.compile(r"(?:(?<![\w])(?i:for|to|of|about|with)|لـ)\s*[:：]$")


def _clean_line(line: str, names: tuple) -> tuple:
    """(new line or None to drop, changed?). A parenthesis of code names / paths is removed; a HARD marker left
    (evidence, path, line number, «method X») cuts the line at the clause before it. A lone code name inside a
    plan / step sentence stays: cutting it would drop a plan item the owner approves (replayed on Alex's DM)."""
    masked, toks = _mask(line, names)
    if not _has_marker(masked):
        return line, False
    t = _EVIDENCE.sub("", masked)
    t = _strip_parens(t)
    if t != masked:                                   # tidy only where something was removed; indentation stays
        t = re.sub(r"(?<=\S)[ \t]{2,}", " ", t).rstrip()
        t = re.sub(r"(?<=\S)[ \t]+([.،,;:)])", r"\1", t)
    if t == masked and not _hard(t):
        return line, False
    if not _hard(t):
        lead = _LEAD.match(t).group(1)
        body = t[len(lead):]
        if body.strip().startswith(("_(", "*(")):
            body = _unwrap(body)
        return _unmask(lead + body, toks), True
    lead = _LEAD.match(t).group(1)
    body = _unwrap(t[len(lead):])
    kept: list = []
    for c in _CLAUSE.split(body):
        if _hard(c):
            break
        kept.append(c)
    # a label whose subject was cut («Here's my plan for: <the request naming hello.py>» → «Here's my plan for.»,
    # live run #2) says nothing: treat it like a stub — the clauses with only their file names taken out
    label_only = bool(kept) and bool(_LABEL_END.search(kept[-1].rstrip())) and len(kept) < len(_CLAUSE.split(body))
    text = "" if label_only else _finish(" ".join(x.strip() for x in kept if x.strip()))
    if label_only or not text or len(re.findall(rf"[{_AR}A-Za-z]+", _TOK_RX.sub(" ", text))) < 2:
        if no_stub_on():
            # the line's FIRST clause names a file / line → the old rule dropped the
            # whole line (a step post shrank 551 → 90 chars to its title). Keep every clause that still says
            # something once its file paths / line numbers are taken out; a clause that explains code is dropped.
            sc = _scrub(body)
            if sc:
                return _unmask(lead + sc, toks), True
        return None, True
    return _unmask(lead + text, toks), True
_PREP = (r"(?:(?:in|at|from|inside|on|under|of|via|to|for|about)\s+(?:the\s+)?(?:file\s+)?"
         rf"|(?<![{_AR}])(?:في|من|داخل|ب|على|عبر)\s*(?:الـ?\s*)?(?:ملف\s+)?)?")
_PATH_P = re.compile(_PREP + "(?:" + _PATH.pattern + ")", re.I)
_LINE_P = re.compile(_PREP + "(?:" + _LINE_REF.pattern + ")", re.I)
_EMPTY_PARENS = re.compile(r"\(\s*[,،;:/\-–—]*\s*\)")


def no_stub_on(tenant_id: str = "") -> bool:
    """owner-internals-no-stub (default on; off = the line is dropped as before)."""
    return "on" not in _OFF


def _scrub(body: str) -> str:
    """PURE. The clauses of body with their file paths / line references taken out («in src/a.ts», «على السطر 12»);
    a clause with an evidence tag or «the helper method X» is dropped, and so is one left with < 3 words.
    '' when nothing meaningful is left."""
    kept: list = []
    for c in _CLAUSE.split(body):
        if not c.strip() or _EVIDENCE.search(c) or _CODE_TALK.search(_SPAN.sub(" ", c)):
            continue
        t = _PATH_P.sub(" ", c)
        t = _LINE_P.sub(" ", t)
        t = _EMPTY_PARENS.sub(" ", t)
        t = re.sub(r"[ \t]{2,}", " ", t).strip()
        t = re.sub(r"\s+([.،,;:)!?؟])", r"\1", t)
        t = re.sub(r"^[,،;:\-–—\s]+", "", t)
        if not t or _hard(t):
            continue
        if len(re.findall(rf"[{_AR}A-Za-z]+", _TOK_RX.sub(" x ", t))) < 3:
            continue
        kept.append(t)
    if not kept:
        return ""
    return _finish(" ".join(kept))


def strip(text: Optional[str], names: tuple = ()) -> tuple:
    """PURE. (text, n_lines_changed). Never raises; never returns an empty text for a non-empty input."""
    if not text or not str(text).strip():
        return text, 0
    try:
        out: list = []
        n = 0
        in_fence = False
        for ln in str(text).split("\n"):
            if ln.strip().startswith("\x60\x60\x60"):
                in_fence = not in_fence
                out.append(ln)
                continue
            if in_fence:
                if _hard(ln):
                    n += 1
                    continue
                out.append(ln)
                continue
            new, changed = _clean_line(ln, names)
            n += 1 if changed else 0
            if new is not None:
                out.append(new)
        if not n:
            return text, 0
        res = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip("\n")
        res = re.sub(r"\x60\x60\x60\s*\x60\x60\x60\n?", "", res).strip("\n")
        if not re.search(rf"[{_AR}A-Za-z]", res):
            return EMPTY_LINE, n
        return res, n
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_internals.strip_failed", error=type(e).__name__)
        return text, 0


def requester_terms(owner_text: Optional[str]) -> tuple:
    """PURE. The file names / code names the requester wrote in her own request («Add a hello.py script») — her words,
    not Squad's internals: kept in every outbound text of that request (sanitize_for / owner_gate.at_send)."""
    try:
        t = str(owner_text or "")[:4000]
        if not t.strip():
            return ()
        out: dict = {}
        for rx in (_PATH, _IDENT):
            for m in rx.finditer(t):
                v = re.sub(_LN + "$", "", m.group(0)).strip(" .,:;")
                if len(v) >= 3:
                    out[v] = None
        for m in re.finditer(r"(?<![\w.-])[a-z0-9]+(?:-[a-z0-9]+)+(?![\w-])", t):   # squad-core
            out[m.group(0)] = None
        return tuple(out)[:40]
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_internals.requester_terms_failed", error=type(e).__name__)
        return ()


def _asked_command() -> bool:
    """An explicit command the user typed (/ask «where is X?»): the answer may name files and code."""
    try:
        from v2 import command_reply as _cr  # noqa: PLC0415
        return _cr.current() is not None
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_internals.command_ctx_failed", error=type(e).__name__)
        return False


def sanitize(text: Optional[str], names: tuple = (), tenant_id: str = "") -> Optional[str]:
    """The outbound hook: the stripped text when the flag is on. Never raises."""
    if not text:
        return text
    try:
        if not enabled(tenant_id) or _asked_command():
            return text
        out, n = strip(text, names)
        if n:
            _log.info("owner_internals.stripped", lines=n, chars_in=len(text), chars_out=len(out or ""))
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_internals.sanitize_failed", error=type(e).__name__)
        return text


async def sanitize_for(text: Optional[str], session: Optional[dict] = None, *, recipient: str = "",
                       channel: str = "", chat_id: Optional[str] = None) -> Optional[str]:
    """sanitize() with the tenant's project names and the requester's own words kept (shared._wa_send_raw).
    No session passed (a web / CLI send: customer_outbound skips its anchor lookup there) → the recipient's
    session in this chat. Never raises."""
    import asyncio  # noqa: PLC0415
    if not text:
        return text
    try:
        if not isinstance(session, dict) and recipient:
            session = await asyncio.to_thread(_session_of, recipient, channel, chat_id)
        tid = str((session or {}).get("tenant_id") or "") if isinstance(session, dict) else ""
        names: tuple = ()
        if tid:
            from v2 import customer_outbound as _co  # noqa: PLC0415
            names = await asyncio.to_thread(_co._project_names, tid)
        return sanitize(text, tuple(names or ()) + session_terms(session), tid)
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_internals.sanitize_for_failed", error=type(e).__name__)
        return text


def _session_of(recipient: str, channel: str, chat_id: Optional[str]) -> Optional[dict]:
    try:
        from v2 import request_anchor as _ra  # noqa: PLC0415
        return _ra.resolve_session_sync(recipient, (channel or "web").lower(), chat_id or recipient)
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_internals.session_lookup_failed", error=type(e).__name__)
        return None


def session_terms(session: Optional[dict]) -> tuple:
    """requester_terms() of the session's own request text. Never raises."""
    try:
        from v2 import owner_vocab as _ov  # noqa: PLC0415
        return requester_terms(_ov.owner_text_of(session))
    except Exception as e:  # noqa: BLE001
        _log.debug("owner_internals.session_terms_failed", error=type(e).__name__)
        return ()


# ── I/O: the detail goes to the request's PR ───────────────────────────────────
async def to_pr(recipient: str, channel: str, chat_id: Optional[str], text: str, where: str = "no-change") -> bool:
    """Put text on the PR of the request this chat is running (buffered until the PR exists). Never raises."""
    import asyncio  # noqa: PLC0415
    try:
        if not text or not str(text).strip():
            return False
        from v2 import owner_minimal as _om  # noqa: PLC0415
        from v2 import request_anchor as _ra  # noqa: PLC0415
        ch = (channel or "web").lower()
        session = await asyncio.to_thread(_ra.resolve_session_sync, recipient, ch, chat_id or recipient)
        if not session:
            return False
        spec = await asyncio.to_thread(_om.live_spec, session)
        if not spec:
            return False
        return bool(await asyncio.to_thread(_om.divert, spec, text, where))
    except Exception as e:  # noqa: BLE001
        _log.warning("owner_internals.to_pr_failed", error=type(e).__name__)
        return False


__all__ = ["EMPTY_LINE", "clip_reason", "clip_sentence", "no_change_event", "enabled", "no_change_line", "pr_detail", "sanitize",
           "sanitize_for", "strip", "to_pr"]
