"""test_planner_empty_plan_fixes.py — the two planner_emitted_empty_plan fixes.

Fix 2 (message): the empty-plan failure must classify to planner_blocked (an
honest, non-blame-shifting customer message) instead of falling through to the
generic "didn't land — send the task again" (prod spec_db2779).
Fix 1 (root): the auto-retry directive must demand a concrete plan OR a proper
terminal marker so the planner doesn't emit an empty plan again.
"""
from __future__ import annotations

from v2.orchestration.spec_pipeline_v2 import (
    _classify_failure_cause,
    _retry_feedback,
    scrub_error_for_customer,
)

_EMPTY_PLAN = (
    "planner_emitted_empty_plan: machine_plan has no files_to_modify, "
    "files_to_create, or files_to_delete and the planner did not raise "
    "NO_CHANGES_NEEDED / ASK_USER / BLOCKED. This is a research-only or "
    "placeholder output that shouldn't have reached planning."
)


# ── Fix 2: classification + honest copy ────────────────────────────
def test_empty_plan_classifies_planner_blocked():
    assert _classify_failure_cause(_EMPTY_PLAN) == "planner_blocked"


def test_empty_plan_classifies_even_without_codename():
    # code-name stripped, only the human phrase survives → still classified
    assert _classify_failure_cause("machine_plan has no files to change") == "planner_blocked"
    assert _classify_failure_cause("research-only or placeholder output") == "planner_blocked"


def test_scrub_gives_honest_planner_message_not_generic():
    msg = scrub_error_for_customer(_EMPTY_PLAN)
    # NOT the generic "didn't land — send the task again" fallback
    assert "didn't land on our end" not in msg
    # honest: a Squad-side problem, not blaming the customer's request
    assert "squad-side problem" in msg.lower()


def test_generic_still_used_for_truly_unknown():
    # final-msg-clarity (2026-10-21): the generic copy is an honest reason +
    # next step — never "didn't land — send it again / rephrase it".
    msg = scrub_error_for_customer("some totally novel error xyz")
    assert "couldn't be completed automatically" in msg
    assert "didn't land" not in msg and "send" not in msg.lower() and "rephras" not in msg.lower()


# ── Fix 1: retry directive demands a concrete plan ─────────────────
def test_retry_feedback_targets_empty_plan():
    fb = _retry_feedback(2, _EMPTY_PLAN)
    assert "EMPTY" in fb
    assert "NO_CHANGES_NEEDED" in fb and "ASK_USER" in fb and "BLOCKED" in fb
    assert "concrete" in fb.lower()


def test_retry_feedback_directs_atlas_localization(tmp_path=None):
    # 2026-08-11 (Acme/Fireflies): the planner emitted a placeholder because
    # it never LOCALIZED the named entities. The retry must direct atlas-tool
    # localization + a SPECIFIC blocked path (not a generic placeholder).
    fb = _retry_feedback(2, _EMPTY_PLAN)
    assert "atlas_lookup" in fb and "LOCALIZE" in fb
    assert "already" in fb.lower() and "specific" in fb.lower()


def test_retry_feedback_empty_on_first_attempt():
    assert _retry_feedback(1, _EMPTY_PLAN) == ""


def test_retry_feedback_zero_file_branch_intact():
    fb = _retry_feedback(2, "EXECUTOR_ZERO_FILE_CHANGE: wrote 0 files")
    assert "0 files" in fb and "EDIT files" in fb


# ── Fix 3: empty-plan-with-sibling-PR ⇒ no-change (prod spec_963d4224) ──
from v2.orchestration.spec_pipeline_v2 import reclassify_empty_plan_with_sibling_pr  # noqa: E402


def test_empty_plan_softened_when_sibling_pr_shipped():
    ms = [
        {"project_id": "v1", "ok": True, "pr_url": "https://github.com/o/r/pull/239"},
        {"project_id": "v1", "ok": False, "error": _EMPTY_PLAN, "pr_url": ""},
    ]
    n = reclassify_empty_plan_with_sibling_pr(ms)
    assert n == 1
    assert ms[1]["ok"] is True and ms[1]["no_changes"] is True and ms[1]["error"] == ""


def test_empty_plan_NOT_softened_without_sibling_pr():
    ms = [{"project_id": "v1", "ok": False, "error": _EMPTY_PLAN, "pr_url": ""}]
    assert reclassify_empty_plan_with_sibling_pr(ms) == 0
    assert ms[0]["ok"] is False  # still a real failure — nothing shipped


def test_reclassify_ignores_other_failure_causes():
    ms = [
        {"project_id": "v1", "ok": True, "pr_url": "https://github.com/o/r/pull/1"},
        {"project_id": "v1", "ok": False, "error": "clone failed: repo missing"},
    ]
    assert reclassify_empty_plan_with_sibling_pr(ms) == 0  # not planner_blocked


def test_reclassify_never_raises_on_garbage():
    assert reclassify_empty_plan_with_sibling_pr([None, "x", {}]) == 0
