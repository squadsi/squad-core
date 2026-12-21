"""test_execution_capsule_links — 2026-06-23.

Regression for the EMPTY ATLAS GRAPH bug: build_execution_capsule used to
traverse `list(allowed_ids)[:16]` — an arbitrary hash-ordered slice of an
unordered SET — calling links_for once per node. It kept landing on
link-less declaration nodes and reported 0 neighbors / 0 facts for files
that actually had thousands of links (DataContext.cs 2261,
MarketingController.cs 11370), so the executor silently fell back to
bash-grep instead of using a rich, indexed Atlas graph.

The fix: ONE batch `links_for_many(atlas_ids=ALL allowed)` query —
deterministic + complete. These tests pin that behaviour (DB mocked).
"""
from __future__ import annotations

from unittest import mock

from atlas import execution_capsule as ec
from atlas.models import AtlasLink, AtlasNode


def _node(i, fp, kind, name):
    return AtlasNode(
        id=i, tenant_id="t", workspace_id="w", project_id="p",
        repo_name="r", kind=kind, name=name, file_path=fp,
    )


def _link(s, d, lt="calls", conf=0.9):
    return AtlasLink(
        id=s * 1000 + d, tenant_id="t", workspace_id="w",
        src_atlas_id=s, dst_atlas_id=d, link_type=lt, confidence=conf,
    )


def test_capsule_uses_one_batch_query_and_is_not_empty():
    allowed = [_node(1, "ctrl.cs", "endpoint", "GetX"),
               _node(2, "ctx.cs", "class", "Ctx")]
    links = [_link(1, 2), _link(1, 99)]   # internal (1↔2) + neighbor (99)
    neighbor = _node(99, "helper.cs", "function", "helper")
    with mock.patch.object(ec, "_atlas_nodes_in_files", return_value=allowed), \
         mock.patch.object(ec, "_atlas_links_for_many", return_value=links) as m_links, \
         mock.patch("atlas.db.nodes_by_ids", return_value=[neighbor]):
        cap = ec.build_execution_capsule(
            tenant_id="t", workspace_id="w", project_id="p",
            allowed_edit_files=["ctrl.cs", "ctx.cs"], acceptance_check="- it works",
        )
    # ONE batch query, given ALL allowed ids (not a per-node 16-slice loop)
    assert m_links.call_count == 1
    assert sorted(m_links.call_args.kwargs["atlas_ids"]) == [1, 2]
    # neighbor → read_first ; internal link → atlas_fact ; capsule NOT empty
    assert "helper.cs" in cap.read_first
    assert len(cap.atlas_facts) == 1 and cap.atlas_facts[0]["type"] == "calls"
    assert not cap.is_empty()


def test_capsule_batch_called_exactly_once_for_many_nodes():
    allowed = [_node(i, f"f{i}.cs", "function", f"fn{i}") for i in range(1, 40)]
    with mock.patch.object(ec, "_atlas_nodes_in_files", return_value=allowed), \
         mock.patch.object(ec, "_atlas_links_for_many", return_value=[]) as m, \
         mock.patch("atlas.db.nodes_by_ids", return_value=[]):
        ec.build_execution_capsule(
            tenant_id="t", workspace_id="w", project_id="p",
            allowed_edit_files=["x.cs"], acceptance_check="",
        )
    # 39 allowed nodes → still exactly ONE links query (was up to 16 per build)
    assert m.call_count == 1
    assert len(m.call_args.kwargs["atlas_ids"]) == 39


def test_capsule_empty_when_no_nodes_indexed():
    # genuinely-new file with no atlas nodes → minimal capsule, no links query
    with mock.patch.object(ec, "_atlas_nodes_in_files", return_value=[]), \
         mock.patch.object(ec, "_atlas_links_for_many", return_value=[]) as m:
        cap = ec.build_execution_capsule(
            tenant_id="t", workspace_id="w", project_id="p",
            allowed_edit_files=["brand_new.cs"], acceptance_check="",
        )
    assert m.call_count == 0
    assert cap.read_first == [] and cap.atlas_facts == []
