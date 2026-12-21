"""Regression for the 2026-06-09 sweep-failure root-cause persistence.

Before this fix
===============
When the stall sweep flipped a milestone to `failed`, the milestone's
`data.last_error` got set to:
    "no heartbeat in `executing` for >30 min — sweep marked failed"
…and that was the only signal in the admin panel. Ops triage had no
idea WHAT the engine was last doing (which model, which stage, was
output_tokens still landing, was it stuck in a tool loop).

After
=====
`resumer._mark_failed` now calls `_last_executor_signal(mid)` first.
That helper reads the costs table for the last 60 minutes for this
milestone's project, takes the most recent row, and writes:
    data.last_executor_signal = {
      "last_stage":         "planning",
      "last_model":         "openai/deepseek-v4-pro",
      "last_ts":            "2026-06-09T07:35:42.123456Z",
      "last_output_tokens": 0,
      "calls_60min":        12,
    }

This survives the sweep and is queryable in the admin panel.
"""
from __future__ import annotations

import inspect


def test_mark_failed_calls_last_executor_signal_helper():
    """Source-level pin: _mark_failed must call _last_executor_signal
    BEFORE update_milestone_status. Otherwise the signal lookup runs
    against a row that's already been mutated and may miss the
    pre-failure context."""
    from v2.orchestration import resumer
    src = inspect.getsource(resumer._mark_failed)

    assert "_last_executor_signal" in src, (
        "_mark_failed no longer calls _last_executor_signal — sweep "
        "failures will have no root-cause context in the admin panel. "
        "See test_resumer_last_executor_signal.py."
    )
    # Ordering check: signal CALL (not docstring mention) should appear
    # before the status UPDATE call. Use the actual call markers `(` to
    # skip docstring references.
    sig_idx = src.find("_last_executor_signal(")
    update_idx = src.find("update_milestone_status(")
    assert sig_idx >= 0, "no actual call to _last_executor_signal — only a docstring mention"
    assert update_idx >= 0, "no actual call to update_milestone_status"
    assert sig_idx < update_idx, (
        "_last_executor_signal must be called BEFORE "
        "update_milestone_status — otherwise we may snapshot the row "
        "after it's been mutated by the failure write."
    )


def test_last_executor_signal_writes_to_data_last_executor_signal():
    """Pin the JSONB key name. The admin panel reads
    `data.last_executor_signal` so a typo / rename here makes the
    panel look empty."""
    from v2.orchestration import resumer
    src = inspect.getsource(resumer._mark_failed)
    assert '"last_executor_signal"' in src or "'last_executor_signal'" in src, (
        "_mark_failed no longer writes `last_executor_signal` into "
        "milestone.data. The admin panel reads this key."
    )


def test_last_executor_signal_query_bounded():
    """The signal-lookup query must be bounded — both a time window
    AND a row LIMIT — so a sweeper doesn't accidentally scan all
    costs for the tenant."""
    from v2.orchestration import resumer
    src = inspect.getsource(resumer._last_executor_signal)

    # Time window — `interval 'N minutes'` clause
    assert "interval" in src and "minutes" in src, (
        "_last_executor_signal SQL no longer has a time-window filter. "
        "Without it the helper can read the entire costs table for the "
        "project — slow + memory hungry."
    )
    # Row cap
    assert "LIMIT" in src, (
        "_last_executor_signal SQL no longer has a LIMIT — could scan "
        "thousands of cost rows per sweep tick."
    )


def test_last_executor_signal_never_raises():
    """The helper is best-effort — it must never raise. If the costs
    table lookup fails the sweep must still mark the row failed (a
    stale failed row is better than a forever-executing one)."""
    from v2.orchestration import resumer
    src = inspect.getsource(resumer._last_executor_signal)
    # Must have a try/except that returns {} on failure
    assert "try:" in src and "except" in src, (
        "_last_executor_signal must wrap its DB read in try/except. "
        "A raise here blocks the sweep from marking stuck milestones failed."
    )
    assert "return {}" in src, (
        "_last_executor_signal must return {} on failure (so the caller "
        "skips the signal write and proceeds to mark failed)."
    )


def test_stall_sweep_excludes_parked_awaiting_user_input():
    """2026-09-09: a spec PARKED awaiting the customer's answer (planner_park
    stamps data.awaiting_user_input=true WHERE status='planning', releases the
    claim, nulls heartbeat_at) looked exactly like a dead planner. The stall
    sweep was mislabelling it `heartbeat_stall` and failing it (spec_98b4aee9).
    The planning/pending/intake branch must exclude it so the 6h
    SPEC_AWAITING_PLANNER_ANSWER timeout owns the wait/cancel UX. (Only that
    branch — a true marker on an 'executing' row is stale and must not
    immortalise a genuinely dead executor.)"""
    from v2.orchestration import resumer
    src = inspect.getsource(resumer._sweep_stalled_milestones)
    assert "COALESCE(m.data->>'awaiting_user_input', '') <> 'true'" in src, (
        "_sweep_stalled_milestones must exclude data.awaiting_user_input in the "
        "planning/pending/intake branch (mirroring the retry_requested guard) — "
        "else a parked spec awaiting the customer gets failed as a dead zombie."
    )
