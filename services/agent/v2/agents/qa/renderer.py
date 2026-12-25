"""Renderer for the /ask Q&A report.

Three outcomes:
  • refused (guardrail)      → a fixed "No Comment" (localized). The
    machine refusal_reason is NEVER shown to the user.
  • answerable but no answer → a soft "couldn't answer" (engine hiccup).
  • answered                 → the model's prose answer, passed through the
    SAME safety sanitizer as /analyze (mask secrets for ALL roles + rewrite
    internal project ids → public names) as a backstop.

Plain text + minimal markdown so it renders the same on WhatsApp / Slack /
Telegram. Bilingual EN/AR (mirrors discovery's _t pattern); the ANSWER
itself is already in the asker's language (the prompt's OUTPUT LANGUAGE
directive), so only the fixed system strings are localized here.
"""
from __future__ import annotations

from typing import Any, Optional

from v2.agents.deep_analysis.renderer import _id_to_name
from v2.agents.deep_analysis.safety import sanitize_text

from .models import QAReport


def _t(en: str, ar: str, language: str) -> str:
    return ar if (language or "en").lower().startswith("ar") else en


# The fixed refusal. Intentionally terse + identical across all refusal
# reasons (off_workspace / secret_request / high_risk) so we never leak
# WHICH guardrail tripped.
def _no_comment(language: str) -> str:
    return _t("🚫 No Comment.", "🚫 لا تعليق.", language)


def render_qa(
    report: QAReport,
    *,
    language: str = "en",
    projects: Optional[list[dict[str, Any]]] = None,
) -> str:
    """Render the Q&A reply. `projects` supplies the id→name map for the
    masking backstop."""
    id_map = _id_to_name(projects)
    qa = report.qa

    # Guardrail refusal → fixed No Comment (never reveal the reason).
    # CHECKED FIRST, before report.ok: a refusal legitimately has a thin or
    # empty core (the model refused, so it didn't investigate / fill
    # findings), which would make report.ok False. The guardrail verdict,
    # not the core's completeness, decides a refusal.
    #
    # EXCEPT format failures: "missing_qa_block" is the fail-closed PARSER
    # default, not a model verdict — the model investigated and answered
    # but skipped the block (live incident 2026-07-19: legit enum question
    # rendered as "No Comment"). After the agent's repair round, if it
    # still lands here it's an engine failure → the soft try-again line.
    if not qa.answerable and qa.refusal_reason != "missing_qa_block":
        return _no_comment(language)
    if not qa.answerable:
        return _t(
            "⚠️ I couldn't look into that just now — please try again.",
            "⚠️ ما قدرت أبحث في سؤالك الآن — جرّب مرة أخرى.",
            language,
        )

    # Engine-level failure (LLM/parse) on a NON-refused question — soft,
    # not a guardrail refusal.
    if not report.ok:
        return _t(
            "⚠️ I couldn't look into that just now — please try again.",
            "⚠️ ما قدرت أبحث في سؤالك الآن — جرّب مرة أخرى.",
            language,
        )

    answer = (qa.answer or "").strip()
    if not answer:
        # claimed answerable but produced nothing usable.
        return _t(
            "⚠️ I looked into it but couldn't form a clear answer this time — "
            "that's a Squad-side problem, not your question.",
            "⚠️ بحثت في سؤالك لكن ما قدرت أطلع بإجابة واضحة هالمرة — المشكلة من جهة Squad، مش من سؤالك.",
            language,
        )

    # Answered: pass the model's prose through the safety backstop (mask any
    # secret value, rewrite proj_/ws_ ids → public names) before sending.
    return sanitize_text(answer, id_map)
