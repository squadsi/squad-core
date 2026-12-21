"""Regression tests for spec_gen's submit_spec tool (Phase 1 of the
2026-05-25 spec_gen schema-tool migration, Option A — soft enforcement,
primary call site only).

Pins six guarantees:

1. SUBMIT_SPEC_TOOL schema shape is stable (the OpenAI dict downstream
   passes directly to litellm).
2. `submit_spec_tool_enabled()` defaults OFF (gated rollout).
3. `build_submit_spec_tool(capture)` returns a langchain
   StructuredTool whose invocation writes captured args into `capture`.
4. Back-compat: `edit_project_ids` is also mirrored as legacy
   `project_ids` on each todo (older code paths read both).
5. `reconstruct_spec_json(capture)` returns the parsed dict shape the
   existing `_validate_spec_json` already accepts (NOT a JSON string
   like the planner — different downstream surface).
6. `_llm_structured_call` accepts `tools` + `tool_call_capture` kwargs
   (the seam spec_gen uses to inject submit_spec) with default None
   so every existing caller is unaffected.
"""
from __future__ import annotations

import inspect
import os


def test_submit_spec_tool_schema_shape():
    """Stable contract for the OpenAI tool dict downstream callers
    pass directly to litellm."""
    from v2.tool_schemas import SUBMIT_SPEC_TOOL
    assert SUBMIT_SPEC_TOOL["type"] == "function"
    fn = SUBMIT_SPEC_TOOL["function"]
    assert fn["name"] == "submit_spec"
    params = fn["parameters"]
    # 2026-06-10 (over-forcing audit F1): `confidence` promoted to
    # required — it was optional + coerced via a fabricated 0.85
    # default, which made the clarification gate impossible to trip.
    assert set(params["required"]) == {"intent", "todos", "confidence"}, params["required"]
    todo_props = params["properties"]["todos"]["items"]
    assert set(todo_props["required"]) == {"description", "edit_project_ids"}, (
        todo_props["required"]
    )
    # Scope hint enum stays stable — used downstream for routing decisions.
    sh = params["properties"]["scope_hint"]
    assert set(sh["enum"]) == {"single_project", "multi_project", "unknown"}


def test_submit_spec_tool_enabled_defaults_on(monkeypatch):
    """R3 (2026-06-18) flipped the code default to ON (already true in prod;
    durable default so a lost env var can't drop spec-gen back to the brittle
    prose path). Env can still force OFF."""
    from v2.tool_schemas import submit_spec_tool_enabled
    monkeypatch.delenv("SQ_SPEC_GEN_SUBMIT_TOOL", raising=False)
    assert submit_spec_tool_enabled() is True


def test_submit_spec_tool_enabled_explicit_off(monkeypatch):
    from v2.tool_schemas import submit_spec_tool_enabled
    for v in ("0", "false", "False", "no", "off"):
        monkeypatch.setenv("SQ_SPEC_GEN_SUBMIT_TOOL", v)
        assert submit_spec_tool_enabled() is False, v


def test_submit_spec_tool_enabled_honors_truthy(monkeypatch):
    from v2.tool_schemas import submit_spec_tool_enabled
    for v in ("1", "true", "True", "yes", "on"):
        monkeypatch.setenv("SQ_SPEC_GEN_SUBMIT_TOOL", v)
        assert submit_spec_tool_enabled() is True, v


def test_build_submit_spec_tool_captures_args_via_closure():
    from v2.tool_schemas import build_submit_spec_tool
    capture: dict = {}
    tool = build_submit_spec_tool(capture)
    assert tool is not None, "missing langchain/pydantic"
    assert tool.name == "submit_spec"

    msg = tool.invoke({
        "intent": "Fix checkout crash on zero total",
        "confidence": 0.9,
        "todos": [
            {
                "description": "Add null/zero guard in CheckoutService.Calculate",
                "edit_project_ids": ["pid_backend"],
                "todo_type": "code_change",
                "title": "null check",
                "acceptance": "no crash when total is 0",
            },
        ],
        "scope_hint": "single_project",
        "acceptance_criteria": ["no crash", "regression test added"],
    })
    assert "submitted" in msg.lower(), msg
    assert capture["intent"] == "Fix checkout crash on zero total"
    assert len(capture["todos"]) == 1
    assert capture["todos"][0]["description"].startswith("Add null/zero guard")
    assert capture["todos"][0]["edit_project_ids"] == ["pid_backend"]
    assert capture["scope_hint"] == "single_project"
    assert len(capture["acceptance_criteria"]) == 2


