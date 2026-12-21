"""test_atlas_empirical_confidence — Phase 6.

Pure unit tests on the discovery validator's confidence computation.
No DB needed — they exercise the pure-function path and verify that
LLM-claimed confidence is replaced with one derived from evidence.
"""
from __future__ import annotations

import pytest

from v2.agents.discovery.models import (
    DiscoveryFinding,
    DiscoveryReport,
    DiscoverySessionState,
    DiscoveryStep,
    ProjectInvolvement,
    WorkspaceProject,
)
from v2.agents.discovery.report_validator import ValidationResult, _validate_confidence


def _make_state(*, read_files=None, previewed_files=None,
                affected=None, projects=None) -> DiscoverySessionState:
    s = DiscoverySessionState(
        workspace_projects=[
            WorkspaceProject(id=p) for p in (projects or ["p_a", "p_b"])
        ],
    )
    s.read_files = set(read_files or [])
    s.previewed_files = set(previewed_files or [])
    s.affected_project_ids = set(affected or [])
    return s


def _result(report: DiscoveryReport) -> ValidationResult:
    return ValidationResult(report=report)


def test_high_llm_claim_with_zero_evidence_is_crushed():
    """LLM says 0.95 but the agent read zero files: empirical
    score floors at 0.0 (coverage_floor = 0)."""
    report = DiscoveryReport(summary="x", confidence=0.95)
    state = _make_state(read_files=set())  # nothing
    res = _result(report)
    _validate_confidence(report, state, res)
    assert report.confidence < 0.05, f"expected near-zero, got {report.confidence}"
    assert any("overridden" in w for w in res.warnings)


def test_perfect_evidence_yields_high_score():
    """Every cited file was read, every plan path was read, every
    affected project has reads → score → 1.0."""
    report = DiscoveryReport(
        summary="x", confidence=0.30,  # LLM lowballed
        per_project_analysis=[
            ProjectInvolvement(project_id="p_a", affects=True),
        ],
        findings=[
            DiscoveryFinding(text="f1", file="p_a/repoA/services.py", lines="1-20"),
        ],
        plan=[
            DiscoveryStep(title="t1", files_hint=["p_a/repoA/services.py"]),
        ],
    )
    state = _make_state(
        read_files={"p_a/repoA/services.py"},
        affected={"p_a"},
        projects=["p_a", "p_b"],
    )
    res = _result(report)
    _validate_confidence(report, state, res)
    assert report.confidence >= 0.90, f"expected >= 0.90, got {report.confidence}"


def test_hallucinated_findings_drag_confidence_down():
    """Half the cited files weren't actually read."""
    report = DiscoveryReport(
        summary="x", confidence=0.85,
        findings=[
            DiscoveryFinding(text="real",  file="p_a/r/a.py", lines="1-20"),
            DiscoveryFinding(text="fake1", file="p_a/r/never_read.py", lines="1-20"),
            DiscoveryFinding(text="fake2", file="p_a/r/imaginary.py", lines="1-20"),
        ],
    )
    state = _make_state(
        read_files={"p_a/r/a.py"},
        affected={"p_a"},
    )
    res = _result(report)
    _validate_confidence(report, state, res)
    # cited_files_read = 1/3 ≈ 0.33, weight 0.40 → 0.133 contribution
    # plan_files_read = 1.0 (no plan paths), weight 0.30 → 0.30
    # affected_have_reads = 1.0 (p_a has read), weight 0.20 → 0.20
    # coverage_floor = 1.0 → 0.10
    # total ≈ 0.733
    assert 0.65 <= report.confidence <= 0.80, (
        f"expected ~0.73 from 1/3 hallucinated, got {report.confidence}"
    )


def test_plan_paths_missing_reads_drag_score():
    """Plan cites files the agent never opened."""
    report = DiscoveryReport(
        summary="x", confidence=0.90,
        plan=[
            DiscoveryStep(title="a", files_hint=["p_a/r/a.py"]),
            DiscoveryStep(title="b", files_hint=["p_a/r/b.py"]),
            DiscoveryStep(title="c", files_hint=["p_a/r/c.py"]),
        ],
    )
    state = _make_state(
        read_files={"p_a/r/a.py"},
        previewed_files={"p_a/r/b.py"},
        affected={"p_a"},
    )
    res = _result(report)
    _validate_confidence(report, state, res)
    # plan_files_read = 2/3 ≈ 0.67, weight 0.30 → 0.20
    # cited_files_read = 1.0 (no findings paths), weight 0.40 → 0.40
    # affected_have_reads = 1.0 → 0.20
    # coverage_floor = 1.0 → 0.10
    # total ≈ 0.90
    assert 0.85 <= report.confidence <= 0.95


def test_affected_with_zero_reads_costs_score():
    """A project marked affects=true must have at least one read
    file or it pulls the affected_have_reads component down."""
    report = DiscoveryReport(
        summary="x", confidence=0.80,
        per_project_analysis=[
            ProjectInvolvement(project_id="p_a", affects=True),
            ProjectInvolvement(project_id="p_b", affects=True),
        ],
    )
    state = _make_state(
        read_files={"p_a/r/x.py"},  # only p_a has reads
        affected={"p_a", "p_b"},     # but BOTH are marked affected
        projects=["p_a", "p_b"],
    )
    res = _result(report)
    _validate_confidence(report, state, res)
    # affected_have_reads = 1/2 = 0.5, weight 0.20 → 0.10
    # cited_files_read = 1.0 (no findings paths), weight 0.40 → 0.40
    # plan_files_read = 1.0, weight 0.30 → 0.30
    # coverage_floor = 1.0 → 0.10
    # total = 0.90
    assert 0.85 <= report.confidence <= 0.95


def test_warning_only_fires_on_significant_swing():
    """Small differences between LLM claim and empirical don't warn
    (prevents log noise)."""
    report = DiscoveryReport(
        summary="x", confidence=0.95,
        findings=[
            DiscoveryFinding(text="f", file="p_a/r/a.py", lines="1-20"),
        ],
    )
    state = _make_state(
        read_files={"p_a/r/a.py"},
        affected={"p_a"},
    )
    res = _result(report)
    _validate_confidence(report, state, res)
    # Empirical → ~1.0, LLM was 0.95, swing 0.05 < 0.10 threshold
    assert not any("overridden" in w for w in res.warnings)
