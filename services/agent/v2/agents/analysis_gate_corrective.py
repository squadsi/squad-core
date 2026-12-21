"""v2/agents/analysis_gate_corrective.py — feed the analysis quality-gate
rejection reason into the analysis retry so the chain-walk stops re-emitting the
SAME non-actionable shape.

Root cause (live specs spec_3a0569af 2026-09-30 partial_success — one todo failed
"Analysis blocked: Findings only map the existing code ... there is no diagnosis";
spec_59fd7322 2026-09-30 partial_success — one todo failed "Analysis blocked:
analysis is empty"): the analysis stage runs a 3-model chain-walk
(spec_pipeline._analyze_todo._analysis_chain_walk). When GATE-1
(``v2.gates.validate_analysis``, surfaced by unified.py as
``Analysis blocked: <reason>``) rejects an attempt for being a findings-only MAP /
a refusal claiming insufficient evidence / an empty output, the walk just tries
the NEXT model with the IDENTICAL task+context and NO feedback about WHY the last
attempt was rejected. Each model then produces the same non-actionable shape, the
chain exhausts, and the todo hard-fails → the spec lands ``partial_success`` with
one todo missing while its siblings shipped.

The PLANNING stage already closes exactly this loop for its analogous empty-plan
failure (``v2/agents/planning/empty_plan_corrective.build_corrective_block``); the
ANALYSIS stage had no equivalent. This supplies ONE pure helper: when the PRIOR
analysis error was a GATE-1 block, build a short corrective directive that names
why the last attempt was rejected + a hard directive to produce a CONCRETE
grounded diagnosis OR an explicit ``NO_CHANGES_NEEDED`` OR an honest "cannot read
the source". The caller appends it to the retry's ``task`` (the user message,
which unified.py leaves UNCAPPED — so it cannot evict the grounding context).

Anti-Goodhart: this does NOT touch the gate (``v2/gates.py``) and does NOT change
what COUNTS as a block. It only makes the retry more likely to satisfy the
UNCHANGED gate — and it explicitly forbids fabricating file/line refs to sneak
past the gate's deterministic "guessing" tells, so a genuinely-ungrounded attempt
still fails honestly (which discovery-side clarification routes upstream).

Pure + truly no-raise; any shape issue → "" (retry unchanged). Unit-tested — no
DB, no LLM.
"""
from __future__ import annotations

from observability.logging import get_logger

_log = get_logger("squadcode.analysis.analysis_gate_corrective")

# unified.py prefixes every validate_analysis rejection with "Analysis blocked: ".
_GATE_MARKER = "analysis blocked"


def is_analysis_gate_block(prior_error: str) -> bool:
    """True iff the prior analysis failure was a GATE-1 quality block (the loop
    trigger). Deliberately narrow: an empty-MODEL early return ("Analysis produced
    no output") and provider/transport errors carry no "Analysis blocked:" prefix,
    so they do NOT fire the corrective — walking to the next model is the right
    response there, and a "write a better analysis" nudge would not help them."""
    return _GATE_MARKER in (prior_error or "").lower()


def _extract_reason(prior_error: str) -> str:
    """The human reason after the 'Analysis blocked:' marker, trimmed + bounded.
    The chain-walk may wrap it ("analysis could not be completed after N
    attempt(s) — <reason>"); we still surface the concrete tail."""
    e = (prior_error or "").strip()
    idx = e.lower().find(_GATE_MARKER)
    if idx < 0:
        return ""
    tail = e[idx + len(_GATE_MARKER):].lstrip(": ").strip()
    return tail[:300]


def build_analysis_corrective_block(prior_error: str) -> str:
    """The corrective directive to append to the analysis RETRY task, or '' when
    it shouldn't fire (prior error was not a gate block, or was empty). Truly
    no-raise: any bad shape → ''."""
    try:
        if not is_analysis_gate_block(prior_error):
            return ""
        reason = _extract_reason(prior_error) or "it was not a concrete, actionable diagnosis"
        return "\n\n".join([
            "## Your PREVIOUS analysis for this todo was REJECTED — do not repeat it",
            f"The quality gate rejected the last attempt because: {reason}.",
            "A read-only MAP/summary of the existing code, a refusal that claims "
            "insufficient evidence, or an empty analysis is NOT acceptable.",
            "You MUST now do exactly ONE of:",
            "1. Produce a CONCRETE diagnosis: name the exact file(s) and line(s) you "
            "ACTUALLY read, state the root cause, and give an actionable fix; or",
            "2. State `NO_CHANGES_NEEDED: <specific grounded reason>` if no code change "
            "is genuinely required; or",
            "3. If you truly cannot read the source needed to decide, say that plainly "
            "— do NOT fabricate file or line references to get past the gate.",
        ])
    except Exception as e:  # noqa: BLE001 — a loop-breaker must NEVER crash analysis
        _log.debug("analysis_gate_corrective skipped: %s", type(e).__name__)
        return ""


__all__ = ["is_analysis_gate_block", "build_analysis_corrective_block"]
