"""test_discovery_truncation_repair — Tier A, 2026-05-26.

Pins the truncation-repair path that turns a max_tokens-cut discovery
report into a usable one instead of dropping the whole thing.

Failure mode this guards (real incident — spec_0dc2c4cc):
  LLM emits a JSON payload, response hits `max_tokens` mid-string,
  json.loads rejects the document, parse_discovery_report returns an
  empty report with `per_project_analysis=[]`, validator can't derive
  `summary` from nothing → `discovery.empty_report` → spec_gen runs
  blind → 3 vague todos + 4 uncovered acceptance criteria.

With the repair: at least one COMPLETE per-project entry survives →
validator's existing summary-derivation path uses its `why` → spec_gen
gets useful grounding.
"""
from __future__ import annotations

import json

import pytest

# ─── _repair_truncated_json in isolation ──────────────────────────────

def test_repair_cuts_mid_string_recovers_complete_prior_entry():
    """Real shape from spec_0dc2c4cc: truncation lands inside a nested
    string value. Repair must keep the COMPLETE prior entries and
    discard the half-emitted one."""
    from v2.agents.discovery.report_parser import _repair_truncated_json

    truncated = (
        '{"per_project_analysis": {'
        '"proj_a": {"affects": true, "why": "owns the lead engine"},'
        '"proj_b": {"affects": false, "why": "frontend only",'
        ' "summary": "Has ~80% of the data lay'  # ← cut here
    )
    repaired = _repair_truncated_json(truncated)
    assert repaired is not None, "repair should produce a candidate"
    data = json.loads(repaired)
    ppa = data["per_project_analysis"]
    # proj_a was complete BEFORE the cut → must survive.
    assert "proj_a" in ppa
    assert ppa["proj_a"]["affects"] is True
    assert ppa["proj_a"]["why"] == "owns the lead engine"
    # proj_b was being written when the cut happened → can be missing
    # OR present-but-truncated. Either is acceptable; the contract is
    # "don't lose the complete prior entries."


def test_repair_cuts_inside_first_key_returns_none():
    """If the cut lands before ANY inner structure closes, there's
    nothing to recover. Repair must return None — the validator's
    summary-derivation path can't do anything either, but at least we
    don't pretend we have data."""
    from v2.agents.discovery.report_parser import _repair_truncated_json

    truncated = '{"per_project_analysis": {"proj_a": {"affects": true, "why": "owns the lead engi'
    repaired = _repair_truncated_json(truncated)
    # The inner `}` for proj_a never appeared, so last_safe_close = -1.
    assert repaired is None


def test_repair_already_balanced_returns_input_unchanged():
    """If the JSON is already well-formed, repair must not corrupt it
    (no double-close, no extra commas stripped)."""
    from v2.agents.discovery.report_parser import _repair_truncated_json

    intact = '{"per_project_analysis": {"proj_a": {"affects": true}}}'
    repaired = _repair_truncated_json(intact)
    assert repaired == intact
    # And it parses identically.
    assert json.loads(repaired) == json.loads(intact)


def test_repair_handles_braces_inside_strings():
    """Brackets/braces inside JSON STRINGS must not move the depth
    counter (would cause incorrect closes). E.g. a `why` field
    containing '{' shouldn't trick the repair into opening a phantom
    nested object."""
    from v2.agents.discovery.report_parser import _repair_truncated_json

    truncated = (
        '{"per_project_analysis": {'
        '"proj_a": {"affects": true, "why": "uses dict{key: val} notation"},'
        '"proj_b": {"affects": false, "why": "trun'
    )
    repaired = _repair_truncated_json(truncated)
    assert repaired is not None
    data = json.loads(repaired)
    assert data["per_project_analysis"]["proj_a"]["why"] == "uses dict{key: val} notation"


def test_repair_handles_escaped_quotes():
    """Backslash-escaped quotes inside strings must not toggle the
    in_string state, or `\"` inside a value would prematurely flip to
    out-of-string and the bracket counter would go wild."""
    from v2.agents.discovery.report_parser import _repair_truncated_json

    truncated = (
        '{"findings": ['
        '{"text": "method foo called as \\"helper\\" elsewhere", "file": "a.py"},'
        '{"text": "half-written'  # cut mid-string
    )
    repaired = _repair_truncated_json(truncated)
    assert repaired is not None
    data = json.loads(repaired)
    assert len(data["findings"]) == 1
    assert data["findings"][0]["text"] == 'method foo called as "helper" elsewhere'


