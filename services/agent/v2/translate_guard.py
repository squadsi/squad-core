"""v2/translate_guard.py — never ship an LLM's meta text to a customer.

Prod 2026-10-21 (~04:28 UTC, Slack, tenant_aa43b315…): the Arabic plan card
went out starting with the translator model's own narration:

    ترجمة البيانات السابقة إلى العربية، مع الحفاظ على العناصر المحمية كما هي:
    I'll translate the message while keeping placeholders byte-identical.
    Wait—I need to be careful: the instructions say output only the translation.
    Here's the translation.
    <real Arabic plan>

Path: shared.wa_send → customer_outbound.prepare → audience.render (technical
reader, push-localize) → language_layer.translate_from_english, stage
"metadata" = bedrock/global.anthropic.claude-haiku-5-5. The free-text output
was trusted after an English-only phrase blacklist; the prompt's "keep
__PROTECTED_*__ placeholders byte-identical" rule is what it narrated.

This module is the shared guard for every LLM-rewritten customer text
(translation, plain-language audience rewrite, clarify-question translation):

  * mask/unmask — code/URLs/identifiers become opaque ⟦N⟧ tokens, swapped
    back deterministically; the prompt never asks the model to "keep
    placeholders byte-identical".
  * envelope — the model answers inside <out>…</out>; only that is used.
  * leak_reason — meta/reasoning markers (English + Arabic) and a language-
    mismatch check (an English sentence in an ar answer that is not in the
    source) reject the output.
  * salvage — drop leading/trailing meta paragraphs when the rest is clean.
  * fallback_text — deterministic: the original text, with exact i18n template
    lines swapped for their localized version.

(default on; off = legacy behaviour).
Never raises.
"""
from __future__ import annotations

import os
import re
from typing import Callable, Optional

from observability.log_privacy import text_meta
from observability.logging import get_logger

_log = get_logger("squadcode.translate_guard")

def enabled() -> bool:
    return True


def retry_task_type() -> str:
    """Stage used for the single strict retry — a DIFFERENT model chain than
    the first attempt (metadata = Haiku in prod; analysis = Sonnet)."""
    return (os.getenv("SQ_TRANSLATE_RETRY_TASK", "analysis") or "analysis").strip()


# ── deterministic mask / unmask ──────────────────────────────────────────
_LEGACY_KEY_RE = re.compile(r"__PROTECTED_(\d+)__")
_TOKEN_RE = re.compile(r"⟦\s*(\d+)\s*⟧")


def to_tokens(protected: str) -> str:
    """language_layer __PROTECTED_N__ keys → opaque ⟦N⟧ tokens."""
    return _LEGACY_KEY_RE.sub(lambda m: f"⟦{m.group(1)}⟧", protected or "")


def from_tokens(text: str) -> str:
    """⟦N⟧ (any inner spacing) → __PROTECTED_N__ for _restore_code."""
    return _TOKEN_RE.sub(lambda m: f"__PROTECTED_{m.group(1)}__", text or "")


def has_residual_tokens(text: str) -> bool:
    return bool(_TOKEN_RE.search(text or "") or _LEGACY_KEY_RE.search(text or ""))


# ── output envelope ──────────────────────────────────────────────────────
_OUT_BLOCK_RE = re.compile(r"<out>\s*(.*?)\s*</out>", re.S | re.I)
_OUT_TAG_RE = re.compile(r"</?\s*out\s*>", re.I)

ENVELOPE_RULE = (
    "Write your answer between <out> and </out>. Everything inside the tags is sent to the "
    "customer as-is, so put nothing there except the message itself; anything outside the "
    "tags is discarded."
)


def extract(raw: str) -> str:
    """Only the text inside the LAST complete <out>…</out> block (narration
    precedes the answer). An unterminated <out> (token cut) → text after it.
    No tags → the whole reply (still leak-checked by the caller)."""
    raw = raw or ""
    blocks = _OUT_BLOCK_RE.findall(raw)
    if blocks:
        return blocks[-1].strip()
    i = raw.lower().rfind("<out>")
    if i >= 0:
        return _OUT_TAG_RE.sub("", raw[i + 5:]).strip()
    return _OUT_TAG_RE.sub("", raw).strip()


