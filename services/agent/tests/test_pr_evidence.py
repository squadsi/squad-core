"""test_pr_evidence.py — evidence-cited PR bodies (A+++ 2.2).

Every claim in a generated PR body must carry its evidence or be
labeled honestly:

  * the build verdict is a CITATION (verdict + duration + log tail),
    never an unbacked checkmark;
  * the tests line is verbatim `Tests: NOT_RUN — test gate not enabled
    for this project` until a real test gate produces a real run;
  * acceptance criteria render as an UNVERIFIED table (the acceptance
    judge WS1.6 hasn't landed — honest by construction);
  * flag `pr_evidence` OFF (the default) leaves the legacy body
    byte-for-byte unchanged;
  * an evidence-builder crash NEVER blocks a PR (fail-open contract).
"""
from __future__ import annotations

import pathlib

import pytest

from pr_lifecycle import evidence
from pr_lifecycle.evidence import (
    TESTS_NOT_RUN_LINE,
    append_evidence_if_enabled,
    build_evidence_section,
    record_preflight,
)
from pr_lifecycle.pr import render_pr_body

# ── shared fixtures / helpers ────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _isolated_evidence(monkeypatch):
    """Every test gets an empty stash and NO DB access: the spec-row
    loader is stubbed to None so tests exercise pure logic + wiring."""
    monkeypatch.setattr(evidence, "_PREFLIGHT_RECORDS", {})
    monkeypatch.setattr(evidence, "_load_spec_row", lambda _sid: None)
    yield


def _flag(monkeypatch, value: bool) -> None:
    monkeypatch.setattr(evidence, "_flag_is_on", lambda _tenant: value)


def _render(**overrides) -> str:
    kwargs = {
        "spec_title": "Fix the 401 on bundle select",
        "spec_id": "spec_abc123def456",
        "change_summary": "Refreshed the token before the bundle call.",
        "final": True,
    }
    kwargs.update(overrides)
    return render_pr_body(**kwargs)


GREEN = {
    "verdict": "green",
    "duration_s": 42.3,
    "iterations": 2,
    "log_tail": "iteration 2: TS2551 fixed\nng build completed with errors\nretrying",
}


# ── pure builder: build-verdict citation ─────────────────────────────────


def test_green_citation_includes_duration_and_log_tail():
    out = build_evidence_section(preflight=GREEN)
    assert "## Evidence" in out
    assert "preflight green" in out
    assert "42.3s" in out                      # duration is part of the citation
    assert "2 self-heal iteration(s)" in out
    assert "Build log tail" in out             # the receipt itself
    assert "ng build completed with errors" in out


def test_green_without_selfheal_has_no_log_tail_block():
    out = build_evidence_section(
        preflight={"verdict": "green", "duration_s": 10.0, "iterations": 0,
                   "log_tail": ""},
    )
    assert "preflight green" in out
    assert "10.0s" in out
    assert "Build log tail" not in out         # nothing captured → nothing claimed


def test_log_tail_capped_at_15_lines_and_fence_safe():
    tail = "\n".join(f"line {i}" for i in range(1, 31)) + "\n```"
    out = build_evidence_section(preflight={**GREEN, "log_tail": tail})
    assert "line 30" in out
    assert "line 1\n" not in out               # older lines dropped
    # a raw ``` inside the log cannot break out of the fenced block
    assert out.count("\n```\n") + out.count("\n```") >= 2
    assert "` ``" in out                       # neutralized fence-breaker


def test_red_and_skipped_and_absent_are_labeled_honestly():
    red = build_evidence_section(
        preflight={"verdict": "red", "duration_s": 61.0, "iterations": 3,
                   "log_tail": "error TS2551: no it did not"},
    )
    assert "build failed after 61.0s" in red
    assert "error TS2551" in red

    skipped = build_evidence_section(preflight={"verdict": "skipped"})
    assert "preflight skipped" in skipped
    assert "not verified" in skipped

    absent = build_evidence_section(preflight=None)
    assert "no preflight verdict recorded" in absent
    assert "unverified" in absent.lower()


# ── pure builder: honesty invariants ─────────────────────────────────────


def test_tests_not_run_line_always_present_verbatim():
    assert TESTS_NOT_RUN_LINE == (
        "Tests: NOT_RUN — test gate not enabled for this project"
    )
    for section in (
        build_evidence_section(preflight=GREEN),
        build_evidence_section(preflight=None),
        build_evidence_section(preflight={"verdict": "skipped"},
                               criteria=["a"], files=[{"path": "x", "stat": ""}]),
    ):
        assert TESTS_NOT_RUN_LINE in section


def test_no_pass_claims_outside_a_citation_context():
    """No '✅' ever; 'passed' may appear ONLY on the build-verdict line
    that carries its receipt (the duration). Without a green verdict
    the words never appear at all."""
    uncited = build_evidence_section(
        preflight=None, criteria=["works"], files=[],
    )
    assert "✅" not in uncited
    assert "passed" not in uncited.lower()

    green = build_evidence_section(preflight=GREEN)
    assert "✅" not in green
    for line in green.splitlines():
        if "passed" in line.lower():
            assert "42.3s" in line, (
                f"'passed' appeared without its duration citation: {line!r}"
            )


