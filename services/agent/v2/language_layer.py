"""
v2/language_layer.py — Language detection and translation layer.

Squad works internally in English. This layer:
1. Detects the user's language from their message
2. Translates non-English messages to English for processing
3. Translates English responses back to the user's language
4. Preserves code blocks, file paths, and technical terms untouched

Uses quick_llm() with task_type="metadata" — routes through MODEL_PLAN (GLM/Bedrock).
"""

import asyncio
import re

# ── Language detection (no LLM needed) ──────────────────────────────────

# Common words per language — enough to detect with 3+ word matches
_LANG_MARKERS = {
    "ar": {"في", "من", "على", "إلى", "هذا", "هذه", "ال", "مش", "كل", "اللي",
           "يا", "مو", "بس", "كان", "عن", "هل", "لا", "نعم", "شو", "ليش",
           "كيف", "وين", "هاي", "بدي", "عم", "مشكلة", "صفحة", "يتم", "لما",
           "الان", "عند", "بعد", "قبل", "ارسال", "تسجيل", "دخول"},
    "tr": {"bir", "ve", "bu", "için", "ile", "olan", "var", "değil", "çok",
           "gibi", "daha", "ama", "nasıl", "neden", "sorun", "sayfa", "giriş",
           "çalışmıyor", "hata", "yavaş", "lütfen", "evet", "hayır"},
    "es": {"el", "la", "los", "las", "un", "una", "del", "que", "por", "con",
           "para", "como", "pero", "más", "este", "esta", "problema", "página",
           "error", "lento", "funciona", "enviar"},
    "fr": {"le", "la", "les", "un", "une", "des", "que", "pour", "avec", "dans",
           "pas", "sur", "est", "sont", "mais", "plus", "cette", "problème",
           "page", "erreur", "lent", "envoyer"},
    "de": {"der", "die", "das", "ein", "eine", "und", "ist", "mit", "für",
           "auf", "nicht", "von", "aber", "wie", "warum", "fehler", "seite",
           "langsam", "senden"},
}

# Characters that strongly indicate a script
_SCRIPT_RANGES = {
    "ar": re.compile(r'[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]'),
    "zh": re.compile(r'[\u4E00-\u9FFF]'),
    "ja": re.compile(r'[\u3040-\u309F\u30A0-\u30FF]'),
    "ko": re.compile(r'[\uAC00-\uD7AF]'),
}


def detect_language(text: str) -> str:
    """
    Detect language from text. Returns ISO 639-1 code.
    Fast, no LLM call. Uses script detection + word matching.
    """
    # Strip code blocks before detection
    clean = re.sub(r'```[\s\S]*?```', '', text)
    clean = re.sub(r'`[^`]+`', '', clean)

    # Script-based detection (instant, high confidence)
    for lang, pattern in _SCRIPT_RANGES.items():
        matches = pattern.findall(clean)
        if len(matches) >= 3:
            return lang

    # Word-based detection
    words = set(re.findall(r'\b\w+\b', clean.lower()))
    best_lang = "en"
    best_score = 0

    for lang, markers in _LANG_MARKERS.items():
        score = len(words & markers)
        if score > best_score:
            best_score = score
            best_lang = lang

    # Need at least 2 marker words to override English default
    if best_score >= 2:
        return best_lang

    return "en"



_LANG_TAG_RE = re.compile(r"^\[lang:([a-zA-Z-]+)\]")


def resolve_message_lang(text: str, detected_lang: str, context_summary: str) -> str:
    """The language to attribute to this message. Normally `detected_lang`, but
    a NEUTRAL token — a bare "✅" / "1" / 👍 approval with NO alphabetic word —
    carries no language signal: `detect_language` returns "en", which would
    STRIP a live `[lang:xx]` tag mid-conversation and flip the rest of the run
    to English (the "replied in English to my Arabic task" report). For such
    signal-less messages, keep the prior tagged language.

    Safe against the 2026-05-16 stickiness bug: that was triggered by real
    English SENTENCES (which have alphabetic words) pinning the language;
    this carve-out fires ONLY when the message has zero alphabetic characters,
    so a genuine English reply is never kept as Arabic. Pure; never raises.
    lang-keep-tag-on-neutral 0` disables (falls back to detected_lang)."""
    if detected_lang != "en":
        return detected_lang
    m = _LANG_TAG_RE.match(context_summary or "")
    if m and not any(ch.isalpha() for ch in (text or "")):
        return m.group(1)
    return detected_lang


