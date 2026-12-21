"""test_projects_routing — the kickoff chat is an interactive session state
routed like /feature (one owner per state), never a work state."""
from __future__ import annotations


def test_refine_handler_mapping():
    from initiatives.kickoff import kickoff_reply
    from v2.feature_design import feature_refine
    from v2.interactive_routes import refine_handler
    assert refine_handler("project_kickoff") is kickoff_reply
    assert refine_handler("feature_designing") is feature_refine


def test_project_kickoff_is_a_spec_flow_state_and_epic_park_state():
    from v2.epics.driver import HUMAN_PARK_STATES
    from v2.orchestration.spec_orchestrator import SPEC_FLOW_STATES
    assert "project_kickoff" in SPEC_FLOW_STATES
    assert "project_kickoff" in HUMAN_PARK_STATES


def test_kickoff_reply_signature_matches_feature_refine():
    import inspect

    from initiatives.kickoff import kickoff_reply
    from v2.feature_design import feature_refine
    a = inspect.signature(kickoff_reply)
    b = inspect.signature(feature_refine)
    assert list(a.parameters) == list(b.parameters)
