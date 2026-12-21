"""test_discovery_no_affects_gate — discovery has no relevance gate.

PR1 (2026-05-21). The discovery tool gateway used to:
  (a) block every code read until a per_project_analysis
      classification existed (Phase 0), and
  (b) block reads into any project that classification marked
      affects=false.

So a blind, pre-investigation guess could permanently lock discovery
out of the project that actually held the answer — incident: a funnel
spec where the V1 backend (which has the entire funnel module) was
excluded as "old", and the spec was generated against an empty project.

New contract, pinned here: every CONNECTED workspace project is
readable from round 1. The only requirement on a read/search is that
it names a valid project_id. `affects` is a label, never a gate.
"""
from __future__ import annotations

from v2.agents.discovery.models import (
    DiscoveryFinding,
    DiscoveryReport,
    DiscoverySessionState,
    DiscoveryStep,
    ProjectInvolvement,
    WorkspaceProject,
)
from v2.agents.discovery.report_validator import validate_report
from v2.agents.discovery.tool_gateway import DiscoveryToolGateway


def _gateway(project_ids=("p1", "p2")) -> DiscoveryToolGateway:
    state = DiscoverySessionState(
        workspace_projects=[WorkspaceProject(id=p) for p in project_ids],
    )
    return DiscoveryToolGateway(tools=[], state=state)


# ── gateway: no relevance gate ──────────────────────────────────────


def test_read_allowed_into_any_connected_project_round_1():
    """No classification done, affected set empty — a read into a
    connected project is still allowed. Pre-fix this was blocked
    twice (Phase-0, then affects=false)."""
    gw = _gateway()
    assert gw.state.affected_project_ids == set()
    reason = gw._blocked_reason("read_file", {"project_id": "p2", "file_path": "a.py"})
    assert reason == "", reason


def test_search_allowed_into_any_connected_project():
    gw = _gateway()
    assert gw._blocked_reason("search_codebase", {"project_id": "p1", "query": "funnel"}) == ""


def test_read_without_project_id_is_blocked():
    gw = _gateway()
    assert "project_id" in gw._blocked_reason("read_file", {"file_path": "a.py"})


def test_read_into_unknown_project_is_blocked():
    gw = _gateway()
    reason = gw._blocked_reason("read_file", {"project_id": "ghost", "file_path": "a.py"})
    assert "unknown project_id" in reason


def test_atlas_tool_needs_no_project_id_and_no_classification():
    gw = _gateway()
    assert gw._blocked_reason("atlas_lookup", {}) == ""


def test_non_read_only_tool_still_blocked():
    gw = _gateway()
    assert "non-read-only" in gw._blocked_reason("write_file", {"project_id": "p1"})


# ── validator: grounding by reads, not by `affects` ─────────────────


def _state_with_reads(project_ids, read_files) -> DiscoverySessionState:
    s = DiscoverySessionState(
        workspace_projects=[WorkspaceProject(id=p) for p in project_ids],
    )
    s.read_files = set(read_files)
    return s


def test_validator_accepts_finding_in_non_affected_project():
    """A finding citing a file the agent READ is grounded — even when
    that project is marked affects=false in per_project_analysis."""
    state = _state_with_reads(["p1", "p2"], {"p2/repo/x.py"})
    state.affected_project_ids = {"p1"}
    report = DiscoveryReport(
        summary="found it",
        per_project_analysis=[
            ProjectInvolvement(project_id="p1", affects=True),
            ProjectInvolvement(project_id="p2", affects=False),
        ],
        findings=[DiscoveryFinding(text="bug here", file="p2/repo/x.py", lines="1-9")],
    )
    res = validate_report(report, state)
    assert res.ok, res.hard_errors


def test_validator_still_rejects_unread_file():
    state = _state_with_reads(["p1"], set())
    report = DiscoveryReport(
        summary="x",
        per_project_analysis=[ProjectInvolvement(project_id="p1", affects=True)],
        findings=[DiscoveryFinding(text="bug", file="p1/repo/x.py")],
    )
    res = validate_report(report, state)
    assert not res.ok
    assert any("unread file" in e for e in res.hard_errors)


def test_validator_rejects_plan_in_unknown_project():
    state = _state_with_reads(["p1"], {"p1/repo/x.py"})
    report = DiscoveryReport(
        summary="x",
        per_project_analysis=[ProjectInvolvement(project_id="p1", affects=True)],
        findings=[DiscoveryFinding(text="bug", file="p1/repo/x.py")],
        plan=[DiscoveryStep(title="fix", files_hint=["ghost/repo/y.py"])],
    )
    res = validate_report(report, state)
    assert not res.ok
    assert any("unknown project" in e for e in res.hard_errors)
