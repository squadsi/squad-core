"""v2/orchestration/pr_title_clean.py — the PR title says what the PR delivers, never the raw request.

2026-11-10 (howtouse ship, owner, default ON, rollback =off via
flags.env_or_flag). Example v1API PR #429 was titled «Squad · I want a backgroundservice to do the
following (Backend v1)» — spec_title = the first line of the customer's message. Now:

  * title_for(...)   — ONE short model pass (stage 'metadata') over the request + the PR's step titles →
                       a concise imperative summary in the request's language; validated (one line, length
                       budget so the whole title is ≤ 72 chars, no «I want…», no phone/email, not empty);
                       anything else → the deterministic fallback.
  * clean_core(s)    — deterministic: the spec title without the request wrapper («I want / we need / can
                       you / please / بدي / أريد …», trailing «to do the following:»), sentence-cased.
                       Also applied by pr_lifecycle.pr.human_pr_title for every other PR-open path.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Awaitable, Callable, Optional

from observability.logging import get_logger

_log = get_logger("v2.pr_title_clean")

_OFF = ("off", "0", "false", "no", "disabled")
_PREFIX = "Squad · "
_MAX_TOTAL = 72
_TIMEOUT_S = 25.0

_ASK_EN = re.compile(
    r"^(?:(?:hi|hello|hey|dear\s+\w+)[\s,!.:]+)*(?:(?:please|pls|kindly)\s+)?"
    r"(?:(?:i|we)\s+(?:want|need|would\s+like|'d\s+like|wanna)|(?:can|could|would|will)\s+(?:you|u|we)"
    r"|(?:i|we)'?d\s+like|let'?s|(?:you|we)\s+(?:should|must|have\s+to|need\s+to)|i\s+am\s+asking|it\s+is\s+required)"
    r"\s+(?:(?:you|u)\s+)?(?:(?:to|that)\s+)?(?:please\s+)?", re.I)
_ASK_PLEASE = re.compile(r"^(?:please|pls|kindly)\s+", re.I)
_ASK_AR = re.compile(
    r"^(?:(?:لو\s+سمحت|من\s+فضلك|ياريت|يا\s+ريت)\s*[،,]?\s*)?"
    r"(?:بدي|بدنا|بدّي|أريد|اريد|نريد|أبغى|ابغى|ابي|أبي|نبي|عايز|عاوز|عايزين|محتاج|محتاجين|ممكن|بنحتاج|نحتاج)"
    r"\s+(?:(?:إنك|انك|إنكم|انكم|أن|ان|انو|إنو)\s+)?")
_TAIL = re.compile(r"[\s,]*(?:that\s+does|which\s+does|to\s+do|to\s+make|doing)?\s*(?:the\s+following|as\s+follows|below)"
                   r"\s*(?:things?|steps?|tasks?)?\s*[:.…-]*\s*$|[\s:،,]*(?:التالي|الآتي|التالية)\s*[:.]*\s*$", re.I)
_ARTICLE = re.compile(r"^(?:a|an|the)\s+", re.I)
_RAW = re.compile(r"^(?:i|we)\s+(?:want|need)\b|^(?:can|could)\s+you\b|^please\b|^(?:بدي|أريد|اريد)(?:\s|$)", re.I)
_STRIP = "#*\x60 _-—–"


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_title_clean.flag_read_failed", error=type(e).__name__)
        return True


def _first_line(s: Any) -> str:
    s = str(s or "")
    line = next((ln for ln in s.splitlines() if ln.strip()), "")
    return re.sub(r"\s+", " ", line).strip().strip(_STRIP).strip()


def clean_core(spec_title: Any) -> str:
    """Deterministic: the request wrapper removed; '' when nothing is left (caller keeps the original)."""
    line = _first_line(spec_title)
    core = _ASK_AR.sub("", _ASK_PLEASE.sub("", _ASK_EN.sub("", line))).strip()
    core = _TAIL.sub("", core).strip(" ,.:;،-?؟!")
    core = _ARTICLE.sub("", core).strip()
    if not core:
        return ""
    return core[0].upper() + core[1:]


def _budget(project_name: str) -> int:
    from pr_lifecycle.pr import _clean_title_core  # noqa: PLC0415
    proj = _clean_title_core(project_name)
    return _MAX_TOTAL - len(_PREFIX) - (len(proj) + 3 if proj else 0)


def valid(title: Any, budget: int) -> str:
    """The model's title if usable, else ''."""
    raw = str(title or "").strip()
    t = _first_line(raw).strip("\"'«»“”").rstrip(".").strip()
    if not t or len(t) < 8 or len(t) > budget or "\n" in raw:
        return ""
    t = t[0].upper() + t[1:]
    if _RAW.search(t) or clean_core(t) != t:
        return ""
    if no_greeting_on() and (is_preamble(t) or strip_greeting(t) != t):
        return ""         # a model title is never a greeting / lead-in / problem line
    from pr_lifecycle import pii_guard as _pii  # noqa: PLC0415
    return "" if _pii.has_pii(t) else t


