"""RLS milestone 1 — runs as a NON-OWNER login against real Postgres (CI job
`rls-nonowner`, PG16 + pgvector; also the snapshot-clone lab).

Needs RLS_OWNER_DSN (table owner), RLS_APP_DSN (sq_app), RLS_OPS_DSN (sq_ops)
and scripts/rls/milestone1.py roles+policies applied. Skips otherwise.
"""
import os
import uuid

import psycopg2
import pytest
from psycopg2 import errors as pg_errors

pytestmark = pytest.mark.integration

OWNER = os.getenv("RLS_OWNER_DSN")
APP = os.getenv("RLS_APP_DSN")
OPS = os.getenv("RLS_OPS_DSN")
if not (OWNER and APP and OPS):
    pytest.skip("RLS_OWNER_DSN / RLS_APP_DSN / RLS_OPS_DSN not set", allow_module_level=True)

TABLES = ("project_atlas", "project_atlas_links", "atlas_topics", "lessons", "lesson_events")
RUN = uuid.uuid4().hex[:8]
TA, TB = f"rlsA_{RUN}", f"rlsB_{RUN}"


def _conn(dsn, autocommit=False):
    c = psycopg2.connect(dsn)
    c.autocommit = autocommit
    return c


def _seed(cur, t):
    ids = []
    for i in range(2):
        cur.execute(
            "INSERT INTO project_atlas (tenant_id, workspace_id, project_id, repo_name, kind, name, file_path) "
            "VALUES (%s, %s, %s, 'r', 'file', %s, %s) RETURNING id",
            (t, f"ws_{t}", f"p_{t}", f"n{i}", f"f{i}.py"))
        ids.append(cur.fetchone()[0])
    cur.execute(
        "INSERT INTO project_atlas_links (tenant_id, workspace_id, src_atlas_id, dst_atlas_id, link_type) "
        "VALUES (%s, %s, %s, %s, 'calls')", (t, f"ws_{t}", ids[0], ids[1]))
    cur.execute("INSERT INTO atlas_topics (id, tenant_id, workspace_id, label) VALUES (%s, %s, %s, 'L')",
                (f"topic_{t}", t, f"ws_{t}"))
    cur.execute("INSERT INTO lessons (tenant_id, trigger_key) VALUES (%s, 'k')", (t,))
    cur.execute("INSERT INTO lesson_events (tenant_id, kind) VALUES (%s, 'x')", (t,))


@pytest.fixture(scope="module", autouse=True)
def seeded():
    c = _conn(OWNER)
    with c.cursor() as cur:
        for t in (TA, TB):
            cur.execute("SELECT set_config('squadcode.tenant_id', %s, true)", (t,))  # FORCE-RLS tables
            _seed(cur, t)
    c.commit()
    yield
    with c.cursor() as cur:
        for t in (TA, TB):
            cur.execute("SELECT set_config('squadcode.tenant_id', %s, true)", (t,))
            for tbl in ("project_atlas_links", "project_atlas", "atlas_topics", "lesson_events", "lessons"):
                cur.execute(f"DELETE FROM {tbl} WHERE tenant_id = %s", (t,))  # noqa: S608
            c.commit()
    c.close()


def _counts(cur):
    out = {}
    for tbl in TABLES:
        cur.execute(f"SELECT tenant_id, count(*) FROM {tbl} WHERE tenant_id IN (%s, %s) GROUP BY 1",  # noqa: S608
                    (TA, TB))
        out[tbl] = dict(cur.fetchall())
    return out


def test_app_login_is_not_privileged():
    with _conn(APP) as c, c.cursor() as cur:
        cur.execute("SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb FROM pg_roles WHERE rolname = current_user")
        assert cur.fetchone() == (False, False, False, False)
        cur.execute("SELECT pg_has_role(current_user, c.relowner, 'USAGE') FROM pg_class c WHERE oid = 'project_atlas'::regclass")
        assert cur.fetchone()[0] is False
        for tbl in TABLES:
            cur.execute("SELECT row_security_active(%s)", (tbl,))
            assert cur.fetchone()[0] is True, tbl


def test_no_scope_fails_closed():
    with _conn(APP) as c, c.cursor() as cur:
        assert _counts(cur) == {t: {} for t in TABLES}


def test_empty_string_scope_fails_closed():
    with _conn(APP) as c, c.cursor() as cur:
        cur.execute("SELECT set_config('squadcode.tenant_id', '', true)")
        assert _counts(cur) == {t: {} for t in TABLES}


def test_scope_sees_only_own_tenant():
    with _conn(APP) as c, c.cursor() as cur:
        cur.execute("SELECT set_config('squadcode.tenant_id', %s, true)", (TA,))
        got = _counts(cur)
        assert got["project_atlas"] == {TA: 2}
        for tbl in TABLES[1:]:
            assert got[tbl] == {TA: 1}, tbl


def test_scope_is_transaction_local_on_pooled_connection():
    c = _conn(APP)
    with c.cursor() as cur:
        cur.execute("SELECT set_config('squadcode.tenant_id', %s, true)", (TA,))
        cur.execute("SELECT count(*) FROM lessons WHERE tenant_id = %s", (TA,))
        assert cur.fetchone()[0] == 1
    c.commit()  # next transaction on the same connection: scope gone (reverts to '')
    with c.cursor() as cur:
        cur.execute("SELECT current_setting('squadcode.tenant_id', true), sq_current_tenant()")
        assert cur.fetchone() == ("", None)
        cur.execute("SELECT count(*) FROM lessons WHERE tenant_id = %s", (TA,))
        assert cur.fetchone()[0] == 0
    c.close()


