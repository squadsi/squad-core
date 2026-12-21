"""test_atlas_miss_honesty — Atlas-miss must be distinguishable from absence.

2026-06-25 root-cause fix. Every Atlas query tool used to return a bare
{"count": 0} on a miss, indistinguishable from "this code doesn't exist."
The analyzer read count:0 as "absent", wrote placeholder analysis or
guessed a wrong fix, and the planner shipped it (World Cup
`payrequestoffers`, filterCourses).

Fix: a miss now carries `atlas_miss: true` + an explicit note telling the
model NOT-INDEXED != absent, verify with search_codebase/read_file.

These tests mock the underlying lookup fns so no DB/Bedrock is needed —
they assert the tool's JSON envelope shape on hit vs miss.
"""
from __future__ import annotations

import json
from unittest import mock

from atlas import tools as atlas_tools


def _get_tool(tools, name):
    for t in tools:
        if getattr(t, "name", "") == name:
            return t
    raise AssertionError(f"tool {name} not built")


def _invoke(tool, **kwargs):
    # langchain @tool — call via .invoke with the arg dict
    return tool.invoke(kwargs)


def test_atlas_lookup_miss_carries_signal():
    """Zero rows → atlas_miss:true + note. The model must not read it
    as 'code absent'."""
    with mock.patch.object(atlas_tools, "atlas_lookup_fn", return_value=[]), \
         mock.patch.object(atlas_tools, "_cache_get", return_value=None), \
         mock.patch.object(atlas_tools, "_cache_set"):
        tools = atlas_tools.build_atlas_tools("tenant_x", "ws_x")
        out = json.loads(_invoke(_get_tool(tools, "atlas_lookup"),
                                 query="payrequestoffers"))
    assert out["count"] == 0
    assert out.get("atlas_miss") is True
    assert "ATLAS_MISS" in out.get("note", "")
    assert "search_codebase" in out["note"]


class _Node:
    """Minimal AtlasNode stand-in with real (JSON-serializable) fields."""
    def __init__(self):
        self.id = 1
        self.kind = "endpoint"
        self.name = "payrequestoffers"
        self.project_id = "p"
        self.repo_name = "r"
        self.file_path = "API.cs"
        self.line_start = 543
        self.line_end = 543
        self.signature = "POST payrequestoffers"
        self.attrs = {}
        self.body_snippet = None


def test_atlas_lookup_hit_has_no_miss_flag():
    """A real hit must NOT carry the miss flag."""
    fake_node = _Node()
    with mock.patch.object(atlas_tools, "atlas_lookup_fn", return_value=[fake_node]), \
         mock.patch.object(atlas_tools, "_cache_get", return_value=None), \
         mock.patch.object(atlas_tools, "_cache_set"):
        tools = atlas_tools.build_atlas_tools("tenant_x", "ws_x")
        out = json.loads(_invoke(_get_tool(tools, "atlas_lookup"),
                                 query="payrequestoffers"))
    assert out["count"] == 1
    assert "atlas_miss" not in out
    assert "note" not in out


def test_atlas_endpoint_and_table_miss_carry_signal():
    with mock.patch.object(atlas_tools, "atlas_endpoint_lookup", return_value=[]), \
         mock.patch.object(atlas_tools, "atlas_table_lookup", return_value=[]), \
         mock.patch.object(atlas_tools, "_cache_get", return_value=None), \
         mock.patch.object(atlas_tools, "_cache_set"):
        tools = atlas_tools.build_atlas_tools("tenant_x", "ws_x")
        ep = json.loads(_invoke(_get_tool(tools, "atlas_endpoint"), path="/browse/category"))
        tb = json.loads(_invoke(_get_tool(tools, "atlas_table"), name="MAS_FOO"))
    for out in (ep, tb):
        assert out["count"] == 0
        assert out.get("atlas_miss") is True
        assert "ATLAS_MISS" in out.get("note", "")
