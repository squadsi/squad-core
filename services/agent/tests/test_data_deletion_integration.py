"""tools.data delete against a real Postgres: what goes, what stays, refusal, audit line, files on disk.

Skips when DATABASE_URL is not set (the unit job). Runs in the integration job and locally with
DATABASE_URL pointing at a migrated *_test database.
"""
from __future__ import annotations

import io
import json
import os
import uuid

import pytest

pytestmark = pytest.mark.integration

_DB = os.getenv("DATABASE_URL")
if not _DB:
    pytest.skip("DATABASE_URL not set - data deletion integration tests need real Postgres", allow_module_level=True)

import psycopg2  # noqa: E402
from psycopg2.extras import Json, RealDictCursor  # noqa: E402

from tools import data  # noqa: E402


@pytest.fixture
def conn():
    try:
        c = psycopg2.connect(_DB, cursor_factory=RealDictCursor)
    except psycopg2.OperationalError as e:
        pytest.skip(f"Postgres unreachable: {e}")
    c.autocommit = True
    yield c
    c.close()


def _tables(cur) -> set:
    cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
    return {r["table_name"] for r in cur.fetchall()}


def _ins(cur, tables, table, **cols):
    if table not in tables:
        return
    cur.execute(f'INSERT INTO "{table}" ({", ".join(cols)}) VALUES ({", ".join(["%s"] * len(cols))})',
                [Json(v) if isinstance(v, (dict, list)) else v for v in cols.values()])


def _n(cur, table, where, *params) -> int:
    cur.execute(f'SELECT count(*) AS n FROM "{table}" WHERE {where}', params)
    return cur.fetchone()["n"]


@pytest.fixture
def world(conn, tmp_path, monkeypatch, request):
    """Two projects. P1: request A (own), request C (plan steps on P1 and P2). P2: request B."""
    u = uuid.uuid4().hex[:8]
    t, p1, p2 = f"test_del_{u}", f"proj_d1{u}", f"proj_d2{u}"
    s1, s2, s3 = f"sess_d1{u}", f"sess_d2{u}", f"sess_d3{u}"
    a, b, c = f"spec_da{u}", f"spec_db{u}", f"spec_dc{u}"
    cur = conn.cursor()
    tables = _tables(cur)

    def cleanup():
        for table, col, vals in (("costs", "project_id", [p1, p2]), ("pipeline_events", "spec_id", [a, b, c]),
                                 ("entity_history", "entity_id", [f"ms_a{u}"]), ("audit_log", "project_id", [p1]),
                                 ("milestones", "project_id", [p1]), ("todos", "spec_id", [a, b, c]),
                                 ("specs", "id", [a, b, c]), ("v2_sessions", "id", [s1, s2, s3]),
                                 ("code_index", "project_id", [p1, p2]), ("pr_triage_items", "tenant_id", [t]),
                                 ("projects", "id", [p1, p2]), ("tenants", "id", [t])):
            if table in tables:
                cur.execute(f'DELETE FROM "{table}" WHERE {col} = ANY(%s)', (vals,))
        cur.execute("DELETE FROM audit_log WHERE action = 'data.delete' AND target LIKE %s", (f"%{u}%",))

    request.addfinalizer(cleanup)
    _ins(cur, tables, "tenants", id=t, name="del test")
    _ins(cur, tables, "projects", id=p1, name="one", tenant_id=t, repos={"web": f"acme/web-{u}"})
    _ins(cur, tables, "projects", id=p2, name="two", tenant_id=t, repos={"api": f"acme/api-{u}"})
    for sid, pid in ((s1, p1), (s2, p2), (s3, p2)):
        _ins(cur, tables, "v2_sessions", id=sid, tenant_id=t, phone="web:x", project_id=pid, state="completed",
             branch_name=f"squad/{sid}")
    for sid, sess, ref in ((a, s1, f"RA{u}"), (b, s2, f"RB{u}"), (c, s3, f"RC{u}")):
        _ins(cur, tables, "specs", id=sid, session_id=sess, ref_code=ref, tenant_id=t, state="completed",
             user_message="private request text")
    _ins(cur, tables, "todos", id=f"todo_a{u}", spec_id=a, project_ids=[p1])
    _ins(cur, tables, "todos", id=f"todo_b{u}", spec_id=b, project_ids=[p2])
    _ins(cur, tables, "todos", id=f"todo_c{u}", spec_id=c, project_ids=[p1, p2])
    _ins(cur, tables, "milestones", id=f"ms_a{u}", owner_id="x", status="complete", project_id=p1,
         todo_id=f"todo_a{u}", tenant_id=t)
    _ins(cur, tables, "costs", kind="tokens", spec_id=a, project_id=p1, tenant_id=t)
    _ins(cur, tables, "costs", kind="tokens", spec_id=b, project_id=p2, tenant_id=t)
    for pid in (p1, p2):
        _ins(cur, tables, "code_index", repo_name="web", file_path="a.py", project_id=pid, tenant_id=t)
    _ins(cur, tables, "pipeline_events", kind="stage", spec_id=a, tenant_id=t)
    _ins(cur, tables, "pipeline_events", kind="stage", spec_id=b, tenant_id=t)
    _ins(cur, tables, "entity_history", entity_id=f"ms_a{u}", entity_kind="milestone", to_status="complete")
    _ins(cur, tables, "audit_log", action="test.seed", project_id=p1)
    _ins(cur, tables, "pr_triage_items", tenant_id=t, pr_url="https://x/pr/1", repo=f"acme/web-{u}", number=1, state="snoozed")
    for k, v in {"WORKSPACES_ROOT": tmp_path / "ws", "WORKSPACES_PATH": tmp_path / "clones",
                 "SQUADCODE_BASE": tmp_path / "base", "SQ_GRAPH_STORE_DIR": tmp_path / "ws" / ".sq-graphs",
                 "SQ_DESIGN_MD_STATE_DIR": tmp_path / "ws" / ".sq-design-md",
                 "SQ_ROUTE_TRUTH_CACHE": tmp_path / "ws" / ".sq-route-truth",
                 "SQ_RUNTIME_DIAG_ROOT": tmp_path / "ws" / "runtime_diag",
                 "SQ_GOAL_RUN_ROOT": tmp_path / "ws" / "goal_runs"}.items():
        monkeypatch.setenv(k, str(v))
    for rel in (f"ws/.sq-graphs/{p1}/web/graph.json", f"ws/.sq-graphs/{p2}/api/graph.json",
                f"ws/spec_pool/{a}/{p1}/f.txt", f"ws/spec_pool/{b}/{p2}/f.txt", f"clones/{p1}/web/.git/HEAD",
                f"clones/{p2}/api/.git/HEAD", f"base/tenants/{t}/projects/{p1}/README.md",
                f"ws/.sq-route-truth/acme_web-{u}_0123456789abcdef_x.json.gz"):
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x")
    w = dict(u=u, t=t, p1=p1, p2=p2, a=a, b=b, c=c, s1=s1, s2=s2, s3=s3, tables=tables, tmp=tmp_path)
    return w