def test_build_submit_spec_tool_captures_coverage_contracts_dag():
    """2026-06-11 parity fix: the builder previously dropped coverage /
    contracts / dag (only the OpenAI-dict path carried them). Pin that
    all three now round-trip into capture with the LIVE validator's wire
    keys (contracts use todo_idx, coverage uses addressed_by_todo)."""
    from v2.contracts.schema import Contract, validate_contracts
    from v2.tool_schemas import build_submit_spec_tool
    capture: dict = {}
    tool = build_submit_spec_tool(capture)
    tool.invoke({
        "intent": "Add funnel templates gallery",
        "confidence": 0.85,
        "todos": [
            {"description": "API exposes templates",
             "edit_project_ids": ["proj_api"], "title": "API templates"},
            {"description": "UI picker",
             "edit_project_ids": ["proj_panel"], "title": "UI picker"},
        ],
        "coverage": [
            {"component": "templates_ep", "status": "partial",
             "addressed_by_todo": "API templates"},
        ],
        "contracts": [
            {"id": "tmpl_list",
             "endpoint": {"method": "GET", "path": "/v1/funnel-templates"},
             "producer": {"project_id": "proj_api", "todo_idx": 0},
             "consumers": [{"project_id": "proj_panel", "todo_idx": 1}]},
        ],
        "dag": [{"prerequisite": 0, "dependent": 1, "reason": "ui needs ep"}],
    })
    # All three captured.
    assert capture["coverage"][0]["addressed_by_todo"] == "API templates"
    assert capture["contracts"][0]["producer"]["todo_idx"] == 0
    assert capture["dag"][0] == {"prerequisite": 0, "dependent": 1, "reason": "ui needs ep"}
    # The captured contract must pass the LIVE validator unchanged —
    # proving the builder's wire keys match what validate_contracts reads.
    assert validate_contracts(
        [Contract.from_dict(c) for c in capture["contracts"]]
    ) == []


def test_submit_spec_tool_schema_has_confidence_field():
    """Regression for 2026-06-04 conf=0.00 false-trigger.

    The schema previously had no `confidence` field; the model never
    filled one, the parser defaulted to 0.0, and the confidence-gate
    fired on EVERY bug-report-shaped message routed via submit_spec.
    The field must be present + reachable by the model."""
    from v2.tool_schemas import SUBMIT_SPEC_TOOL
    props = SUBMIT_SPEC_TOOL["function"]["parameters"]["properties"]
    assert "confidence" in props, "submit_spec needs a confidence field"
    assert props["confidence"]["type"] == "number"
    # Description must steer the model away from defaulting low.
    desc = props["confidence"]["description"].lower()
    assert "0.75" in desc, "description must reference the gate threshold"


def test_build_submit_spec_tool_requires_confidence():
    """2026-06-11 (#4): confidence is now REQUIRED in the Pydantic
    schema — omitting it raises ValidationError instead of silently
    defaulting. This is strictly stronger than the old 0.75 fallback:
    the model can no longer dodge the honesty estimate at all, so there
    is no 'omitted ⇒ inflate to floor' path left to exploit. (The old
    test pinned the now-removed fallback; this pins its replacement.)"""
    import pytest as _pytest

    from v2.tool_schemas import build_submit_spec_tool
    capture: dict = {}
    tool = build_submit_spec_tool(capture)
    with _pytest.raises(Exception):  # pydantic ValidationError
        tool.invoke({
            "intent": "Fix divide-by-zero in progress endpoint",
            "todos": [
                {"description": "guard zero divisor",
                 "edit_project_ids": ["proj_v1"]},
            ],
            # confidence deliberately omitted → must raise
        })


def test_build_submit_spec_tool_captures_explicit_confidence():
    """When the model DOES fill confidence, the explicit value wins
    over the default — including low values that should trip the
    legitimate gate."""
    from v2.tool_schemas import build_submit_spec_tool
    capture: dict = {}
    tool = build_submit_spec_tool(capture)
    tool.invoke({
        "intent": "Maybe fix something",
        "todos": [{"description": "best guess", "edit_project_ids": ["p"]}],
        "confidence": 0.42,
        "reasoning": "Which page is broken — the dashboard or settings?",
    })
    assert capture["confidence"] == 0.42
    assert "dashboard" in capture["reasoning"]


