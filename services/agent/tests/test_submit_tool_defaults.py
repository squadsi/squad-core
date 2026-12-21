"""R3 — the structured submit_plan path is ON by default (durable), so a lost
env var can't silently drop the planner back to the brittle prose path."""
from v2.tool_schemas import submit_plan_tool_enabled


def test_submit_plan_default_on(monkeypatch):
    monkeypatch.delenv("SQ_PLANNER_SUBMIT_PLAN_TOOL", raising=False)
    assert submit_plan_tool_enabled() is True


def test_submit_plan_explicit_off(monkeypatch):
    monkeypatch.setenv("SQ_PLANNER_SUBMIT_PLAN_TOOL", "false")
    assert submit_plan_tool_enabled() is False


def test_discovery_submit_tool_default_on(monkeypatch):
    # R6: discovery's structured submit tool is ON by default (durable).
    monkeypatch.delenv("SQ_DISCOVERY_SUBMIT_TOOL", raising=False)
    from v2.tool_schemas import submit_discovery_report_tool_enabled
    assert submit_discovery_report_tool_enabled() is True


def test_discovery_submit_tool_explicit_off(monkeypatch):
    monkeypatch.setenv("SQ_DISCOVERY_SUBMIT_TOOL", "false")
    from v2.tool_schemas import submit_discovery_report_tool_enabled
    assert submit_discovery_report_tool_enabled() is False
