"""clarification/confidence.py — heuristic confidence scorer.

NO LLM. Score is derived from cheap signals on the user's text:
  - length (very short → less context → lower)
  - imperative verbs (add/fix/remove/refactor) → more direction
  - explicit references (URLs, file paths, code blocks) → concrete
  - vague intensifiers (better/improve/optimize without specifics) → fuzzy
  - questions (user asking us, not requesting work) → low intent confidence
  - product/page mentions → concrete target

Output is a float in [0, 1]:
    >= 0.70 → confident, proceed to spec gen
    0.40–0.69 → ambiguous, ask 1-2 questions
    < 0.40 → very ambiguous, ask 2-3 questions

Heuristics may produce false confidence on poetic-but-vague text, so the
gate caller can override the threshold per-tenant via feature flags.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# ── Signal patterns ─────────────────────────────────────────────────────

# Concrete-action verbs in EN + AR (the agent serves Arabic-speaking
# customers prominently; see project memories).
_IMPERATIVE_PATTERNS = [
    r"\b(add|create|build|implement|wire|hook(?:up)?|integrate)\b",
    r"\b(fix|repair|resolve|patch|debug)\b",
    r"\b(remove|delete|deprecate|drop|kill)\b",
    r"\b(refactor|rename|move|extract|inline|split|merge)\b",
    r"\b(rebuild|redesign|rewrite|migrate|upgrade)\b",
    # Arabic counterparts (frequent in customer messages)
    r"اضف|أضف|أضيف|أنشئ|أنشأ|اعمل|اعمل\s+لي",
    r"اصلح|أصلح|عطل|رتب",
    r"احذف|إحذف",
    r"اعد\s+بناء|إعادة\s+بناء|اعد\s+تصميم",
]

# Concrete reference signals — boost confidence
_CONCRETE_PATTERNS = [
    r"https?://\S+",                               # URL
    r"`[^`\n]{2,}`",                               # inline code
    r"```",                                        # code block
    r"\b[A-Za-z_][\w]*\.(ts|tsx|js|jsx|py|cs|java|go|rb|php|html|css|scss)\b",
    r"\b[A-Z][a-zA-Z]+(?:Component|Service|Controller|Page|Form|Model|Helper|Util)\b",
    r"\b[a-z]+[-_][a-z]+\b.*\b(component|module|service)\b",
    # Route-like paths: /login, /signup, /course/123, /api/...
    r"(?<!\w)/[a-z][\w/-]{1,}(?!\w)",
]

# Fuzzy intensifiers without specifics — drop confidence
_VAGUE_PATTERNS = [
    r"\b(better|nicer|cleaner|smoother|faster|safer)\b",
    r"\b(improve|enhance|optimi[sz]e|polish|tidy)\b",
    r"\b(it\s+(?:looks|feels|seems))\b",
    r"\b(make\s+it\s+(?:better|nicer|cleaner|good|great))\b",
    # Arabic vague
    r"احسن|أحسن|أفضل|اجمل|أجمل|اسرع|أسرع",
]

# Question marks — user is asking us, not requesting
_QUESTION_PATTERNS = [
    r"\?\s*$",
    r"^\s*(how|what|why|when|where|which|can\s+you|could\s+you)\b",
    r"^(كيف|ماذا|ما\s+هو|لماذا|متى|أين|هل)\b",
]

# UI / page nouns — boosts confidence (mention of WHAT)
_UI_NOUN_PATTERNS = [
    r"\b(page|screen|view|tab|modal|dialog|button|form|input|menu|nav|sidebar)\b",
    r"\b(login|signup|signin|signout|checkout|cart|profile|settings|dashboard)\b",
    r"\b(course|lesson|chapter|exam|quiz|assignment|grade|student|teacher)\b",
    r"\b(صفحة|قسم|قائمة|نموذج|زر|واجهة)\b",
    r"\b(درس|دورة|اختبار|طالب|مدرس|بوابة|تعلم)\b",
]


# ── Scorer ──────────────────────────────────────────────────────────────

@dataclass
class ConfidenceResult:
    score: float                  # 0..1
    missing: list[str]            # human-readable signals that are missing
    signals: dict[str, int]       # raw signal counts (for debugging / telemetry)


def score_confidence(text: str) -> ConfidenceResult:
    """Score how confidently we can build a useful spec from this text.

    Pure function. No I/O. Safe to call thousands of times per request.
    """
    if not text:
        return ConfidenceResult(score=0.0, missing=["empty_text"], signals={})

    t = text.strip()
    n_words = len(t.split())
    n_chars = len(t)

    counts = {
        "imperatives": _count(t, _IMPERATIVE_PATTERNS),
        "concrete":    _count(t, _CONCRETE_PATTERNS),
        "vague":       _count(t, _VAGUE_PATTERNS),
        "questions":   _count(t, _QUESTION_PATTERNS),
        "ui_nouns":    _count(t, _UI_NOUN_PATTERNS),
        "n_words":     n_words,
        "n_chars":     n_chars,
    }

    # ── Score ───────────────────────────────────────────────────────────
    # Start from a neutral baseline that scales with length: very short
    # messages start at 0.3 (low confidence); 50+ words start at 0.5.
    if n_words <= 3:
        score = 0.10
    elif n_words <= 8:
        score = 0.30
    elif n_words <= 25:
        score = 0.45
    else:
        score = 0.55

    # Concrete signals: each adds confidence
    score += min(0.25, 0.10 * counts["concrete"])
    score += min(0.20, 0.07 * counts["imperatives"])
    score += min(0.15, 0.05 * counts["ui_nouns"])

    # Vague signals: each removes
    score -= min(0.30, 0.10 * counts["vague"])

    # Questions about the world reduce intent-confidence (user is unsure)
    score -= min(0.25, 0.12 * counts["questions"])

    # Clamp
    score = max(0.0, min(1.0, score))

    # Build "missing" list — human-readable for the question generator
    missing: list[str] = []
    if counts["imperatives"] == 0 and counts["questions"] == 0:
        missing.append("clear_action")
    if counts["concrete"] == 0:
        missing.append("specific_target")  # which file/page/component
    if counts["ui_nouns"] == 0 and "front" not in t.lower() and "back" not in t.lower():
        missing.append("scope_area")
    if counts["vague"] > 0 and counts["concrete"] == 0:
        missing.append("acceptance_criteria")
    if n_words < 8:
        missing.append("context")

    return ConfidenceResult(score=round(score, 3), missing=missing, signals=counts)


# ── Internal helpers ────────────────────────────────────────────────────

def _count(text: str, patterns: list[str]) -> int:
    """Total non-overlapping matches across all given regex patterns."""
    n = 0
    for p in patterns:
        try:
            n += len(re.findall(p, text, flags=re.IGNORECASE | re.UNICODE))
        except re.error:
            continue
    return n
