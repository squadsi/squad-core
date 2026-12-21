"""test_spec_auto_review — the automated spec-review judge.

Pins the pure deterministic verdict (assess_spec) against the exact Squad-defect
classes the 40-spec audit found (SQUAD_40SPEC_REVIEW_2026-08-11): false-complete,
no-behavioural-proof, recurrence, honest no-change, hard failure — plus the
recurrence fingerprint matcher and the flag gate.
"""
import json

from v2.spec_auto_review import assess_spec, is_recurrence

_PR = [{"status": "complete", "pr_url": "https://github.com/o/r/pull/1"}]


# ── false-complete (the dominant defect) ─────────────────────────────────────
def test_completed_but_shipped_nothing_is_false_complete():
    v = assess_spec({"state": "completed"}, [{"status": "complete"}])
    assert v["rate"] == 2 and "false_complete_no_pr" in v["signals"]
    assert v["didimprove"] is True


def test_completed_but_a_milestone_failed():
    v = assess_spec({"state": "completed"},
                    [{"status": "failed", "pr_url": "https://x/pull/1"}])
    assert v["rate"] == 2 and "false_complete_failed_milestone" in v["signals"]


def test_completed_but_milestone_blocked_marker():
    v = assess_spec({"state": "completed"},
                    [{"status": "complete", "pr_url": "https://x/pull/1",
                      "data": {"last_error": "planner_emitted_empty_plan: ..."}}])
    assert v["rate"] == 2
    assert any(s.startswith("blocked_milestone:") for s in v["signals"])


# ── no behavioural proof caps a clean completed at 3 ─────────────────────────
def test_completed_with_pr_but_no_proof_caps_at_3():
    an = json.dumps({"redgreen": {"0": {"confirmed": False},
                                  "1": {"confirmed": False}}})
    v = assess_spec({"state": "completed", "analysis": an}, _PR)
    assert v["rate"] == 3 and "no_behavioural_proof" in v["signals"]


def test_completed_with_pr_and_no_redgreen_info_is_4():
    v = assess_spec({"state": "completed"}, _PR)
    assert v["rate"] == 4 and v["signals"] == []


# ── hard states ──────────────────────────────────────────────────────────────
def test_failed_with_nothing_shipped_is_1():
    assert assess_spec({"state": "failed"}, [])["rate"] == 1


def test_cancelled_is_2():
    assert assess_spec({"state": "cancelled"}, [])["rate"] == 2


def test_honest_no_changes_is_4_and_not_didimprove():
    v = assess_spec({"state": "no_changes_needed"}, [])
    assert v["rate"] == 4 and v["didimprove"] is False


def test_partial_success_capped_at_3():
    assert assess_spec({"state": "partial_success"}, _PR)["rate"] == 3


# ── recurrence (Squad rebuilding instead of debugging root) ──────────────────
def test_recurrence_caps_rate_and_flags():
    v = assess_spec({"state": "completed"}, _PR, recurrence=True)
    assert v["rate"] == 2 and "recurrence" in v["signals"]


def test_is_recurrence_matches_same_tenant_near_identical_ask():
    cur = {"tenant_id": "t1",
           "user_message": "scorm course fails to launch black screen dashboard iframe proxy"}
    prior = [{"tenant_id": "t1", "state": "completed",
              "user_message": "scorm course fails to launch black screen dashboard iframe proxy content"}]
    assert is_recurrence(cur, prior) is True


def test_is_recurrence_ignores_other_tenants_and_unrelated():
    cur = {"tenant_id": "t1", "user_message": "scorm course fails to launch black screen"}
    # different tenant → not a recurrence
    assert is_recurrence(cur, [{"tenant_id": "t2", "state": "completed",
                                "user_message": "scorm course fails to launch black screen"}]) is False
    # same tenant but unrelated ask
    assert is_recurrence(cur, [{"tenant_id": "t1", "state": "completed",
                                "user_message": "add stripe subscription billing webhook renewal flow"}]) is False


def test_is_recurrence_only_counts_completed_priors():
    cur = {"tenant_id": "t1", "user_message": "tickets module replies timeline missing detail view"}
    # a prior that FAILED is not "Squad already fixed this" → not a recurrence
    assert is_recurrence(cur, [{"tenant_id": "t1", "state": "failed",
                                "user_message": "tickets module replies timeline missing detail view"}]) is False
