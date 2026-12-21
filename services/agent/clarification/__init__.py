"""clarification — pre-spec dialogue gate.

Goal: stop ambiguous requests from reaching spec generation. When a
fresh user message scores below confidence threshold, ask 1-3 sharp
questions, accumulate answers, re-score, then proceed to spec gen with
the full clarified intent.

Hard rules:
  - Confidence comes from HEURISTICS, not the GLM that already
    misclassifies things. (See ROADMAP_1M.md self-critique #3.)
  - LLM is used ONLY to generate the QUESTIONS, not to score.
  - Max 3 rounds. After round 3 with confidence still low: prompt user
    "best-effort or rephrase?" — never silently guess and waste a spec.
  - Behind `flags.clarification_gate` flag. Default off.

Public API:
    evaluate_fresh_message(text, ...) -> Decision
    evaluate_answer(session_id, answer_text, ...) -> Decision

`Decision` is one of:
    Proceed(combined_text, confidence)
    Ask(questions, round_number, confidence)
    Abandon(reason)
"""
from clarification.confidence import score_confidence  # noqa: F401
from clarification.gate import (  # noqa: F401
    Abandon,
    Ask,
    Decision,
    Proceed,
    evaluate_answer,
    evaluate_fresh_message,
)
