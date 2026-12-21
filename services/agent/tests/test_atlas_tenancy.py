"""test_atlas_tenancy — multi-tenant isolation must hold.

These tests are the contract atlas was built to enforce. Every one
verifies the boundary that, if it ever broke in prod, would leak
one customer's codebase into another's. Run them on every CI pass.

Tagged `integration` because they require a real Postgres with
migration 036 applied. Self-skip when DATABASE_URL isn't set.
"""
from __future__ import annotations

import os
import uuid

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.getenv("DATABASE_URL"),
        reason="atlas tests require DATABASE_URL (real Postgres)",
    ),
]


@pytest.fixture
def tenant_a():
    return f"tenant_test_a_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def tenant_b():
    return f"tenant_test_b_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def workspace_a():
    return f"ws_test_a_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def workspace_b():
    return f"ws_test_b_{uuid.uuid4().hex[:8]}"


@pytest.fixture(autouse=True)
def _cleanup(tenant_a, tenant_b):
    """Best-effort cleanup of test rows. RLS makes targeted DELETE
    tricky — use a privileged escape via tenant_cursor for each
    tenant id we created."""
    yield
    try:
        from atlas import db as _adb
        for tid in (tenant_a, tenant_b):
            with _adb.tenant_cursor(tid) as cur:
                cur.execute("DELETE FROM project_atlas_links")
                cur.execute("DELETE FROM project_atlas")
    except Exception:
        pass


# ─────────────────────────────────────────────────────────────────────
# Cross-tenant isolation — the headline test
# ─────────────────────────────────────────────────────────────────────

def test_tenant_a_cannot_see_tenant_b_nodes(
    tenant_a, tenant_b, workspace_a, workspace_b
):
    """Two tenants insert nodes with the same workspace+project+kind+
    name. Each tenant's lookup must return ONLY its own row, never
    the other's. RLS does the actual enforcement."""
    from atlas import db as adb
    from atlas import lookup, upsert_node

    # Tenant A inserts a row
    a_node = upsert_node(
        tenant_a,
        workspace_id=workspace_a,
        project_id="proj_alpha",
        repo_name="repoA",
        kind="endpoint",
        name="GET /reports/learners",
        file_path="services/reports.py",
    )

    # Tenant B inserts a row with the SAME logical name
    b_node = upsert_node(
        tenant_b,
        workspace_id=workspace_b,
        project_id="proj_alpha",
        repo_name="repoA",
        kind="endpoint",
        name="GET /reports/learners",
        file_path="services/reports.py",
    )

    assert a_node.id != b_node.id, "two distinct rows expected"
    assert a_node.tenant_id == tenant_a
    assert b_node.tenant_id == tenant_b

    # Tenant A's lookup returns only A's row
    a_view = lookup(tenant_a, workspace_id=workspace_a, name="learners")
    assert len(a_view) == 1
    assert a_view[0].id == a_node.id

    # Tenant B's lookup returns only B's row
    b_view = lookup(tenant_b, workspace_id=workspace_b, name="learners")
    assert len(b_view) == 1
    assert b_view[0].id == b_node.id

    # Tenant A queries Tenant B's workspace_id → still empty (RLS
    # filters by tenant_id BEFORE the workspace_id check kicks in).
    crossed = lookup(tenant_a, workspace_id=workspace_b, name="learners")
    assert crossed == [], "tenant A must not see tenant B's rows even at B's workspace_id"


def test_blank_tenant_id_rejected():
    """Passing an empty tenant_id must raise — defense in depth on
    top of the schema's CHECK constraint."""
    from atlas import upsert_node

    with pytest.raises(ValueError, match="tenant_id is required"):
        upsert_node(
            "",
            workspace_id="ws_x", project_id="p_x", repo_name="r",
            kind="file", name="x.py", file_path="x.py",
        )