# ── Code block preservation ─────────────────────────────────────────────

_CODE_BLOCK_RE = re.compile(r'```[\s\S]*?```')
_INLINE_CODE_RE = re.compile(r'`[^`]+`')
# A shell command line outside backticks (2026-11-18: "git log" → "git سجل", "| tail" → "| ذيل"):
# a known command word followed, on the same line, by a shell metacharacter → never translated.
_SHELL_RE = re.compile(r'(?<![\w-])(?:git|cd|python3?|pip3?|npm|npx|pnpm|yarn|dotnet|bash|tail|grep|sed|awk|curl)'
                       r'\s+[^\n]*?(?:;|\|\s|&&|>\s*/dev/null|<<)[^\n]*')
# API endpoints, URLs, file paths
_ENDPOINT_RE = re.compile(r'(?:GET|POST|PUT|DELETE|PATCH)\s+/[\w/{}.-]+|/(?:v\d+|api)/[\w/{}.-]+')
_URL_RE = re.compile(r'https?://\S+')
_FILE_PATH_RE = re.compile(r'(?:^|\s)([A-Za-z][\w./\\-]+\.\w{1,5})(?:\s|$|:|\()', re.MULTILINE)
# Technical identifiers: PascalCase, snake_case, UPPER_CASE, dotted.names
_TECHNICAL_RE = re.compile(
    r'\b(?:'
    r'[A-Z][a-zA-Z]+(?:Service|Controller|Helper|Manager|Factory|Handler|Middleware|Config|Settings|Component|Module|Repository|Context|Entity|Provider|Resolver)'
    r'|MAS_\w+'                   # MAS_ prefixed DB entities
    r'|[a-z]+(?:_[a-z]+){1,}'    # snake_case (2+ parts)
    r'|[A-Z]{2,}(?:_[A-Z]+)*'    # UPPER_CASE constants
    r'|[a-z]+[A-Z]\w+'           # camelCase
    r'|\w+\(\)'                  # function calls like ratecourse()
    r'|\w+\.\w+\.\w+'            # dotted paths like project.repos.name
    r')\b'
)
# Markdown headers with technical content (## 1. Create Database Model)
_HEADER_RE = re.compile(r'^#{1,6}\s+.+$', re.MULTILINE)
# Numbered/bulleted list markers (preserve structure)
_LIST_MARKER_RE = re.compile(r'^(\s*[-*•]\s+|\s*\d+\.\s+)', re.MULTILINE)


from contextvars import ContextVar as _ContextVar  # noqa: E402

_DNT_NAMES: _ContextVar = _ContextVar("sq_dnt_names", default=())
_REPO_REF_RE = re.compile(r"(?<![\w/.#-])[A-Za-z][\w.-]*#\d+\b")


def bind_dnt_names(names) -> object:
    """Names the translator must never translate for the current task (the tenant's project /
    service names). Returns the reset token."""
    keep = tuple(sorted({str(n).strip() for n in (names or ())
                         if str(n or "").strip() and re.search(r"[A-Za-z]", str(n)) and len(str(n).strip()) >= 3},
                        key=len, reverse=True))
    return _DNT_NAMES.set(keep)


def reset_dnt_names(token) -> None:
    try:
        _DNT_NAMES.reset(token)
    except (ValueError, LookupError, RuntimeError) as e:
        _glog().debug("lang.dnt_reset_failed", error=type(e).__name__)


def dnt_names() -> tuple:
    return _DNT_NAMES.get()


