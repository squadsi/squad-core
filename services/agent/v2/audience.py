"""v2/audience.py — who is reading, and render every customer text for them.

Product-owner requirement (2026-10-20): a NON-technical customer must never
see technical detail — no file paths, repo/project/service names, branches,
PR jargon, todos, model names, stack traces, gate codes. Plain business
language about what changes for them. Technical users keep today's detail.
Every customer text is in the language of the customer's first message.

Technical level (per user), first match wins — owner decision 2026-10-20:
  1. users.preferences.tech_level  ("technical" | "non_technical") — explicit
     per-user override (admin escape hatch: PUT /api/users/{id}/tech-level).
  2. role tech_support (technical-support) → NON-technical.
  3. EVERYTHING else → technical: any other role (owner, admin, developer,
     super_admin, reviewer…), no role, unknown user, lookup failure.
  There is no "default non-technical" and no tenant-level default.

Rendering (outbound, shared.wa_send + returned replies):
  * technical  → translated to the session language when it is not English
                 (language_layer.translate_from_english), otherwise as-is.
  * non-tech   → one LLM rewrite into plain business language in the session
                 language (button/action lines preserved), then a
                 deterministic scrub backstop. LLM failure → scrub + translate.

Kill switch: audience-render off (no rewrite / scrub);
push-localize off (no translation of pushed messages).
"""
from __future__ import annotations

import os
import re
import time
from contextvars import ContextVar
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.audience")

TECHNICAL = "technical"
NON_TECHNICAL = "non_technical"
TECHNICAL_ROLES = frozenset({
    "super_admin", "developer", "senior_reviewer", "reviewer", "feature_enabler",
})
NON_TECHNICAL_ROLES = frozenset({"tech_support", "technical_support", "techsupport", "support"})
_ALIASES = {
    "technical": TECHNICAL, "tech": TECHNICAL, "developer": TECHNICAL, "dev": TECHNICAL,
    "non_technical": NON_TECHNICAL, "non-technical": NON_TECHNICAL,
    "nontechnical": NON_TECHNICAL, "business": NON_TECHNICAL, "plain": NON_TECHNICAL,
}

LANG_NAMES = {
    "ar": "Arabic", "tr": "Turkish", "es": "Spanish", "fr": "French",
    "de": "German", "fa": "Persian", "pt": "Portuguese", "zh": "Chinese",
    "ja": "Japanese", "ko": "Korean", "en": "English",
}


def _on(name: str) -> bool:
    return (os.getenv(name, "on") or "on").strip().lower() not in ("off", "false", "0", "no")


def normalize_level(value) -> Optional[str]:
    return _ALIASES.get(str(value or "").strip().lower())


def _json(v) -> dict:
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v.strip():
        import json
        try:
            out = json.loads(v)
            return out if isinstance(out, dict) else {}
        except ValueError as e:
            _log.debug("audience.bad_json", error=str(e)[:80])
            return {}
    return {}


def resolve_level(user: Optional[dict], tenant: Optional[dict] = None) -> str:
    """Pure policy — see module docstring."""
    user = user or {}
    pref = normalize_level(_json(user.get("preferences")).get("tech_level"))
    if pref:
        return pref
    role = (user.get("role") or "").strip().lower().replace("-", "_").replace(" ", "_")
    if role in NON_TECHNICAL_ROLES:
        return NON_TECHNICAL
    return TECHNICAL  # every other role, no role, unknown user


_cache: dict[tuple[str, str], tuple[float, str]] = {}
_CACHE_TTL = 300.0


def level_for(phone: str, tenant_id: str | None = None) -> str:
    """Technical level of the person behind phone/user-id. SYNC (DB, cached
    5 min). Never raises; unknown user / lookup failure → TECHNICAL."""
    key = (phone or "", tenant_id or "")
    hit = _cache.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < _CACHE_TTL:
        return hit[1]
    level = TECHNICAL
    try:
        import db
        user = None
        if tenant_id:
            user = db.get_user_by_phone(phone, tenant_id=tenant_id)
        user = user or db.get_user(phone) or db.get_user_by_phone(phone)
        level = resolve_level(user)
    except Exception as e:  # noqa: BLE001
        _log.debug("audience.lookup_failed", error=str(e)[:120])
    _cache[key] = (now, level)
    if len(_cache) > 4000:
        _cache.clear()
    return level


def is_technical(phone: str, tenant_id: str | None = None) -> bool:
    return level_for(phone, tenant_id) == TECHNICAL