def test_repair_strips_trailing_comma():
    """After truncating to the last safe close, any dangling `,` from
    the in-progress next element must be removed before closing —
    otherwise the repaired output is `{..., }` which json.loads
    rejects."""
    from v2.agents.discovery.report_parser import _repair_truncated_json

    truncated = '{"per_project_analysis": {"proj_a": {"affects": true}}, "find'
    repaired = _repair_truncated_json(truncated)
    assert repaired is not None
    # Must not contain `}, }` — that's the comma bug
    assert ", }" not in repaired
    assert ",}" not in repaired
    # And it must parse.
    json.loads(repaired)


def test_repair_returns_none_on_empty_or_non_json():
    """Defensive — empty / non-JSON input must not crash."""
    from v2.agents.discovery.report_parser import _repair_truncated_json

    assert _repair_truncated_json("") is None
    assert _repair_truncated_json("   ") is None
    assert _repair_truncated_json("not json at all") is None
    assert _repair_truncated_json("[1,2,3") is None  # we only repair objects


# ─── Full chain: parse → validator derives summary ────────────────────

def test_truncated_report_recovers_summary_via_validator():
    """End-to-end recovery: a truncated discovery JSON → parser
    repairs it → validator derives `summary` from the surviving
    per_project_analysis entry's `why`. The customer ends up with a
    spec grounded in real evidence instead of a vague one.

    This is the exact failure pattern the Tier-A fix targets — drop a
    single line and the spec is degraded; recover one entry and the
    spec is usable."""
    from v2.agents.discovery.models import DiscoverySessionState, WorkspaceProject
    from v2.agents.discovery.report_parser import parse_discovery_report
    from v2.agents.discovery.report_validator import validate_report

    truncated = (
        '{"per_project_analysis": {'
        '"proj_alpha": {"affects": true, '
        '"why": "Primary owner of funnel/lead engine — Lead model, LeadService, OptInHandler all live here", '
        '"summary": "Has the data layer; missing Status column"},'
        '"proj_beta": {"affects": false, "why": "frontend only — calls API endpoints in proj_alpha",'
        ' "summary": "No backend changes nee'  # ← max_tokens cut
    )

    report = parse_discovery_report(truncated)
    # Repair recovers proj_alpha; proj_beta may or may not survive
    # but at minimum the parser produced a non-empty report.
    assert len(report.per_project_analysis) >= 1
    alpha = next(p for p in report.per_project_analysis if p.project_id == "proj_alpha")
    assert alpha.affects is True
    assert "lead engine" in alpha.why.lower()

    # Now hand it to the validator. With proj_alpha.affects=True +
    # non-empty why, the existing summary-derivation path fires.
    # project_ids is a derived property from workspace_projects, so we
    # construct the projects directly. Repos dict can be empty for
    # validation-purpose tests.
    state = DiscoverySessionState(
        workspace_projects=[
            WorkspaceProject(id="proj_alpha", name="alpha", repos={}),
            WorkspaceProject(id="proj_beta",  name="beta",  repos={}),
        ],
        language="en",
        tool_budget=20,
    )
    result = validate_report(report, state)
    # Validator should NOT raise the "summary is required" hard error.
    hard_errors = [e for e in result.hard_errors if "summary is required" in e]
    assert hard_errors == [], f"expected summary derivation to succeed, got: {result.hard_errors}"
    # And summary should be populated from proj_alpha.why.
    assert report.summary, "validator should have set summary"
    assert "lead engine" in report.summary.lower()


def test_intact_report_still_parses_unchanged():
    """The truncation-repair path is a fallback — well-formed reports
    must still parse via the original strict path with no behavioral
    change. Guards against a repair-path bug that "fixes" non-broken
    inputs into different shapes."""
    from v2.agents.discovery.report_parser import parse_discovery_report

    payload = {
        "summary": "Add Lead Status column + CRM endpoints to backend.",
        "confidence": 85,
        "per_project_analysis": {
            "proj_alpha": {"affects": True, "why": "owns it"},
        },
        "findings": [{"text": "Lead model lacks Status field", "file": "Models/Lead.cs", "lines": "12-30"}],
    }
    report = parse_discovery_report(json.dumps(payload))
    assert report.summary == payload["summary"]
    assert report.confidence == pytest.approx(85.0)
    assert len(report.per_project_analysis) == 1
    assert len(report.findings) == 1
