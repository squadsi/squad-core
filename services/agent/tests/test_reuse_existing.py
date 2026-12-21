"""spec_e7e2c5 duplicate-work root: discovery marked the trainee cert-download
backend `complete` (the `.../my-download/` route exists), but the planner never
received that status and shipped a functional DUPLICATE. This pins the fix —
the planner now gets an 'ALREADY BUILT — reuse, do NOT rebuild' block for every
component discovery found to exist, and `missing` stays a build target."""
import inspect

from v2.agents.planning.reuse_existing import build_reuse_existing_block


def _sd(inventory):
    return {"discovery_component_inventory": inventory}


def test_complete_component_is_listed_as_reuse_not_rebuild():
    block = build_reuse_existing_block(_sd([
        {"component": "Trainee self-service certificate download backend endpoint",
         "status": "complete", "project_id": "proj_0a132",
         "evidence": ["proj_0a132/b2bService/dashboard/urls.py"]},
    ]), project_id="proj_0a132")
    assert "ALREADY BUILT" in block
    assert "do NOT rebuild" in block
    assert "REUSE as-is" in block
    assert "certificate download backend endpoint" in block
    assert "dashboard/urls.py" in block          # the existing evidence is surfaced
    assert "proj_0a132" not in block             # the proj_<id>/ locator prefix is stripped


def test_partial_and_broken_are_complete_in_place_never_duplicate():
    block = build_reuse_existing_block(_sd([
        {"component": "Opt-in endpoint", "status": "partial", "evidence": ["a.py"]},
        {"component": "Legacy report", "status": "broken", "evidence": ["b.py"]},
    ]))
    assert "COMPLETE/FIX the EXISTING code in place" in block
    assert "never a parallel copy" in block


def test_missing_component_is_NOT_listed_it_is_a_build_target():
    # a genuinely-missing component must NOT appear (it's a build, not a reuse)
    block = build_reuse_existing_block(_sd([
        {"component": "Trainee 'my completed courses' page", "status": "missing",
         "evidence": ["x.ts"]},
    ]))
    assert block == ""


def test_mixed_inventory_lists_only_existing():
    block = build_reuse_existing_block(_sd([
        {"component": "cert download backend", "status": "complete", "evidence": ["u.py"]},
        {"component": "my-courses page", "status": "missing", "evidence": ["p.ts"]},
    ]))
    assert "cert download backend" in block
    assert "my-courses page" not in block


def test_project_scoping_prefers_this_project():
    inv = [
        {"component": "this-proj thing", "status": "complete", "project_id": "P1", "evidence": ["a"]},
        {"component": "sibling thing", "status": "complete", "project_id": "P2", "evidence": ["b"]},
    ]
    block = build_reuse_existing_block(_sd(inv), project_id="P1")
    assert "this-proj thing" in block
    assert "sibling thing" not in block


def test_foreign_project_components_are_NOT_dumped_into_this_milestone():
    # fable backfire fix: rows scoped to OTHER projects must NOT surface as
    # "reuse" here — else the planner NO_CHANGES a genuinely-missing milestone
    # because the sibling backend showed complete "elsewhere".
    inv = [
        {"component": "sibling backend", "status": "complete", "project_id": "P2", "evidence": ["b"]},
    ]
    assert build_reuse_existing_block(_sd(inv), project_id="P1") == ""


def test_unscoped_inventory_falls_back_to_all_single_project_spec():
    # single-project spec: rows carry NO project_id, milestone project_id unset
    inv = [{"component": "the thing", "status": "complete", "evidence": ["a.py"]}]
    assert "the thing" in build_reuse_existing_block(_sd(inv), project_id="P1")
    assert "the thing" in build_reuse_existing_block(_sd(inv), project_id="")


def test_proj_prefix_stripped_from_evidence():
    block = build_reuse_existing_block(_sd([
        {"component": "x", "status": "complete",
         "evidence": ["proj_abc123def/v1API/MAS.Data/Models/X.cs"]},
    ]))
    assert "v1API/MAS.Data/Models/X.cs" in block
    assert "proj_abc123def" not in block


def test_no_changes_scope_is_this_todo_not_the_whole_request():
    block = build_reuse_existing_block(_sd([
        {"component": "x", "status": "complete", "evidence": ["a"]},
    ]))
    assert "THIS todo's task" in block
    assert "this does NOT mean THIS todo has nothing to do" in block


def test_evidence_dict_shape_is_handled():
    block = build_reuse_existing_block(_sd([
        {"component": "x", "status": "complete", "evidence": [{"file": "svc/x.cs"}]},
    ]))
    assert "svc/x.cs" in block


def test_bad_shapes_are_noop():
    assert build_reuse_existing_block(None) == ""
    assert build_reuse_existing_block({}) == ""
    assert build_reuse_existing_block(_sd("nope")) == ""
    assert build_reuse_existing_block(_sd([])) == ""
    assert build_reuse_existing_block(_sd(["garbage", 123])) == ""


def test_block_is_injected_at_the_planner_seam():
    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline)
    assert "build_reuse_existing_block(" in src
    assert "_planner_extra_parts.append(_reuse_block)" in src