_SYSTEM = (
    "You write GitHub pull request titles. Return JSON {\"title\": \"...\"} only.\n"
    "The title states what this pull request DELIVERS, as a short imperative phrase (e.g. \"Add batch AI-draft "
    "job for course ranges\", \"Fix 401 on bundle select\"). Rules: at most {budget} characters; ONE line; the "
    "same language as the customer's request; no quotes, no trailing period, no emoji; never start with "
    "\"I want\", \"We need\", \"Please\", \"Can you\" or similar; never include names, phone numbers, emails, "
    "ticket ids or the word Squad; cover the whole PR (all steps), not only the first step."
)


def build_prompt(request: str, steps: list, budget: int) -> tuple:
    st = "\n".join(f"- Step {i}: {_first_line((s or {}).get('title'))[:160]}" for i, s in enumerate(steps or [], 1))
    user = (f"Customer request (their words):\n{str(request or '')[:1500]}\n\n"
            f"Steps delivered in this pull request:\n{st or '- (one step)'}")
    system = _SYSTEM.replace("{budget}", str(budget))
    from v2 import product_register as _preg  # noqa: PLC0415 — Arabic PR title = MSA
    return _preg.with_rule(system, "", _preg.TITLE_RULE), user   # with_rule never raises


def default_call_llm() -> Callable[[str, str], Awaitable[Any]]:
    async def _c(system: str, user: str):
        def _run():
            from claude_runner import _get_litellm_model, model_out_limit  # noqa: PLC0415
            from v2.brain import _llm_structured_call  # noqa: PLC0415
            _m, _ = _get_litellm_model("metadata")
            return _llm_structured_call(system_prompt=system, user_prompt=user, task_type="metadata",
                                        max_tokens=min(600, model_out_limit(_m)), kind="pr_title_clean")
        r = await asyncio.to_thread(_run)
        return (r or {}).get("parsed") or {}
    return _c


# pr-title-no-cut (Alex 2026-11-24, acmev1#156): the model title was refused, the fallback was the request's
# first line and human_pr_title cut it at the budget — «Squad · حسّن صفحة الدفع بالفانلز. هيك المشتري بي…». A PR title
# is never the cut-off request: one more model try told why the first was refused, then the first step title that fits,
# then the cleaned request line only when it fits whole, else a fixed «apply the approved changes» line.
_GENERIC = {"ar": "تطبيق التعديلات المعتمدة", "en": "Apply the approved changes"}
_AR_RX = re.compile("[\u0600-\u06FF]")


def no_cut_on() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_title_clean.no_cut_flag_failed", error=type(e).__name__)
        return True