def test_cursor_without_tenant_var_sees_nothing(tenant_a, workspace_a):
    """The fail-closed promise: if any new code path forgets to use
    atlas.db.tenant_cursor and queries with a vanilla cursor, RLS
    must return zero rows. This locks the contract — any future
    "shortcut" that bypasses the cursor wrapper instantly breaks
    the test."""
    import db as plain_db
    from atlas import upsert_node

    upsert_node(
        tenant_a,
        workspace_id=workspace_a, project_id="p_zero", repo_name="r",
        kind="file", name="hidden.py", file_path="hidden.py",
    )

    # Plain cursor — never sets squadcode.tenant_id session var.
    with plain_db.get_cursor() as cur:
        cur.execute(
            "SELECT count(*) AS n FROM project_atlas "
            "WHERE project_id = %s",
            ("p_zero",),
        )
        row = cur.fetchone()
        n = (row or {}).get("n") or row[0] if row else 0

    assert n == 0, (
        "RLS must hide rows from any cursor that didn't SET LOCAL "
        "squadcode.tenant_id — a non-zero count means the policy "
        "isn't FORCEd or wasn't applied"
    )


# ─────────────────────────────────────────────────────────────────────
# Cross-workspace + cross-project link guards
# ─────────────────────────────────────────────────────────────────────

def test_link_rejects_cross_workspace(tenant_a, workspace_a, workspace_b):
    """Two projects in DIFFERENT workspaces (same tenant) cannot be
    linked. The architecture says cross-project links travel WITHIN
    one workspace — never across."""
    from atlas import upsert_link, upsert_node

    src = upsert_node(
        tenant_a,
        workspace_id=workspace_a, project_id="proj_a1", repo_name="r",
        kind="endpoint", name="GET /a",
        file_path="a.py",
    )
    dst = upsert_node(
        tenant_a,
        workspace_id=workspace_b,  # different workspace, same tenant
        project_id="proj_b1", repo_name="r",
        kind="db_table", name="users",
        file_path="users.sql",
    )

    with pytest.raises(ValueError, match="same workspace"):
        upsert_link(
            tenant_a,
            workspace_id=workspace_a,
            src_atlas_id=src.id, dst_atlas_id=dst.id,
            link_type="endpoint_reads_table",
        )


def test_link_accepts_same_project_intra_links(tenant_a, workspace_a):
    """Intra-project links (function `calls` function, class `extends`
    class) are valid as of 2026-06-02. Pre-fix `upsert_link` raised
    ValueError for any same-project pair; that silently broke the
    `_link_calls` / `_link_extends` / `_link_imports` passes (each
    wraps upsert in `except ValueError: continue`). The .NET workspace
    had ZERO `calls` links in `project_atlas_links` because of this —
    Atlas execution capsule then returned `read_first=0, facts=0` and
    the executor had to bash-grep the codebase. See the fix note in
    `atlas/db.py:upsert_link` for the full history."""
    from atlas import upsert_link, upsert_node

    src = upsert_node(
        tenant_a,
        workspace_id=workspace_a, project_id="proj_x", repo_name="r",
        kind="function", name="foo",
        file_path="foo.py", line_start=10,
    )
    dst = upsert_node(
        tenant_a,
        workspace_id=workspace_a, project_id="proj_x", repo_name="r",
        kind="function", name="bar",
        file_path="bar.py", line_start=20,
    )
    # Should succeed now (intra-project allowed).
    link = upsert_link(
        tenant_a, workspace_id=workspace_a,
        src_atlas_id=src.id, dst_atlas_id=dst.id,
        link_type="calls",
        confidence=0.85,
        evidence={"callee": "bar"},
    )
    assert link.src_atlas_id == src.id
    assert link.dst_atlas_id == dst.id
    assert link.link_type == "calls"

    # Self-loop still rejected.
    with pytest.raises(ValueError, match="different nodes"):
        upsert_link(
            tenant_a, workspace_id=workspace_a,
            src_atlas_id=src.id, dst_atlas_id=src.id,
            link_type="calls",
        )


def test_link_rejects_other_tenants_node(tenant_a, tenant_b, workspace_a):
    """Tenant A cannot link a Tenant B node. RLS makes B's node
    invisible to A, so the lookup inside upsert_link finds 'no node'
    and raises ValueError with the right message."""
    from atlas import upsert_link, upsert_node

    a_src = upsert_node(
        tenant_a, workspace_id=workspace_a,
        project_id="proj_a", repo_name="r",
        kind="endpoint", name="GET /a", file_path="a.py",
    )
    b_dst = upsert_node(
        tenant_b, workspace_id=workspace_a,
        project_id="proj_b", repo_name="r",
        kind="db_table", name="users", file_path="users.sql",
    )

    with pytest.raises(ValueError, match="not found"):
        upsert_link(
            tenant_a, workspace_id=workspace_a,
            src_atlas_id=a_src.id, dst_atlas_id=b_dst.id,
            link_type="endpoint_reads_table",
        )


