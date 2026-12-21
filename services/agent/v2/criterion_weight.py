"""v2/criterion_weight.py — LLM must/should/could weights for acceptance criteria (Slice 3).

Slice 1/2 weigh criteria with `weighted_acceptance_scorer.infer_weight` (keyword
heuristic) → in practice almost everything defaults `must`, so the "weighted" score is
~unweighted and the must-DROPPED→partial downgrade fires on ANY dropped criterion. This
grades each criterion must|should|could with a cheap LLM call so the score + downgrade
reflect real priority.

Graded at FINALIZE, NOT in the spec-gen prompt: `spec_generator` is a frozen god-module
with prompt-regression history, and the weight is consumed only by the finalize scorer,
so grading the (now-fixed) criteria at scoring time is the same outcome at a fraction of
the risk. The downgrade it feeds is still HONEST + bounded: it only ever fires on a
`dropped` MUST — and `dropped` is a coverage_honesty FACT (covering todos existed, none
completed), behind the #585 unbuilt-trace guard, yielding `partial_success` never
`failed`. The LLM RE-TIERS severity, so it CAN raise a keyword-`should`/`could` to
`must` (by design — it corrects the regex's modal-"should" over-match, e.g. "the system
should reject invalid tokens" is must-level); that is a more-accurate honest downgrade,
not a false one. What it must NOT do is manufacture `must` on FAILURE — see parse_weights.

PURE + injectable: `build_weight_prompt` + `parse_weights` are unit-tested; the LLM is
passed in. Best-effort — any failure → [] → the caller falls back to keyword
`infer_weight` per criterion (never worse than Slice 1/2). Gated acceptance-llm-weights
(on | off; default on). Never raises.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable

from observability.logging import get_logger

_log = get_logger("squadcode.criterion_weight")

_VALID = {"must", "should", "could"}


def weights_mode() -> str:
    """on (default) | off. off → caller keeps keyword weights."""
    return "on"


def build_weight_prompt(criteria) -> tuple[str, str]:
    """System + user to grade each acceptance criterion must|should|could. Pure."""
    items = [str(c or "")[:300] for c in (criteria or [])][:40]
    numbered = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(items))
    system = (
        "You assign a PRIORITY WEIGHT to each acceptance criterion of a software change "
        "in a multi-tenant SaaS. Weigh by how essential the criterion is to the user's "
        "REQUEST, never by effort:\n"
        "  must   — core to the request; if it is not met the change has FAILED.\n"
        "  should — important, but the change is still useful without it.\n"
        "  could  — nice-to-have / optional / cosmetic.\n"
        "Default to `must` when unsure — most acceptance criteria are load-bearing. "
        "Return STRICT JSON {\"weights\": [\"must\"|\"should\"|\"could\", ...]} with EXACTLY "
        "one entry per criterion, in the SAME order as listed."
    )
    user = f"CRITERIA:\n{numbered or '(none)'}\n\nWeights — one per criterion, in order?"
    return system, user


def parse_weights(raw: Any, n: int) -> list:
    """Coerce a model reply → EXACTLY `n` entries, each a weight in {must,should,could}
    OR "" when that criterion was missing / invalid / beyond the prompt's 40-item cap.
    "" is deliberate (fable): the caller treats "" as 'no LLM opinion' and falls back to
    keyword `infer_weight` — so a SOFT LLM failure (`_llm_structured_call` returns
    parsed={} without raising) degrades EXACTLY to Slice 1, instead of flat-`must`
    overriding a keyword should/could and firing a spurious downgrade. Pure; [] when n<=0."""
    if n <= 0:
        return []
    d = raw if isinstance(raw, dict) else {}
    ws = d.get("weights") if isinstance(d.get("weights"), list) else []
    out = []
    for i in range(n):
        w = str(ws[i]).strip().lower() if i < len(ws) else ""
        out.append(w if w in _VALID else "")
    return out


async def classify_weights(criteria, call_llm: Callable[[str, str], Awaitable[Any]]) -> list:
    """Grade `criteria` → list of must/should/could aligned by index. Returns [] on any
    failure or no adapter (caller then falls back to keyword inference). Never raises."""
    crit = list(criteria or [])
    if not crit or not callable(call_llm):
        return []
    try:
        system, user = build_weight_prompt(crit)
        return parse_weights(await call_llm(system, user), len(crit))
    except Exception as e:  # noqa: BLE001
        _log.warning("criterion_weight.classify_failed", error=type(e).__name__)
        return []


def build_brain_call_llm() -> Callable[[str, str], Awaitable[Any]]:
    """Async call_llm(system,user)→parsed-dict adapter over the brain, off the event
    loop. Mirrors the other finalize/grounding adapters."""
    async def _c(system: str, user: str):
        import asyncio  # noqa: PLC0415

        def _run():
            from claude_runner import _get_litellm_model, model_out_limit  # noqa: PLC0415
            from v2.brain import _llm_structured_call  # noqa: PLC0415
            _m, _ = _get_litellm_model("validation")
            return _llm_structured_call(
                system_prompt=system, user_prompt=user,
                task_type="validation", max_tokens=model_out_limit(_m))
        r = await asyncio.to_thread(_run)
        return (r or {}).get("parsed") or {}
    return _c


__all__ = [
    "weights_mode", "build_weight_prompt", "parse_weights",
    "classify_weights", "build_brain_call_llm",
]