@pytest.mark.parametrize("sql,params", [
    ("INSERT INTO lessons (tenant_id, trigger_key) VALUES (%s, 'x2')", None),
    ("INSERT INTO lesson_events (tenant_id, kind) VALUES (%s, 'y')", None),
    ("INSERT INTO atlas_topics (id, tenant_id, workspace_id, label) VALUES ('t_" + RUN + "_x', %s, 'w', 'L')", None),
    ("INSERT INTO project_atlas (tenant_id, workspace_id, project_id, repo_name, kind, name, file_path) "
     "VALUES (%s, 'w', 'p', 'r', 'file', 'n', 'f')", None),
])
def test_cross_tenant_write_rejected(sql, params):
    with _conn(APP) as c, c.cursor() as cur:
        cur.execute("SELECT set_config('squadcode.tenant_id', %s, true)", (TA,))
        with pytest.raises(pg_errors.InsufficientPrivilege) as ei:
            cur.execute(sql, (TB,))
        assert "row-level security" in str(ei.value)
        c.rollback()


def test_cross_tenant_update_moves_nothing():
    with _conn(APP) as c, c.cursor() as cur:
        cur.execute("SELECT set_config('squadcode.tenant_id', %s, true)", (TA,))
        cur.execute("UPDATE atlas_topics SET label = 'pwned' WHERE tenant_id = %s", (TB,))
        assert cur.rowcount == 0
        with pytest.raises(pg_errors.InsufficientPrivilege):
            cur.execute("UPDATE atlas_topics SET tenant_id = %s WHERE tenant_id = %s", (TB, TA))
        c.rollback()


def test_ops_login_sees_all_tenants():
    with _conn(OPS) as c, c.cursor() as cur:
        got = _counts(cur)
        assert got["project_atlas"] == {TA: 2, TB: 2}
        assert got["lessons"] == {TA: 1, TB: 1}


def test_app_cannot_ddl_or_touch_alembic():
    with _conn(APP) as c, c.cursor() as cur:
        with pytest.raises(pg_errors.InsufficientPrivilege):
            cur.execute("ALTER TABLE lessons DISABLE ROW LEVEL SECURITY")
        c.rollback()
        with pytest.raises(pg_errors.InsufficientPrivilege):
            cur.execute("SELECT * FROM alembic_version")
        c.rollback()


def test_rollback_drill_grant_ops_to_app():
    owner = _conn(OWNER, autocommit=True)
    try:
        owner.cursor().execute("GRANT squadcode_ops TO sq_app")
        with _conn(APP) as c, c.cursor() as cur:  # new statement, no reconnect needed
            assert _counts(cur)["lessons"] == {TA: 1, TB: 1}
    finally:
        owner.cursor().execute("REVOKE squadcode_ops FROM sq_app")
        owner.close()
    with _conn(APP) as c, c.cursor() as cur:
        assert _counts(cur)["lessons"] == {}


# ── the app code paths, connected as sq_app ─────────────────────────────────
@pytest.fixture
def app_db(monkeypatch):
    import db
    old_pool = db._pool
    monkeypatch.setattr(db, "DATABASE_URL", APP)
    db._pool = None
    yield db
    try:
        if db._pool is not None:
            db._pool.closeall()
    finally:
        db._pool = old_pool


def test_get_cursor_sends_no_tenant(app_db, monkeypatch):
    # The ambient SET LOCAL path was retired in the flag cleanup:
    # db.get_cursor never sets squadcode.tenant_id, so RLS tables fail closed for sq_app.
    import db_rls
    with db_rls.tenant_scope(TA):
        assert app_db.fetch_all("SELECT 1 FROM lessons WHERE tenant_id = %s", (TA,)) == []


def test_atlas_tenant_cursor_works_as_app(app_db):
    from atlas.db import tenant_cursor
    with tenant_cursor(TB) as cur:
        cur.execute("SELECT tenant_id FROM atlas_topics WHERE workspace_id = %s", (f"ws_{TB}",))
        assert [r["tenant_id"] for r in cur.fetchall()] == [TB]


def test_shadow_counts_match_real_rls(app_db, monkeypatch):
    """would_block in shadow ⇔ RLS really returns 0 rows for that statement."""
    import db_rls
    db_rls.reset_shadow_counts()
    with app_db.get_cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM lessons WHERE tenant_id = %s", (TA,))
        assert cur.fetchone()["n"] == 0
    assert any(k.startswith("would_block|lessons|") for k in db_rls.shadow_counts())
    db_rls.reset_shadow_counts()


def test_init_schema_skipped_for_non_owner(app_db):
    import db_rls
    assert db_rls.init_schema_allowed() is False
    app_db.init_schema()  # must not raise (no DDL attempted)


def test_lessons_paths_work_as_app(app_db, monkeypatch):
    """Lab finding: v2.lessons ran CREATE TABLE IF NOT EXISTS on every call →
    'permission denied for schema public' under sq_app (swallowed → empty)."""
    monkeypatch.setenv("SQ_LESSONS_ENABLED", "true")
    from v2 import lessons as L
    monkeypatch.setattr(L, "lessons_enabled", lambda *a, **k: True)
    assert L.tenant_repeat_mistake_rate(TA) is not None
    L.record_event(tenant_id=TA, project_id="p_rls", kind="violation",
                   situation="deploy failed on migration lock", correction="use lock_timeout")
    owner = _conn(OWNER)
    with owner.cursor() as cur:
        cur.execute("SELECT set_config('squadcode.tenant_id', %s, true)", (TA,))
        cur.execute("SELECT count(*) FROM lesson_events WHERE tenant_id = %s AND project_id = 'p_rls'", (TA,))
        assert cur.fetchone()[0] == 1
        cur.execute("DELETE FROM lesson_events WHERE tenant_id = %s AND project_id = 'p_rls'", (TA,))
    owner.commit()
    owner.close()

