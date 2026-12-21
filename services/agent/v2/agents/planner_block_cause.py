"""planner_block_cause — attribute a planner-declared BLOCK to the planner.

SISA 2026-09-16. Root of a large slice of the "unknown" failure bucket
(prod self-backlog `unknown_rate` ≈ 0.45; concrete spec_202ad2de64df4879):

A milestone whose planner DECLARED ITSELF BLOCKED (planning-round / budget
exhaustion, answerability gate, read-first exhaustion — the row carries
`planner_blocked=True`, `readfirst_recovery_trigger`, `planning_rounds_total`)
is stamped `failure_cause="unknown"` instead of `planner_blocked`. Two harms:
  * it is INVISIBLE on the founder's problem surface (the ledger buckets it
    "unknown", so a real, repeated planner failure never surfaces); and
  * cascade-abort (spec_pipeline_v2) IGNORES unknown-cause streaks, so the spec
    keeps burning its retry budget on a doomed plan.

WHY it happens: `data.failure_cause` is stamped by
`v2.spec.update_milestone_status` via the pure substring classifier
`spec_pipeline_v2._classify_failure_cause(error)`. The planner-block terminal
emits its `error` as the planner-authored PROSE reason (Arabic for Arabic
customers, or literally "planning_rounds_budget_exhausted: N rounds"). None of
those substrings match the `planner_blocked` classifier patterns
("planner blocked", "planner_emitted_empty_plan", …) → "unknown". The one branch
that WOULD classify correctly (`f"planner blocked: {blocked_reason}"`) is nearly
dead code because `plan_error` is almost never empty when blocked.

THE FIX (pure, planner-owned, one concern): when the planner is `blocked` and its
reason string does NOT already classify to a specific cause, prefix the
classifiable `planner blocked:` marker — preserving the operator-facing reason
after it. A reason that ALREADY carries a MORE SPECIFIC planner cause
(empty-plan / plan_hallucinated_files / plan_parse_failed) is returned unchanged
so the finer attribution — and its dedicated corrective retry — is preserved.
The customer never sees this raw string (the milestone renderers scrub it and
render the friendly blurb keyed on the CAUSE), so making the string classifiable
changes attribution only, never customer copy.

Pure + I/O-free → unit-tested offline; deliberately py3.9-safe (no `X | None`
runtime annotations) so it imports without the heavy pipeline chain.
"""
from __future__ import annotations

from typing import Callable

_MARKER = "planner blocked"


def normalize_block_error(
    plan_error: str,
    blocked_reason: str,
    blocked: bool,
    classify: Callable[[str], str],
) -> str:
    """Return the milestone error string for a planner-block terminal, ensuring
    it classifies to the planner-owned `planner_blocked` cause instead of
    `unknown` — WITHOUT clobbering a more specific planner cause.

    `classify` is the same substring classifier used downstream
    (`_classify_failure_cause`), injected so this stays pure/offline-testable.

    Behaviour:
      • Base string mirrors the pre-existing inline expression
        `plan_error or f"planner blocked: {blocked_reason}"`.
      • not blocked           → base unchanged (byte-for-byte current behaviour).
      • base already classifies to a specific cause → unchanged (preserve it).
      • base already carries the marker              → unchanged (no double prefix).
      • otherwise (blocked + unclassifiable prose)   → prefix `planner blocked:`.

    `classify` is expected to be the pure/total substring classifier
    (`_classify_failure_cause`): it lower-cases and substring-matches, returning
    "unknown" rather than raising, so no defensive swallow is needed here."""
    base = (plan_error or "") or f"planner blocked: {blocked_reason or ''}"
    base = base.strip()
    if not blocked:
        return base
    cause = classify(base)
    if cause and cause != "unknown":
        return base
    if _MARKER in base.lower():
        return base
    return (f"planner blocked: {base}".strip()) if base else _MARKER


__all__ = ["normalize_block_error"]
