"""test_empty_plan_corrective — the empty-plan re-plan loop breaker.

Root cause (spec_e2824): on a FEATURE spec the planner never gets discovery's
concrete target, emits an empty plan, and re-plans with the same grounding. These
pin: the corrective fires ONLY on an empty-plan error, injects discovery's evidence
files SCOPED to the milestone's project, and is truly no-raise on bad shapes.
"""
from v2.agents.planning.empty_plan_corrective import (
    build_corrective_block,
    is_empty_plan_error,
)

_INV = {
    "discovery_component_inventory": [
        {"component": "TranscriptWebhook", "status": "missing", "project_id": "p1",
         "evidence": ["src/api/webhooks/fireflies.py", "src/api/routes.py"]},
        {"component": "MeetingModel", "status": "partial", "project_id": "p1",
         "evidence": ["src/models/meeting.py"]},
        {"component": "OtherRepoThing", "status": "missing", "project_id": "p2",
         "evidence": ["other/repo/file.py"]},
    ]
}


def test_is_empty_plan_error_is_narrow():
    assert is_empty_plan_error("planner_emitted_empty_plan: machine_plan has no files")
    assert is_empty_plan_error("empty machine_plan")
    assert not is_empty_plan_error("")
    assert not is_empty_plan_error("PLAN_VERIFY_FAILED: file not found")
    assert not is_empty_plan_error("files_to_modify path invalid")  # not hijacked


def test_corrective_only_fires_on_empty_plan_error():
    assert build_corrective_block(_INV, "PLAN_VERIFY_FAILED", project_id="p1") == ""
    assert build_corrective_block(_INV, "", project_id="p1") == ""


def test_corrective_injects_this_projects_evidence_only():
    block = build_corrective_block(_INV, "planner_emitted_empty_plan", project_id="p1")
    assert "anchor here" in block.lower()
    assert "src/api/webhooks/fireflies.py" in block
    assert "src/models/meeting.py" in block
    assert "TranscriptWebhook" in block
    # a SIBLING project's file must NOT be injected (fable wrong-repo fix)
    assert "other/repo/file.py" not in block
    assert "NO_CHANGES_NEEDED" in block and "submit_plan" in block


def test_corrective_falls_back_to_all_when_no_project_match():
    # single-project spec: milestone project_id unset → use all components
    block = build_corrective_block(_INV, "planner_emitted_empty_plan", project_id="")
    assert "src/api/webhooks/fireflies.py" in block
    assert "other/repo/file.py" in block  # no scoping → all included


def test_corrective_surfaces_cross_project_work_when_own_project_is_complete():
    # spec_ff0173: the milestone is scoped to project A, but A is all-complete and
    # the only actionable (partial) component lives in sibling project B — the alert
    # code. Scoping to A hides the sole anchor → empty plan every retry. The
    # cross-project fallback keeps B's evidence so the planner can anchor on the real
    # integration point.
    inv = {"discovery_component_inventory": [
        {"component": "SsoSubscribe", "status": "complete", "project_id": "pA",
         "evidence": ["sso/subscribe.py"]},
        {"component": "PaymentFailureAlert", "status": "partial", "project_id": "pB",
         "evidence": ["backend/PaymentsService.cs"]},
    ]}
    block = build_corrective_block(inv, "planner_emitted_empty_plan", project_id="pA")
    assert "backend/PaymentsService.cs" in block      # the real (sibling) anchor surfaces
    assert "PaymentFailureAlert" in block


def test_cross_project_fallback_does_not_loosen_the_scope_when_own_project_has_work():
    # regression guard for the fable wrong-repo fix: when the milestone's OWN project
    # has work-needed components, stay tightly scoped — never leak a sibling's file.
    block = build_corrective_block(_INV, "planner_emitted_empty_plan", project_id="p1")
    assert "other/repo/file.py" not in block


def test_corrective_empty_when_no_discovery_target():
    assert build_corrective_block({"discovery_component_inventory": []},
                                  "planner_emitted_empty_plan", project_id="p1") == ""
    assert build_corrective_block(None, "planner_emitted_empty_plan") == ""


def test_corrective_caps_evidence_files():
    big = {"discovery_component_inventory": [
        {"component": "C", "status": "missing", "project_id": "p1",
         "evidence": [f"dir/f{i}.py" for i in range(50)]}]}
    block = build_corrective_block(big, "planner_emitted_empty_plan", project_id="p1")
    anchor_lines = [ln for ln in block.splitlines()
                    if ln.startswith("- `dir/f")]
    assert len(anchor_lines) <= 12


def test_no_raise_on_bad_inventory_shapes():
    # evidence as a non-list, component as a non-dict, inventory as a non-list —
    # a loop-breaker must NEVER crash planning.
    assert build_corrective_block(
        {"discovery_component_inventory": [{"component": "X", "evidence": 42}]},
        "planner_emitted_empty_plan", project_id="p1") == ""
    assert build_corrective_block(
        {"discovery_component_inventory": ["not-a-dict", 7]},
        "planner_emitted_empty_plan") == ""
    assert build_corrective_block(
        {"discovery_component_inventory": "nope"},
        "planner_emitted_empty_plan") == ""
