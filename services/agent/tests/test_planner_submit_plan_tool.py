"""Regression tests for the planner's submit_plan tool (Phase 1 of the
2026-05-24 schema-tool migration, Option A — soft enforcement).

Pins five guarantees:

1. SUBMIT_PLAN_TOOL schema shape is stable (downstream consumers
   read its `function.name`, `function.parameters` structure).
2. `submit_plan_tool_enabled()` defaults OFF (gated rollout).
3. `build_submit_plan_tool(capture)` returns a langchain
   StructuredTool whose invocation writes parsed args into `capture`.
4. `reconstruct_plan_json(capture)` produces JSON the existing
   `_parse_plan_json` / `_extract_plan_file_paths` already accept.
5. `run_unified_analysis` accepts the `extra_tools` kwarg (the
   plumbing hole the planner uses to pass submit_plan in).

NO tests of network calls — Phase 3 live-tested 9 chain models and
all 9 voluntarily called submit_plan. Network behavior isn't a
regression suite concern; the schema + wiring contract is.
"""
from __future__ import annotations

import inspect
import json
import os


def test_submit_plan_tool_schema_shape():
    """The tool dict that goes into litellm.completion(tools=...) must
    expose: function.name='submit_plan', required={machine_plan,
    executor_brief, customer_summary}, and machine_plan.files_to_modify
    must be present and required. Anyone tightening or loosening these
    breaks the contract with the planner's prompt and downstream parser."""
    from v2.tool_schemas import SUBMIT_PLAN_TOOL
    assert SUBMIT_PLAN_TOOL["type"] == "function"
    fn = SUBMIT_PLAN_TOOL["function"]
    assert fn["name"] == "submit_plan"
    params = fn["parameters"]
    assert set(params["required"]) == {
        "machine_plan", "executor_brief", "customer_summary",
    }, params["required"]
    mp = params["properties"]["machine_plan"]
    assert "files_to_modify" in mp["required"], mp["required"]
    ftm_item = mp["properties"]["files_to_modify"]["items"]
    assert "path" in ftm_item["required"], ftm_item["required"]
    assert "reason" in ftm_item["required"], ftm_item["required"]


def test_submit_plan_tool_enabled_defaults_on(monkeypatch):
    """R3 (2026-06-18) flipped the code default to ON: it's already true in
    prod, so making it the durable default means a lost/reset env var can't
    silently drop the planner back to the brittle prose path (the '89%
    zero-output' history). Env can still force OFF — see the explicit-off
    test below."""
    from v2.tool_schemas import submit_plan_tool_enabled
    monkeypatch.delenv("SQ_PLANNER_SUBMIT_PLAN_TOOL", raising=False)
    assert submit_plan_tool_enabled() is True


def test_submit_plan_tool_enabled_explicit_off(monkeypatch):
    """Env can still force the brittle path off for an incident."""
    from v2.tool_schemas import submit_plan_tool_enabled
    for v in ("0", "false", "False", "no", "off"):
        monkeypatch.setenv("SQ_PLANNER_SUBMIT_PLAN_TOOL", v)
        assert submit_plan_tool_enabled() is False, v


def test_submit_plan_tool_enabled_honors_truthy(monkeypatch):
    from v2.tool_schemas import submit_plan_tool_enabled
    for v in ("1", "true", "True", "yes", "on"):
        monkeypatch.setenv("SQ_PLANNER_SUBMIT_PLAN_TOOL", v)
        assert submit_plan_tool_enabled() is True, v


def test_build_submit_plan_tool_captures_args_via_closure():
    """The factory must return a StructuredTool whose invocation
    writes parsed args into the caller's `capture` dict. This is the
    seam — no engine changes required. If the closure breaks, the
    planner gets an empty capture and falls back to the prose path
    (safety net), but the migration becomes a no-op."""
    from v2.tool_schemas import build_submit_plan_tool
    capture: dict = {}
    tool = build_submit_plan_tool(capture)
    assert tool is not None, (
        "build_submit_plan_tool returned None — langchain_core or "
        "pydantic missing; fix the import"
    )
    assert tool.name == "submit_plan"

    # Simulate engine dispatch: invoke with parsed args
    msg = tool.invoke({
        "machine_plan": {
            "files_to_modify": [
                {"path": "src/a.py", "reason": "fix bug",
                 "change_intent": "patch"},
            ],
            "acceptance_criteria": ["unit test passes"],
            "risk_level": "LOW",
        },
        "executor_brief": "━━━ FILE: src/a.py ━━━\nedit",
        "customer_summary": "Fixes the bug.",
    })
    assert "submitted" in msg.lower(), msg
    assert capture["machine_plan"]["files_to_modify"][0]["path"] == "src/a.py"
    assert capture["executor_brief"].startswith("━━━ FILE:")
    assert capture["customer_summary"] == "Fixes the bug."


