"""test_atlas_tools — LLM tool wrappers + caching + tenancy.

Mostly unit-y but uses the atlas DB layer underneath, so they need
DATABASE_URL. Self-skip otherwise.
"""
from __future__ import annotations

import json
import os
import uuid

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.getenv("DATABASE_URL"),
        reason="atlas tools tests require DATABASE_URL",
    ),
]


@pytest.fixture
def tenant():
    return f"tenant_tools_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def workspace():
    return f"ws_tools_{uuid.uuid4().hex[:8]}"


@pytest.fixture(autouse=True)
def _cleanup(tenant):
    yield
    try:
        from atlas import db as _adb
        with _adb.tenant_cursor(tenant) as cur:
            cur.execute("DELETE FROM project_atlas_links")
            cur.execute("DELETE FROM project_atlas")
    except Exception:
        pass


def test_factory_refuses_blank_ids():
    from atlas import build_atlas_tools
    assert build_atlas_tools("", "ws_x") == []
    assert build_atlas_tools("tenant_x", "") == []
    assert build_atlas_tools("", "") == []


def test_factory_returns_four_tools(tenant, workspace):
    from atlas import build_atlas_tools
    tools = build_atlas_tools(tenant, workspace)
    assert len(tools) == 4
    names = {t.name for t in tools}
    assert names == {"atlas_lookup", "atlas_endpoint", "atlas_table", "atlas_links"}


def test_atlas_lookup_returns_nodes(tenant, workspace):
    from atlas import build_atlas_tools, upsert_node

    upsert_node(
        tenant, workspace_id=workspace,
        project_id="p1", repo_name="r",
        kind="endpoint", name="GET /reports/learners",
        file_path="services.py",
    )
    upsert_node(
        tenant, workspace_id=workspace,
        project_id="p2", repo_name="r",
        kind="endpoint", name="POST /reports",
        file_path="api.py",
    )

    tools = build_atlas_tools(tenant, workspace)
    lookup = next(t for t in tools if t.name == "atlas_lookup")
    raw = lookup.invoke({"query": "reports", "kinds": ["endpoint"]})
    payload = json.loads(raw)
    assert payload["count"] == 2
    names = {n["name"] for n in payload["nodes"]}
    assert "GET /reports/learners" in names
    assert "POST /reports" in names


def test_atlas_table_cross_project(tenant, workspace):
    from atlas import build_atlas_tools, upsert_node

    upsert_node(
        tenant, workspace_id=workspace,
        project_id="proj_b2b", repo_name="b2b",
        kind="db_table", name="MAS_QUI_Attendance",
        file_path="services.py",
        attrs={"orm": "django"},
    )
    upsert_node(
        tenant, workspace_id=workspace,
        project_id="proj_v1", repo_name="v1",
        kind="db_table", name="MAS_QUI_Attendance",
        file_path="MAS.cs",
        attrs={"orm": "ef"},
    )

    tools = build_atlas_tools(tenant, workspace)
    tbl = next(t for t in tools if t.name == "atlas_table")
    raw = tbl.invoke({"name": "MAS_QUI_Attendance"})
    payload = json.loads(raw)
    assert payload["count"] == 2
    projects = {n["project"] for n in payload["tables"]}
    assert projects == {"proj_b2b", "proj_v1"}


def test_atlas_endpoint_with_method_filter(tenant, workspace):
    from atlas import build_atlas_tools, upsert_node

    upsert_node(
        tenant, workspace_id=workspace,
        project_id="p", repo_name="r",
        kind="endpoint", name="GET /users",
        file_path="api.py",
        attrs={"method": "GET", "path": "/users"},
    )
    upsert_node(
        tenant, workspace_id=workspace,
        project_id="p", repo_name="r",
        kind="endpoint", name="POST /users",
        file_path="api.py",
        attrs={"method": "POST", "path": "/users"},
    )

    tools = build_atlas_tools(tenant, workspace)
    ep = next(t for t in tools if t.name == "atlas_endpoint")

    # No method filter → both
    payload = json.loads(ep.invoke({"path": "users"}))
    assert payload["count"] == 2

    # Method filter → only GET
    payload = json.loads(ep.invoke({"path": "users", "method": "GET"}))
    assert payload["count"] == 1
    assert payload["endpoints"][0]["attrs"]["method"] == "GET"


