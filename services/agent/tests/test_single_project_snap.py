"""Single-project snap — prevents the empty-plan / wrong-project drift
(2026-06-14).

Prod failure (spec_62900c430d9c47ff "prevent dup product-category link",
spec_84422f "sitemap for Main App"): the task clearly concerns ONE
project, but discovery sees all 6 workspace projects, and the spec_gen
LLM tagged a todo with a stray SECOND project. That lone stray tag made
the distinct-project count >= 2 → `multi_project_requires_contracts`
fired → regen thrash → contracts gate → the customer got
"ما قدرت أحوّل طلبك... specify which project" (and on the other path, an
empty plan → "Done." with no PR).

`_snap_single_project_todos` runs BEFORE validation: when discovery's
authoritative affected list names exactly ONE project, it drops stray
extra tags so the multi-project gate can't fire on single-project work.
"""
from __future__ import annotations

from v2.agents.spec_generator import _snap_single_project_todos


def _spec(todos, contracts=None):
    return {
        "intent": "prevent duplicate product-category link",
        "projects": {"proj_v1": {"role": "edit", "why": "x",
                                 "expected_change": "y"}},
        "todos": todos,
        "contracts": contracts or [],
    }


def test_snap_drops_stray_tag_when_discovery_single_project():
    parsed = _spec([
        {"title": "a", "description": "update CreateDdownloadCommand",
         "edit_project_ids": ["proj_v1"], "acceptance": "no dup"},
        {"title": "b", "description": "update UpdateDdownloadCommand",
         "edit_project_ids": ["proj_v1", "proj_v2_stray"], "acceptance": "no dup"},
    ])
    n = _snap_single_project_todos(parsed, {"discovery_affected_project_ids": ["proj_v1"]})
    assert n == 1
    pids = {p for t in parsed["todos"] for p in t["edit_project_ids"]}
    assert pids == {"proj_v1"}


def test_snap_collapses_to_single_project_so_gate_cannot_fire():
    """The contracts gate fires when todos touch >=2 distinct projects
    with no contracts. After the snap (discovery=1 project), the distinct
    edit-project count is exactly 1 — so the multi-project gate CANNOT
    fire on this spec regardless of contracts. That's the whole point:
    a stray tag can no longer block single-project work."""
    todos = [
        {"title": "a", "description": "update CreateDdownloadCommand handler in MAS",
         "edit_project_ids": ["proj_v1"], "acceptance": "duplicate link rejected"},
        {"title": "b", "description": "update UpdateDdownloadCommand handler in MAS",
         "edit_project_ids": ["proj_v1", "proj_v2_stray"], "acceptance": "duplicate link rejected"},
    ]
    # Distinct projects BEFORE snap = 2 (the condition the gate keys on).
    pre = _spec([dict(t) for t in todos])
    pre_distinct = {p for t in pre["todos"] for p in t["edit_project_ids"]}
    assert len(pre_distinct) == 2  # would satisfy the gate's >=2 trigger

    # After snap: exactly 1 distinct project → gate's >=2 trigger impossible.
    post = _spec([dict(t) for t in todos])
    _snap_single_project_todos(post, {"discovery_affected_project_ids": ["proj_v1"]})
    post_distinct = {p for t in post["todos"] for p in t["edit_project_ids"]}
    assert post_distinct == {"proj_v1"}
    assert len(post_distinct) == 1


def test_snap_noop_when_discovery_multi_project():
    """Genuinely multi-project: discovery names 2 → do NOT snap (we must
    not hide real cross-project work)."""
    parsed = _spec([
        {"title": "a", "description": "x", "edit_project_ids": ["proj_v1", "proj_v2"]},
    ])
    n = _snap_single_project_todos(parsed, {"discovery_affected_project_ids": ["proj_v1", "proj_v2"]})
    assert n == 0
    assert parsed["todos"][0]["edit_project_ids"] == ["proj_v1", "proj_v2"]


def test_snap_leaves_todo_naming_only_other_project():
    """A todo that names ONLY a different project is a real cross-project
    signal — leave it for the downstream coercion/gate, don't rewrite."""
    parsed = _spec([
        {"title": "a", "description": "main work", "edit_project_ids": ["proj_v1"]},
        {"title": "b", "description": "sibling-only", "edit_project_ids": ["proj_other"]},
    ])
    n = _snap_single_project_todos(parsed, {"discovery_affected_project_ids": ["proj_v1"]})
    assert n == 0  # nothing snapped: todo b doesn't include proj_v1
    assert parsed["todos"][1]["edit_project_ids"] == ["proj_other"]


def test_snap_noop_when_no_discovery():
    parsed = _spec([{"title": "a", "description": "x",
                     "edit_project_ids": ["proj_v1", "proj_v2"]}])
    assert _snap_single_project_todos(parsed, None) == 0
    assert _snap_single_project_todos(parsed, {}) == 0


def test_snap_never_raises_on_garbage():
    # malformed inputs must not raise — spec-gen must never crash here
    assert _snap_single_project_todos(None, {"discovery_affected_project_ids": ["p"]}) == 0
    assert _snap_single_project_todos({"todos": "not a list"},
                                      {"discovery_affected_project_ids": ["p"]}) == 0
    assert _snap_single_project_todos({"todos": [None, "x", 3]},
                                      {"discovery_affected_project_ids": ["p"]}) == 0