def test_build_submit_plan_tool_second_call_replaces_first():
    """If the model calls submit_plan twice (mistake or retry), the
    SECOND call wins. Human intuition + avoids stale merge artifacts.
    Pinned because a future refactor to merge dicts would silently
    keep dead files in the plan."""
    from v2.tool_schemas import build_submit_plan_tool
    capture: dict = {}
    tool = build_submit_plan_tool(capture)
    tool.invoke({
        "machine_plan": {"files_to_modify": [{"path": "old.py", "reason": "x"}]},
        "executor_brief": "OLD",
        "customer_summary": "OLD",
    })
    tool.invoke({
        "machine_plan": {"files_to_modify": [{"path": "new.py", "reason": "y"}]},
        "executor_brief": "NEW",
        "customer_summary": "NEW",
    })
    # Last call wins
    assert [f["path"] for f in capture["machine_plan"]["files_to_modify"]] == ["new.py"]
    assert capture["executor_brief"] == "NEW"
    assert capture["customer_summary"] == "NEW"


def test_reconstruct_plan_json_is_downstream_parseable():
    """The reconstructed JSON must be valid input to the existing
    `_parse_plan_json` and `_extract_plan_file_paths` — the whole
    point of the migration is zero downstream code changes."""
    from v2.orchestration.spec_pipeline import (
        _extract_plan_file_paths,
        _parse_plan_json,
    )
    from v2.tool_schemas import reconstruct_plan_json

    capture = {
        "machine_plan": {
            "files_to_modify": [
                {"path": "src/a.py", "reason": "fix"},
                {"path": "src/b.ts", "reason": "follow-up"},
            ],
        },
        "executor_brief": "━━━ FILE: src/a.py ━━━\nedit\n",
        "customer_summary": "Edits two files",
    }
    js = reconstruct_plan_json(capture)

    # _parse_plan_json must recognize it (since it has machine_plan key)
    parsed = _parse_plan_json(js)
    assert parsed is not None, "reconstructed JSON not recognized by _parse_plan_json"
    assert parsed["machine_plan"]["files_to_modify"][0]["path"] == "src/a.py"

    # _extract_plan_file_paths must return the file list
    paths = _extract_plan_file_paths(js)
    assert paths == ["src/a.py", "src/b.ts"], paths


def test_run_unified_analysis_accepts_extra_tools_kwarg():
    """The engine seam that lets _plan_milestone pass submit_plan in.
    Default MUST be None so every existing caller stays unaffected."""
    from v2.agents.unified import run_unified_analysis
    sig = inspect.signature(run_unified_analysis)
    assert "extra_tools" in sig.parameters, (
        "run_unified_analysis must accept extra_tools kwarg — the "
        "planner uses it to inject the submit_plan StructuredTool"
    )
    assert sig.parameters["extra_tools"].default is None, (
        "extra_tools default MUST be None so legacy callers see no "
        "behavior change"
    )


def test_plan_milestone_wiring_source_check():
    """Source-level check that _plan_milestone wires submit_plan
    correctly. We can't easily invoke the function (needs a real DB +
    session) but we can pin that the source contains:
      - import of build_submit_plan_tool + submit_plan_tool_enabled
      - capture dict construction
      - extra_tools=_planner_extra_tools passed to run_unified_analysis
      - post-call check on _submit_plan_capture
      - reconstruct_plan_json import + override of result.analysis
    """
    from pathlib import Path
    src = (Path(__file__).parent.parent / "v2" / "orchestration"
           / "spec_pipeline.py").read_text()

    assert "from v2.tool_schemas import" in src, "tool_schemas not imported"
    assert "build_submit_plan_tool" in src
    assert "submit_plan_tool_enabled" in src
    assert "_submit_plan_capture" in src, "capture dict not constructed"
    assert "extra_tools=_planner_extra_tools" in src, (
        "submit_plan tool not passed to run_unified_analysis via extra_tools"
    )
    assert "reconstruct_plan_json" in src, (
        "reconstruct_plan_json not called to override result.analysis"
    )
    # Flag-gated default OFF — make sure no commit accidentally
    # hard-codes the tool to always run.
    assert "submit_plan_tool_enabled()" in src, (
        "tool wiring must be guarded by submit_plan_tool_enabled() "
        "(SQ_PLANNER_SUBMIT_PLAN_TOOL env flag)"
    )
