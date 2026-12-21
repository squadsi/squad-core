"""Planning has its own (lower) agentic round cap (cost, 2026-07-14).

Prod cost audit: planning is the top output-token consumer (~$12/50-spec
window) and its rounds balloon on hard/failing todos — 60-100 planning
rounds on a SINGLE todo (20-round analysis cap × retries × chain-walk).
Planning needs less exploration than deep analysis (discovery already
localizes), so it gets a separate env-tunable cap SQ_PLANNER_MAX_ROUNDS
(default 14, aligned with SQ_DIAGNOSIS_MAX_ROUNDS). This test pins the cap
resolution used at the single chokepoint in run_unified_analysis.
"""
from __future__ import annotations

import os


def _cap(task_type: str, incoming: int) -> int:
    """Mirror of the resolution embedded in run_unified_analysis so the
    policy is unit-testable without standing up the whole agent."""
    max_rounds = incoming
    if task_type == "planning":
        try:
            _pcap = int(os.getenv("SQ_PLANNER_MAX_ROUNDS", "14") or 14)
        except Exception:
            _pcap = 14
        max_rounds = min(max_rounds, max(4, _pcap))
    return max_rounds


def test_planning_capped_to_14_by_default(monkeypatch):
    monkeypatch.delenv("SQ_PLANNER_MAX_ROUNDS", raising=False)
    assert _cap("planning", 20) == 14   # the 20 analysis default is bounded
    assert _cap("planning", 10) == 10   # never RAISES a lower caller value


def test_other_task_types_untouched(monkeypatch):
    monkeypatch.setenv("SQ_PLANNER_MAX_ROUNDS", "8")
    assert _cap("analysis", 20) == 20
    assert _cap("discovery", 30) == 30
    assert _cap("execution", 20) == 20


def test_env_override_and_floor(monkeypatch):
    monkeypatch.setenv("SQ_PLANNER_MAX_ROUNDS", "10")
    assert _cap("planning", 20) == 10
    # a nonsense/too-low value is floored at 4 so planning can't be starved
    monkeypatch.setenv("SQ_PLANNER_MAX_ROUNDS", "1")
    assert _cap("planning", 20) == 4
    monkeypatch.setenv("SQ_PLANNER_MAX_ROUNDS", "notanint")
    assert _cap("planning", 20) == 14  # bad value → default


def test_source_has_the_cap_at_the_chokepoint():
    import inspect

    from v2.agents import unified
    src = inspect.getsource(unified.run_unified_analysis)
    assert 'if task_type == "planning":' in src
    assert "SQ_PLANNER_MAX_ROUNDS" in src
    # it must clamp DOWN (min), never widen the loop
    assert "min(max_rounds" in src
