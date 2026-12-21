"""test_epics_decompose — M2 decomposition validation (the dependency law).

The design's hard rule: a spec may depend ONLY on an EARLIER phase, never on a
same-phase sibling (parallel PRs off main) nor forward. These prove the validator
catches sibling/forward/dangling/duplicate deps and passes a clean plan.
"""
from v2.epics.decompose import approval_text, validate_decomposition


def _u(phases):
    return {"title": "T", "suggested_phases": phases}


def test_clean_cross_phase_plan_passes():
    u = _u([
        {"title": "Foundation", "specs": [
            {"title": "schema", "depends_on": []},
            {"title": "auth", "depends_on": []}]},
        {"title": "Builder", "specs": [
            {"title": "funnel-ui", "depends_on": ["schema"]},   # earlier phase ✓
            {"title": "page-ui", "depends_on": ["Foundation"]}]},  # earlier phase title ✓
    ])
    v = validate_decomposition(u)
    assert v["ok"] is True and v["violations"] == []
    assert v["stats"] == {"phases": 2, "specs": 4}


def test_sibling_dependency_is_a_violation():
    u = _u([{"title": "P1", "specs": [
        {"title": "a", "depends_on": []},
        {"title": "b", "depends_on": ["a"]}]}])  # same-phase sibling ✗
    v = validate_decomposition(u)
    assert v["ok"] is False
    assert any("SIBLING" in x for x in v["violations"])


def test_forward_dependency_is_a_violation():
    u = _u([
        {"title": "P1", "specs": [{"title": "a", "depends_on": ["b"]}]},  # b is later ✗
        {"title": "P2", "specs": [{"title": "b", "depends_on": []}]},
    ])
    v = validate_decomposition(u)
    assert v["ok"] is False
    assert any("FORWARD" in x for x in v["violations"])


def test_dangling_dependency_is_a_violation():
    u = _u([{"title": "P1", "specs": [
        {"title": "a", "depends_on": ["ghost"]}]}])
    v = validate_decomposition(u)
    assert v["ok"] is False
    assert any("unknown" in x for x in v["violations"])


def test_duplicate_spec_title_flagged():
    u = _u([
        {"title": "P1", "specs": [{"title": "dup", "depends_on": []}]},
        {"title": "P2", "specs": [{"title": "dup", "depends_on": []}]},
    ])
    v = validate_decomposition(u)
    assert v["ok"] is False
    assert any("duplicate" in x for x in v["violations"])


def test_empty_phase_flagged():
    v = validate_decomposition(_u([{"title": "P1", "specs": []}]))
    assert v["ok"] is False and any("no specs" in x for x in v["violations"])


def test_approval_text_lists_phases_and_deps():
    u = _u([
        {"title": "Foundation", "specs": [{"title": "schema", "depends_on": []}]},
        {"title": "Builder", "specs": [{"title": "ui", "depends_on": ["schema"]}]},
    ])
    txt = approval_text(u)
    assert "Phase 1: Foundation" in txt and "Phase 2: Builder" in txt
    assert "after: schema" in txt
    assert "2 phases · 2 specs" in txt
