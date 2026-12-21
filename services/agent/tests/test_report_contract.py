"""4-status report contract (A2, 2026-07-13).

Every terminal milestone write maps to exactly one routable report status.
"""
from __future__ import annotations

from v2.report_contract import (
    BLOCKED,
    DONE,
    DONE_WITH_CONCERNS,
    NEEDS_CONTEXT,
    classify_report,
    record_report,
)


# ── classifier ─────────────────────────────────────────────────────────
def test_clean_complete_is_done():
    assert classify_report("complete") == DONE


def test_failed_and_cancelled_are_blocked():
    assert classify_report("failed", error="boom") == BLOCKED
    assert classify_report("cancelled") == BLOCKED


def test_awaiting_user_is_needs_context_even_if_planning():
    # NEEDS_CONTEXT wins regardless of the raw status (parked, not terminal).
    assert classify_report("planning", awaiting_user_input=True) == NEEDS_CONTEXT
    assert classify_report("complete", awaiting_user_input=True) == NEEDS_CONTEXT


def test_complete_with_caveats_is_done_with_concerns():
    assert classify_report("complete", no_diff=True) == DONE_WITH_CONCERNS
    assert classify_report("complete", error="tests skipped") == DONE_WITH_CONCERNS
    assert classify_report("complete", gated_unverified=True) == DONE_WITH_CONCERNS
    assert classify_report("complete", exec_status="partial") == DONE_WITH_CONCERNS
    assert classify_report("skipped") == DONE_WITH_CONCERNS


def test_non_terminal_status_is_not_a_report():
    assert classify_report("planning") is None
    assert classify_report("executing") is None
    assert classify_report("generating") is None


# ── emit ────────────────────────────────────────────────────────────────
def test_record_report_emits_stage_outcome(monkeypatch):
    from observability import pipeline_events as pe
    seen = []
    monkeypatch.setattr(pe, "record", lambda kind, **kw: seen.append((kind, kw)))

    record_report(report_status=BLOCKED, stage="execution",
                  spec_id="s1", milestone_id="m1", detail={"x": 1})
    assert len(seen) == 1
    kind, kw = seen[0]
    assert kind == pe.KIND_STAGE_OUTCOME
    assert kw["ok"] is False  # BLOCKED is not ok
    assert kw["detail"]["report_status"] == BLOCKED
    assert kw["detail"]["milestone_id"] == "m1"
    assert kw["detail"]["x"] == 1


def test_record_report_ok_flag_by_status(monkeypatch):
    from observability import pipeline_events as pe
    seen = []
    monkeypatch.setattr(pe, "record", lambda kind, **kw: seen.append(kw))
    for st in (DONE, DONE_WITH_CONCERNS, NEEDS_CONTEXT):
        record_report(report_status=st, stage="execution", milestone_id="m")
    assert all(kw["ok"] is True for kw in seen)


def test_record_report_noop_on_none(monkeypatch):
    from observability import pipeline_events as pe
    seen = []
    monkeypatch.setattr(pe, "record", lambda kind, **kw: seen.append(kw))
    record_report(report_status=None, stage="execution", milestone_id="m")
    assert seen == []
