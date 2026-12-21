"""
v2/agents/diagnoser.py — Structural Failure Diagnosis (Phase R)

Runs a SEPARATE LLM call BEFORE analysis to diagnose WHY the previous
attempt failed. Its JSON output becomes a hard constraint for the analyzer.

Used for:
  1. Reopened tasks (/reopen #N) — previous fix shipped and failed
  2. Re-analysis after ❌ rejection — previous analysis was wrong

NOT used for:
  - New tasks (nothing to diagnose)
  - Plan rejections (analysis was right, diffs were wrong)

The diagnosis is NOT optional. The analyzer receives it as fact.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Optional

from observability.log_privacy import text_tag


@dataclass
class FailureDiagnosis:
    """Structured output from the diagnoser."""
    failure_type: str       # wrong_root_cause | incomplete_scope | wrong_layer | wrong_file | dead_path | regression | expectation_mismatch
    previous_assumption: str  # What the old fix assumed
    what_went_wrong: str      # What the evidence shows now
    user_says: str            # What the user explicitly told us
    search_first: str         # What to search_codebase for FIRST
    success_criteria: str     # Observable behavior that proves the new fix works
    do_not_repeat: str        # Specific approach/file to avoid
    confidence: float = 0.0   # 0-1 how confident the diagnosis is
    raw_output: str = ""

    def to_constraint_block(self) -> str:
        """Format as a hard constraint block injected into the analyzer prompt."""
        return (
            f"## ⚠️ FAILURE DIAGNOSIS (MANDATORY — verified by separate analysis)\n\n"
            f"**Failure type:** `{self.failure_type}`\n"
            f"**Previous assumption:** {self.previous_assumption}\n"
            f"**What actually went wrong:** {self.what_went_wrong}\n"
            f"**User says:** {self.user_says}\n\n"
            f"**Your FIRST tool call MUST be:** `search_codebase(\"{self.search_first}\")`\n"
            f"**Success criteria:** {self.success_criteria}\n"
            f"**DO NOT:** {self.do_not_repeat}\n\n"
            f"---\n"
        )


DIAGNOSIS_PROMPT = """You are a failure diagnosis specialist. A previous code fix attempt FAILED. Your job is to figure out WHY before anyone tries to fix it again.

You are NOT fixing the code. You are diagnosing the failure.

## Previous Attempt Context

{previous_context}

## User's Feedback (this is the MOST IMPORTANT input)

{user_feedback}

## Instructions

Answer these questions in JSON. Be specific and concrete. No generic answers.

```json
{
  "failure_type": "one of: wrong_root_cause | incomplete_scope | wrong_layer | wrong_file | dead_path | regression | expectation_mismatch",
  "previous_assumption": "What did the previous fix assume was the problem? (1 sentence)",
  "what_went_wrong": "Why was that assumption wrong? What does the evidence show? (1-2 sentences)",
  "user_says": "What is the user explicitly telling us? Quote their words.",
  "search_first": "What exact term should the analyzer search_codebase for FIRST? (component name, function name, file name from user's feedback)",
  "success_criteria": "What observable behavior proves the fix works? (1 sentence)",
  "do_not_repeat": "What specific approach/file/function should NOT be tried again? (be specific)",
  "confidence": 0.0 to 1.0
}
```

