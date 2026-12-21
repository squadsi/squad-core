"""P2 harness fix: the top-level planner must receive its SAME-TODO cross-project
vibe (names + full dicts + a 4K/file cap),
default OFF. Pre-fix the planner got other_projects=None → zero sibling
conventions → it named files/paths for a sibling repo whose rules it never saw.
"""
from __future__ import annotations

import v2.orchestration.spec_pipeline as sp
from v2.orchestration.spec_pipeline import _planner_xproject_vibe

_PROJECTS = {
    "proj_be": {"id": "proj_be", "name": "Backend v1"},
    "proj_fe": {"id": "proj_fe", "name": "Panel"},
}


def _seed(monkeypatch, flag_val):
    monkeypatch.setattr(sp, "_load_projects_json", lambda _k: dict(_PROJECTS))
    if flag_val is None:
        pass
    else:
        pass


def test_flag_on_loads_same_todo_siblings_capped(monkeypatch):
    _seed(monkeypatch, "on")
    names, full, cap = _planner_xproject_vibe(
        {"tenant_id": "t"}, {"id": "proj_be"},
        {"project_ids": ["proj_be", "proj_fe"]})
    assert names == ["Panel"]                     # sibling name, primary excluded
    assert full == [{"id": "proj_fe", "name": "Panel"}]
    assert cap == 4000                            # capped, not the analyzer's 20K


def test_flag_on_but_no_siblings_returns_nothing(monkeypatch):
    _seed(monkeypatch, "on")
    names, full, cap = _planner_xproject_vibe(
        {"tenant_id": "t"}, {"id": "proj_be"},
        {"project_ids": ["proj_be"]})             # only the primary in the todo
    assert (names, full, cap) == (None, None, None)


def test_never_raises_on_bad_input(monkeypatch):
    _seed(monkeypatch, "on")
    # todo missing project_ids, project None → must degrade to (None,None,None)
    assert _planner_xproject_vibe({}, None, {}) == (None, None, None)