def _protect_code(text: str) -> tuple[str, dict]:
    """Replace code blocks, endpoints, and technical terms with placeholders.

    Order matters: OUTER constructs (URLs that contain paths, code
    blocks that contain identifiers) MUST be protected BEFORE the
    inner patterns that would match fragments inside them. Before
    2026-04-22 this ran `_ENDPOINT_RE` then `_URL_RE`, so a full URL
    like `https://v1.example-academy.test/v1/mylecturecontents` had
    its `/v1/mylecturecontents` path eaten by the endpoint regex
    first, leaving the URL regex to match the corrupted
    `https://…com__PROTECTED_0__` — and restore then failed because
    of insertion-order iteration in _restore_code (see that
    function's docstring). Fix: URLs before endpoints.
    """
    replacements = {}
    counter = [0]

    def _replace(match):
        key = f"__PROTECTED_{counter[0]}__"
        counter[0] += 1
        replacements[key] = match.group(0)
        return key

    from v2.prelocalized import SPAN_RE as _PRELOCALIZED_RE  # already in the reader's language
    text = _PRELOCALIZED_RE.sub(_replace, text)
    # Protect code blocks first (highest priority — fully self-contained)
    text = _CODE_BLOCK_RE.sub(_replace, text)
    # Protect inline code
    text = _INLINE_CODE_RE.sub(_replace, text)
    # Protect URLs BEFORE endpoints — a URL contains a path, and the
    # endpoint regex would otherwise eat the path and corrupt the URL.
    text = _URL_RE.sub(_replace, text)
    # Do-not-translate terms: branch names, Squad, pull request, PR.
    from v2 import dnt_terms as _dnt  # noqa: PLC0415
    text = _dnt.protect(text, _replace)
    # owner-dnt-names (owner 2026-11-19): the tenant's product / service names are names —
    # «Super Agent» became «سوبر وكيل» / «رائع وكيل» in an owner card.
    for _name in dnt_names():
        text = re.sub(r"(?<![\w])" + re.escape(_name) + r"(?![\w])", _replace, text)
    text = _REPO_REF_RE.sub(_replace, text)
    # Protect API endpoints (now safe — any URL-embedded path is already
    # hidden behind a URL placeholder).
    text = _ENDPOINT_RE.sub(_replace, text)
    # Protect file paths
    text = _FILE_PATH_RE.sub(lambda m: m.group(0).replace(m.group(1), _replace(m)), text)
    text = _SHELL_RE.sub(_replace, text)
    # Protect technical identifiers
    text = _TECHNICAL_RE.sub(_replace, text)

    return text, replacements


def _restore_code(text: str, replacements: dict) -> str:
    """Restore code blocks from placeholders.

    Two failure modes to defend against:

    1. Nested placeholders — a later protection pass may wrap an
       earlier placeholder inside its own replacement value (e.g.
       the URL regex matched `https://...com__PROTECTED_0__`). When
       we substitute that outer placeholder, the inner one
       materializes and also needs restoring. We loop until no more
       placeholders remain so the order of insertion doesn't matter.

    2. Translator-dropped placeholders — LLMs sometimes ignore
       `__PROTECTED_N__` when it lives on its own line because they
       treat it as garbage. We detect that and append the missed
       values at the end so nothing — especially URLs and file
       paths the user cared enough to include — is silently erased.
    """
    # Pass 1: iterative substitution until fixed point. Caps at
    # len(replacements)+1 iterations so a pathological circular
    # nesting can't spin forever.
    for _ in range(len(replacements) + 1):
        changed = False
        for key, value in replacements.items():
            if key in text:
                text = text.replace(key, value)
                changed = True
        if not changed:
            break

    # Pass 2: anything still not in text is genuinely missed.
    # For values that contain nested placeholders (e.g. a URL whose
    # path was itself protected earlier), resolve those first before
    # deciding "missed" — otherwise we'd append the raw stored form
    # `https://host__PROTECTED_0__` as a "lost" value when the real
    # fully-resolved URL is already present in text.
    def _deep_resolve(v: str) -> str:
        for _ in range(len(replacements) + 1):
            before = v
            for ikey, ival in replacements.items():
                if ikey in v:
                    v = v.replace(ikey, ival)
            if v == before:
                break
        return v

    missed: list[str] = []
    for key, value in replacements.items():
        if key in text:
            # Still present after the fixed-point loop — shouldn't
            # happen given the loop cap, but defensive.
            text = text.replace(key, value)
            continue
        resolved = _deep_resolve(value)
        if resolved not in text:
            # The fully-resolved value isn't anywhere in text — the
            # translator actually dropped it. Preserve it.
            missed.append(resolved)

    if missed:
        # Emit a visible block so downstream callers (spec generator,
        # URL router) can still see the dropped content verbatim.
        text = text.rstrip() + "\n\n" + "\n".join(missed)

    return text


