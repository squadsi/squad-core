"""SISA 2026-09-16 — a planner-DECLARED block must attribute to `planner_blocked`,
not `unknown`.

RED→GREEN. Root: a milestone whose planner blocked itself (round/budget
exhaustion) is stamped `failure_cause="unknown"` because the planner-block
terminal (`spec_pipeline_v2._run_one_todo_one_project_v2`) emitted its `error` as
customer-language PROSE ("planning_rounds_budget_exhausted: N rounds" / Arabic
"تعذّر …"), which matches NONE of the `planner_blocked` classifier substrings.
Consequence (evidence spec_202ad2de64df4879): the failure is invisible on the
founder's surface AND cascade-abort — which ignores unknown-cause streaks — keeps
burning the retry budget on a doomed plan.

`normalize_block_error` prefixes the classifiable `planner blocked:` marker ONLY
when the planner is blocked AND the reason doesn't already classify to a more
SPECIFIC planner cause, so the finer attribution (and its corrective retry) is
preserved and customer copy is untouched (it renders from the cause, never this
string).

The unit tests use a faithful fake classifier (mirrors the real substring
contract) so they run without the heavy pipeline import; the integration block
pins the REAL classifier + the two downstream consumers fable flagged
(`reclassify_empty_plan_with_sibling_pr`, cascade-abort), and is skipped where
the pipeline chain can't import (e.g. an old local interpreter).
"""
from __future__ import annotations

import pytest

from v2.agents.planner_block_cause import normalize_block_error


# ── faithful fake of the downstream substring classifier ────────────────────
# Mirrors _CASCADE_CAUSE_PATTERNS ordering/precedence for the cases under test:
# a MORE-SPECIFIC planner cause (hallucinated-files) must win over the generic
# "planner blocked" marker, exactly like the real table.
def _fake_classify(s: str) -> str:
    low = (s or "").lower()
    if "cites file(s) that do not exist" in low or "plan_verify_failed" in low:
        return "plan_hallucinated_files"
    if "planner_emitted_empty_plan" in low or "machine_plan has no" in low:
        return "planner_blocked"
    if "planner blocked" in low or "plan_parse_failed" in low:
        return "planner_blocked"
    return "unknown"


# The bug reproducers: blocked + unclassifiable prose was stamped "unknown".
_ARABIC_BLOCK = "تعذّر تنفيذ هذا الطلب بالكامل داخل لوحة التحكم الجديدة فقط"
_BUDGET_BLOCK = "planning_rounds_budget_exhausted: 30 rounds"


def test_blocked_arabic_prose_now_classifies_planner_blocked():
    """RED before fix: error was the raw Arabic reason → classifier 'unknown'.
    GREEN: prefixed so it attributes to the planner."""
    err = normalize_block_error(_ARABIC_BLOCK, _ARABIC_BLOCK, blocked=True,
                                classify=_fake_classify)
    assert _fake_classify(err) == "planner_blocked"
    assert _ARABIC_BLOCK in err  # operator-facing reason preserved


def test_blocked_budget_exhaustion_now_classifies_planner_blocked():
    err = normalize_block_error(_BUDGET_BLOCK, "", blocked=True,
                                classify=_fake_classify)
    assert _fake_classify(err) == "planner_blocked"
    assert "30 rounds" in err


def test_already_prefixed_is_not_double_prefixed():
    err = normalize_block_error("planner blocked: تعذّر", "", blocked=True,
                                classify=_fake_classify)
    assert err.lower().count("planner blocked") == 1


def test_specific_cause_is_preserved_not_overwritten():
    """A reason that already classifies to a MORE specific planner cause must be
    left untouched so its dedicated corrective retry keeps firing (this is what
    the reclassify/cascade consumers key on)."""
    specific = "plan_verify_failed: cites file(s) that do not exist: Foo.cs"
    err = normalize_block_error(specific, "", blocked=True, classify=_fake_classify)
    assert err == specific
    assert _fake_classify(err) == "plan_hallucinated_files"


