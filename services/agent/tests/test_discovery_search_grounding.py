"""2026-06-21: a /feature failed because discovery cited a file it found via
search_codebase (grep) but never full-read → "finding cites unread file" HARD
error rejected the WHOLE report. A file surfaced in a search/find/list result
is grounded (the model saw it exists); only truly unseen files hard-fail."""
from __future__ import annotations

from v2.agents.discovery.models import (
    DiscoveryFinding,
    DiscoveryReport,
    DiscoverySessionState,
    WorkspaceProject,
)
from v2.agents.discovery.report_validator import _grounded_by_search, validate_report


def _state(searched: set[str]) -> DiscoverySessionState:
    s = DiscoverySessionState(workspace_projects=[WorkspaceProject(id="proj_7bfc5c76d72f")])
    s.searched_file_paths = set(searched)
    return s


def test_search_surfaced_citation_does_not_hard_fail():
    state = _state({"Controllers/FunnelAiController.cs"})
    report = DiscoveryReport(
        summary="x",
        findings=[DiscoveryFinding(
            text="a public funnel AI controller exists",
            file="proj_7bfc5c76d72f/acmeAI/Controllers/FunnelAiController.cs",
        )],
    )
    res = validate_report(report, state)
    assert not any("cites unread file" in e for e in res.hard_errors)


def test_truly_unseen_file_still_hard_fails():
    state = _state({"Controllers/FunnelAiController.cs"})
    report = DiscoveryReport(
        summary="x",
        findings=[DiscoveryFinding(text="hallucinated", file="proj_7bfc5c76d72f/x/Totally/Made/Up.cs")],
    )
    res = validate_report(report, state)
    assert any("cites unread file" in e for e in res.hard_errors)


def test_grounded_by_search_tail_match():
    sp = {"Controllers/FunnelAiController.cs"}
    assert _grounded_by_search("proj_x/repo/Controllers/FunnelAiController.cs", sp) is True
    assert _grounded_by_search("Controllers/FunnelAiController.cs", sp) is True
    assert _grounded_by_search("proj_x/repo/Other.cs", sp) is False
    assert _grounded_by_search("", sp) is False
    assert _grounded_by_search("a/b.cs", set()) is False
