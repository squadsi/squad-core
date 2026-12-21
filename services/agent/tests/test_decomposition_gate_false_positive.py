"""Decomposition-gate false-positive fix (2026-06-17).

The single-todo decomposition gate (spec_generator._validate_spec_json)
hard-rejected a deliberately-narrow single-project change because its
acceptance criteria merely MENTIONED plurals ("all pages across the site").
Live false positive (sid fdd26b60): customer wrote "Project: Acme
Python Backend V2 — Modify ONLY <sitemap path>", discovery found exactly 1
affected project, the model correctly produced 1 todo — blocked anyway,
customer told "specify which projects need editing".

Fix: the gate skips when the spec touches only ONE project (a single-project
change is not the multi-component-rebuild monolith the gate guards against),
and the weakest bare-plural markers were removed.
"""
from __future__ import annotations

from v2.agents.spec_generator import _validate_spec_json


def _sitemap_spec() -> dict:
    """The real false-positive shape: 1 project, 1 todo, sitemap acceptance
    that mentions 'all pages'."""
    return {
        "scope_hint": "work",
        "intent": "modify sitemap path",
        "todos": [{
            "title": "Add domain prefix to sitemap paths",
            "description": "Modify sitemap_view.py to prepend the domain by page type",
            "edit_project_ids": ["proj_e33fb2b103a7"],
        }],
        "acceptance_criteria": [
            "the sitemap endpoint returns correct paths for all pages across the site",
        ],
        "confidence": 0.85,
        "projects": {"proj_e33fb2b103a7": {"role": "edit"}},
    }


def test_single_project_narrow_change_not_decomposition_blocked():
    ok, err = _validate_spec_json(_sitemap_spec(), {"proj_e33fb2b103a7"})
    assert ok, f"single-project sitemap change wrongly blocked: {err}"
    assert "spec_decomposition_failed" not in (err or "")


def test_weak_subject_matter_markers_removed():
    """Bare plural / subject-matter markers no longer imply multi-component
    scope (they describe WHAT, not HOW MANY artifacts)."""
    from v2.agents.spec_generator import _MULTI_COMPONENT_ACCEPTANCE_MARKERS as M
    for weak in (" components ", " pages ", " pages.", "across the", "في كل"):
        assert weak not in M, f"weak marker {weak!r} should have been removed"


def test_genuine_multi_component_still_caught():
    """A real multi-component rebuild across 2 projects with 1 todo must NOT
    pass (caught by decomposition or the multi-project-contracts gate)."""
    spec = {
        "scope_hint": "work",
        "intent": "rebuild the learning portal UI",
        "todos": [{
            "title": "rebuild everything",
            "description": "rebuild all components and pages",
            "edit_project_ids": ["proj_a", "proj_b"],
        }],
        "acceptance_criteria": ["rebuild all components and every page"],
        "confidence": 0.85,
        "projects": {"proj_a": {"role": "edit"}, "proj_b": {"role": "edit"}},
    }
    ok, err = _validate_spec_json(spec, {"proj_a", "proj_b"})
    assert not ok, "genuine multi-project monolith wrongly passed"


def test_strong_markers_kept():
    """Explicit all/every quantifiers + multi-artifact conjunctions stay."""
    from v2.agents.spec_generator import _MULTI_COMPONENT_ACCEPTANCE_MARKERS as M
    for strong in ("all components", "every page", "lessons and courses",
                   "جميع الصفحات"):
        assert strong in M, f"strong marker {strong!r} should be kept"