RULES:
- The user's feedback is MORE IMPORTANT than the previous analysis. If they conflict, the user is right.
- If the user mentions a specific component/file, that's what search_first should be.
- failure_type MUST be one of the 7 options listed. Pick the closest match.
- JSON only. No explanation. No markdown wrapping."""


async def diagnose_failure(
    previous_context: str,
    user_feedback: str,
    task_type: str = "execution",
) -> FailureDiagnosis:
    """
    Run a separate LLM call to diagnose why the previous attempt failed.

    Args:
        previous_context: The reopen context (old analysis + plan + execution result)
                         OR the rejected analysis text
        user_feedback: What the user said about what's wrong
        task_type: LLM tier to use (Sonnet — diagnosis requires understanding nuanced user feedback)

    Returns:
        FailureDiagnosis with structured fields
    """
    import asyncio

    from v2.api_client import get_anthropic_client

    # Build prompt safely — avoid cross-replacement if context contains template vars
    prompt = DIAGNOSIS_PROMPT.replace("{previous_context}", "SEE_BELOW").replace("{user_feedback}", "SEE_BELOW")

    client, model, client_type = get_anthropic_client(task_type)
    if not client:
        print("[diagnoser] No API client available — returning empty diagnosis", flush=True)
        return _empty_diagnosis(user_feedback)

    # Pass context as user message to avoid template injection
    user_msg = (
        f"## Previous Attempt Context\n\n{previous_context[:4000]}\n\n"
        f"## User's Feedback\n\n{user_feedback[:2000]}\n\n"
        f"Diagnose the failure. JSON only."
    )

    try:
        from claude_runner import model_out_limit
        # asyncio.to_thread propagates contextvars; run_in_executor +
        # lambda does NOT, which loses tenant_id/spec_id on the cost row.
        response = await asyncio.to_thread(
            client.messages.create,
            model=model,
            max_tokens=model_out_limit(model),
            temperature=0,
            system=prompt,
            messages=[{"role": "user", "content": user_msg}],
        )
        raw = response.content[0].text.strip()
        return _parse_diagnosis(raw, user_feedback)

    except Exception as e:
        print(f"[diagnoser] LLM call failed: {e}", flush=True)
        return _empty_diagnosis(user_feedback)


def _parse_diagnosis(raw: str, user_feedback: str) -> FailureDiagnosis:
    """Parse LLM JSON output into FailureDiagnosis."""
    clean = raw.strip()
    if "```json" in clean:
        clean = clean.split("```json")[1].split("```")[0].strip()
    elif "```" in clean:
        clean = clean.split("```")[1].split("```")[0].strip()

    try:
        data = json.loads(clean)
    except json.JSONDecodeError:
        print(f"[diagnoser] Failed to parse JSON ({text_tag(clean)})", flush=True)
        return _empty_diagnosis(user_feedback)

    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        return _empty_diagnosis(user_feedback)

    VALID_TYPES = {
        "wrong_root_cause", "incomplete_scope", "wrong_layer",
        "wrong_file", "dead_path", "regression", "expectation_mismatch",
    }
    failure_type = data.get("failure_type", "wrong_root_cause")
    if failure_type not in VALID_TYPES:
        failure_type = "wrong_root_cause"

    return FailureDiagnosis(
        failure_type=failure_type,
        previous_assumption=data.get("previous_assumption", "Unknown"),
        what_went_wrong=data.get("what_went_wrong", "Unknown"),
        user_says=data.get("user_says", user_feedback[:200]),
        search_first=data.get("search_first", ""),
        success_criteria=data.get("success_criteria", "The reported error no longer occurs"),
        do_not_repeat=data.get("do_not_repeat", ""),
        confidence=min(1.0, max(0.0, float(data.get("confidence", 0.5)))),
        raw_output=raw,
    )


def _empty_diagnosis(user_feedback: str) -> FailureDiagnosis:
    """Fallback when LLM fails — extract what we can from user feedback."""
    # Try to find a component/file name in user feedback
    search_term = ""
    words = re.findall(r'\b[A-Z][a-zA-Z]+(?:Controller|Service|Component|Module|Page|View)\b', user_feedback)
    if words:
        search_term = words[0]
    else:
        # Look for file-like patterns
        files = re.findall(r'\b[\w]+\.(?:cs|ts|tsx|js|py|html)\b', user_feedback)
        if files:
            search_term = files[0]

    return FailureDiagnosis(
        failure_type="wrong_root_cause",
        previous_assumption="Unknown — diagnoser failed",
        what_went_wrong="Could not determine automatically. Read user feedback carefully.",
        user_says=user_feedback[:300],
        search_first=search_term or user_feedback.split()[0] if user_feedback.split() else "",
        success_criteria="The reported error no longer occurs",
        do_not_repeat="The previous approach",
        confidence=0.0,
        raw_output="",
    )
