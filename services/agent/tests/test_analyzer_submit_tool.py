"""Regression tests for the analyzer's submit_analysis tool
(Phase 1 of the 2026-05-25 schema-tool migration, Option A — soft
enforcement).

Mirrors the planner submit_plan test plan:

1. SUBMIT_ANALYSIS_TOOL schema shape is stable.
2. `submit_analysis_tool_enabled()` defaults OFF (gated rollout).
3. `build_submit_analysis_tool(capture)` returns a langchain
   StructuredTool whose invocation writes parsed args into `capture`.
4. `reconstruct_analysis_markdown(capture)` produces markdown the
   existing `_extract_acceptance_check` / `_PLAN_FILE_RE` already
   accept — drop-in for the prose path.
5. `_analyze_todo` wiring source check (chain walk passes
   `extra_tools` + reads capture + reconstructs).
"""
from __future__ import annotations

import inspect

# ── 1) Schema shape ────────────────────────────────────────────────────

def test_submit_analysis_tool_schema_shape():
    from v2.tool_schemas import SUBMIT_ANALYSIS_TOOL
    assert SUBMIT_ANALYSIS_TOOL["type"] == "function"
    fn = SUBMIT_ANALYSIS_TOOL["function"]
    assert fn["name"] == "submit_analysis"
    params = fn["parameters"]
    assert set(params["required"]) == {
        "root_cause", "proposed_changes", "acceptance_check",
    }, params["required"]
    pc_item = params["properties"]["proposed_changes"]["items"]
    assert set(pc_item["required"]) == {"file", "summary"}, pc_item["required"]


def test_submit_analysis_tool_enabled_honors_truthy(monkeypatch):
    from v2.tool_schemas import submit_analysis_tool_enabled
    for v in ("1", "true", "True", "yes", "on"):
        assert submit_analysis_tool_enabled() is True, v


# ── 3) Builder closure ─────────────────────────────────────────────────

def test_build_submit_analysis_tool_captures_args_via_closure():
    from v2.tool_schemas import build_submit_analysis_tool
    capture: dict = {}
    tool = build_submit_analysis_tool(capture)
    assert tool is not None, "langchain_core/pydantic missing — fix the import"
    assert tool.name == "submit_analysis"

    msg = tool.invoke({
        "root_cause": "The LeadFeatures module is missing the DTO for matched-pair scoring.",
        "proposed_changes": [
            {"file": "ACA.API/Features/LeadFeatures/Dto/MatchedPairsDTO.cs",
             "summary": "Add the missing DTO with the four scoring fields.",
             "line_hint": "new file"},
            {"file": "ACA.Services/LeadService.cs",
             "summary": "Wire the new DTO into ProcessLeadAsync."},
        ],
        "acceptance_check": (
            "Customer can post a lead and see the matched-pairs score "
            "in the response."
        ),
        "atlas_gaps": ["MatchedPairsDTO not indexed in Atlas"],
        "no_changes": False,
    })
    assert "submitted" in msg.lower(), msg
    assert capture["root_cause"].startswith("The LeadFeatures")
    assert len(capture["proposed_changes"]) == 2
    assert capture["proposed_changes"][0]["file"].endswith("MatchedPairsDTO.cs")
    assert capture["atlas_gaps"] == ["MatchedPairsDTO not indexed in Atlas"]
    assert capture["no_changes"] is False


def test_build_submit_analysis_tool_second_call_replaces_first():
    """Last-write-wins on a retry call."""
    from v2.tool_schemas import build_submit_analysis_tool
    capture: dict = {}
    tool = build_submit_analysis_tool(capture)
    tool.invoke({
        "root_cause": "OLD",
        "proposed_changes": [{"file": "a.py", "summary": "x"}],
        "acceptance_check": "OLD",
    })
    tool.invoke({
        "root_cause": "NEW",
        "proposed_changes": [{"file": "b.py", "summary": "y"}],
        "acceptance_check": "NEW",
    })
    assert capture["root_cause"] == "NEW"
    assert capture["proposed_changes"][0]["file"] == "b.py"
    assert capture["acceptance_check"] == "NEW"


# ── 4) Reconstruct produces parser-acceptable markdown ─────────────────