def set_user_level(user_id: str, level: str) -> bool:
    """Persist users.preferences.tech_level. Returns True on success."""
    lvl = normalize_level(level)
    if not lvl or not user_id:
        return False
    try:
        import json

        import db
        with db.get_cursor() as cur:
            cur.execute(
                "UPDATE users SET preferences = COALESCE(preferences, '{}'::jsonb)"
                " || %s::jsonb WHERE id = %s",
                (json.dumps({"tech_level": lvl}), user_id))
        # keys are (phone, tenant) — not user ids; drop all so the change is
        # visible at once in this process (≤ 5 min elsewhere).
        _cache.clear()
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("audience.set_level_failed", error=str(e)[:160])
        return False


# Audience of the current request — read by prompt builders (discovery
# questions / spec-gen intent) so LLM-written texts come out plain.
_current: ContextVar[str] = ContextVar("sq_audience", default="")


def bind(level: str) -> None:
    if level:
        _current.set(level)


def current() -> str:
    return _current.get()


PROMPT_DIRECTIVE = (
    "AUDIENCE — the requester is NON-TECHNICAL. Every text they will read "
    "(questions, the one-sentence intent, acceptance criteria) must be plain "
    "business language about what changes for THEM (screens, buttons, what "
    "their users will see). Never mention file paths, code, repository / "
    "project / service names, branches, pull requests, todos, AI models, "
    "error codes or logs in those texts."
)


def prompt_directive() -> str:
    """Directive for LLM prompts that write customer-facing text, or ""."""
    if current() != NON_TECHNICAL:
        return ""
    return PROMPT_DIRECTIVE


# ── Deterministic scrub (backstop) ───────────────────────────────────────
_FENCE_RE = re.compile(r"```.*?(?:```|$)", re.S)
_STACK_LINE_RE = re.compile(
    r"^\s*(?:Traceback \(most recent call last\)|File \"[^\"]+\", line \d+|"
    r"at [\w.$<>]+ ?\([^)]*:\d+(?::\d+)?\)|[\w.]+(?:Error|Exception)(?::|\b).*$|"
    r"\[\w+\] .*(?:stderr|stdout).*)", re.M)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
# ASCII path segments only (Arabic "أ/ب" and "and/or" are prose), and either
# two slashes or a file extension — "20/10" is a date, not a path.
_PATH_RE = re.compile(
    r"(?<![\w/@.:])(?=[A-Za-z0-9_./-]*[A-Za-z])(?:\.{0,2}/)?(?:(?:[A-Za-z0-9_.-]+/){2,}[A-Za-z0-9_.-]+|"
    r"(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_-]+\.[A-Za-z]{1,8})(?::\d+)?(?![\w/])")
_FILE_RE = re.compile(
    r"\b[\w-]+\.(?:py|ts|tsx|js|jsx|mjs|cs|csproj|sln|java|kt|go|rb|php|sql|"
    r"json|ya?ml|toml|vue|svelte|swift|css|scss|html|cshtml|razor|md|sh|lock)\b")
_BRANCH_RE = re.compile(
    r"\b(?:branch|الفرع)\s+[`'\"]?[\w./-]+[`'\"]?|"
    r"\b(?:fix|feat|feature|sq|squad|chore|hotfix|bugfix|user|spec)/[\w./-]+", re.I)
_CODE_TOKEN_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")  # GATE_UNPROVEN
_REF_RE = re.compile(r"\bS-[A-Z0-9]{4,}(?:[./][A-Z]?\d+)?\b")
_ID_RE = re.compile(r"\b(?:proj|spec|clar|sess|todo)_[0-9a-f]{6,}\b", re.I)
_SHA_RE = re.compile(r"\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{12,40}\b")
_MODEL_RE = re.compile(
    r"\b(?:claude[\w.-]*|sonnet[\w.-]*|opus[\w.-]*|haiku[\w.-]*|gpt-?[\w.-]+|"
    r"o[134]-[\w-]+|deepseek[\w.-]*|kimi[\w.-]*|glm-?[\w.-]*|qwen[\w.-]*|"
    r"llama[\w.-]*|gemini[\w.-]*|mistral[\w.-]*|bedrock|litellm|openrouter)\b", re.I)
