"""Red→green proof for the revise-contradiction guard.

Live defect (Example, 2026-08-20): the customer reported "GET v2/assigned-training
is missing SCORM courses" (a real Backend v1 bug) and re-submitted it 4+ times.
spec_28101f02 emitted a false NO_CHANGES_NEEDED ("already includes SCORM-as-course
entries…"); the customer REVISED with "it's a Backend v1 bug!"; the revise re-run
spec_ca3b9712 (supersedes_spec_id=spec_28101f02,
analysis.revision_feedback="it's a Backend v1 bug !") emitted the IDENTICAL false
no-change and silently completed as `no_changes_needed`.

Root: `analysis.revision_feedback` was a DEAD field — never consumed in execution.
This guard consumes it. RED before v2/agents/revise_contradiction_guard existed
(import error); GREEN after. The pure detector encodes exactly when a repeat
no-change on a revise re-run is known-wrong.
"""
from v2.agents.revise_contradiction_guard import (
    detect_contradicted_no_change,
    feedback_contradicts_no_change,
    spec_landed_any_change,
)

# The exact live evidence: an all-no-change todo result on the revise re-run.
_NO_CHANGE_MS = [{
    "ok": True, "no_diff": True, "branch": "", "pr_url": "", "files_changed": [],
    "no_diff_reason": ("NO_CHANGES_NEEDED: The assigned-training result already "
                       "includes SCORM-as-course entries alongside regular and "
                       "learning-path courses."),
}]
_LANDED_MS = [{
    "ok": True, "no_diff": False, "branch": "sq/fix-scorm",
    "pr_url": "https://github.com/x/y/pull/1", "files_changed": ["a.cs"],
}]
_REVISE_FB = "it’s a Backend v1 bug !"


# ── the defect reproduction: FIRES on the real evidence ──────────────────
def test_fires_on_real_spec_ca3b9712_evidence():
    fire, reason = detect_contradicted_no_change(_REVISE_FB, _NO_CHANGE_MS, [])
    assert fire is True
    assert "repeat no-change is not acceptable" in reason
    assert "Backend v1 bug" in reason  # the customer's words are echoed back


def test_fires_on_arabic_contradiction():
    fire, _ = detect_contradicted_no_change("لسا ما بيرجع الكورسات", _NO_CHANGE_MS, [])
    assert fire is True


# ── tight trigger: must NOT fire on the legitimate cases ─────────────────
def test_no_fire_without_revision_feedback():
    # Not a revise re-run at all — the field is empty.
    fire, _ = detect_contradicted_no_change("", _NO_CHANGE_MS, [])
    assert fire is False


def test_no_fire_on_benign_revise_feedback():
    # A revise that does NOT assert the behaviour is broken (scope/approach tweak).
    fire, _ = detect_contradicted_no_change(
        "please also translate the labels to Arabic", _NO_CHANGE_MS, [])
    assert fire is False


def test_no_fire_when_current_todo_landed_a_change():
    # The executor actually changed code this todo — no contradiction.
    fire, _ = detect_contradicted_no_change(_REVISE_FB, _LANDED_MS, [])
    assert fire is False


def test_no_fire_when_a_prior_todo_landed_a_change_spec_wide():
    # Something already shipped earlier in the spec → a later no-change is
    # plausibly legitimate; the guard is pinned spec-wide and must stay quiet.
    fire, _ = detect_contradicted_no_change(_REVISE_FB, _NO_CHANGE_MS, _LANDED_MS)
    assert fire is False


def test_no_fire_on_empty_milestones():
    # "no executable milestones" is not an executor no-change claim to contradict.
    fire, _ = detect_contradicted_no_change(_REVISE_FB, [], [])
    assert fire is False


# ── unit-level helpers ───────────────────────────────────────────────────
def test_feedback_contradiction_markers():
    assert feedback_contradicts_no_change("it's a bug!") is True
    assert feedback_contradicts_no_change("still doesn't work") is True
    assert feedback_contradicts_no_change("looks good, ship it") is False
    assert feedback_contradicts_no_change("") is False


def test_spec_landed_any_change():
    assert spec_landed_any_change(_LANDED_MS) is True
    assert spec_landed_any_change(_NO_CHANGE_MS) is False
    assert spec_landed_any_change([]) is False
    assert spec_landed_any_change([None, {"no_diff": True}]) is False