def test_build_submit_spec_tool_mirrors_edit_project_ids_to_project_ids():
    """Back-compat with older code paths (revise routing, dual-write)
    that read `todo.project_ids`. The factory must mirror
    edit_project_ids → project_ids on each todo."""
    from v2.tool_schemas import build_submit_spec_tool
    capture: dict = {}
    tool = build_submit_spec_tool(capture)
    tool.invoke({
        "intent": "test",
        "confidence": 0.8,
        "todos": [{"description": "x", "edit_project_ids": ["p1", "p2"]}],
    })
    assert capture["todos"][0]["edit_project_ids"] == ["p1", "p2"]
    assert capture["todos"][0]["project_ids"] == ["p1", "p2"], (
        "legacy project_ids must mirror edit_project_ids"
    )


def test_reconstruct_spec_json_returns_dict_not_string():
    """Crucial difference from `reconstruct_plan_json` — the spec
    downstream consumes a parsed dict (`result['parsed']` from
    `_llm_structured_call`), not a JSON string. Returning a string
    here would break the validator."""
    from v2.tool_schemas import reconstruct_spec_json
    capture = {
        "intent": "x",
        "todos": [{"description": "y", "edit_project_ids": ["p"]}],
    }
    out = reconstruct_spec_json(capture)
    assert isinstance(out, dict), f"expected dict, got {type(out)}"
    assert out["intent"] == "x"
    # Must NOT be a string — that would mean someone re-serialized
    # and the validator would receive a string instead of dict.
    assert not isinstance(out, str)


def test_llm_structured_call_accepts_tools_and_capture_kwargs():
    """The plumbing seam spec_gen uses to inject submit_spec.
    Both default None so every other brain caller (routing,
    classification, validation, metadata, escalation) is unaffected.

    Source-level check (not `from v2.brain import` + inspect.signature)
    because CI sees `<unknown module name>` ImportError when an earlier
    test in the suite stubs `v2.brain` in sys.modules — sys.modules
    pollution local pytest happens to avoid. Reading the source text
    directly is immune to that class of failure and pins the same
    contract.
    """
    from pathlib import Path
    src = (Path(__file__).parent.parent / "v2" / "brain.py").read_text()
    # Function signature must include both kwargs with default None.
    # Match the exact parameter lines we wrote so a future refactor
    # that drops them fails this test loudly.
    assert "tools: Optional[list] = None" in src, (
        "_llm_structured_call must expose `tools: Optional[list] = None` "
        "so spec_gen can inject SUBMIT_SPEC_TOOL"
    )
    assert "tool_call_capture: Optional[dict] = None" in src, (
        "_llm_structured_call must expose `tool_call_capture: Optional[dict] = None` "
        "so spec_gen can read the model's captured tool_call args"
    )
    # Optional must be imported so the annotations resolve in 3.11+ CI
    # (the F821 ruff rule that hit prod 2026-05-25 before this fix).
    assert "from typing import" in src and "Optional" in src.split(
        "from typing import", 1)[1].split("\n", 1)[0], (
        "Optional must be imported from typing — ruff F821 was raised in CI"
    )


def test_generate_spec_wiring_source_check():
    """Source-level check that the primary `generate_spec` call site
    wires submit_spec correctly. Pin the structure so a future refactor
    doesn't silently drop the wiring."""
    from pathlib import Path
    src = (Path(__file__).parent.parent / "v2" / "agents"
           / "spec_generator.py").read_text()

    assert "from v2.tool_schemas import" in src, "tool_schemas not imported"
    # 2026-09-15 (coverage_graph): the primary call offers SUBMIT_SPEC_TOOL via
    # submit_spec_tool_for_inventory(), a per-session copy whose todos[].covers
    # is restricted to this session's inventory ids.
    assert "submit_spec_tool_for_inventory(" in src, (
        "submit_spec tool not built per session (covers enum) at the primary call"
    )
    assert "submit_spec_tool_enabled" in src
    assert "_spec_capture" in src, "capture dict not constructed"
    assert "tools=_spec_extra_tools" in src, (
        "submit_spec tool not passed to _llm_structured_call via tools="
    )
    assert "tool_call_capture=_spec_capture" in src, (
        "capture dict not passed to _llm_structured_call"
    )
    assert "reconstruct_spec_json" in src, (
        "reconstruct_spec_json not called to override `parsed`"
    )
    assert "submit_spec_tool_enabled()" in src, (
        "tool wiring must be gated by the flag check"
    )
