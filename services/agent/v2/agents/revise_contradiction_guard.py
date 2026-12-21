"""revise_contradiction_guard — consume the customer's revise-contradiction.

When a customer REVISES a spec with feedback that asserts the behaviour is
STILL broken / a real bug / still missing, a repeated NO-CHANGE from the
executor is a KNOWN-WRONG answer: the customer just told us the thing they
asked for does not work. Yet today that contradiction never reaches execution.

Root (grounded): `analysis.revision_feedback` — the customer's raw revise text,
stamped on the new spec in `spec_orchestrator` on a `customer_revise` — is a
DEAD field. It has ZERO consumers in the execution path (only the offline
gold-set touches the OLD spec's `reopen_feedback`). So the executor's
NO_CHANGES_NEEDED gate has no idea a no-change was just rejected and repeats it
verbatim; the pipeline then completes the spec as `no_changes_needed`.

Live evidence (Example, 2026-08-20): spec_28101f02 emitted "already includes
SCORM-as-course entries…" (a false no-change); the customer revised with
"it's a Backend v1 bug!"; the revise re-run spec_ca3b9712
(supersedes_spec_id=spec_28101f02, revision_feedback="it's a Backend v1 bug !")
emitted the IDENTICAL false no-change and silently completed.

This module is the DETECTOR only; the two call sites in `spec_pipeline_v2` flip
the todo to a bounded one-shot re-do (fix it, or declare BLOCKED) with a
corrective directive — exactly the existing route-lock / verbatim-spec re-do
shape (block == internal re-do, never a customer reject).

Pure + data-only. The empty_completion CLASSIFIER
(`v2/empty_completion_guard.py`) and the grounded no-change verifier
(`v2/no_change_evidence.py`) are UNTOUCHED — this is an ORTHOGONAL signal
(customer feedback, not on-disk code evidence), and it only ever makes the
pipeline STRICTER (retry instead of accept), never looser.
"""
from __future__ import annotations

# Phrases where the customer asserts the behaviour is STILL broken / a real bug
# / still missing — i.e. a NO-CHANGE verdict directly contradicts them. Kept
# tight and matched case-insensitively as substrings. English + the Levantine
# Arabic the Example tenant uses. This list is a NECESSARY (not sufficient)
# condition — it only fires alongside an all-no-change result on a revise
# re-run, so the blast radius is bounded regardless of a benign keyword hit.
_CONTRADICTION_MARKERS: tuple[str, ...] = (
    # English
    "bug", "broken", "doesn't work", "does not work", "not working",
    "still", "not fixed", "isn't fixed", "didn't work", "did not work",
    "wrong", "missing", "not returning", "doesn't return", "does not return",
    # Levantine / MSA Arabic
    "خطأ", "غلط", "لسا", "لسه", "ما زال", "مازال",
    "لا يعمل", "ما بيشتغل", "ناقص", "مش راجع", "ما بيرجع", "مو راجع",
)


def feedback_contradicts_no_change(revision_feedback: str) -> bool:
    """True when the customer's revise feedback asserts the behaviour is broken
    — the precondition that makes a repeat no-change known-wrong. Pure."""
    fb = (revision_feedback or "").strip().lower()
    if not fb:
        return False
    return any(marker in fb for marker in _CONTRADICTION_MARKERS)


def _is_no_change_milestone(milestone: dict) -> bool:
    """A milestone that produced NO real change: explicit no_diff, or neither a
    branch nor a PR nor any changed files. Defensive against partial rows.
    An awaiting-approval milestone is NOT a no-change (work is pending)."""
    if not isinstance(milestone, dict):
        return False
    if milestone.get("awaiting_approval"):
        return False
    if milestone.get("no_diff") is True:
        return True
    branch = (milestone.get("branch") or "").strip()
    pr_url = (milestone.get("pr_url") or "").strip()
    files = milestone.get("files_changed") or []
    return not branch and not pr_url and not files


def spec_landed_any_change(prior_milestones) -> bool:
    """True when ANY milestone across the spec so far landed a real change. If
    something already shipped, a later no-change is plausibly legitimate and
    must NOT be flipped. Pure."""
    for milestone in (prior_milestones or []):
        if isinstance(milestone, dict) and not _is_no_change_milestone(milestone):
            return True
    return False


def detect_contradicted_no_change(
    revision_feedback: str,
    current_milestones,
    prior_milestones=(),
) -> tuple[bool, str]:
    """Return (fire, reason).

    Fire IFF all three hold:
      (a) the customer's revise feedback asserts the behaviour is broken, AND
      (b) there is >=1 current milestone and EVERY current milestone is a
          no-change, AND
      (c) NO prior milestone in this spec landed a real change.

    Callers additionally gate on: revision_feedback present (revise re-runs
    only), the todo currently reporting ok, first attempt, and at-most-once per
    spec. Pure; never raises."""
    if not feedback_contradicts_no_change(revision_feedback):
        return False, ""
    current = [m for m in (current_milestones or []) if isinstance(m, dict)]
    if not current or not all(_is_no_change_milestone(m) for m in current):
        return False, ""
    if spec_landed_any_change(prior_milestones):
        return False, ""
    fb = (revision_feedback or "").strip()[:200]
    reason = (
        "customer already rejected a 'no changes needed' answer for this exact "
        f'request and confirmed it is a real bug ("{fb}") — a repeat '
        "no-change is not acceptable"
    )
    return True, reason


__all__ = [
    "feedback_contradicts_no_change",
    "spec_landed_any_change",
    "detect_contradicted_no_change",
]