_URL_RE = re.compile(r"https?://\S+")
_JARGON_EN = [
    (re.compile(r"\bpull requests\b", re.I), "changes"),
    (re.compile(r"\bpull request\b", re.I), "change"),
    (re.compile(r"\bPRs\b"), "changes"),
    (re.compile(r"\bPR\s*#?\d*\b"), "change"),
    (re.compile(r"\btodos\b", re.I), "steps"),
    (re.compile(r"\btodo\b", re.I), "step"),
    (re.compile(r"\bmilestones?\b", re.I), "part"),
    (re.compile(r"\bspecs?\b", re.I), "plan"),
    (re.compile(r"\brepositor(?:y|ies)\b|\brepos?\b", re.I), "app"),
    (re.compile(r"\b(?:merged?|merging|commit(?:ted|s)?)\b", re.I), "publish"),
    (re.compile(r"\b(?:preflight|pipeline|build check|CI/CD|CI)\b", re.I), "check"),
]


def scrub_technical(text: str, project_names: tuple[str, ...] = ()) -> str:
    """Remove technical detail deterministically. Keeps URLs and emoji-led
    lines; idempotent. Used as the backstop after the LLM rewrite and as the
    whole renderer when the LLM is unavailable."""
    if not text:
        return text
    urls: list[str] = []

    def _keep_url(m: re.Match) -> str:
        urls.append(m.group(0))
        return f"\x00{len(urls) - 1}\x00"

    t = _URL_RE.sub(_keep_url, text)
    t = _FENCE_RE.sub("", t)
    t = _STACK_LINE_RE.sub("", t)
    t = _INLINE_CODE_RE.sub(
        lambda m: "" if (_PATH_RE.search(m.group(1)) or _FILE_RE.search(m.group(1))
                         or re.search(r"[(){};=<>]|::|\w\.\w", m.group(1)))
        else m.group(1), t)
    for rx in (_BRANCH_RE, _PATH_RE, _FILE_RE, _REF_RE, _ID_RE, _SHA_RE, _CODE_TOKEN_RE, _MODEL_RE):
        t = rx.sub("", t)
    for name in sorted({n for n in project_names if n and len(n) >= 3}, key=len, reverse=True):
        t = re.sub(r"\*?" + re.escape(name) + r"\*?", "your app", t)
    for rx, rep in _JARGON_EN:
        t = rx.sub(rep, t)
    # tidy: empty brackets/bold, doubled spaces, dangling separators
    t = re.sub(r"\(\s*[,:;—-]?\s*\)|\[\s*\]|\*\s*\*|_\s*_", "", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    t = re.sub(r" +([,.;:!?،])", r"\1", t)
    lines = []
    for ln in t.split("\n"):
        s = ln.rstrip()
        if re.fullmatch(r"\s*(?:[•*-]|\d+\.)?\s*[:—-]?\s*", s) and s.strip():
            continue
        lines.append(s)
    t = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return re.sub(r"\x00(\d+)\x00", lambda m: urls[int(m.group(1))], t)


# ── Action tail (Slack buttons / typed-emoji replies) ───────────────────
_TAIL_LABELS_AR = {
    "Looks good — go": "تمام، ابدأ", "Tweak something": "عدّل شيئاً",
    "Cancel": "إلغاء", "Yes, go ahead": "نعم، ابدأ",
    "Change something": "غيّر شيئاً", "Approve All": "موافقة",
    "Approve": "موافقة", "Revise": "تعديل",
    "Confirm — start the work": "تأكيد — ابدأ العمل",
    "Back — keep things as they are": "رجوع — بدون تغيير",
    "Continue as-is": "متابعة كما هو", "Retry": "إعادة المحاولة",
}


def split_action_tail(text: str) -> tuple[str, str]:
    """(body, tail) where tail is the trailing emoji-led action block that
    Slack turns into buttons. Rewriting must never touch the tail."""
    try:
        from v2.action_buttons import _extract_multiline_actions
        found = _extract_multiline_actions(text)
    except Exception as e:  # noqa: BLE001
        _log.debug("audience.tail_detect_failed", error=str(e)[:80])
        found = None
    if not found:
        return text, ""
    _actions, start = found
    return text[:start].rstrip(), text[start:].lstrip("\n")


# plan-card-owner (Alex 2026-11-25): «عدّل شيئاً» (MSA) under a Levantine card — the buttons speak the card's
# dialect too (labels without a dialect form are the same in every register).
_TAIL_LABELS_DIALECT = {
    "levantine": {"Tweak something": "عدّل شي", "Change something": "غيّر شي", "Yes, go ahead": "إيه، بلّش",
                  "Continue as-is": "كمّل متل ما هو"},
    "egyptian": {"Tweak something": "عدّل حاجة", "Change something": "غيّر حاجة", "Yes, go ahead": "أيوه، ابدأ",
                 "Continue as-is": "كمّل زي ما هو"},
    "gulf": {"Tweak something": "عدّل شي", "Change something": "غيّر شي", "Yes, go ahead": "إي، ابدأ",
             "Continue as-is": "كمّل مثل ما هو"},
}


def _tail_label_ar(en: str) -> str:
    try:
        from v2 import plan_card_owner as _pco  # noqa: PLC0415
        if _pco.on():
            from v2 import translate_polish as _tp  # noqa: PLC0415
            got = _TAIL_LABELS_DIALECT.get(_tp.arabic_dialect(), {}).get(en)
            if got:
                return got
    except Exception as e:  # noqa: BLE001
        _log.debug("audience.tail_dialect_failed", error=type(e).__name__)
    return _TAIL_LABELS_AR[en]


def localize_tail(tail: str, lang: str) -> str:
    if not tail or lang != "ar":
        return tail
    out = []
    for ln in tail.split("\n"):
        m = re.match(r"^(\s*\S+\s+)(.*?)\s*$", ln)
        if m and m.group(2) in _TAIL_LABELS_AR:
            ln = m.group(1) + _tail_label_ar(m.group(2))
        out.append(ln)
    return "\n".join(out)


_APPROVER_RE = re.compile(r"\b(?:approve|deny)\s+\W?S-[A-Z0-9]{4,}", re.I)
_LEAK_SIGNALS = ("rewrite", "rules:", "non-technical user", "output only",
                 "business language", "here is the", "here's the rewritten")


def _rewrite_prompt(lang: str, tagged: bool = False) -> str:
    name = LANG_NAMES.get(lang, lang or "English")
    if tagged:
        from v2 import translate_guard as _tg
        last = "7. " + _tg.ENVELOPE_RULE
    else:
        last = "7. Output ONLY the rewritten message — no preface, no notes, no quotes."
    return (
        "You rewrite chat messages that a software assistant sends to a "
        f"NON-TECHNICAL business customer. Write the result in {name}.\n"
        "RULES:\n"
        "1. Keep the full meaning, every question, every number, every date and "
        "every choice the customer must make. Keep numbered lists numbered.\n"
        "2. Describe what will change FOR THEM in plain business words (pages, "
        "buttons, what their users will see) — never how it is built.\n"
        "3. Remove completely: file paths, code, commands, repository / project / "
        "service / app-internal names, branch names, commit ids, error codes, "
        "stack traces, logs, AI model names, internal ids and reference codes.\n"
        "4. Never use the words pull request, PR, merge, commit, branch, todo, "
        "spec, milestone, pipeline, build, deploy, repository; say 'the change' "
        "or 'the update' instead.\n"
        "5. Keep every URL exactly as written. Keep emoji at the start of lines.\n"
        "6. Same length or shorter. A warm, calm, professional tone. Never speak as 'we / our / us' on behalf of "
        "Squad — name Squad or keep it impersonal.\n"
        + last
    )


async def _llm(system: str, text: str, task_type: str = "metadata") -> str:
    import asyncio

    from claude_runner import _get_litellm_model, model_out_limit, quick_llm
    model, _ = _get_litellm_model(task_type)
    return await asyncio.get_running_loop().run_in_executor(
        None, lambda: quick_llm(
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": text}],
            task_type=task_type, max_tokens=model_out_limit(model)))


async def _guarded_rewrite(body: str, lang: str) -> str:
    """translate-leak-guard path for the plain-language rewrite: <out>
    envelope → leak check (meta / reasoning / wrong language) → salvage →
    one strict retry on a different model chain. "" = caller's
    deterministic fallback (scrub + guarded translate)."""
    from v2 import translate_guard as _tg
    name = LANG_NAMES.get(lang, lang or "English")
    system = _rewrite_prompt(lang, tagged=True)
    attempts = [(system, "metadata"),
                (system + _tg.strict_suffix(name), _tg.retry_task_type())]
    for i, (sp, task) in enumerate(attempts, 1):
        try:
            raw = await (_llm(sp, body) if i == 1 else _llm(sp, body, task_type=task))
        except Exception as e:  # noqa: BLE001
            _log.warning("audience.rewrite_failed", attempt=i, error=str(e)[:160])
            continue
        out = _tg.extract(raw or "")
        reason = _tg.leak_reason(out, lang, body)
        if not reason and _valid_rewrite(body, out):
            return out
        fixed = _tg.salvage(out, lang, body) if reason else None
        if fixed and _valid_rewrite(body, fixed):
            _log.warning("audience.rewrite_salvaged", attempt=i, reason=reason)
            return fixed
        _log.warning("audience.rewrite_leak", attempt=i, task_type=task,
                     reason=reason or "invalid", lang=lang)
    return ""


def _valid_rewrite(orig: str, out: str) -> bool:
    if not out or not out.strip():
        return False
    if len(out) > 2 * len(orig) + 300:
        return False
    low = out.lower()
    return not any(s in low[:200] for s in _LEAK_SIGNALS)


async def render(text: str, *, lang: str = "en", level: str = TECHNICAL,
                 project_names: tuple[str, ...] = ()) -> str:
    """Customer-ready version of text for this reader. Never raises; on any
    failure returns the best safe version it has (scrubbed for non-tech)."""
    if not text or not text.strip():
        return text
    from v2 import prelocalized as _pl
    if _pl.has(text):   # pre-localized spans (drift_i18n) are never translated / rewritten again
        return await _pl.render_around(text, lambda t: render(t, lang=lang, level=level, project_names=project_names))
    lang = (lang or "en").lower()
    plain = level == NON_TECHNICAL
    if not plain:
        if lang == "en":
            return text
        try:
            from v2.language_layer import translate_from_english
            body, tail = split_action_tail(text)
            out = await translate_from_english(body, lang)
            return out + ("\n\n" + localize_tail(tail, lang) if tail else "")
        except Exception as e:  # noqa: BLE001
            _log.warning("audience.translate_failed", error=str(e)[:160])
            return text
    if _APPROVER_RE.search(text):
        # Approver instructions ("reply approve S-AB12/T2") are commands —
        # rewriting would strip the reference they must type back.
        return text
    body, tail = split_action_tail(text)
    urls = _URL_RE.findall(body)
    out = ""
    if len(body) >= 40:
        out = (await _guarded_rewrite(body, lang) or "").strip()
    if not _valid_rewrite(body, out):
        out = scrub_technical(body, project_names)
        if lang != "en":
            try:
                from v2.language_layer import translate_from_english
                out = await translate_from_english(out, lang)
            except Exception as e:  # noqa: BLE001
                _log.warning("audience.translate_failed", error=str(e)[:160])
    else:
        out = scrub_technical(out, project_names)
    out = repair_done_when(out)
    missing = [u for u in urls if u not in out]
    if missing:
        out = out.rstrip() + "\n" + "\n".join(missing)
    return out + ("\n\n" + localize_tail(tail, lang) if tail else "")


_DONE_EMPTY_RE = re.compile(r"^(?P<ind>\s*)(?P<pre>✓\s*)?_?Done when[:.]?_?\s*\.?\s*$", re.I)
_STEP_RE = re.compile(r"^\s*\d+\.\s+(?:[^\w\s]+\s*)?(?P<t>.+?)\s*(?:—\s*[^—]{1,40})?$")
_DANGLING_RE = re.compile(r",?\s+(?:the|a|an|and|or|of|to|with|in|for)\.$", re.I)


def repair_done_when(text: str) -> str:
    """PURE. A plan step never reads «Done when.» (pytest #14853 run 2: the plain-language pass removed every
    file path from «testing/typing_checks.py contains …», leaving nothing): an emptied criterion is derived from
    the step's title; a clause cut after an article («…FixtureFunctionDefinition(), the.») loses the dangling word."""
    if not text or "one when" not in text:
        return text
    lines = text.split("\n")
    for i, ln in enumerate(lines):
        m = _DONE_EMPTY_RE.match(ln)
        if m:
            title = ""
            for j in range(i - 1, max(-1, i - 4), -1):
                s = _STEP_RE.match(lines[j])
                if s:
                    title = s.group("t").strip().rstrip(".")
                    break
            crit = (f"«{title}» is in place and its checks pass." if title else "the step's change is in place and checked.")
            lines[i] = f"{m.group('ind')}{m.group('pre') or ''}Done when: {crit}"
        elif re.match(r"^\s*(?:✓\s*)?_?Done when", ln, re.I):
            lines[i] = _DANGLING_RE.sub(".", ln.rstrip())
    return "\n".join(lines)