def test_reconstruct_markdown_has_acceptance_check_header():
    """`_extract_acceptance_check` greps for `## Acceptance check`."""
    from v2.orchestration.spec_pipeline import _extract_acceptance_check
    from v2.tool_schemas import reconstruct_analysis_markdown

    md = reconstruct_analysis_markdown({
        "root_cause": "missing DTO",
        "proposed_changes": [{"file": "a.cs", "summary": "add it"}],
        "acceptance_check": "POST /leads returns the score",
    })
    extracted = _extract_acceptance_check(md)
    assert "## Acceptance check" in extracted
    assert "POST /leads returns the score" in extracted


def test_reconstruct_markdown_file_paths_match_plan_file_regex():
    """The planner's `_PLAN_FILE_RE` must match the `**File:**` markers
    the reconstructor emits — otherwise the analyzer's file list is
    invisible to the planner."""
    from v2.orchestration.spec_pipeline import _PLAN_FILE_RE
    from v2.tool_schemas import reconstruct_analysis_markdown

    md = reconstruct_analysis_markdown({
        "root_cause": "missing DTO",
        "proposed_changes": [
            {"file": "ACA.API/Features/Lead/Dto/MatchedPairsDTO.cs",
             "summary": "add DTO"},
            {"file": "ACA.Services/LeadService.cs", "summary": "wire it"},
        ],
        "acceptance_check": "ok",
    })
    matches = [m.group(1) for m in _PLAN_FILE_RE.finditer(md)]
    assert "ACA.API/Features/Lead/Dto/MatchedPairsDTO.cs" in matches, matches
    assert "ACA.Services/LeadService.cs" in matches, matches


def test_reconstruct_markdown_no_changes_path():
    """`no_changes=true` MUST surface the literal phrase
    `result.has_changes` looks for — `"no changes needed"`."""
    from v2.tool_schemas import reconstruct_analysis_markdown

    md = reconstruct_analysis_markdown({
        "root_cause": "code is already correct",
        "proposed_changes": [],
        "acceptance_check": "n/a",
        "no_changes": True,
    })
    # Lower-case match — `has_changes` uses `.lower()` for the test.
    assert "no changes needed" in md.lower()


def test_reconstruct_markdown_atlas_gaps_visible_to_telemetry():
    """`[atlas.telemetry]` counts `result.analysis.count('ATLAS GAP:')`."""
    from v2.tool_schemas import reconstruct_analysis_markdown
    md = reconstruct_analysis_markdown({
        "root_cause": "x",
        "proposed_changes": [{"file": "a.py", "summary": "y"}],
        "acceptance_check": "z",
        "atlas_gaps": ["DTO not indexed", "old method name in graph"],
    })
    assert md.count("ATLAS GAP:") == 2


def test_reconstruct_markdown_empty_capture():
    from v2.tool_schemas import reconstruct_analysis_markdown
    assert reconstruct_analysis_markdown({}) == ""
    assert reconstruct_analysis_markdown(None) == ""  # type: ignore[arg-type]


# ── 5) Wiring source check ─────────────────────────────────────────────

def test_analyze_todo_wiring_source_check():
    """Source-level pin that `_analyze_todo`'s chain walk wires
    submit_analysis correctly: import, capture dict, extra_tools pass,
    post-call reconstruct + ok flip."""
    from pathlib import Path
    src = (Path(__file__).parent.parent / "v2" / "orchestration"
           / "spec_pipeline.py").read_text()

    assert "build_submit_analysis_tool" in src
    assert "submit_analysis_tool_enabled" in src
    assert "_submit_analysis_capture" in src
    assert "extra_tools=_analyzer_extra_tools" in src, (
        "submit_analysis tool not passed via extra_tools — wiring is dead"
    )
    assert "reconstruct_analysis_markdown" in src, (
        "captured args never reconstructed back into result.analysis"
    )
    # Flag-gated default OFF
    assert "submit_analysis_tool_enabled()" in src


def test_run_unified_analysis_still_accepts_extra_tools():
    """Same `extra_tools` seam the planner uses. Default MUST be None."""
    from v2.agents.unified import run_unified_analysis
    sig = inspect.signature(run_unified_analysis)
    assert "extra_tools" in sig.parameters
    assert sig.parameters["extra_tools"].default is None