def why_invalid(title: Any, budget: int) -> str:
    """PURE. Why valid() refused a model title (for the second try)."""
    t = _first_line(str(title or "")).strip("\"'«»“”").rstrip(".").strip()
    if not t:
        return "the title was empty"
    if len(t) > budget:
        return f"the title had {len(t)} characters; the limit is {budget}"
    if len(t) < 8:
        return "the title was too short"
    if no_greeting_on() and (is_preamble(t) or strip_greeting(t) != t):
        return ("the title was a greeting or a description of the problem; say what this pull request delivers "
                "(the change it makes)")
    return "the title repeated the customer's wording (\"I want…\" / «بدي…») or carried a name / number"


# pr-title-no-greeting (Alex 2026-11-25, acmev1#159 «Squad · مرحبا، عنا مشكلة مهمة بالفلوس لازم تنحل»,
# v2#42 «Squad · تطبيق التعديلات المعتمدة»): the model title was refused twice, every step title was longer than the
# budget, and the next fallback was the request's first line — a greeting plus a lead-in to her numbered list. A PR
# title is never a greeting, a lead-in («…:») or a problem statement: a step title that is too long gives its first
# clause, a request line counts only when it says what is delivered, and an open PR still titled with a greeting /
# lead-in / the generic line is retitled on the next PR-body refresh. "off" = the previous behaviour.
_GREET = re.compile(
    r"^(?:(?:hi|hello|hey|dear|good\s+(?:morning|afternoon|evening)|greetings|salam)\b[^\n,،.!:]*[,،.!:]?\s*"
    r"|(?:مرحب[اًا]?|مرحبًا|مرحبتين|هلا|اهلا|أهلا|أهلاً|اهلين|هاي|صباح\s+\S+|مساء\s+\S+|السلام\s+عليكم|سلام)"
    r"(?:\s+(?:فيك|فيكم|يا\s+\S+|شباب|جماعة))?\s*[,،.!:]?\s*)+", re.I)
_PROBLEM = re.compile(
    r"(?:(?:^|\s)(?:عنا|عندنا|عندي|في|فيه|we\s+have|i\s+have|there\s+is|there's|we've\s+got)\s+(?:\S+\s+){0,2}"
    r"(?:مشكل[ةه]|مشاكل|problems?|issues?|bugs?)\b|لازم\s+تنحل|ضروري\s+تنحل|needs?\s+to\s+be\s+(?:fixed|solved)"
    r"|must\s+be\s+(?:fixed|solved))", re.I)


def no_greeting_on() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_title_clean.greeting_flag_failed", error=type(e).__name__)
        return True


def strip_greeting(s: Any) -> str:
    """PURE. The line without a leading greeting («مرحبا، …», «Hi team, …»)."""
    return _GREET.sub("", str(s or "")).strip(" ,،.:;!-")


def is_preamble(line: Any) -> bool:
    """PURE. A request line that is not a deliverable: a bare greeting, a lead-in to a list («…:»), or a problem
    statement («عنا مشكلة مهمة … لازم تنحل»)."""
    raw = re.sub(r"\s+", " ", str(line or "")).strip()
    if not raw:
        return True
    core = strip_greeting(raw)
    if not core or (core != raw and len(core) < 6):
        return True
    if raw.rstrip().endswith((":", "：")):
        return True
    return bool(_PROBLEM.search(core)) and len(core.split()) <= 12


_LABEL = re.compile(r"^(?:Backend|Frontend|Front|Back|API|UI|[A-Z][\w.]*(?:\s+[A-Za-z0-9][\w.]*){0,3})\s*[:：]\s+")
_CONNECT = re.compile(r"\s+(?:من|مع|عبر|بدون|حسب|بحيث|لما|عند|with|from|via|using|so\s+that|when|without)\s+", re.I)


def strip_label(t: Any) -> str:
    """PURE. «Backend V1: وسم الدفعة …» → «وسم الدفعة …» (a leading Latin project / layer label)."""
    return _LABEL.sub("", str(t or "").strip()).strip()