def _json(scope, ident, yes=False):
    buf = io.StringIO()
    rc = data.run(scope, ident, yes=yes, as_json=True, out=buf)
    return rc, (json.loads(buf.getvalue()) if buf.getvalue() else {})


def test_dry_run_counts_and_changes_nothing(conn, world):
    cur = conn.cursor()
    rc, out = _json("project", world["p1"])
    assert rc == 0 and out["dry_run"] is True
    assert out["requests"] == 2 and out["shared_requests"] == 1   # A, and C (also on P2)
    assert out["rows"]["specs"] == 2 and out["rows"]["projects"] == 1 and out["rows"]["code_index"] == 1
    assert any(world["p1"] in p for p in out["paths"])
    assert not any(world["p2"] in p for p in out["paths"])
    assert _n(cur, "specs", "id = ANY(%s)", [world["a"], world["c"]]) == 2
    assert (world["tmp"] / "clones" / world["p1"]).exists()


def test_project_delete_removes_project_keeps_others(conn, world):
    cur = conn.cursor()
    rc, out = _json("project", world["p1"], yes=True)
    assert rc == 0 and out["errors"] == []
    p1, p2, tables = world["p1"], world["p2"], world["tables"]
    assert _n(cur, "projects", "id = %s", p1) == 0
    assert _n(cur, "specs", "id = ANY(%s)", [world["a"], world["c"]]) == 0
    assert _n(cur, "todos", "spec_id = ANY(%s)", [world["a"], world["c"]]) == 0
    assert _n(cur, "v2_sessions", "id = ANY(%s)", [world["s1"], world["s3"]]) == 0
    assert _n(cur, "code_index", "project_id = %s", p1) == 0
    assert _n(cur, "costs", "spec_id = %s", world["a"]) == 0
    assert _n(cur, "pipeline_events", "spec_id = %s", world["a"]) == 0
    assert _n(cur, "entity_history", "entity_id = %s", f"ms_a{world['u']}") == 0
    if "milestones" in tables:
        assert _n(cur, "milestones", "project_id = %s", p1) == 0
    if "pr_triage_items" in tables:
        assert _n(cur, "pr_triage_items", "tenant_id = %s", world["t"]) == 0
    # the other project and its own request stay
    assert _n(cur, "projects", "id = %s", p2) == 1
    assert _n(cur, "specs", "id = %s", world["b"]) == 1
    assert _n(cur, "costs", "spec_id = %s", world["b"]) == 1
    assert _n(cur, "code_index", "project_id = %s", p2) == 1
    tmp = world["tmp"]
    assert not (tmp / "clones" / p1).exists() and (tmp / "clones" / p2).exists()
    assert not (tmp / "ws" / ".sq-graphs" / p1).exists() and (tmp / "ws" / ".sq-graphs" / p2).exists()
    assert not (tmp / "ws" / "spec_pool" / world["a"]).exists() and (tmp / "ws" / "spec_pool" / world["b"]).exists()
    assert not (tmp / "base" / "tenants" / world["t"] / "projects" / p1).exists()
    assert not list((tmp / "ws" / ".sq-route-truth").iterdir())
    # one audit line: ids and counts, no content
    cur.execute("SELECT * FROM audit_log WHERE action = 'data.delete' AND target = %s", (f"project:{p1}",))
    rows = cur.fetchall()
    assert len(rows) == 1 and rows[0]["status"] == "ok"
    d = rows[0]["details"]
    assert d["rows"] >= 8 and d["rows_by_table"]["specs"] == 2 and d["files"] >= 4
    assert "private request text" not in json.dumps(d) and "acme/" not in json.dumps(d)