# ── leak detection ───────────────────────────────────────────────────────
_I = re.IGNORECASE
_META_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("en_i_will", re.compile(
        r"\bI(?:'|’)?(?:ll| will| am going to|'m going to|’m going to| need to| should| must| have to|"
        r"'m| am)\s+(?:now\s+|just\s+|first\s+)?(?:translat\w*|rewrit\w*|preserv\w*|be careful|"
        r"output\w*)\b", _I)),
    ("en_here_is", re.compile(
        r"\bhere(?:'|’)?s?(?: is| are)?\s+(?:the|my|your)\s+(?:\w+\s+){0,2}"
        r"(?:translation|translated|rewrite|rewritten|output|result|version)\b", _I)),
    ("en_instructions", re.compile(
        r"\b(?:the|my|these|your)\s+(?:instructions?|rules?|system prompt|prompt|guidelines)\s+"
        r"(?:say|says|said|state|states|ask|asks|tell|tells|require|requires|want|wants|mention)\b", _I)),
    ("en_byte_identical", re.compile(r"\bbyte[-\s]?identical\b", _I)),
    ("en_keep_placeholders", re.compile(
        r"\b(?:keep|keeping|preserv\w*|leave|leaving|maintain\w*|retain\w*)\b[^.\n]{0,40}"
        r"\b(?:placeholders?|protected (?:elements|tokens|items|markers)|markers?|tokens?)\b", _I)),
    ("en_placeholders_intact", re.compile(
        r"\b(?:placeholders?|markers?)\b[^.\n]{0,40}\b(?:intact|unchanged|as[- ]is|identical|untouched)\b", _I)),
    ("en_wait", re.compile(r"(?:^|[\n.!?]\s*)wait\s*(?:[—–,:!.]|-|\s+I\b|\s+let\b)", _I)),
    ("en_let_me", re.compile(
        r"\blet me\s+(?:now\s+)?(?:translat\w*|re-?read|re-?check|check|think|rewrit\w*|be careful|"
        r"reconsider|make sure|try)\b", _I)),
    ("en_output_only", re.compile(r"\b(?:output|return|respond with)\s+only\s+the\b", _I)),
    ("en_header", re.compile(
        r"(?m)^\s*(?:translation|translated (?:text|message)|rewritten message|rewrite|output|result)\s*:\s*$",
        _I)),
    ("en_lang_meta", re.compile(r"\b(?:target|source) language\b", _I)),
    ("ar_header", re.compile(
        r"(?m)^\s*(?:إليك\s+|هذه\s+)?ترجمة\s+\S+(?:\s+\S+)?\s+إلى\s+(?:اللغة\s+)?العربية[^\n]{0,80}:\s*$")),
    ("ar_prev_data", re.compile(r"ترجمة\s+(?:البيانات|النص|الرسالة|المحتوى)\s+السابق")),
    ("ar_protected", re.compile(r"(?:العناصر|الرموز|العلامات)\s+(?:المحمية|النائبة)")),
    ("ar_here_is", re.compile(
        r"(?:إليك|إليكم|فيما\s+يلي|هذه\s+هي|ها\s+هي)\s+(?:الترجمة|النص\s+المترجم|الرسالة\s+المترجمة|"
        r"الصياغة|إعادة\s+الصياغة)")),
    ("ar_label", re.compile(r"(?m)^\s*(?:الترجمة|النص\s+المترجم)\s*:")),
    ("ar_i_will", re.compile(r"سأقوم\s+ب(?:ترجمة|إعادة\s+صياغة)|سأترجم|سأعيد\s+صياغة")),
    ("ar_instructions", re.compile(r"(?:التعليمات|القواعد)\s+(?:تقول|تنص|تطلب)")),
    ("envelope_tag", re.compile(r"</?\s*out\s*>", _I)),
    ("prompt_echo", re.compile(
        r"inside the tags|stand for code or links|hard rules|begin the translation now|"
        r"do not transliterate|non-technical business customer|output only the rewritten", _I)),
)

_SCRIPT = {
    "ar": r"\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF",
    "zh": r"\u4E00-\u9FFF",
    "ja": r"\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF",
    "ko": r"\uAC00-\uD7AF",
    "he": r"\u0590-\u05FF",
    "ru": r"\u0400-\u04FF",
}
_SCRIPT["fa"] = _SCRIPT["ur"] = _SCRIPT["ar"]
_URLISH_RE = re.compile(r"https?://\S+|`[^`\n]*`")
_EN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'’]+")


def _strip_tokens(s: str) -> str:
    return _TOKEN_RE.sub(" ", _LEGACY_KEY_RE.sub(" ", s or ""))


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", _strip_tokens(s)).strip().lower()


def _english_line_outside_source(out: str, target_lang: str, source: str) -> Optional[str]:
    rng = _SCRIPT.get((target_lang or "").lower())
    if not rng:
        return None  # Latin-script targets: the meta patterns carry the check
    script = re.compile(f"[{rng}]")
    src = _norm(source)
    for line in (out or "").split("\n"):
        s = _URLISH_RE.sub(" ", _strip_tokens(line))
        if script.search(s):
            continue
        if len(_EN_WORD_RE.findall(s)) < 3:
            continue
        n = _norm(s).strip(" .:*_-•")
        if n and src and n in src:
            continue  # the source line itself, left untranslated — not narration
        return line.strip()[:80]
    return None