def first_clause(s: Any, budget: int) -> str:
    """PURE. The first clause of a long step title that fits the budget whole ('' = none): split at punctuation,
    then at a connector («من / مع / with / from …»), never mid-word, never with an ellipsis."""
    t = strip_label(_first_line(s))
    for part in re.split(r"\s*(?:[.:;؛،,(]|\s[-–—+]\s)\s*", t):
        part = part.strip(" -–—+")
        if 8 <= len(part) <= budget and not is_preamble(part):
            return part
        words = part.split()
        best = ""
        for i in range(2, len(words)):      # a cut only BEFORE a connector or an «و+ال» / «and» conjunct
            nxt = words[i]
            if not (_CONNECT.match(" " + nxt + " ") or nxt.startswith("وال") or nxt.lower() in ("and", "or")):
                continue
            head = " ".join(words[:i]).strip(" ,،")
            if 8 <= len(head) <= budget and not is_preamble(head):
                best = head
        if best:
            return best
    return ""


def is_bad_title(title: str, request: str = "") -> bool:
    """PURE. An open Squad PR whose title core is a greeting / lead-in / problem line or the generic fallback."""
    m = re.match(r"^Squad · (.*?)(?: \([^()]*\))?$", str(title or "").strip())
    if not m:
        return False
    core = m.group(1).strip()
    if core in _GENERIC.values():
        return True
    if _GREET.match(core) and strip_greeting(core) != core:
        return True
    return is_preamble(core) and bool(request) and (
        strip_greeting(core)[:20] in re.sub(r"\s+", " ", str(request)))


def _request_lines(spec_title: str, request: str) -> list:
    src = str(request or spec_title or "")
    out = []
    for ln in src.splitlines()[:12]:
        ln = re.sub(r"\s+", " ", ln).strip().strip(_STRIP).strip()
        if not ln or ln.startswith("["):
            continue
        ln = re.sub(r"^\d+[.)]\s*", "", ln)
        out.append(ln)
    return out


def no_cut_fallback(spec_title: str, request: str, steps: list, budget: int) -> str:
    """PURE. The deterministic title core that is never a cut-off request."""
    greet = no_greeting_on()
    for s in steps or []:
        t = clean_core(_first_line((s or {}).get("title")))
        t = re.sub(r"^(?:Backend|Frontend|Front|Back|API|UI)\s*[:：-]\s*", "", t).strip()
        if greet:
            t = strip_label(t)
        if 8 <= len(t) <= budget and not (greet and is_preamble(t)):
            return t[0].upper() + t[1:]
    if greet:      # the first clause of a step, then a request line that says what is wanted
        for s in steps or []:
            t = first_clause(clean_core(_first_line((s or {}).get("title"))), budget)
            if t:
                return t[0].upper() + t[1:]
        for ln in _request_lines(spec_title, request):
            core = clean_core(strip_greeting(ln))
            if core and len(core) <= budget and not core.endswith("…") and not is_preamble(core):
                return core
            c = first_clause(core, budget)
            if c and not is_preamble(c):
                return c
    else:
        core = clean_core(spec_title) or _first_line(spec_title)
        if core and len(core) <= budget and not core.endswith("…"):
            return core
    lang = "ar" if _AR_RX.search(str(request or spec_title or "")) else "en"
    return _GENERIC[lang]


async def core_for(spec_title: str, request: str, steps: list, project_name: str = "",
                   call_llm: Optional[Callable[[str, str], Awaitable[Any]]] = None) -> tuple:
    """(core, source) — source ∈ model | fallback | legacy."""
    if not enabled():
        return spec_title, "legacy"
    budget = _budget(project_name)
    nocut = no_cut_on()
    fallback = no_cut_fallback(spec_title, request, steps, budget) if nocut else (clean_core(spec_title) or spec_title)
    tries = 2 if nocut else 1
    system, user, why = "", "", ""
    for n in range(tries):
        try:
            if not system:
                system, user = build_prompt(request or spec_title, steps, budget)
            u = user if not why else (user + f"\n\nYour previous title was refused: {why}. Answer again.")
            raw = await asyncio.wait_for((call_llm or default_call_llm())(system, u), timeout=_TIMEOUT_S)
            if isinstance(raw, str):
                raw = json.loads(raw)
            got = (raw or {}).get("title") if isinstance(raw, dict) else ""
            t = valid(got, budget)
            if t:
                return t, "model" if n == 0 else "model_retry"
            why = why_invalid(got, budget)
        except Exception as e:  # noqa: BLE001 — model failure → deterministic fallback
            _log.warning("pr_title_clean.model_failed", error=type(e).__name__)
            break
    return fallback, "fallback"