# ── Translation via LLM ────────────────────────────────────────────────

async def translate_to_english(text: str, source_lang: str) -> str:
    """Translate user message to English. Preserves code blocks."""
    if source_lang == "en":
        return text
    if len(text.strip()) < 3:
        return text

    protected, replacements = _protect_code(text)

    try:
        from claude_runner import _get_litellm_model, model_out_limit, quick_llm

        _system = (
            "You translate software bug reports and feature requests to English.\n"
            "Context: this is a software development task management system.\n\n"
            "Rules:\n"
            "1. Output ONLY the translation. No explanations.\n"
            "2. Keep code/technical terms unchanged.\n"
            "3. Use precise software terminology:\n"
            "   - تقييم = rating (NOT survey, NOT evaluation, NOT assessment)\n"
            "   - مراجعة = review\n"
            "   - استبيان = survey\n"
            "   - تقرير = report\n"
            "   - لوحة التحكم = dashboard/panel\n"
            "   - واجهة = interface/UI\n"
            "   - خلل/باق = bug\n"
            "   - ميزة/خاصية = feature\n"
            "   - فلتر = filter\n"
            "   - ترتيب = sort/ranking\n"
            "4. When in doubt between synonyms, pick the one more commonly used "
            "in software (e.g., 'rating' not 'evaluation' for star-based scoring)."
        )

        _ll1_model, _ = _get_litellm_model("metadata")
        translated = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: quick_llm(
                messages=[
                    {"role": "system", "content": _system},
                    {"role": "user", "content": protected},
                ],
                task_type="metadata", max_tokens=model_out_limit(_ll1_model),
            )
        )
        translated = translated or protected
    except Exception as e:
        print(f"[lang] Translation to English failed: {e}", flush=True)
        translated = protected

    return _restore_code(translated, replacements)


# Meta-commentary the model sometimes emits INSTEAD of translating: narrating our
# numbered rules ("per rule 8" / "وفقاً للقاعدة 8"), announcing the text is
# "already in the target language", or that it will "return the text unchanged".
# That is the model talking ABOUT the task, not a translation — and it shipped to
# a customer inside a clarify question (prod 2026-08-18) because the `_leak_signals`
# list below is English-only and the leak was in Arabic. Detect it in any language
# and fall back to the untranslated original.
#
# Every arm is ANCHORED to meta-context so it can't fire on legitimate content
# (fable review 2026-08-18: bare `rule \d` / `القاعدة \d` / `دون تغيير` / bare
# `بالفعل بالل` false-fired on real messages — "Firewall rule 2", a translated
# "validation rule 3", "leaves rows unchanged", "بالفعل باللوحة"=already in the
# dashboard). Rule citations need a meta-preposition/predicate; "unchanged" needs
# the النص/"the text" anchor; "already in" needs باللغة/"language" specifically.
_META_LEAK_RE = re.compile(
    r"(?:\b(?:per|according\s+to|as\s+per|following)\s+rule\s*#?\s*\d)"
    r"|(?:\brule\s*#?\s*\d\s+(?:states|says|requires|instructs))"
    r"|(?:(?:وفقا|وفقًا|وفقاً|طبقا|طبقًا|طبقاً|بموجب|حسب|استنادا)\s+(?:لل|ال)?قاعدة\s*(?:رقم\s*)?\d)"
    r"|(?:\breturn(?:ing)?\s+(?:it|the\s+(?:text|input))\s+unchanged)"
    r"|(?:(?:إرجاع|سأعيد|يعاد|أعيد|إعادة)\s+النص[^.\n]{0,40}?(?:دون|بدون)\s+(?:أي\s+)?تغيير)"
    r"|(?:\balready\s+(?:entirely\s+)?in\s+(?:the\s+)?(?:target|source|\w+)\s+language)"
    r"|(?:النص\s+بالفعل\s+باللغة|بالفعل\s+باللغة\s+\S+\s+بالكامل)"
    r"|no\s+translatable"
    r"|(?:(?:ليس|لا)\s+(?:هناك|توجد|يوجد)[^.\n]{0,60}?(?:تحتاج|بحاجة)\s+إلى\s+ترجمة)",
    re.IGNORECASE,
)


