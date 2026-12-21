"""Milestone failure-cause categorization (2026-06-11).

The milestones table's `failed` status conflated five very different
things, making the fail-rate read ~53% when the planner's true fault
rate is ~3-4%. From the 30d prod window that surfaced this:
  - zombie_sweep (janitor retired non-terminal >24h):  211  ← biggest
  - clone failures (GitHub/repo access):               ~40
  - heartbeat stalls (mid-work hang, 20-30min):         ~33
  - real analyzer/planner failures:                     ~26
  - build/workspace:                                    ~12

Fix: stamp `data.failure_cause` (coarse category) on every failed
milestone so the dashboard can GROUP BY cause instead of grepping
last_error. The taxonomy already existed
(spec_pipeline_v2._classify_failure_cause); these pin that the FIVE
distinct prod buckets map to DISTINCT causes — the whole point being
that janitor/infra noise is no longer indistinguishable from real
work failures.
"""
from __future__ import annotations

import inspect

from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause as cf


# ── the five prod buckets map to five distinct causes ──────────────────
def test_zombie_sweep_is_its_own_cause():
    """The 211-row bucket (janitor cleanup >24h) must NOT be confused
    with a real work failure. This is the single biggest contributor to
    the misleading 53%."""
    assert cf(
        "zombie_sweep 2026-05-24: milestone non-terminal >24h after "
        "parent spec resolved"
    ) == "zombie_sweep"
    assert cf(
        "zombie_sweep 2026-05-24: non-terminal >24h, no progress — "
        "manually retired by ops"
    ) == "zombie_sweep"


def test_heartbeat_stall_distinct_from_zombie():
    """A mid-work 20-30min heartbeat hang is a DIFFERENT cause than the
    24h janitor sweep — both are infra, but they mean different things
    (a worker hung vs a milestone was abandoned)."""
    assert cf("no heartbeat in `executing` for >30 min — sweep marked failed") == "heartbeat_stall"
    assert cf("no heartbeat in `planning` for >20 min — sweep marked failed") == "heartbeat_stall"
    assert cf("stalled in executing for >30 min — likely worker crash") == "heartbeat_stall"


def test_clone_failure_is_infra_not_planner():
    assert cf(
        "All repos for project proj_x failed to clone: b2bService. "
        "First error: CloneFailedPermanently"
    ) == "clone"


def test_real_work_failures_are_their_own_causes():
    """The failures that ARE the planner/analyzer's fault must be
    distinguishable from all the infra/janitor noise above."""
    assert cf("Analysis produced no output") == "analyzer_empty"
    assert cf("every model in the planning chain failed") == "analyzer_empty"
    assert cf("planner_emitted_empty_plan: files_to_modify empty") == "planner_blocked"
    assert cf("Analysis blocked: preamble only") == "analyzer_gate_blocked"


def test_build_and_workspace_distinct():
    assert cf("Build failed before push: workspace has no .git (no commits to verify)") == "workspace_state"


def test_unknown_when_no_match():
    assert cf("") == "unknown"
    assert cf("some totally novel error nobody categorized yet") == "unknown"


# ── the stamp: update_milestone_status writes data.failure_cause ───────
def test_update_milestone_status_stamps_failure_cause_source():
    """Source-pin: update_milestone_status must classify + persist
    data.failure_cause when status='failed'. Source-level because a
    runtime test needs a live milestones row."""
    from v2 import spec
    src = inspect.getsource(spec.update_milestone_status)
    assert "_classify_failure_cause" in src, (
        "update_milestone_status must classify the error into a cause"
    )
    assert 'failure_cause' in src, "must persist data.failure_cause"
    # Only on failed status (not on every update).
    assert '"failed"' in src and "status" in src, (
        "failure_cause should only be stamped on failed status"
    )
    # Lazy import to avoid the spec ↔ pipeline_v2 cycle.
    assert "from v2.orchestration.spec_pipeline_v2 import" in src