def test_atlas_links_returns_edges(tenant, workspace):
    from atlas import build_atlas_tools, upsert_link, upsert_node

    e = upsert_node(
        tenant, workspace_id=workspace,
        project_id="proj_b2b", repo_name="b2b",
        kind="endpoint", name="GET /x", file_path="x.py",
    )
    t = upsert_node(
        tenant, workspace_id=workspace,
        project_id="proj_v1", repo_name="v1",
        kind="db_table", name="users", file_path="users.cs",
    )
    upsert_link(
        tenant, workspace_id=workspace,
        src_atlas_id=e.id, dst_atlas_id=t.id,
        link_type="endpoint_reads_table",
        confidence=0.95,
    )

    tools = build_atlas_tools(tenant, workspace)
    links = next(tt for tt in tools if tt.name == "atlas_links")

    raw = links.invoke({"atlas_id": e.id})
    payload = json.loads(raw)
    assert payload["count"] == 1
    assert payload["links"][0]["type"] == "endpoint_reads_table"
    assert payload["links"][0]["confidence"] == 0.95


def test_atlas_tools_tenant_isolation(workspace):
    """Tenant A's tool MUST NOT see tenant B's nodes."""
    from atlas import build_atlas_tools, upsert_node

    tA = f"tenant_iso_a_{uuid.uuid4().hex[:8]}"
    tB = f"tenant_iso_b_{uuid.uuid4().hex[:8]}"

    upsert_node(
        tA, workspace_id=workspace,
        project_id="p", repo_name="r",
        kind="endpoint", name="GET /secret-from-a",
        file_path="a.py",
    )
    upsert_node(
        tB, workspace_id=workspace,
        project_id="p", repo_name="r",
        kind="endpoint", name="GET /secret-from-b",
        file_path="b.py",
    )

    tools_a = build_atlas_tools(tA, workspace)
    lookup_a = next(t for t in tools_a if t.name == "atlas_lookup")
    payload = json.loads(lookup_a.invoke({"query": "secret"}))
    names = {n["name"] for n in payload["nodes"]}
    assert "GET /secret-from-a" in names
    assert "GET /secret-from-b" not in names, (
        "Tenant A's atlas_lookup tool returned tenant B's data"
    )

    # Cleanup tenant B (autouse only handles its bound tenant fixture).
    from atlas import db as _adb
    with _adb.tenant_cursor(tB) as cur:
        cur.execute("DELETE FROM project_atlas")
    with _adb.tenant_cursor(tA) as cur:
        cur.execute("DELETE FROM project_atlas")


def test_atlas_lookup_caches_via_redis(tenant, workspace):
    """Two identical calls hit the cache — the second response is
    byte-identical to the first even after the underlying row was
    modified, because the cache returns the snapshot."""
    from atlas import build_atlas_tools, upsert_node
    from atlas.tools import _get_redis

    if _get_redis() is None:
        pytest.skip("Redis unavailable; cache test cannot validate")

    n = upsert_node(
        tenant, workspace_id=workspace,
        project_id="p", repo_name="r",
        kind="endpoint", name="GET /cache-test",
        file_path="api.py", signature="def cache_test()",
    )
    tools = build_atlas_tools(tenant, workspace)
    lookup = next(t for t in tools if t.name == "atlas_lookup")
    first = lookup.invoke({"query": "cache-test"})

    # Mutate the node — bumps signature, but the cached response
    # should be returned unchanged.
    upsert_node(
        tenant, workspace_id=workspace,
        project_id="p", repo_name="r",
        kind="endpoint", name="GET /cache-test",
        file_path="api.py", signature="def cache_test_NEW_SIGNATURE()",
    )
    second = lookup.invoke({"query": "cache-test"})
    assert first == second, (
        "cache miss: second call should have returned the cached body"
    )
