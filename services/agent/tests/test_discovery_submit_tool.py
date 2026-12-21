"""Regression for the 2026-05-25 discovery schema-tool migration
(Phase 1, Option C — soft enforcement, flag-gated OFF).

Same pattern as the planner + spec_gen migrations. Pins:

1. SUBMIT_DISCOVERY_REPORT_TOOL schema shape is stable (downstream
   readers — agent.py and reconstruct_discovery_report — depend on it).
2. `submit_discovery_report_tool_enabled()` defaults OFF (gated rollout).
3. `build_submit_discovery_report_tool(capture)` returns a langchain
   StructuredTool whose invocation writes parsed args into `capture`.
4. `reconstruct_discovery_report` builds a valid DiscoveryReport from
   captured args, including the legacy-shape recovery (dict-shape
   per_project_analysis — the exact wrong-shape live bug that
   triggered this migration).
5. DiscoveryAgent's run loop wires the tool when the flag is on and
   intercepts the call name in the tool-call dispatch path.
"""
from __future__ import annotations

import inspect
import json
from pathlib import Path

_AGENT_ROOT = Path(__file__).parent.parent


def _read(rel_path: str) -> str:
    return (_AGENT_ROOT / rel_path).read_text()


def test_submit_discovery_report_tool_schema_shape():
    from v2.tool_schemas import SUBMIT_DISCOVERY_REPORT_TOOL
    assert SUBMIT_DISCOVERY_REPORT_TOOL["type"] == "function"
    fn = SUBMIT_DISCOVERY_REPORT_TOOL["function"]
    assert fn["name"] == "submit_discovery_report"
    params = fn["parameters"]
    # Only `summary` is required — everything else has back-fill
    # tolerance in the validator. This matches the spec_gen pattern.
    assert params["required"] == ["summary"], params["required"]
    # All expected DiscoveryReport fields are exposed
    expected_fields = {
        "summary", "confidence", "per_project_analysis",
        "component_inventory", "findings", "plan",
        "questions", "risks", "unknowns",
    }
    assert expected_fields <= set(params["properties"].keys()), (
        f"missing fields: {expected_fields - set(params['properties'].keys())}"
    )


def test_submit_discovery_report_tool_enabled_defaults_on(monkeypatch):
    # R6 (2026-06-18, commit b48eb36): Discovery submit-tool is the durable
    # default ON (proven in prod). The env var remains the kill switch.
    from v2.tool_schemas import submit_discovery_report_tool_enabled
    monkeypatch.delenv("SQ_DISCOVERY_SUBMIT_TOOL", raising=False)
    assert submit_discovery_report_tool_enabled() is True


def test_submit_discovery_report_tool_enabled_honors_truthy(monkeypatch):
    from v2.tool_schemas import submit_discovery_report_tool_enabled
    for v in ("1", "true", "True", "yes", "on"):
        monkeypatch.setenv("SQ_DISCOVERY_SUBMIT_TOOL", v)
        assert submit_discovery_report_tool_enabled() is True, v


def test_submit_discovery_report_tool_enabled_kill_switch(monkeypatch):
    # The off-switch still works after the default flip.
    from v2.tool_schemas import submit_discovery_report_tool_enabled
    for v in ("0", "false", "False", "no", "off"):
        monkeypatch.setenv("SQ_DISCOVERY_SUBMIT_TOOL", v)
        assert submit_discovery_report_tool_enabled() is False, v


def test_build_submit_discovery_report_tool_captures_args():
    from v2.tool_schemas import build_submit_discovery_report_tool
    capture: dict = {}
    tool = build_submit_discovery_report_tool(capture)
    assert tool is not None, "langchain/pydantic missing"
    assert tool.name == "submit_discovery_report"

    msg = tool.invoke({
        "summary": "Backend has LeadService; UI missing.",
        "confidence": 0.85,
        "per_project_analysis": [
            {"project_id": "p1", "affects": True, "why": "owns LeadService"},
            {"project_id": "p2", "affects": True, "why": "needs UI"},
        ],
        "plan": [{"title": "Add LeadController", "why": "no endpoint"}],
        "findings": [{"text": "GetFunnelLeadsHandler exists"}],
    })
    assert "submitted" in msg.lower()
    assert capture["summary"].startswith("Backend")
    assert len(capture["per_project_analysis"]) == 2
    assert capture["per_project_analysis"][0]["project_id"] == "p1"