def _is_translation_meta_leak(s: str) -> bool:
    """True when a translation OUTPUT is actually the model narrating the task
    (rule citation / 'already in the target language' / 'return the text
    unchanged') rather than the translated text. Language-agnostic backstop;
    every arm is meta-context-anchored to avoid firing on real content."""
    return bool(_META_LEAK_RE.search(s or ""))


# The outbound chokepoint (main.py) translates whenever the USER's language != en,
# but the pipeline often already emits the reply in that language. A naive
# `detect_language(text) == target` skip is a TRAP: detect_language flips to a
# script language on as few as 3 characters, so one Arabic word inside an English
# approval card (whose `intent` falls back to the customer's raw Arabic
# user_message) would ship the WHOLE card untranslated — worse than the leak it
# guards. Gate the skip on SCRIPT DOMINANCE instead, and only for script-detectable
# targets (ar/zh/ja/ko); marker-word detection (fr/es/tr/de) is too weak to gate a
# skip, so those always fall through to the LLM (fable review 2026-08-18).
_PLACEHOLDER_RE = re.compile(r"__PROTECTED_\d+__")
_LATIN_LETTER_RE = re.compile(r"[A-Za-z]")
_EN_PROSE_WORD_RE = re.compile(r"(?<![A-Za-z_])[a-z][a-z']+(?![A-Za-z_])")


def _mixed_lines_on() -> bool:
    """translate-mixed-lines (flag store / env, default on). Owner 2026-11-24 (spec_6c22aa7fa587461c): the
    plan card's todo titles were already Arabic, so the whole card counted as «already Arabic» and its English
    scaffold went out as is — «I'll do 10 things:», «🎯 Will change:», «Heads up: this one's higher-risk.»,
    «Reply ✅ to go…». on: those English lines are translated, the Arabic ones kept. Never raises."""
    return True


def english_lines(text: str, target_lang: str) -> list:
    """PURE. Indexes of the lines of text written in English prose (Latin letters dominate the line and it carries
    2+ lower-case English words) — code, links and placeholders excluded. At most 20."""
    pat = _SCRIPT_RANGES.get(target_lang)
    out = []
    for i, ln in enumerate((text or "").split("\n")):
        body = _PLACEHOLDER_RE.sub("", _protect_code(ln)[0])
        body = re.sub(r":[a-z0-9_+-]+:", " ", body)          # Slack emoji codes are not words
        lat = len(_LATIN_LETTER_RE.findall(body))
        tgt = len(pat.findall(body)) if pat else 0
        if lat > tgt and len(_EN_PROSE_WORD_RE.findall(body)) >= 2:
            out.append(i)
    return out[:20]


