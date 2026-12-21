"""test_atlas_linker — cross-project link discovery.

Integration tests against a real Postgres with migration 036 applied.
Self-skip when DATABASE_URL isn't set.
"""
from __future__ import annotations

import os
import uuid

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.getenv("DATABASE_URL"),
        reason="atlas linker tests require DATABASE_URL (real Postgres)",
    ),
]


@pytest.fixture
def tenant():
    return f"tenant_link_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def workspace():
    return f"ws_link_{uuid.uuid4().hex[:8]}"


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


def test_shares_table_links_two_projects(tenant, workspace):
    """db_table nodes with the same name in different projects produce
    a shares_table link with confidence based on ORM evidence."""
    from atlas import link_workspace, links_for, upsert_node

    a = upsert_node(
        tenant, workspace_id=workspace,
        project_id="proj_b2b", repo_name="b2b",
        kind="db_table", name="MAS_QUI_Attendance",
        file_path="dashboard/services.py",
        attrs={"orm": "django"},
    )
    b = upsert_node(
        tenant, workspace_id=workspace,
        project_id="proj_v1", repo_name="v1",
        kind="db_table", name="MAS_QUI_Attendance",
        file_path="MAS.Data/MAS_QUI_Attendance.cs",
        attrs={"orm": "ef"},
    )

    summary = link_workspace(tenant, workspace)
    assert summary["shares_table"] >= 1
    assert summary["errors"] == 0

    edges = links_for(tenant, workspace_id=workspace, atlas_id=a.id)
    assert len(edges) == 1
    edge = edges[0]
    assert edge.link_type == "shares_table"
    # Both sides ORM-typed → confidence 1.0
    assert edge.confidence == 1.0
    # src/dst pair touches a + b in some order
    assert {edge.src_atlas_id, edge.dst_atlas_id} == {a.id, b.id}


def test_shares_table_skips_same_project(tenant, workspace):
    """Two db_table rows with the same name in the SAME project must
    not produce a link (intra-project edges out of scope in Phase 1)."""
    from atlas import link_workspace, lookup, upsert_node

    upsert_node(
        tenant, workspace_id=workspace,
        project_id="proj_x", repo_name="r",
        kind="db_table", name="users",
        file_path="a.py", line_start=10,
    )
    upsert_node(
        tenant, workspace_id=workspace,
        project_id="proj_x", repo_name="r",
        kind="db_table", name="users",
        file_path="b.py", line_start=20,
    )
    summary = link_workspace(tenant, workspace)
    assert summary["shares_table"] == 0
    assert summary["errors"] == 0


def test_endpoint_reads_table_cross_project(tenant, workspace):
    """db_query node with attrs.tables_referenced=[X] links to
    db_table 'X' in another project via endpoint_reads_table."""
    from atlas import link_workspace, links_for, upsert_node

    q = upsert_node(
        tenant, workspace_id=workspace,
        project_id="proj_b2b", repo_name="b2b",
        kind="db_query", name="SELECT * FROM MAS_QUI_Attendance ...",
        file_path="dashboard/services.py", line_start=681,
        attrs={
            "function": "get_course_learners",
            "tables_referenced": ["MAS_QUI_Attendance"],
        },
    )
    t = upsert_node(
        tenant, workspace_id=workspace,
        project_id="proj_v1", repo_name="v1",
        kind="db_table", name="MAS_QUI_Attendance",
        file_path="MAS.Data/MAS_QUI_Attendance.cs",
        attrs={"orm": "ef"},
    )

    summary = link_workspace(tenant, workspace)
    assert summary["endpoint_reads_table"] >= 1

    edges = links_for(tenant, workspace_id=workspace, atlas_id=q.id)
    assert any(
        e.link_type == "endpoint_reads_table" and e.dst_atlas_id == t.id
        for e in edges
    )


def test_linker_idempotent(tenant, workspace):
    """Re-running link_workspace on the same data must not duplicate
    rows — the unique constraint on (src,dst,link_type) makes UPSERT
    a no-op for unchanged links."""
    from atlas import db as adb
    from atlas import link_workspace, upsert_node

    upsert_node(
        tenant, workspace_id=workspace,
        project_id="proj_a", repo_name="r",
        kind="db_table", name="orders",
        file_path="a.py", attrs={"orm": "django"},
    )
    upsert_node(
        tenant, workspace_id=workspace,
        project_id="proj_b", repo_name="r",
        kind="db_table", name="orders",
        file_path="b.cs", attrs={"orm": "ef"},
    )

    link_workspace(tenant, workspace)
    link_workspace(tenant, workspace)
    link_workspace(tenant, workspace)

    with adb.tenant_cursor(tenant) as cur:
        cur.execute(
            "SELECT count(*) AS n FROM project_atlas_links "
            "WHERE workspace_id = %s",
            (workspace,),
        )
        row = cur.fetchone()
        n = (row.get("n") if isinstance(row, dict) else row[0])
    assert n == 1, f"three runs produced {n} rows; should always be 1"


def test_linker_respects_tenant_isolation(workspace):
    """A linker run for tenant A must not see (or link) tenant B's
    nodes — RLS enforces, but we double-check at the API level."""
    from atlas import link_workspace, upsert_node

    tA = f"tenant_a_{uuid.uuid4().hex[:8]}"
    tB = f"tenant_b_{uuid.uuid4().hex[:8]}"

    upsert_node(
        tA, workspace_id=workspace,
        project_id="proj_x", repo_name="r",
        kind="db_table", name="shared",
        file_path="a.py", attrs={"orm": "django"},
    )
    upsert_node(
        tB, workspace_id=workspace,
        project_id="proj_y", repo_name="r",
        kind="db_table", name="shared",
        file_path="b.cs", attrs={"orm": "ef"},
    )

    summary_a = link_workspace(tA, workspace)
    summary_b = link_workspace(tB, workspace)

    # Each tenant has only ONE node in this name-group, so neither
    # produces a link — they can't see each other.
    assert summary_a["shares_table"] == 0, (
        "tenant A produced a link — that means it saw tenant B's node"
    )
    assert summary_b["shares_table"] == 0
    # Cleanup tenant B explicitly (autouse fixture only cleans tA).
    from atlas import db as _adb
    with _adb.tenant_cursor(tB) as cur:
        cur.execute("DELETE FROM project_atlas")
