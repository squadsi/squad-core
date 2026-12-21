"""
disambiguator.py — Prevent AI misunderstanding before execution

The "change the price" problem:
- Non-technical user says "change the price" (meaning font size)
- AI understands "change price values"
- AI pushes price changes to production
- Disaster

This module detects ambiguous requests and generates clarifying questions
BEFORE any code analysis or execution begins.
"""

import json
import re
from dataclasses import dataclass
from enum import Enum


class AmbiguityType(str, Enum):
    """Types of ambiguity we detect."""
    NONE = "none"
    VALUE_VS_DISPLAY = "value_vs_display"      # "change price" - value or how it looks?
    SCOPE_UNCLEAR = "scope_unclear"            # Which page/component?
    ACTION_UNCLEAR = "action_unclear"          # Add, remove, or modify?
    TECHNICAL_TERM = "technical_term"          # Non-tech user using tech term incorrectly
    MULTIPLE_MEANINGS = "multiple_meanings"    # Word has multiple interpretations


@dataclass
class DisambiguationResult:
    """Result of ambiguity check."""
    is_ambiguous: bool
    ambiguity_type: AmbiguityType
    clarification_question: str
    options: list[str]              # Possible interpretations
    detected_risk: str              # What could go wrong if we guess
    confidence: float


# ═══════════════════════════════════════════════════════════════════════════════
# High-Risk Ambiguity Patterns
# ═══════════════════════════════════════════════════════════════════════════════

_VALUE_VS_DISPLAY_PATTERNS = [
    # Pattern: (trigger, clarification question, options, risk)
    (
        r"\b(change|update|modify|fix)\b.*\b(price|pricing|cost)\b",
        "When you say 'change the price', do you mean:",
        [
            "Change the ACTUAL price value (e.g., $49 → $99)",
            "Change how the price LOOKS (font size, color, position)",
        ],
        "Changing actual prices affects billing and revenue",
    ),
    (
        r"\b(change|update|modify)\b.*\b(number|amount|value)\b",
        "What exactly do you want to change:",
        [
            "The actual NUMBER/VALUE in the data",
            "How it DISPLAYS (format, size, style)",
        ],
        "Changing data values vs display formatting",
    ),
    (
        r"\b(bigger|smaller|larger)\b.*\b(price|number|amount)\b",
        "Do you want to make:",
        [
            "The FONT SIZE bigger/smaller (visual change only)",
            "The actual VALUE higher/lower (data change)",
        ],
        "Font size vs actual value change",
    ),
    (
        r"\b(fix|change)\b.*\b(text|label|title)\b",
        "What needs to change:",
        [
            "The WORDING/CONTENT of the text",
            "How the text LOOKS (style, size, color)",
        ],
        "Content vs styling change",
    ),
]

_SCOPE_UNCLEAR_PATTERNS = [
    (
        r"\b(the|this|that)\b\s+(button|link|page|section|component)",
        "Which {match} are you referring to? Can you:",
        [
            "Share a screenshot",
            "Provide the page URL",
            "Describe where it is (e.g., 'homepage hero section')",
        ],
        "Could change wrong component",
    ),
    (
        r"\b(it|this|that)\b\s+(is|doesn't|won't|isn't)\b",
        "What exactly is the issue? Please describe:",
        [
            "What page/screen you're on",
            "What you see vs what you expect",
            "Steps to reproduce",
        ],
        "Vague reference could lead to wrong fix",
    ),
]

_TECHNICAL_TERM_MISUSE = [
    (
        r"\b(api|endpoint|database|backend|frontend)\b",
        None,  # Will be filled dynamically based on user expertise
        [],
        "Non-technical user using technical term",
    ),
]


# ═══════════════════════════════════════════════════════════════════════════════
# Disambiguation Logic
# ═══════════════════════════════════════════════════════════════════════════════

def check_ambiguity(
    message: str,
    user_expertise: str = "unknown",
    context: dict = None,
) -> DisambiguationResult:
    """
    Check if message is ambiguous and needs clarification.

    Args:
        message: User's message
        user_expertise: "developer", "tech_support", "non_technical", "unknown"
        context: Additional context (current page, selected project, etc.)

    Returns:
        DisambiguationResult with clarification details
    """
    msg_lower = message.lower()

    # Check value vs display patterns (highest risk)
    for pattern, question, options, risk in _VALUE_VS_DISPLAY_PATTERNS:
        if re.search(pattern, msg_lower, re.IGNORECASE):
            # Extra check: if user mentions specific technical details, less ambiguous
            if _has_technical_specifics(message):
                continue

            return DisambiguationResult(
                is_ambiguous=True,
                ambiguity_type=AmbiguityType.VALUE_VS_DISPLAY,
                clarification_question=question,
                options=options,
                detected_risk=risk,
                confidence=0.85,
            )

    # Check scope unclear patterns - BUT skip if message has technical specifics
    # (URLs, file paths, code snippets = user is being specific, not vague)
    if not _has_technical_specifics(message):
        for pattern, question_template, options, risk in _SCOPE_UNCLEAR_PATTERNS:
            match = re.search(pattern, msg_lower, re.IGNORECASE)
            if match:
                # Fill in template with matched word
                matched_word = match.group(2) if match.lastindex >= 2 else "element"
                question = question_template.replace("{match}", matched_word)

                return DisambiguationResult(
                    is_ambiguous=True,
                    ambiguity_type=AmbiguityType.SCOPE_UNCLEAR,
                    clarification_question=question,
                    options=options,
                    detected_risk=risk,
                    confidence=0.75,
                )

    # Check for non-technical user using technical terms
    if user_expertise in ("non_technical", "tech_support", "unknown"):
        tech_terms = re.findall(r"\b(api|endpoint|backend|frontend|database|model)\b", msg_lower)
        if tech_terms and not _has_technical_specifics(message):
            return DisambiguationResult(
                is_ambiguous=True,
                ambiguity_type=AmbiguityType.TECHNICAL_TERM,
                clarification_question=f"You mentioned '{tech_terms[0]}'. Can you describe what you're seeing on screen instead of technical terms?",
                options=[
                    "Describe what you see that's wrong",
                    "Share a screenshot",
                    "Tell me what you expected to happen",
                ],
                detected_risk=f"Term '{tech_terms[0]}' might mean different things",
                confidence=0.7,
            )

    # No ambiguity detected
    return DisambiguationResult(
        is_ambiguous=False,
        ambiguity_type=AmbiguityType.NONE,
        clarification_question="",
        options=[],
        detected_risk="",
        confidence=0.9,
    )