async def _translate_english_lines(text: str, target_lang: str) -> str:
    """Translate only the English lines of a message that is otherwise in the reader's language. Never raises."""
    try:
        idx = english_lines(text, target_lang)
        if not idx:
            return text
        lines = text.split("\n")
        got = await _translate_from_english_raw("\n".join(lines[i] for i in idx), target_lang)
        new = (got or "").split("\n")
        if len(new) != len(idx):
            new = [await _translate_from_english_raw(lines[i], target_lang) for i in idx]
        for i, s in zip(idx, new):
            if isinstance(s, str) and s.strip():
                lines[i] = s
        _glog().info("lang.mixed_lines_translated", lang=target_lang, n=len(idx))
        return "\n".join(lines)
    except Exception as e:  # noqa: BLE001
        _glog().warning("lang.mixed_lines_failed", error=type(e).__name__)
        return text


def _already_in_target(protected: str, target_lang: str) -> bool:
    """True only when the target-language script strictly dominates the Latin
    text in `protected` (placeholders excluded) — the safe skip condition."""
    pat = _SCRIPT_RANGES.get(target_lang)
    if not pat:
        return False
    body = _PLACEHOLDER_RE.sub("", protected)
    hits = len(pat.findall(body))
    return hits >= 3 and hits > len(_LATIN_LETTER_RE.findall(body))


_GUARD_LANG_NAMES = {
    "ar": "Arabic", "tr": "Turkish", "es": "Spanish", "fr": "French",
    "de": "German", "fa": "Persian", "pt": "Portuguese", "zh": "Chinese",
    "ja": "Japanese", "ko": "Korean",
}


def _glog():
    from observability.logging import get_logger  # noqa: PLC0415
    return get_logger("squadcode.language_layer")


def _guarded_system_prompt(lang_name: str) -> str:
    """Translator prompt for the translate-leak-guard path. Answer goes in
    an <out> envelope; code/URLs arrive as opaque ⟦N⟧ tokens (masked and
    unmasked deterministically) so the prompt never has to demand that
    placeholders stay "byte-identical" — the instruction Haiku narrated to a
    customer on 2026-10-21."""
    from v2 import translate_guard as _tg  # noqa: PLC0415
    return (
        f"You translate chat messages that a software assistant sends to a customer, "
        f"from English into {lang_name}.\n"
        f"{_tg.ENVELOPE_RULE}\n\n"
        "Guidelines:\n"
        "- Keep technical words in English, inline in the sentence: code identifiers, file paths, "
        "programming terms (API, endpoint, migration, schema, cache, ...), HTTP verbs and status codes, "
        "tool names (Git, GitHub, Docker, ...) and button/status labels (Approve, Cancel, Retry, ✅, ❌).\n"
        "- Symbols such as ⟦0⟧ or ⟦1⟧ stand for code or links; put each one where it belongs in the "
        "translated sentence.\n"
        "- Keep markdown (headings, **bold**, lists, links), line breaks and emoji.\n"
        "- The product names Squad and squad-core are names: keep them exactly as written.\n"
        "- Keep the source's voice: never add «we / our / us» (Arabic «نحن / عنا / فريقنا») on behalf of Squad — "
        "where the source names Squad or is impersonal, the translation does too. No first-person-plural verb "
        "either (Arabic never «نمشي / نعدّل / نلغي / منضيف / نضيف / سنضيف»): a reply option or a step becomes a "
        "verbal noun or an imperative («✅ للمتابعة، 📝 للتعديل، ❌ للإلغاء»).\n"
        f"- A line that is already in {lang_name} is copied as-is.\n"
        "- Translate literally and precisely.\n\n"
        "Example (Arabic):\n"
        "Reading ⟦0⟧ to find the ⟦1⟧\n"
        "<out>قراءة ⟦0⟧ للعثور على ⟦1⟧</out>"
    )


