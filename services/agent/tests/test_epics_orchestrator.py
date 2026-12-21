"""test_epics_orchestrator — M3.2 pure phase-loop decisions.

Budget ceiling, repo-disjoint dispatch selection (never co-dispatch two specs in
the same repo → 8 PM merge conflict), and phase-status rollup (a blocked/failed/
partial spec blocks the phase).
"""
from v2.epics.orchestrator import (
    budget_ok,
    epic_done,
    phase_status_from_specs,
    pick_active_phase,
    select_dispatchable,
)


def test_pick_active_phase_is_lowest_incomplete():
    phases = [
        {"order_idx": 0, "status": "complete"},
        {"order_idx": 1, "status": "active"},
        {"order_idx": 2, "status": "planned"},
    ]
    assert pick_active_phase(phases)["order_idx"] == 1
    assert pick_active_phase([{"order_idx": 0, "status": "complete"}]) is None
    assert pick_active_phase([]) is None


def test_epic_done():
    assert epic_done([{"status": "complete"}, {"status": "complete"}]) is True
    assert epic_done([{"status": "complete"}, {"status": "active"}]) is False
    assert epic_done([]) is False


def test_budget_ok():
    assert budget_ok(0, None) is True           # no ceiling
    assert budget_ok(9999, 0) is True           # 0 = unbounded
    assert budget_ok(500, 1000) is True
    assert budget_ok(1000, 1000) is False       # at ceiling
    assert budget_ok(1200, 1000) is False


def test_select_dispatchable_respects_cap_and_in_flight():
    specs = [{"status": "planned", "repo": f"r{i}"} for i in range(5)]
    picked = select_dispatchable(specs, cap=2, in_flight=0)
    assert len(picked) == 2
    picked = select_dispatchable(specs, cap=2, in_flight=1)
    assert len(picked) == 1
    picked = select_dispatchable(specs, cap=2, in_flight=2)
    assert picked == []


def test_select_dispatchable_is_repo_disjoint():
    specs = [
        {"status": "planned", "repo": "same"},
        {"status": "planned", "repo": "same"},   # collides → deferred
        {"status": "planned", "repo": "other"},
    ]
    picked = select_dispatchable(specs, cap=3, in_flight=0)
    repos = [p["repo"] for p in picked]
    assert repos == ["same", "other"]            # only one from 'same'


def test_select_dispatchable_skips_non_planned():
    specs = [
        {"status": "dispatched", "repo": "a"},
        {"status": "merged", "repo": "b"},
        {"status": "planned", "repo": "c"},
    ]
    picked = select_dispatchable(specs, cap=5, in_flight=0)
    assert [p["repo"] for p in picked] == ["c"]


def test_select_dispatchable_no_repo_specs_are_independent():
    specs = [{"status": "planned", "repo": ""} for _ in range(3)]
    picked = select_dispatchable(specs, cap=3, in_flight=0)
    assert len(picked) == 3   # no repo → no collision constraint


def test_phase_status_rollup():
    assert phase_status_from_specs([]) == "planned"
    assert phase_status_from_specs(["merged", "merged"]) == "complete"
    assert phase_status_from_specs(["merged", "pr_open"]) == "active"
    assert phase_status_from_specs(["merged", "blocked"]) == "blocked"
    assert phase_status_from_specs(["dispatched", "failed"]) == "blocked"
    assert phase_status_from_specs(["merged", "partial_success"]) == "blocked"
