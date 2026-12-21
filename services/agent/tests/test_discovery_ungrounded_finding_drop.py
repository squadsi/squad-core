"""Ungrounded-finding drop in the shared discovery validator (2026-07-20).

Live incident 11:11Z (/feature on Acme, session f27a48ff): after 8
rounds of real, grounded discovery the model's report had SIX grounded
plan steps and one finding citing "ACA.Data/Models (inferred from
PaymentsService usage)" — a path it never read. The validator hard-failed
the WHOLE report, and the customer saw "temporary problem reading your
code". That violates the standing rule: a block is an internal re-do,
never a customer error.

New contract: an ungrounded finding is DROPPED (with a warning) and the
grounded remainder ships. The report stays a hard failure only when EVERY
finding is ungrounded AND there is no plan — i.e. nothing trustworthy
would remain.
"""
from v2.agents.discovery.models import (
    DiscoveryFinding,
    DiscoveryReport,
    DiscoverySessionState,
    WorkspaceProject,
)
from v2.agents.discovery.report_validator import validate_report


def _state(project_ids, read_files):
    s = DiscoverySessionState(
        workspace_projects=[WorkspaceProject(id=p) for p in project_ids],
    )
    s.read_files = set(read_files)
    return s


def test_one_ungrounded_among_grounded_is_dropped_report_ships():
    state = _state(("p1",), read_files={"p1/a.cs", "p1/b.cs"})
    report = DiscoveryReport(
        summary="payments flow mapped",
        findings=[
            DiscoveryFinding(text="stripe key read here", file="p1/a.cs"),
            DiscoveryFinding(text="subscription saved here", file="p1/b.cs"),
            DiscoveryFinding(text="models live here (inferred)",
                             file="p1/ACA.Data/Models"),  # never read
        ],
    )
    v = validate_report(report, state)
    assert v.ok
    assert [f.file for f in report.findings] == ["p1/a.cs", "p1/b.cs"]
    assert any("dropped finding citing unread file" in w for w in v.warnings)


def test_all_ungrounded_no_plan_still_hard_fails():
    # Nothing trustworthy would remain — keep the honest hard failure.
    state = _state(("p1",), read_files={"p1/a.cs"})
    report = DiscoveryReport(
        summary="pure hallucination",
        findings=[
            DiscoveryFinding(text="ghost 1", file="p1/ghost1.cs"),
            DiscoveryFinding(text="ghost 2", file="p1/ghost2.cs"),
        ],
    )
    v = validate_report(report, state)
    assert not v.ok
    assert sum("cites unread file" in e for e in v.hard_errors) == 2
    # findings are NOT silently dropped on the hard-fail path
    assert len(report.findings) == 2


def test_all_findings_grounded_untouched():
    state = _state(("p1",), read_files={"p1/a.cs"})
    report = DiscoveryReport(
        summary="clean",
        findings=[DiscoveryFinding(text="ok", file="p1/a.cs")],
    )
    v = validate_report(report, state)
    assert v.ok
    assert len(report.findings) == 1
    assert not any("dropped finding" in w for w in v.warnings)