def test_not_blocked_is_unchanged():
    """The non-blocked plan_error path must be byte-for-byte the old behaviour."""
    assert normalize_block_error("some analyzer prose", "", blocked=False,
                                 classify=_fake_classify) == "some analyzer prose"


def test_empty_reason_blocked_falls_back_to_marker():
    err = normalize_block_error("", "", blocked=True, classify=_fake_classify)
    assert _fake_classify(err) == "planner_blocked"


# ── integration: real classifier + the two downstream consumers ─────────────
# Skipped when the heavy pipeline chain can't import (old local interpreter);
# runs in CI (py3.11) to pin the real end-to-end attribution.
def _pipe():
    return pytest.importorskip("v2.orchestration.spec_pipeline_v2")


def test_integration_real_classifier_attributes_planner_blocked():
    sp = _pipe()
    err = normalize_block_error(_ARABIC_BLOCK, _ARABIC_BLOCK, blocked=True,
                                classify=sp._classify_failure_cause)
    assert sp._classify_failure_cause(err) == "planner_blocked"
    # and the budget-exhaustion variant
    err2 = normalize_block_error(_BUDGET_BLOCK, "", blocked=True,
                                 classify=sp._classify_failure_cause)
    assert sp._classify_failure_cause(err2) == "planner_blocked"


def test_integration_real_classifier_preserves_hallucinated_files():
    sp = _pipe()
    specific = "plan_verify_failed: cites file(s) that do not exist: Foo.cs"
    err = normalize_block_error(specific, "", blocked=True,
                                classify=sp._classify_failure_cause)
    assert sp._classify_failure_cause(err) == "plan_hallucinated_files"


def test_integration_cascade_abort_now_counts_planner_block_streak():
    """fable item 2: with the block now classifying `planner_blocked` (a KNOWN
    cause), a repeated-block streak is countable by cascade-abort instead of
    being skipped as 'unknown'. Pins the intended retry-budget-saving change via
    the whole-result classifier the cascade path uses."""
    sp = _pipe()
    err = normalize_block_error(_BUDGET_BLOCK, _BUDGET_BLOCK, blocked=True,
                                classify=sp._classify_failure_cause)
    todo_result = {
        "ok": False,
        "error": err,
        "milestones": [{"ok": False, "error": err}],
    }
    assert sp._classify_todo_result_cause(todo_result) == "planner_blocked"


def test_integration_sibling_pr_reclassify_leaves_prose_block_visible():
    """2026-09-28 (founder call): REVERSES the 2026-09-16 widening. A prose planner
    BLOCK ("couldn't confirm which file implements X") is a REAL gap, NOT a
    no-change — laundering it into "complete" behind a same-project sibling PR hid
    the CoachAI Ask/Explain/Quiz mode-buttons miss (spec_10bd5987). Now only a TRUE
    empty plan is softened; a prose block stays FAILED and visible."""
    sp = _pipe()
    err = normalize_block_error(_ARABIC_BLOCK, _ARABIC_BLOCK, blocked=True,
                                classify=sp._classify_failure_cause)
    results = [
        {"ok": False, "project_id": "p1", "error": err},
        {"ok": True, "project_id": "p1", "pr_url": "https://x/pr/1"},
    ]
    n = sp.reclassify_empty_plan_with_sibling_pr(results)
    assert n == 0                                          # prose block is NOT laundered
    assert results[0].get("ok") is False                  # stays a real, visible failure


def test_integration_sibling_pr_reclassify_still_softens_true_empty_plan():
    """The legit case is preserved: a genuinely EMPTY plan (over-decomposed
    milestone, the sibling shipped the change) is still softened to no-change."""
    sp = _pipe()
    results = [
        {"ok": False, "project_id": "p1",
         "error": "planner_emitted_empty_plan: machine_plan has no files_to_modify"},
        {"ok": True, "project_id": "p1", "pr_url": "https://x/pr/1"},
    ]
    assert sp.reclassify_empty_plan_with_sibling_pr(results) == 1
    assert results[0].get("ok") is True and results[0].get("no_changes") is True