def is_cut_request(title: str, request: str) -> bool:
    """PURE. A PR title whose core is the owner's request cut at the budget («… هيك المشتري بي…»)."""
    m = re.match(r"^Squad · (.*?)(?: \([^()]*\))?$", str(title or "").strip())
    core = (m.group(1) if m else str(title or "")).strip()
    if not core.endswith("…"):
        return False
    stem = re.sub(r"\s+", " ", core[:-1]).strip()
    req = re.sub(r"[*_\x60]", "", re.sub(r"\s+", " ", str(request or ""))).strip()
    return len(stem) >= 12 and (stem in req or stem in clean_core(req))


async def title_for(session: dict, spec_title: str, project_name: str, milestone_ids: list, *, request: str = "",
                    call_llm: Optional[Callable[[str, str], Awaitable[Any]]] = None) -> str:
    """The full «Squad · <summary> (<project>)» title for the v2 PR open (request = the PII-scrubbed
    original task from _pr_provenance; session kept for logging/future use)."""
    from pr_lifecycle.pr import _scrub_pii, human_pr_title  # noqa: PLC0415
    steps = []
    if enabled():
        try:
            from v2.orchestration.pr_how_to_use import plan_steps  # noqa: PLC0415
            steps = plan_steps(milestone_ids or [])
        except Exception as e:  # noqa: BLE001
            _log.warning("pr_title_clean.context_failed", error=type(e).__name__)
    req = _scrub_pii(request or spec_title)
    core, source = await core_for(spec_title, req, steps, project_name, call_llm)
    title = human_pr_title(core, project_name)
    try:        # the title in the owner's own words too («الفانل», not «القمع»)
        from v2 import owner_vocab as _ov  # noqa: PLC0415
        if _ov.pr_on(str((session or {}).get("tenant_id") or "")):
            title = _ov.align_prose(title, _ov.owner_text_of(session) or request) or title
    except Exception as e:  # noqa: BLE001
        _log.debug("pr_title_clean.vocab_failed", error=type(e).__name__)
    _log.info("pr_title_clean.title", source=source, chars=len(title), steps=len(steps))
    return title


def retitle(title: str, request: str, steps: list, project_name: str, *,
            call_llm: Optional[Callable[[str, str], Awaitable[Any]]] = None) -> str:
    """SYNC (a worker thread). The new title for an OPEN PR still titled with the cut-off request, or (with
    pr-title-no-greeting) with a greeting / lead-in / the generic line ('' = keep). Never raises."""
    try:
        bad = is_cut_request(title, request) or (no_greeting_on() and is_bad_title(title, request))
        if not (enabled() and no_cut_on() and bad):
            return ""
        from pr_lifecycle.pr import human_pr_title  # noqa: PLC0415
        core, _src = asyncio.run(core_for(_first_line(request), request, steps, project_name, call_llm))
        new = human_pr_title(core, project_name)
        return new if new and new != title and not new.rstrip(")").rstrip().endswith("…") else ""
    except Exception as e:  # noqa: BLE001
        _log.warning("pr_title_clean.retitle_failed", error=type(e).__name__)
        return ""


__all__ = ["build_prompt", "clean_core", "core_for", "enabled", "title_for", "valid",
           "no_cut_fallback", "is_cut_request", "retitle", "why_invalid", "no_cut_on", "is_bad_title",
           "is_preamble", "strip_greeting", "first_clause", "no_greeting_on"]
