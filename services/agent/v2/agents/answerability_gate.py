"""answerability_gate — decide if a planner clarification is ALREADY answered.

2026-09-11 (spec_ad2f27bd, founder directive "بناء رابع بوابة"): the planner
kept asking the customer for information the request LITERALLY contained (a URL,
a path, an id). PR #479 hardened the planner's instruction and PR #480 made SISA
*measure* the class — but neither PREVENTS the question from reaching the
customer. This is the HARD gate: before Squad parks and asks, a strict judge
decides whether the answer is already present in the customer's request. When it
is, the caller injects the answer and RE-PLANS once instead of asking (the
"block means internal re-do" principle).

Design contract:
  * STRICT / fail-toward-asking. `answerable` is True ONLY when the exact
    information the question asks for is explicitly present in the request. When
    in doubt the judge must say `no` — building the wrong thing is far worse
    than one extra question. `is_answerable` additionally floors on confidence
    AND requires a non-empty extracted answer + evidence.
  * PURE + I/O-free. The prompt builder and verdict parsing live here and are
    unit-tested offline; the single LLM round-trip is done by the caller
    (spec_pipeline_v2._apply_answerability_gate), mirroring intent_coverage.
"""
from __future__ import annotations

from typing import Any

# Confidence floor for acting on an "answerable" verdict. High on purpose: a
# false positive here means we DON'T ask and build on a guessed answer, so the
# bar to skip the question is deliberately steep.
ANSWERABLE_FLOOR = 0.75


def build_answerability_prompt(question: str, request: str) -> tuple[str, str]:
    """(system, user) for the strict answerability judge. Pure."""
    system = (
        "You are a STRICT gate protecting a customer from a needless question. "
        "A planner is about to ask the customer a clarifying question before "
        "building their software request. Decide ONLY whether that question is "
        "ALREADY answered by the information the customer themselves provided in "
        "their request.\n\n"
        "RULES:\n"
        "1. Answer `answerable: true` ONLY if the exact information the question "
        "asks for is EXPLICITLY present in the request — e.g. a URL, path, "
        "endpoint, route, id, filename, number, field name, example, payload, or "
        "error message the customer already wrote.\n"
        "2. Answer `answerable: false` if the question asks for something NOT in "
        "the request: a preference, a decision, a design choice, missing context, "
        "or anything you would have to guess.\n"
        "3. When in doubt, answer `false`. Building the wrong thing is far worse "
        "than asking one more question. Do NOT rationalize a guess into an answer.\n"
        "4. `answer` must be copied verbatim from the request (the exact URL / id "
        "/ value), never paraphrased or invented. `evidence` is the quoted "
        "snippet of the request that contains it.\n\n"
        "Return STRICT JSON only:\n"
        '{"answerable": true|false, "answer": "<exact info from the request, '
        'empty if not answerable>", "evidence": "<quoted snippet from the '
        'request>", "confidence": <0.0-1.0>}'
    )
    user = (
        "CUSTOMER REQUEST:\n"
        f"{(request or '').strip()}\n\n"
        "QUESTION THE PLANNER WANTS TO ASK THE CUSTOMER:\n"
        f"{(question or '').strip()}\n\n"
        "Is that question already answered by the request above? Return the JSON."
    )
    return system, user


def parse_verdict(parsed: Any) -> dict:
    """Normalize the judge's parsed JSON into a safe dict. Pure; never raises."""
    if not isinstance(parsed, dict):
        return {"answerable": False, "answer": "", "evidence": "", "confidence": 0.0}
    # Defensive numeric coercion WITHOUT a swallow: the judge returns a numeric
    # confidence; anything non-numeric (or a bare string) collapses to 0.0, which
    # fails toward asking the customer — the safe direction.
    raw_conf = parsed.get("confidence", 0.0)
    conf = float(raw_conf) if isinstance(raw_conf, (int, float)) else 0.0
    return {
        "answerable": bool(parsed.get("answerable")),
        "answer": str(parsed.get("answer") or "").strip(),
        "evidence": str(parsed.get("evidence") or "").strip(),
        "confidence": max(0.0, min(1.0, conf)),
    }


def is_answerable(verdict: dict, floor: float = ANSWERABLE_FLOOR) -> bool:
    """True only when the judge is CONFIDENTLY sure the request already answers
    the question AND handed back a concrete answer + evidence. Pure."""
    v = parse_verdict(verdict)
    return bool(
        v["answerable"]
        and v["confidence"] >= floor
        and v["answer"]
        and v["evidence"]
    )


def answer_text(verdict: dict) -> str:
    """The extracted answer (empty when not answerable). Pure."""
    return parse_verdict(verdict)["answer"]


__all__ = [
    "ANSWERABLE_FLOOR",
    "build_answerability_prompt",
    "parse_verdict",
    "is_answerable",
    "answer_text",
]