def test_request_delete_by_reference_code(conn, world):
    cur = conn.cursor()
    rc, out = _json("request", f"RB{world['u']}", yes=True)
    assert rc == 0
    assert _n(cur, "specs", "id = %s", world["b"]) == 0
    assert _n(cur, "v2_sessions", "id = %s", world["s2"]) == 0
    assert _n(cur, "costs", "spec_id = %s", world["b"]) == 0
    assert _n(cur, "projects", "id = %s", world["p2"]) == 1          # the project itself stays
    assert _n(cur, "code_index", "project_id = %s", world["p2"]) == 1
    assert _n(cur, "specs", "id = %s", world["a"]) == 1
    assert not (world["tmp"] / "ws" / "spec_pool" / world["b"]).exists()
    assert (world["tmp"] / "clones" / world["p2"]).exists()


def test_refuses_while_a_run_is_active(conn, world):
    cur = conn.cursor()
    cur.execute("UPDATE specs SET state = 'executing' WHERE id = %s", (world["a"],))
    rc, _ = _json("project", world["p1"], yes=True)
    assert rc == 1
    assert _n(cur, "projects", "id = %s", world["p1"]) == 1
    assert (world["tmp"] / "clones" / world["p1"]).exists()
    rc, _ = _json("request", world["a"], yes=True)
    assert rc == 1


def test_unknown_id_exits_2(conn, world):
    rc, _ = _json("request", "spec_does_not_exist_" + world["u"])
    assert rc == 2


def test_all_dry_run_lists_every_work_table_and_keeps_config(conn, world):
    rc, out = _json("all", "")
    assert rc == 0 and out["dry_run"] is True
    assert {"projects", "specs", "code_index", "costs"} <= set(out["rows"])
    assert not set(out["rows"]) & data.KEEP_TABLES
    cur = conn.cursor()
    assert _n(cur, "projects", "id = %s", world["p1"]) == 1


def test_every_table_is_classified(conn):
    """A new table is either kept by --all or deleted by it - never silently missed."""
    cur = conn.cursor()
    tables = _tables(cur)
    import db
    with db.get_cursor() as c2:
        def q(sql, params=()):
            c2.execute(sql, params)
            return [dict(x) for x in c2.fetchall()]
        catalog = data.load_catalog(q)
    planned = {r.table for r in data.plan_rules(catalog, "all", data.Ids())}
    base = {t for t in tables if t in catalog}
    assert base == planned | (base & data.KEEP_TABLES)
