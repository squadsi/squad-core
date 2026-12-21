"""v2/agents/exhaustion_error.py — keep the REAL cause on retry-exhaustion.

SISA 2026-09-23. When a todo exhausts its retries, the finalize roll-up in
spec_pipeline_v2 stamps the milestone error as
`todo_result.get("error") or "exhausted retries"`. When the FINAL attempt
returns ok=False with an EMPTY error (a common terminal shape), that collapses
to the literal "exhausted retries", which `_classify_failure_cause` cannot
bucket → `failure_cause="unknown"` — discarding the real, classifiable error an
EARLIER attempt produced (build / plan_verify / verbatim / clone …). That
stamped milestone error is exactly what `v2/spec.py:update_milestone_status`
re-classifies into the `failure_cause` ledger event the self-backlog reads, so a
collapsed literal feeds the ledger's 'unknown' blind spot — hiding the true
cause from the founder and from SISA. (Live self-backlog at authoring time:
`unknown` = 11 specs. The DAG-parallel mirror `finalize_contracts.dag_mark_todo_
failed` has the same collapse but is OUT of finalize's STAGE_PATHS — a separate
follow-up, not this PR.)

Pure + offline-testable. The classifier is INJECTED as a callable so this
module never imports the pipeline (no cycle). It NEVER redefines what counts as
a failure (Goodhart-safe) — it only chooses WHICH real error string the
EXISTING classifier already sees. Substitution fires ONLY when the final error
is empty, so it can only turn a blind 'unknown' into a real cause, never the
reverse.
"""
from __future__ import annotations

from typing import Callable, Optional

# Causes we deliberately DON'T preserve across attempts:
#  * "unknown"        — the blind bucket this fix exists to shrink (no signal).
#  * "planner_blocked" — a preserved planner-block paired with a sibling PR
#    would trip reclassify_empty_plan_with_sibling_pr and FLIP an exhausted
#    milestone to no_changes. Keep this fix to pure ATTRIBUTION, no lifecycle
#    side effects — a planner-block that is the FINAL error still flows through
#    unchanged (this only governs the cross-attempt stash).
_SKIP_CAUSES = frozenset({"unknown", "planner_blocked"})

_EXHAUSTED = "exhausted retries"


def stash_last_real_error(
    stash: Optional[dict],
    idx,
    error: Optional[str],
    classify: Callable[[str], str],
) -> dict:
    """Return a NEW ``{str(idx): error}`` map that remembers the last attempt
    error the classifier can attribute (cause not in ``_SKIP_CAUSES``). Empty
    or unattributable errors leave the map unchanged, so a good cause is never
    overwritten with a blind one. Pure — never mutates the input dict."""
    out = dict(stash or {})
    e = (error or "").strip()
    if e and classify(e) not in _SKIP_CAUSES:
        out[str(idx)] = e[:500]
    return out


def clear_todo(stash: Optional[dict], idx) -> dict:
    """Return a NEW stash map without ``str(idx)`` (fable F1). Called when a todo
    SUCCEEDS so a later re-run of the same idx that exhausts with empty errors
    can't resurrect the now-fixed pre-success error as its milestone cause. Pure
    — never mutates the input dict; no-op when the idx isn't present."""
    return {k: v for k, v in (stash or {}).items() if k != str(idx)}


def exhaustion_error(
    final_error: Optional[str], last_real_error: Optional[str],
) -> str:
    """The error string to stamp on a retry-EXHAUSTED todo. Prefer the final
    attempt's own error; else the last attributable attempt error we preserved;
    else the generic literal. Pure."""
    fe = (final_error or "").strip()
    if fe:
        return fe[:500]
    lre = (last_real_error or "").strip()
    if lre:
        return lre[:500]
    return _EXHAUSTED


__all__ = ["stash_last_real_error", "exhaustion_error", "clear_todo"]