def _has_technical_specifics(message: str) -> bool:
    """Check if message has specific technical details that reduce ambiguity."""
    specifics = [
        r"https?://\S+",         # URLs
        r"localhost:\d+",        # Local URLs
        r"/\w+/\w+",             # URL paths like /courses/course
        r"\?[\w=&]+",            # Query strings
        r"line\s+\d+",           # Line number
        r"\.[a-z]{2,4}\b",       # File extension
        r"src/|app/|lib/|pages/|components/",  # File paths
        r"function\s+\w+",       # Function name
        r"class\s+\w+",          # Class name
        r"\$\d+",                # Dollar amount with number
        r"#[0-9a-fA-F]{3,6}\b",  # Hex color
        r"\d+px|\d+rem|\d+em",   # CSS units
        r"id=\d+",               # ID parameters
        r"\w+\.\w+\(",           # Method calls like router.get(
    ]
    return any(re.search(p, message) for p in specifics)


# ═══════════════════════════════════════════════════════════════════════════════
# LLM-Enhanced Disambiguation (for complex cases)
# ═══════════════════════════════════════════════════════════════════════════════

_LLM_DISAMBIGUATE_PROMPT = """Analyze this user message for a coding assistant:

MESSAGE: "{message}"
USER TYPE: {user_type}
PROJECT CONTEXT: {context}

Is this message ambiguous? Could it be misunderstood?

Common misunderstandings:
- "change the price" could mean: actual price value OR font size/display
- "fix the button" could mean: different buttons on different pages
- "make it bigger" could mean: value increase OR visual size increase

Respond with JSON:
{{
  "is_ambiguous": true/false,
  "reason": "why it's ambiguous or not",
  "clarification_question": "question to ask if ambiguous",
  "options": ["interpretation 1", "interpretation 2"],
  "risk_if_wrong": "what could go wrong if AI guesses wrong"
}}

Only set is_ambiguous=true if there's REAL risk of misunderstanding that could cause problems."""


async def llm_disambiguate(
    message: str,
    user_expertise: str = "unknown",
    project_context: str = "",
) -> DisambiguationResult:
    """Use LLM for complex disambiguation when patterns aren't enough."""
    try:
        from workflow.smart_intake import _get_intake_llm

        llm = _get_intake_llm()
        if not llm:
            return check_ambiguity(message, user_expertise)

        prompt = _LLM_DISAMBIGUATE_PROMPT.format(
            message=message[:500],
            user_type=user_expertise,
            context=project_context[:300] if project_context else "(none)",
        )

        response = await llm.ainvoke(prompt)
        content = response.content

        # Parse JSON response
        json_match = re.search(r'\{.*\}', content, re.DOTALL)
        if json_match:
            data = json.loads(json_match.group())
            return DisambiguationResult(
                is_ambiguous=bool(data.get("is_ambiguous", False)),
                ambiguity_type=AmbiguityType.MULTIPLE_MEANINGS if data.get("is_ambiguous") else AmbiguityType.NONE,
                clarification_question=data.get("clarification_question", ""),
                options=data.get("options", []),
                detected_risk=data.get("risk_if_wrong", ""),
                confidence=0.8,
            )
    except Exception as e:
        print(f"[disambiguator] LLM error: {e}")

    # Fallback to pattern matching
    return check_ambiguity(message, user_expertise)


# ═══════════════════════════════════════════════════════════════════════════════
# Format Clarification Message
# ═══════════════════════════════════════════════════════════════════════════════

def format_clarification_message(result: DisambiguationResult) -> str:
    """Format a user-friendly clarification message."""
    if not result.is_ambiguous:
        return ""

    lines = [f"🤔 {result.clarification_question}"]
    lines.append("")

    for i, option in enumerate(result.options, 1):
        lines.append(f"{i}. {option}")

    if result.detected_risk:
        lines.append("")
        lines.append(f"_⚠️ {result.detected_risk}_")

    lines.append("")
    lines.append("Reply with the number or describe in more detail.")

    return "\n".join(lines)