def leak_reason(out: str, target_lang: str = "", source: str = "") -> Optional[str]:
    """Why out must not be sent to a customer, or None when it is clean.

    source is the text that was given to the model (tokens are fine): a meta
    pattern that also matches the source is real content, not narration."""
    if not out or not out.strip():
        return "empty"
    body = _strip_tokens(out)
    src = _strip_tokens(source)
    for name, rx in _META_PATTERNS:
        if rx.search(body) and not rx.search(src):
            return f"meta:{name}"
    try:
        from v2.language_layer import _is_translation_meta_leak  # noqa: PLC0415
        if _is_translation_meta_leak(body) and not _is_translation_meta_leak(src):
            return "meta:rule_citation"
    except Exception as e:  # noqa: BLE001
        _log.debug("translate_guard.meta_import_failed", error=str(e)[:80])
    if _english_line_outside_source(out, target_lang, source):
        return "lang_mismatch"
    return None


def is_leak(out: str, target_lang: str = "", source: str = "") -> bool:
    return leak_reason(out, target_lang, source) is not None


def salvage(out: str, target_lang: str = "", source: str = "") -> Optional[str]:
    """Drop leading/trailing paragraphs that are PURE meta — a single short
    line that trips the detector — or letter-less (a lone "."); return the
    rest when it is clean AND plausibly the whole answer (≥ 40% of the source
    length). A multi-line paragraph mixing meta with content is never cut
    (content would be lost) → None, and the caller retries / falls back."""
    paras = re.split(r"\n\s*\n", out or "")

    def _bad(p: str) -> bool:
        p = p.strip()
        if not any(ch.isalpha() for ch in p):
            return True
        if "\n" in p or len(p) > 300 or not is_leak(p, target_lang, source):
            return False
        # an English meta sentence glued to target-language content: not pure meta
        rng = _SCRIPT.get((target_lang or "").lower())
        if rng and re.search(f"[{rng}]", p):
            return any(rx.search(p) for name, rx in _META_PATTERNS if name.startswith("ar_"))
        return True

    while paras and _bad(paras[0]):
        paras.pop(0)
    while paras and _bad(paras[-1]):
        paras.pop()
    rest = "\n\n".join(paras).strip()
    if not rest or rest == (out or "").strip():
        return None
    if leak_reason(rest, target_lang, source):
        return None
    if source and len(rest) < 0.4 * len(_strip_tokens(source).strip()):
        return None
    return rest


# ── deterministic fallback ───────────────────────────────────────────────
_I18N_CACHE: dict[str, dict[str, str]] = {}


def _i18n_map(lang: str) -> dict[str, str]:
    if lang in _I18N_CACHE:
        return _I18N_CACHE[lang]
    m: dict[str, str] = {}
    try:
        from i18n.strings import STRINGS  # noqa: PLC0415
        for entry in STRINGS.values():
            if not isinstance(entry, dict):
                continue
            en, loc = entry.get("en"), entry.get(lang)
            if isinstance(en, str) and isinstance(loc, str) and "{" not in en and en.strip():
                m.setdefault(en.strip(), loc)
    except Exception as e:  # noqa: BLE001
        _log.debug("translate_guard.i18n_failed", error=str(e)[:80])
    _I18N_CACHE[lang] = m
    return m


def fallback_text(original: str, lang: str) -> str:
    """Original text, with every line that is EXACTLY an i18n template string
    swapped for its lang version. Never contains model output."""
    if not original or not lang or lang == "en":
        return original
    m = _i18n_map(lang)
    if not m:
        return original
    out = []
    for ln in original.split("\n"):
        key = ln.strip()
        if key in m:
            ln = ln[: len(ln) - len(ln.lstrip())] + m[key]
        out.append(ln)
    return "\n".join(out)


# ── guarded completion loop ──────────────────────────────────────────────
def guarded_complete(call: Callable[[str, str], str], attempts: list[tuple[str, str]], *,
                     target_lang: str, source: str, label: str) -> Optional[str]:
    """Run call(system, task_type) for each (system, task_type) attempt until
    one yields a clean answer (a leaked answer whose meta paragraphs can be
    cut off cleanly counts). Returns the clean text, or None (caller falls
    back deterministically). Never raises."""
    for i, (system, task_type) in enumerate(attempts, 1):
        try:
            raw = call(system, task_type) or ""
        except Exception as e:  # noqa: BLE001
            _log.warning("translate_guard.call_failed", label=label, attempt=i,
                         task_type=task_type, error=str(e)[:160])
            continue
        out = extract(raw)
        reason = leak_reason(out, target_lang, source)
        if not reason:
            return out
        fixed = salvage(out, target_lang, source)
        if fixed:
            _log.warning("translate_guard.salvaged", label=label, attempt=i,
                         task_type=task_type, reason=reason)
            return fixed
        _log.warning("translate_guard.leak", label=label, attempt=i, task_type=task_type,
                     reason=reason, lang=target_lang, **text_meta(raw, "draft"))
    return None


def strict_suffix(lang_name: str) -> str:
    return (
        "\n\nIMPORTANT: a previous answer to this request included commentary about the task. "
        f"Reply with exactly one <out>…</out> block containing only the {lang_name} message. "
        "Do not describe the task, do not think aloud, do not mention markers or rules."
    )
