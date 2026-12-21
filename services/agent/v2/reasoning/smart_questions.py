"""
smart_questions.py — Decides what to ask the user (if anything).

Rules:
  1. SEARCH BEFORE ASKING — if the agent can find it, don't ask
  2. MATCH USER'S LANGUAGE — non-technical users get non-technical questions
  3. ASK SCOPE, NOT LOCATION — "all courses or one?" not "which endpoint?"
  4. MAX 2 QUESTIONS — then start with best guess
  5. SHOW REASONING — "I found X, let me trace the chain..."

Returns either:
  - None (enough context, proceed to analysis)
  - A clarification question (in the user's language)
"""
from __future__ import annotations

_LANG_NAMES = {
    "ar": "Arabic", "tr": "Turkish", "fr": "French", "es": "Spanish",
    "de": "German", "pt": "Portuguese", "zh": "Chinese", "hi": "Hindi",
    "fa": "Persian",
}


def _lang_name(code: str) -> str:
    return _LANG_NAMES.get(code, code)

from dataclasses import dataclass

from v2.reasoning.architecture_mapper import ArchitectureMap
from v2.reasoning.problem_classifier import ProblemClassification


@dataclass
class ClarificationDecision:
    should_ask: bool
    question: str = ""              # the question to ask (in user's language)
    question_type: str = ""         # "scope", "location", "confirmation"
    what_we_know: str = ""          # summary of what we already found (show to user)
    what_we_need: str = ""          # internal: what info would help
    can_proceed_without: bool = True  # can we start without the answer?


def decide_clarification(
    classification: ProblemClassification,
    architecture: ArchitectureMap,
    user_language: str = "en",
    user_is_technical: bool = False,
) -> ClarificationDecision:
    """
    Decide whether to ask the user a question or proceed directly.

    Priority: proceed > ask scope > ask location
    """

    # ── Rule 1: If we found the entry point, DON'T ASK ──
    if architecture.entry_point and architecture.total_files_found >= 3:
        return ClarificationDecision(
            should_ask=False,
            what_we_know=_summarize_findings(architecture, classification),
        )

    # ── Rule 2: If we found SOME files but no clear entry point ──
    if architecture.total_files_found > 0 and not architecture.entry_point:
        # We have candidates but not sure which one — proceed with best guess
        return ClarificationDecision(
            should_ask=False,
            what_we_know=_summarize_findings(architecture, classification),
        )

    # ── Rule 3: If we found NOTHING — ask a scope question ──
    if architecture.total_files_found == 0:
        question = _generate_scope_question(classification, user_language, user_is_technical)
        return ClarificationDecision(
            should_ask=True,
            question=question,
            question_type="scope",
            what_we_know="I couldn't find the relevant code yet.",
            what_we_need="Which area of the app this affects",
            can_proceed_without=False,
        )

    # ── Default: proceed with what we have ──
    return ClarificationDecision(
        should_ask=False,
        what_we_know=_summarize_findings(architecture, classification),
    )


def _summarize_findings(arch: ArchitectureMap, cls: ProblemClassification) -> str:
    """Create a concise summary of what we found — shown to user as status."""
    parts = []

    if cls.reasoning:
        parts.append(cls.reasoning)

    if arch.entry_point:
        parts.append(f"Starting from: {arch.entry_point.split('/')[-1]}")

    backend_count = len(arch.backend)
    frontend_count = len(arch.frontend)
    if backend_count + frontend_count > 0:
        parts.append(f"Found {backend_count} backend + {frontend_count} frontend files")

    if arch.chain_summary:
        parts.append(arch.chain_summary)

    return " | ".join(parts) if parts else "Analyzing..."


def _generate_scope_question(
    classification: ProblemClassification,
    language: str,
    is_technical: bool,
) -> str:
    """Generate a non-technical clarification question."""

    # Use classification's scope_questions if available
    if classification.scope_questions:
        question = classification.scope_questions[0]
    else:
        # Generate based on domain
        domain = classification.domain.lower()
        if "progress" in domain or "attendance" in domain:
            question = "Does this happen with all courses or a specific one?"
        elif "billing" in domain or "payment" in domain:
            question = "Is this affecting all users or a specific account?"
        elif "auth" in domain:
            question = "Is this happening for all users or just you?"
        elif "content" in domain or "video" in domain:
            question = "Which section of the app is this in — courses, library, or somewhere else?"
        else:
            question = "Can you point me to where in the app you see this issue?"

    # Translate if needed
    if language == "ar":
        return _translate_question(question, "ar")
    if language == "tr":
        return _translate_question(question, "tr")

    return question


def _translate_question(question: str, lang: str) -> str:
    """Translate a clarification question to the user's language."""
    return _translate_question_guarded(question, lang)



def _translate_question_guarded(question: str, lang: str) -> str:
    """translate-leak-guard path: <out> envelope, leak check, one strict
    retry on a different model chain, else the original question (+ exact
    i18n template swap). Never returns model meta text."""
    from v2 import translate_guard as _tg
    name = _lang_name(lang)
    system = (f"Translate the user's clarification question into {name}. Keep it casual and friendly. "
              + _tg.ENVELOPE_RULE)

    def _call(sp: str, task_type: str) -> str:
        from claude_runner import _get_litellm_model, model_out_limit, quick_llm
        model, _ = _get_litellm_model(task_type)
        return quick_llm(messages=[{"role": "system", "content": sp},
                                   {"role": "user", "content": question}],
                         task_type=task_type, max_tokens=model_out_limit(model))

    clean = _tg.guarded_complete(
        _call, [(system, "metadata"), (system + _tg.strict_suffix(name), _tg.retry_task_type())],
        target_lang=lang, source=question, label="smart_question")
    return clean or _tg.fallback_text(question, lang)
