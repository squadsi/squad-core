"""Regression for the 2026-06-09 customer-facing error leak fixes.

Background
==========
Three customer-message renderers used to slice the raw internal error
string directly into the WhatsApp/Slack/Telegram bubble:
  - spec_pipeline_v2.py:5940 — "code committed but PR didn't open"
  - spec_pipeline_v2.py:6020 — mixed/full-failure per-milestone error
  - spec_pipeline.py:8353  — _render_failure_singleton

Customers saw strings like:
  - "Analysis produced no output"
  - "customer_summary_engineering_changelog: planner emitted forbidden
    engineering tokens (violations=3): file_path:'docs/...', ..."
  - "planner_emitted_empty_plan: machine_plan has no files_to_modify..."

The fix adds `scrub_error_for_customer(err)` which classifies the
error against `_CASCADE_CAUSE_PATTERNS` and returns the matching
human-readable copy from `_CASCADE_CUSTOMER_BLURB`. Unknown causes
fall through to a generic "didn't land — send again" rather than
leaking the raw string.

These tests pin the contract: every known internal failure string
maps to plain prose, and unknown strings never leak.
"""
from __future__ import annotations

import inspect


def test_scrubber_handles_analysis_no_output():
    from v2.orchestration.spec_pipeline_v2 import scrub_error_for_customer
    msg = scrub_error_for_customer("Analysis produced no output")
    assert "Analysis produced no output" not in msg
    assert msg  # non-empty
    assert msg[0].islower() or msg[0].isupper()  # plain prose


def test_scrubber_handles_engineering_tokens_leak():
    from v2.orchestration.spec_pipeline_v2 import scrub_error_for_customer
    raw = (
        "customer_summary_engineering_changelog: planner emitted "
        "forbidden engineering tokens in customer_summary "
        "(violations=3): file_path:'docs/COACHING_TABLE_DESIGN_REF', "
        "db_table_name:'ACA_DEF_Coaching'. This summary would render "
        "as a changelog for the customer; chain-walking to the next "
        "model."
    )
    msg = scrub_error_for_customer(raw)
    # NONE of the internal tokens or file paths appear in the customer
    # bubble. This is the whole point of the scrubber.
    assert "customer_summary_engineering_changelog" not in msg
    assert "ACA_DEF_Coaching" not in msg
    assert "docs/COACHING_TABLE_DESIGN_REF" not in msg
    assert "chain-walking" not in msg
    assert "file_path:" not in msg
    assert "db_table_name:" not in msg


def test_scrubber_handles_planner_empty_plan():
    from v2.orchestration.spec_pipeline_v2 import scrub_error_for_customer
    raw = (
        "planner_emitted_empty_plan: machine_plan has no "
        "files_to_modify, files_to_create, or files_to_delete and the "
        "planner did not raise NO_CHANGES_NEEDED / ASK_USER / BLOCKED. "
        "This is a research-only or placeholder output that shouldn't "
        "have reached planning."
    )
    msg = scrub_error_for_customer(raw)
    assert "planner_emitted_empty_plan" not in msg
    assert "machine_plan" not in msg
    assert "files_to_modify" not in msg
    assert "NO_CHANGES_NEEDED" not in msg


def test_scrubber_handles_plan_parse_failed():
    from v2.orchestration.spec_pipeline_v2 import scrub_error_for_customer
    raw = (
        "PLAN_PARSE_FAILED: plan text contains a `Changes:` block but "
        "the file-path parser extracted zero paths. Refusing to execute "
        "with an empty allow-list — this would bypass the plan-completion "
        "gate."
    )
    msg = scrub_error_for_customer(raw)
    assert "PLAN_PARSE_FAILED" not in msg
    assert "allow-list" not in msg
    assert "Changes:" not in msg