def test_reconstruct_builds_valid_discoveryreport():
    """The whole point of the migration: captured args → DiscoveryReport
    that passes `validate_report` downstream. Without this, the
    schema-tool path delivers garbage just like the prose-JSON path did."""
    from v2.tool_schemas import reconstruct_discovery_report
    args = {
        "summary": "Lead Engine backend exists; UI missing.",
        "confidence": 0.85,
        "per_project_analysis": [
            {"project_id": "proj_60bcd6ca3", "affects": True, "why": "Owns LeadService"},
            {"project_id": "proj_9bc6d575e", "affects": True, "why": "Needs UI"},
        ],
        "plan": [
            {"title": "Add LeadController", "why": "Expose lead API"},
            {"title": "Build Angular lead list page", "why": "Customer needs UI"},
        ],
    }
    report = reconstruct_discovery_report(args)
    assert report.summary.startswith("Lead Engine")
    assert report.ok is True, (
        f"report.ok must be True (has summary, no error). "
        f"summary={report.summary!r} error={report.error!r}"
    )
    assert len(report.per_project_analysis) == 2
    assert report.per_project_analysis[0].project_id == "proj_60bcd6ca3"
    assert report.per_project_analysis[0].affects is True
    assert "proj_60bcd6ca3" in report.affected_project_ids
    assert "proj_9bc6d575e" in report.affected_project_ids
    assert len(report.plan) == 2


def test_reconstruct_handles_dict_shape_legacy():
    """The EXACT wrong-shape live bug that prompted this migration:
    model sent `per_project_analysis` as a dict instead of a list
    (the spec_generator's god-mode shape). The reconstruct path must
    recover gracefully — convert dict-shape to list-shape so the
    spec_orchestrator doesn't fall through to the empty-report
    error path."""
    from v2.tool_schemas import reconstruct_discovery_report
    legacy_shape = {
        "summary": "Backend owns leads.",
        "per_project_analysis": {
            "proj_60bcd6ca3": {"affects": True, "why": "Owns LeadService"},
            "proj_9bc6d575e": {"affects": False, "why": "Read-only"},
        },
    }
    report = reconstruct_discovery_report(legacy_shape)
    assert report.ok is True
    assert len(report.per_project_analysis) == 2
    pids = {p.project_id for p in report.per_project_analysis}
    assert pids == {"proj_60bcd6ca3", "proj_9bc6d575e"}


def test_reconstruct_returns_failed_report_on_garbage_input():
    """None → DiscoveryReport with no error but empty summary
    (caller's `ok` check then handles it as a failed parse)."""
    from v2.tool_schemas import reconstruct_discovery_report
    report = reconstruct_discovery_report(None)
    assert report.summary == ""
    assert report.ok is False  # empty summary → ok=False


# ── Source-level wiring check for the agent ───────────────────────


def test_discovery_agent_wires_submit_tool_when_flag_on():
    """`v2/agents/discovery/agent.py` must:
       - import SUBMIT_DISCOVERY_REPORT_TOOL + the flag check
       - append the tool to litellm_tools when the flag is on
       - intercept the tool call by name in the tool-call dispatch
       - call reconstruct_discovery_report on captured args
       - return the validated report instead of routing through the gateway
    """
    src = _read("v2/agents/discovery/agent.py")
    assert "SUBMIT_DISCOVERY_REPORT_TOOL" in src, (
        "agent.py must import SUBMIT_DISCOVERY_REPORT_TOOL"
    )
    assert "submit_discovery_report_tool_enabled" in src, (
        "agent.py must gate the wiring on the flag"
    )
    assert "submit_discovery_report" in src, (
        "agent.py must reference the tool name in the dispatch path"
    )
    assert "reconstruct_discovery_report" in src, (
        "agent.py must call reconstruct_discovery_report to build the "
        "DiscoveryReport from captured args"
    )


def test_discovery_agent_intercepts_before_gateway_dispatch():
    """The submit_discovery_report intercept must run BEFORE
    `gateway.run_batch(tool_calls)` — otherwise the gateway raises
    'unknown tool' for submit_discovery_report and the loop dies."""
    src = _read("v2/agents/discovery/agent.py")
    intercept_pos = src.find("reconstruct_discovery_report")
    gateway_pos = src.find("gateway.run_batch(tool_calls)")
    assert intercept_pos != -1 and gateway_pos != -1, (
        "intercept or gateway-dispatch lines missing"
    )
    assert intercept_pos < gateway_pos, (
        "submit_discovery_report intercept must come BEFORE "
        "gateway.run_batch — otherwise the gateway raises 'unknown "
        "tool' and the loop crashes"
    )
