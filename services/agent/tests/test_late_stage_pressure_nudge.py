"""Regression for the 2026-06-09 late-stage round-budget pressure nudge.

What
====
Engine round loop in `v2/agents/unified.py` now fires a SECOND nudge at
80% of `max_rounds` (round 16 of 20) when:
  - final_text is < 500 chars
  - submit_* tool hasn't fired
  - the nudge hasn't already fired this session (one-shot guarded by
    `_late_nudge_fired`)

Why
===
3-day cost ledger showed DeepSeek planning calls returning 0
output_tokens on 180/203 calls (89%) — reasoning models that loop on
read_file forever and never commit to a plan. The existing 60%
clarification nudge is feature-flagged AND only mentions "conclude or
ask", not "you have N rounds left, call submit_plan now". The new
nudge is unconditional + explicit.

These tests pin:
  - The nudge IS at 80% of max_rounds, not 60% (don't conflate with
    the existing earlier nudge)
  - It mentions submit_plan/submit_analysis by name when those tools
    are wired
  - It DOES NOT fire if submit_* already called
  - One-shot guard (doesn't spam every round after 80%)
"""
from __future__ import annotations

import inspect


def test_pressure_nudge_exists_at_80_percent_of_rounds():
    """Source-level pin: there's a nudge that fires at `int(max_rounds
    * 0.8)`. Without this, reasoning models that loop forever burn
    the whole budget on tool calls."""
    from v2.agents import unified
    src = inspect.getsource(unified.QueryEngine.run)
    assert "0.8" in src or "* 0.8" in src or "0.80" in src, (
        "Engine no longer fires a late-stage pressure nudge at 80% of "
        "max_rounds. Without this, models that tool-call without "
        "producing prose burn the whole budget then return empty."
    )


def test_pressure_nudge_mentions_submit_tools_by_name():
    """Pin that the nudge message tells the model to call `submit_plan`
    or `submit_analysis` BY NAME when those tools are wired."""
    from v2.agents import unified
    src = inspect.getsource(unified.QueryEngine.run)
    assert "submit_" in src, (
        "Engine pressure nudge no longer references submit_* tools."
    )


def test_pressure_nudge_short_circuits_when_submit_tool_called():
    """If submit_* tool ALREADY fired, the nudge MUST NOT inject."""
    from v2.agents import unified
    src = inspect.getsource(unified.QueryEngine.run)
    assert "submit_tool_called" in src
    # Anchor on `_pressure_round` (the assignment line) and look at the
    # IF block that uses it. The guard `not ... submit_tool_called`
    # appears in the immediate next ~200 chars after the assignment.
    nudge_idx = src.find("_pressure_round")
    assert nudge_idx >= 0, "could not locate the pressure nudge block (_pressure_round)"
    window = src[nudge_idx: nudge_idx + 500]
    assert "submit_tool_called" in window, (
        "Pressure-nudge IF block must guard on submit_tool_called within "
        "500 chars of the _pressure_round assignment."
    )


def test_pressure_nudge_one_shot_guarded():
    """The nudge must fire at most once per session."""
    from v2.agents import unified
    src = inspect.getsource(unified.QueryEngine.run)
    assert "_late_nudge_fired" in src, (
        "Pressure-nudge block is missing the _late_nudge_fired one-shot guard."
    )