def test_criteria_render_unverified_table():
    out = build_evidence_section(
        preflight=None,
        criteria=["Filter > 100 returns matching leads",
                  "GET /v1/templates | returns the catalog"],
    )
    assert "| # | Criterion | Status |" in out
    assert "| 1 | Filter > 100 returns matching leads | UNVERIFIED |" in out
    # pipes in free text can't break the table
    assert "| 2 | GET /v1/templates \\| returns the catalog | UNVERIFIED |" in out
    assert "PASS" not in out


def test_no_criteria_says_so_instead_of_inventing():
    out = build_evidence_section(preflight=None, criteria=[])
    assert "No acceptance criteria recorded." in out
    assert "UNVERIFIED" not in out


def test_files_cited_with_diff_stat_or_labeled_absent():
    cited = build_evidence_section(
        preflight=None,
        files=[{"path": "src/app/auth.ts", "stat": "12 ++++----"}],
        diff_stat_total="1 file changed, 8 insertions(+), 4 deletions(-)",
    )
    assert "- `src/app/auth.ts` — 12 ++++----" in cited
    assert "1 file changed, 8 insertions(+), 4 deletions(-)" in cited

    absent = build_evidence_section(preflight=None, files=[])
    assert "diff stat not recorded" in absent


def test_builder_is_deterministic():
    kwargs = dict(preflight=GREEN, criteria=["c1", "c2"],
                  files=[{"path": "a.py", "stat": "3 +--"}],
                  diff_stat_total="1 file changed")
    assert build_evidence_section(**kwargs) == build_evidence_section(**kwargs)


# ── flag gating: OFF must be byte-for-byte legacy ────────────────────────


def test_flag_off_produces_unchanged_legacy_body(monkeypatch):
    _flag(monkeypatch, False)
    body_off = _render()
    # identical to a render where the evidence layer is a pure no-op
    monkeypatch.setattr(
        evidence, "append_evidence_if_enabled",
        lambda body, **_kw: body,
    )
    assert body_off == _render()
    assert "## Evidence" not in body_off
    assert body_off.endswith("_Generated by Squad._")


def test_flag_on_appends_evidence_after_the_legacy_body(monkeypatch):
    _flag(monkeypatch, False)
    body_off = _render()
    _flag(monkeypatch, True)
    body_on = _render()
    assert body_on.startswith(body_off)        # legacy body untouched
    assert "## Evidence" in body_on
    assert TESTS_NOT_RUN_LINE in body_on
    assert "no preflight verdict recorded" in body_on  # nothing stashed → honest


def test_flag_on_cites_the_recorded_preflight(monkeypatch):
    _flag(monkeypatch, True)
    record_preflight(
        spec_id="spec_abc123def456", project_id="proj_1", tenant_id="t1",
        verdict="green", duration_s=97.4, iterations=1,
        log_tail="warning X\nbuild ok after heal",
    )
    body = _render()
    assert "preflight green" in body
    assert "97.4s" in body
    assert "build ok after heal" in body


# ── fail-open contract ───────────────────────────────────────────────────


def test_builder_crash_falls_back_to_legacy_body(monkeypatch):
    _flag(monkeypatch, True)

    def _boom(**_kw):
        raise RuntimeError("evidence builder exploded")

    monkeypatch.setattr(evidence, "build_evidence_section", _boom)
    try:
        body = _render()
    except Exception as e:  # pragma: no cover — the failure message
        pytest.fail(f"render_pr_body raised through the evidence hook: {e}")
    assert "## Evidence" not in body
    assert body.endswith("_Generated by Squad._")


def test_append_never_raises_even_when_lookups_blow_up(monkeypatch):
    _flag(monkeypatch, True)

    def _db_boom(_sid):
        raise ConnectionError("no database in sight")

    monkeypatch.setattr(evidence, "_load_spec_row", _db_boom)
    out = append_evidence_if_enabled("BODY", spec_id="spec_x", todos=None)
    assert out == "BODY"


def test_record_preflight_never_raises_on_garbage():
    record_preflight(spec_id="spec_bad", duration_s=object())  # type: ignore[arg-type]
    assert "spec_bad" not in evidence._PREFLIGHT_RECORDS  # swallowed + logged


def test_flag_check_failure_fails_closed_to_legacy(monkeypatch):
    def _flag_boom(_tenant):
        raise RuntimeError("flags service down")

    monkeypatch.setattr(evidence, "_flag_is_on", _flag_boom)
    assert append_evidence_if_enabled("BODY", spec_id="s") == "BODY"


# ── wiring invariant: pr.py calls into the evidence module ───────────────


def test_pr_body_builder_is_wired_to_the_evidence_module():
    """render_pr_body must route through evidence.append_evidence_if_enabled
    (lazy import by design — an evidence import crash degrades to the
    legacy body instead of breaking PR opens). Invariant, not a line pin."""
    pr_src = (
        pathlib.Path(__file__).parent.parent / "pr_lifecycle" / "pr.py"
    ).read_text()
    assert "from pr_lifecycle.evidence import append_evidence_if_enabled" in pr_src
    assert "append_evidence_if_enabled(" in pr_src


def test_finalize_preflight_records_evidence():
    """The finalize preflight (spec_pipeline_v2._lheavy_run_preflight)
    must stash its verdict for the PR body. Invariant, not a line pin."""
    spv2_src = (
        pathlib.Path(__file__).parent.parent
        / "v2" / "orchestration" / "spec_pipeline_v2.py"
    ).read_text()
    assert "from pr_lifecycle.evidence import record_preflight" in spv2_src
    assert "verdict=_outcome" in spv2_src
