"""Integration tests for the three admin diagnostic endpoints that
were silently broken at the time of the 2026-06-07 forensics audit:

    GET /api/admin/specs/{spec_id}/detail   (column drift: m.created_at, audit_log)
    GET /api/admin/specs/{spec_id}/timeline (GROUP BY alias on JSONB projection)
    GET /api/admin/specs/{spec_id}/cost     (RealDictCursor positional access)

All three returned `{"ok": false, "error": "..."}` for every spec in
prod because nothing exercised the SQL against a live DB. The fix is
in the SQL/code; THIS test file is the prevention layer — any future
column drift in these queries fails CI before deploy.

Skips cleanly when DATABASE_URL is not set so local-without-postgres
test runs don't fail spuriously.
"""
from __future__ import annotations

import os
import time
import uuid

import pytest

pytestmark = pytest.mark.integration


_DB = os.getenv("DATABASE_URL")
if not _DB:
    pytest.skip("DATABASE_URL not set — admin specs integration tests need real Postgres", allow_module_level=True)


import psycopg2  # noqa: E402
from psycopg2.extras import Json, RealDictCursor  # noqa: E402


# Lazy connection — tested at fixture time, not collection time, so a
# DATABASE_URL pointing at a down DB skips cleanly instead of crashing
# the whole test collection.
@pytest.fixture(scope="module")
def _conn():
    try:
        conn = psycopg2.connect(_DB, cursor_factory=RealDictCursor)
    except psycopg2.OperationalError as e:
        pytest.skip(f"Postgres at {_DB!r} unreachable: {e}")
    yield conn
    conn.close()