async def _guarded_translate(text: str, target_lang: str, protected: str, replacements: dict) -> str:
    """translate-leak-guard path: envelope → leak check → (salvage) → one
    strict retry on a different model chain → deterministic fallback
    (original text + exact i18n template lines). Never returns model meta."""
    from v2 import translate_guard as _tg  # noqa: PLC0415
    from v2 import translate_polish as _tp  # noqa: PLC0415
    lang_name = _tp.lang_label(target_lang, _GUARD_LANG_NAMES.get(target_lang, target_lang))
    masked = _tg.to_tokens(protected)
    system = _guarded_system_prompt(lang_name)

    def _call(sys_prompt: str, task_type: str) -> str:
        from claude_runner import _get_litellm_model, model_out_limit, quick_llm  # noqa: PLC0415
        model, _ = _get_litellm_model(task_type)
        return quick_llm(
            messages=[{"role": "system", "content": sys_prompt},
                      {"role": "user", "content": masked}],
            task_type=task_type, max_tokens=model_out_limit(model))

    attempts = [(system, "metadata"),
                (system + _tg.strict_suffix(lang_name), _tg.retry_task_type())]
    try:
        clean = await asyncio.get_running_loop().run_in_executor(
            None, lambda: _tg.guarded_complete(
                _call, attempts, target_lang=target_lang, source=masked,
                label="translate_from_english"))
    except Exception as e:  # noqa: BLE001
        _glog().warning("lang.guarded_translation_failed", error=str(e)[:160])
        clean = None
    if clean:
        restored = _restore_code(_tg.from_tokens(clean), replacements)
        if not _tg.has_residual_tokens(restored):
            return restored
        _glog().warning("lang.translation_residual_tokens", lang=target_lang)
    _glog().warning("lang.translation_guard_fallback", lang=target_lang)
    return _tg.fallback_text(text, target_lang)


async def translate_from_english(text: str, target_lang: str) -> str:
    """Translate response from English to target language. Preserves code blocks; Arabic in the
    reader's stored dialect; leftover English words patched (v2/translate_polish.py)."""
    out = await _translate_from_english_raw(text, target_lang)
    if out is text or target_lang == "en":
        return out
    from v2 import translate_polish as _tp  # noqa: PLC0415
    shield = list(_protect_code(text)[1].values())
    if _tp.in_product_text():   # the MSA scope must reach the executor thread too
        import contextvars  # noqa: PLC0415
        _ctx = contextvars.copy_context()
        return await asyncio.get_running_loop().run_in_executor(
            None, lambda: _ctx.run(_tp.patch_leftovers, out, shield, target_lang))
    return await asyncio.get_running_loop().run_in_executor(
        None, lambda: _tp.patch_leftovers(out, shield, target_lang))


async def _translate_from_english_raw(text: str, target_lang: str) -> str:
    if target_lang == "en":
        return text
    if len(text.strip()) < 3:
        return text

    protected, replacements = _protect_code(text)
    from v2 import prelocalized as _pl
    if _pl.has(text) and not any(  # all of it already in the reader's language
            ch.isalpha() for ch in _PLACEHOLDER_RE.sub("", protected)):
        return text

    # ── Same-language short-circuit (2026-08-18, prod clarify leak) ──────
    # The outbound chokepoint (main.py) translates whenever the USER's language
    # != en, but the pipeline frequently ALREADY emits the reply in that
    # language (clarify questions, `_localize`'d banners). Asking the model to
    # translate e.g. Arabic→Arabic is nonsensical and made it narrate its own
    # instructions to the customer — it shipped
    # "هذا النص بالفعل باللغة العربية… وفقاً للقاعدة 8، يجب إرجاع النص دون تغيير"
    # in front of a real clarify question. If the target-language script already
    # DOMINATES the body, skip the LLM entirely (see `_already_in_target` — a
    # dominance gate, not a 3-char script flip, so a mostly-English card with one
    # Arabic word still translates).
    if _already_in_target(protected, target_lang):
        if _mixed_lines_on():   # the English lines of a mostly-translated card still go
            return await _translate_english_lines(text, target_lang)
        return text

    return await _guarded_translate(text, target_lang, protected, replacements)