# ─────────────────────────────────────────────────────────────────────
# Basic CRUD smoke tests — make sure the happy paths work
# ─────────────────────────────────────────────────────────────────────

def test_upsert_idempotent(tenant_a, workspace_a):
    """Re-upserting the same conflict key must update, not insert."""
    from atlas import lookup, upsert_node

    n1 = upsert_node(
        tenant_a, workspace_id=workspace_a,
        project_id="p", repo_name="r",
        kind="function", name="foo",
        file_path="foo.py", line_start=10,
        signature="def foo() -> None",
    )
    n2 = upsert_node(
        tenant_a, workspace_id=workspace_a,
        project_id="p", repo_name="r",
        kind="function", name="foo",
        file_path="foo.py", line_start=10,
        signature="def foo(x: int) -> None",  # changed signature
    )
    assert n1.id == n2.id, "same conflict key → same row"
    assert n2.signature == "def foo(x: int) -> None"

    # Only one row visible
    rows = lookup(tenant_a, workspace_id=workspace_a, name="foo")
    assert len(rows) == 1


def test_cross_project_link_happy_path(tenant_a, workspace_a):
    """The whole point of atlas: link an endpoint in one project to
    a db_table in another, same workspace + tenant."""
    from atlas import links_for, upsert_link, upsert_node

    endpoint = upsert_node(
        tenant_a, workspace_id=workspace_a,
        project_id="proj_b2b", repo_name="b2bService",
        kind="endpoint", name="GET /reports/learners",
        file_path="services/reports.py", line_start=562,
    )
    table = upsert_node(
        tenant_a, workspace_id=workspace_a,
        project_id="proj_v1", repo_name="v1API",
        kind="db_table", name="MAS_QUI_Attendance",
        file_path="MAS.Data/Models/MAS_QUI_Attendance.cs",
    )
    link = upsert_link(
        tenant_a, workspace_id=workspace_a,
        src_atlas_id=endpoint.id, dst_atlas_id=table.id,
        link_type="endpoint_reads_table",
        confidence=0.92,
        evidence={"match": "exact-name", "src_lines": [562, 595]},
    )
    assert link.confidence == 0.92
    assert link.evidence["match"] == "exact-name"

    # Read it back via either side
    by_src = links_for(tenant_a, workspace_id=workspace_a, atlas_id=endpoint.id)
    assert len(by_src) == 1
    assert by_src[0].id == link.id

    by_dst = links_for(tenant_a, workspace_id=workspace_a, atlas_id=table.id)
    assert len(by_dst) == 1
    assert by_dst[0].id == link.id


def test_delete_project_cascades_links(tenant_a, workspace_a):
    """Reindexing a project: delete_project should clean nodes AND
    their incident links via FK ON DELETE CASCADE."""
    from atlas import db as adb
    from atlas import delete_project, upsert_link, upsert_node

    e = upsert_node(
        tenant_a, workspace_id=workspace_a,
        project_id="proj_b2b", repo_name="b2b",
        kind="endpoint", name="GET /x", file_path="x.py",
    )
    t = upsert_node(
        tenant_a, workspace_id=workspace_a,
        project_id="proj_v1", repo_name="v1",
        kind="db_table", name="users", file_path="users.sql",
    )
    upsert_link(
        tenant_a, workspace_id=workspace_a,
        src_atlas_id=e.id, dst_atlas_id=t.id,
        link_type="endpoint_reads_table",
    )

    n = delete_project(tenant_a, project_id="proj_b2b")
    assert n == 1

    # Link cascaded — the dst still exists, but the link is gone.
    with adb.tenant_cursor(tenant_a) as cur:
        cur.execute(
            "SELECT count(*) AS n FROM project_atlas_links WHERE dst_atlas_id = %s",
            (t.id,),
        )
        row = cur.fetchone()
        assert (row.get("n") if isinstance(row, dict) else row[0]) == 0