def test_scrubber_handles_stall_sweep():
    from v2.orchestration.spec_pipeline_v2 import scrub_error_for_customer
    raw = "no heartbeat in `executing` for >30 min — sweep marked failed"
    msg = scrub_error_for_customer(raw)
    assert "heartbeat" not in msg
    assert "sweep" not in msg
    assert "executing" not in msg


def test_scrubber_handles_unknown_falls_through_generic():
    """An unrecognized error must NOT leak the raw string. Generic
    safe copy."""
    from v2.orchestration.spec_pipeline_v2 import scrub_error_for_customer
    raw = "internal:something_weird:component=X:fn=Y:line=42"
    msg = scrub_error_for_customer(raw)
    assert "internal:" not in msg
    assert "component=" not in msg
    assert "fn=" not in msg
    assert "line=" not in msg


def test_scrubber_handles_empty_input():
    from v2.orchestration.spec_pipeline_v2 import scrub_error_for_customer
    assert scrub_error_for_customer("") != ""
    assert scrub_error_for_customer("   ") != ""
    assert scrub_error_for_customer(None) != ""  # type: ignore[arg-type]


def test_three_leak_sites_use_scrubber():
    """Source-level pin: the three known leak sites must reference
    `scrub_error_for_customer`. If a refactor regresses any of them
    back to raw `err[:200]`, this test catches it before prod.
    Source-level so immune to sys.modules pollution.
    """
    from v2.orchestration import spec_pipeline, spec_pipeline_v2

    v2_src = inspect.getsource(spec_pipeline_v2)
    p_src = inspect.getsource(spec_pipeline)

    # spec_pipeline_v2.py — the two leak sites in _format_todo_preview_message
    # are both within the same function. Pin that the function uses the scrubber.
    assert "scrub_error_for_customer" in v2_src, (
        "spec_pipeline_v2.py no longer references scrub_error_for_customer — "
        "raw internal errors will leak to the customer message again."
    )

    # _format_todo_preview_message specifically
    fn_src = inspect.getsource(spec_pipeline_v2._format_todo_preview_message)
    # The "code committed but PR didn't open" branch
    assert "scrub_error_for_customer" in fn_src, (
        "_format_todo_preview_message no longer scrubs errors before "
        "rendering — the mixed-failure branch will leak again."
    )
    # No `err[:200]` style raw slice should remain in the customer-rendered
    # paths (other contextual uses of err[:N] elsewhere in the file are fine).
    # We scope this check to the function body only.
    assert "err[:200]" not in fn_src and "_short(err, 200)" not in fn_src, (
        "_format_todo_preview_message still slices raw err for the customer. "
        "Replace with scrub_error_for_customer(err)."
    )

    # spec_pipeline.py — _render_failure_singleton
    ren_src = inspect.getsource(spec_pipeline._render_failure_singleton)
    assert "scrub_error_for_customer" in ren_src, (
        "_render_failure_singleton no longer scrubs errors — the final "
        "spec summary will leak raw internal codes again."
    )


def test_classify_failure_cause_recognizes_new_patterns():
    """Pin that the new pattern groups (analyzer_empty,
    planner_summary_dirty, analyzer_gate_blocked, stalled) are wired
    into _CASCADE_CAUSE_PATTERNS. Else the scrubber would fall through
    to the generic blurb for every analyzer/planner failure.
    """
    from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause
    assert _classify_failure_cause("Analysis produced no output") == "analyzer_empty"
    assert _classify_failure_cause(
        "customer_summary_engineering_changelog: ..."
    ) == "planner_summary_dirty"
    assert _classify_failure_cause("analysis too short (178 chars, min 500)") == "analyzer_gate_blocked"
    # `heartbeat_stall` is the older sibling group that matches first
    # in the list (existing pattern); `stalled` is the new group we
    # added. Both are valid — what matters is the classification doesn't
    # fall through to `unknown` and leak the raw string.
    assert _classify_failure_cause(
        "no heartbeat in `executing` for >30 min"
    ) in {"heartbeat_stall", "stalled"}