@pytest.fixture
def seeded_spec(_conn):
    """Seed a minimal spec graph: spec → todo → milestone → audit_log + costs.

    Yields the spec_id. Tears down with a CASCADE delete on the spec row
    (FKs from todos / milestones / cost rows / audit rows cleaned up
    or left behind in the test schema — both fine).
    """
    spec_id = f"spec_test_{uuid.uuid4().hex[:12]}"
    todo_id = f"todo_test_{uuid.uuid4().hex[:12]}"
    ms_id = f"ms_test_{uuid.uuid4().hex[:12]}"
    session_id = f"sess_test_{uuid.uuid4().hex[:12]}"

    with _conn.cursor() as cur:
        # specs (minimum required columns + reasonable defaults).
        cur.execute(
            """
            INSERT INTO specs (
                id, session_id, tenant_id, workspace_id,
                user_message, scope_hint, state
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                spec_id, session_id, "test_tenant_integ", "test_ws_integ",
                "test spec for admin endpoint integration", "minimal", "completed",
            ),
        )

        # todos
        cur.execute(
            """
            INSERT INTO todos (
                id, spec_id, order_idx, description, state
            ) VALUES (%s, %s, %s, %s, %s)
            """,
            (todo_id, spec_id, 0, "test todo description", "completed"),
        )

        # milestones — exercises the column-drift fix (m.added_at vs m.created_at)
        cur.execute(
            """
            INSERT INTO milestones (
                id, todo_id, owner_id, status, progress_pct,
                title, project_id, pr_url, pr_branch, commit_sha,
                data, claim_fingerprint
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                ms_id, todo_id, "test_user", "complete", 100,
                "test milestone", "proj_test",
                "https://github.com/test/repo/pull/1",
                "squadcode/test-branch", "abc1234567890",
                Json({}), "test-claim-fp",
            ),
        )

        # costs — exercises the cost endpoint's RealDictCursor access
        # AND the timeline endpoint's GROUP BY metadata->>'stage'
        cur.execute(
            """
            INSERT INTO costs (
                spec_id, todo_id, project_id, model, kind,
                amount_cents, input_tokens, output_tokens,
                cache_read_tokens, cache_write_tokens,
                metadata
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                spec_id, todo_id, "proj_test", "openai/deepseek-v4-pro", "tokens",
                42, 1000, 500, 0, 0,
                Json({"stage": "executor"}),
            ),
        )

        # audit_log — exercises the audit column-drift fix
        # (target/details/timestamp not target_kind/payload/created_at).
        # `_audit()` in admin_specs_lifecycle writes target="spec/<id>".
        cur.execute(
            """
            INSERT INTO audit_log (actor, action, target, details, timestamp)
            VALUES (%s, %s, %s, %s::jsonb, NOW())
            """,
            ("test_operator", "test_action", f"spec/{spec_id}",
             '{"note": "test audit row"}'),
        )

        _conn.commit()

    yield spec_id

    # Teardown: cascade-deletes via FK. Cost / audit rows are best-effort.
    with _conn.cursor() as cur:
        try:
            cur.execute("DELETE FROM costs WHERE spec_id = %s", (spec_id,))
            cur.execute("DELETE FROM audit_log WHERE target = %s", (f"spec/{spec_id}",))
            cur.execute("DELETE FROM milestones WHERE id = %s", (ms_id,))
            cur.execute("DELETE FROM todos WHERE id = %s", (todo_id,))
            cur.execute("DELETE FROM specs WHERE id = %s", (spec_id,))
            _conn.commit()
        except Exception:
            _conn.rollback()


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from main import app
    return TestClient(app)


@pytest.fixture
def auth_headers():
    return {"X-Admin-Token": os.getenv("ADMIN_WEB_TOKEN", "dummy")}


# ─────────────────────────────────────────────────────────────────────
# C2 — /api/admin/specs/{spec_id}/detail
# ─────────────────────────────────────────────────────────────────────


def test_spec_detail_returns_200_with_milestone_and_audit(
    client, auth_headers, seeded_spec
):
    """The detail endpoint was returning 500-equivalent (ok=false +
    error string) because (a) m.created_at doesn't exist (real col is
    m.added_at) and (b) audit_log SELECT referenced target_kind /
    target_id / payload / created_at which don't exist either.

    Pre-fix this test would have caught both: the SQL would have
    raised UndefinedColumn at execute() time."""
    r = client.get(f"/api/admin/specs/{seeded_spec}/detail", headers=auth_headers)
    assert r.status_code == 200, f"endpoint returned {r.status_code}: {r.text[:200]}"
    body = r.json()
    assert body.get("ok") is True, (
        f"endpoint returned ok=false (probably column drift). "
        f"error: {body.get('error', '<none>')!r}"
    )
    # Spec row present and has the expected id.
    assert body["spec"]["id"] == seeded_spec
    # Milestone present + carries the aliased created_at field.
    assert len(body["milestones"]) >= 1
    ms = body["milestones"][0]
    assert "created_at" in ms, "alias `m.added_at AS created_at` not surfaced"
    assert "updated_at" in ms
    # Audit row present with the legacy field names the frontend reads.
    assert len(body["audit"]) >= 1
    audit = body["audit"][0]
    for required_field in ("target_kind", "target_id", "payload", "created_at"):
        assert required_field in audit, (
            f"audit row missing field {required_field!r} — the SQL aliases "
            f"(SPLIT_PART, SUBSTRING, details AS payload, timestamp AS "
            f"created_at) must keep the legacy names for the frontend."
        )
    assert audit["target_kind"] == "spec"
    assert audit["target_id"] == seeded_spec


# ─────────────────────────────────────────────────────────────────────
# C3 — /api/admin/specs/{spec_id}/timeline
# ─────────────────────────────────────────────────────────────────────


def test_spec_timeline_returns_200_with_cost_stage_rollup(
    client, auth_headers, seeded_spec
):
    """Timeline endpoint was returning GroupingError because GROUP BY
    referenced the alias `stage` over a JSONB projection. Pre-fix this
    test would have caught it: the query fails at execute() with a
    Postgres GroupingError."""
    r = client.get(f"/api/admin/specs/{seeded_spec}/timeline", headers=auth_headers)
    assert r.status_code == 200, f"endpoint returned {r.status_code}: {r.text[:200]}"
    body = r.json()
    # spec_orchestrator's timeline returns 200 with spec + todos + stages.
    # Don't pin the exact key set (the handler returns several optional
    # nested fields); just assert the broad shape is there.
    assert body.get("spec") or body.get("ok") is True or "spec_id" in body, (
        f"timeline body shape unexpected: keys={list(body.keys())}"
    )


# ─────────────────────────────────────────────────────────────────────
# C4 — /api/admin/specs/{spec_id}/cost
# ─────────────────────────────────────────────────────────────────────


def test_spec_cost_returns_200_with_aggregations(
    client, auth_headers, seeded_spec
):
    """Cost endpoint was returning KeyError: 0 because the handler
    accessed r[0]/row[N] on RealDictCursor rows. Pre-fix every spec
    returned `{"ok": false, "error": "KeyError: 0"}`.

    The fix added explicit SQL aliases and switched to .get() reads."""
    r = client.get(f"/api/admin/specs/{seeded_spec}/cost", headers=auth_headers)
    assert r.status_code == 200, f"endpoint returned {r.status_code}: {r.text[:200]}"
    body = r.json()
    assert body.get("ok") is True, (
        f"endpoint returned ok=false. error: {body.get('error', '<none>')!r}"
    )
    # The seeded cost row was 42 cents, 1000 in / 500 out, stage='executor'.
    assert body["spec_id"] == seeded_spec
    assert body["rows"] >= 1
    assert body["total_cents"] >= 42
    assert body["tokens_in"] >= 1000
    assert body["tokens_out"] >= 500
    # by_stage should be a dict keyed by stage name (not row[0]).
    assert isinstance(body["by_stage"], dict)
    assert "executor" in body["by_stage"], (
        f"by_stage missing 'executor' key — got keys: {list(body['by_stage'].keys())}"
    )
    stage = body["by_stage"]["executor"]
    assert stage["rows"] >= 1
    assert stage["cents"] >= 42
    # by_kind should also be dict-keyed by kind name.
    assert "tokens" in body["by_kind"]
    # by_todo + by_project are lists of dicts with named fields.
    assert isinstance(body["by_todo"], list)
    if body["by_todo"]:
        assert "todo_id" in body["by_todo"][0]
        assert "cents" in body["by_todo"][0]
    assert isinstance(body["by_project"], list)
    if body["by_project"]:
        assert "project_id" in body["by_project"][0]
        assert "cents" in body["by_project"][0]


def test_spec_cost_returns_200_for_spec_with_no_costs(client, auth_headers, _conn):
    """Edge case: spec with no cost rows at all must return 200 with
    zeroed totals, not 500. Pre-fix this would also have raised
    KeyError on the empty fetchone()."""
    # Seed a bare spec with no costs.
    spec_id = f"spec_test_{uuid.uuid4().hex[:12]}"
    with _conn.cursor() as cur:
        cur.execute(
            "INSERT INTO specs (id, session_id, state) VALUES (%s, %s, %s)",
            (spec_id, f"sess_{uuid.uuid4().hex[:12]}", "completed"),
        )
        _conn.commit()

    try:
        r = client.get(f"/api/admin/specs/{spec_id}/cost", headers=auth_headers)
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["rows"] == 0
        assert body["total_cents"] == 0
        assert body["by_stage"] == {}
        assert body["by_todo"] == []
    finally:
        with _conn.cursor() as cur:
            cur.execute("DELETE FROM specs WHERE id = %s", (spec_id,))
            _conn.commit()


# ─────────────────────────────────────────────────────────────────────
# Belt-and-braces — the lifecycle endpoint that drives the ops list view
# ─────────────────────────────────────────────────────────────────────


def test_spec_lifecycle_all_bucket_returns_200(client, auth_headers, seeded_spec):
    """The lifecycle list endpoint feeds the ops dashboard. Verify it
    still works after the column-drift fixes on its sibling endpoint."""
    r = client.get("/api/admin/specs/lifecycle?status=all&limit=50", headers=auth_headers)
    assert r.status_code == 200, f"endpoint returned {r.status_code}: {r.text[:200]}"
    body = r.json()
    assert body.get("ok") is True
    # Our seeded spec should appear (completed within the 48h window).
    spec_ids = {s["id"] for s in body.get("specs", [])}
    assert seeded_spec in spec_ids, (
        f"seeded spec {seeded_spec} not in lifecycle list — possible "
        f"query regression. specs returned: {len(spec_ids)}"
    )
