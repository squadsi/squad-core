"""test_atlas_tenant_filters — R9.3: explicit tenant_id filters on atlas reads.

Prod finding (2026-10-24, Projects Phase 0): the app DB role is a member of
rds_superuser and row_security_active('project_atlas') is FALSE for it, so the
RLS policy of migration 036 does NOT filter its queries — a session with
squadcode.tenant_id set still saw every tenant's atlas rows. Isolation must
therefore be explicit in every query. These tests pin that:

  * fake-cursor: every atlas.db read/delete binds tenant_id and filters on it
  * static: no atlas SQL literal in the customer-facing modules lacks tenant_id
  * atlas.tenant_reads: tenant-wide reads anchor on tenant_id, reject blanks
  * integration (real Postgres; CI role is a superuser → RLS bypassed exactly
    like prod): two tenants with the SAME workspace/project ids — each read
    returns only its own rows (0 cross-tenant rows).
"""
from __future__ import annotations

import ast
import contextlib
import os
import pathlib
import re
import uuid

import pytest

_AGENT = pathlib.Path(__file__).resolve().parents[1]
T = "tenant_aaa"
OTHER = "tenant_bbb"


class _Cur:
    def __init__(self, rows=None):
        self.calls = []
        self.rows = rows or []
        self.rowcount = 0

    def execute(self, sql, params=None):
        self.calls.append((" ".join(str(sql).split()), tuple(params or ())))

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None


@pytest.fixture
def cur(monkeypatch):
    from atlas import db as adb
    c = _Cur()

    @contextlib.contextmanager
    def fake_tc(tenant_id):
        assert tenant_id == T
        yield c

    monkeypatch.setattr(adb, "tenant_cursor", fake_tc)
    return c


def _assert_scoped(c, n_min=1):
    assert len(c.calls) >= n_min, "no SQL executed"
    for sql, params in c.calls:
        assert re.search(r"\btenant_id = %s", sql), f"unscoped SQL: {sql[:160]}"
        assert T in params, f"tenant not bound: {sql[:120]} {params}"
        # the tenant param must line up with the FIRST tenant placeholder
        first_ph = sql.count("%s", 0, sql.index("tenant_id = %s"))
        assert params[first_ph] == T, f"tenant bound to wrong placeholder: {sql[:160]}"


_READ_CALLS = [
    ("lookup", dict(workspace_id="ws1", name="x", kinds=["endpoint"], project_id="p1")),
    ("nodes_in_files", dict(workspace_id="ws1", file_paths=["a.py"], project_id="p1")),
    ("nodes_by_ids", dict(workspace_id="ws1", ids=[1, 2])),
    ("project_file_paths", dict(workspace_id="ws1", project_id="p1")),
    ("http_calls_for", dict(workspace_id="ws1", project_id="p1")),
    ("producer_routes_for", dict(workspace_id="ws1", project_id="p1")),
    ("endpoint", dict(workspace_id="ws1", path="/api/x", method="GET")),
    ("table", dict(workspace_id="ws1", name="Orders")),
    ("project_file_extensions", dict(project_id="p1")),
    ("project_summaries", dict(project_ids=["p1"])),
    ("links_for", dict(workspace_id="ws1", atlas_id=5)),
    ("links_for", dict(workspace_id="ws1", atlas_id=5, direction="src")),
    ("links_for_many", dict(workspace_id="ws1", atlas_ids=[1, 2])),
]

_DELETE_CALLS = [
    ("delete_project", dict(project_id="p1")),
    ("delete_stale_nodes_after_pass",
     dict(workspace_id="ws1", project_id="p1", file_paths=["a.py"], before="2026-01-01")),
    ("delete_nodes_for_files",
     dict(workspace_id="ws1", project_id="p1", repo_name="r", file_paths=["a.py"])),
    ("delete_stale_endpoints_after_pass",
     dict(workspace_id="ws1", project_id="p1", repo_name="r", before="2026-01-01")),
]


@pytest.mark.parametrize("fn,kw", _READ_CALLS + _DELETE_CALLS,
                         ids=[f"{f}-{i}" for i, (f, _) in enumerate(_READ_CALLS + _DELETE_CALLS)])
def test_atlas_db_reads_and_deletes_filter_tenant(cur, fn, kw):
    from atlas import db as adb
    getattr(adb, fn)(T, **kw)
    _assert_scoped(cur)


def test_semantic_filters_tenant(cur, monkeypatch):
    import sys
    import types

    from atlas import db as adb
    stub = types.ModuleType("atlas.embeddings")  # other tests stub this module
    stub.embed_text = lambda *a, **k: [0.1, 0.2]
    monkeypatch.setitem(sys.modules, "atlas.embeddings", stub)
    adb.semantic(T, workspace_id="ws1", query="pay", project_id="p1")
    _assert_scoped(cur)


def test_upsert_link_endpoint_lookup_is_tenant_scoped(cur):
    from atlas import db as adb
    with pytest.raises(ValueError):  # fake cursor returns no nodes
        adb.upsert_link(T, workspace_id="ws1", src_atlas_id=1, dst_atlas_id=2,
                        link_type="calls", confidence=0.5)
    _assert_scoped(cur)


# ── static: every atlas SQL literal in customer-facing modules is scoped ──

_SQL_RX = re.compile(
    r"\b(FROM|UPDATE|DELETE\s+FROM|JOIN)\s+(project_atlas(_links)?|atlas_topics)\b", re.I)
_SCANNED = ("atlas/db.py", "atlas/tools.py", "atlas/narratives.py", "atlas/glossary.py",
            "atlas/clustering.py", "atlas/tenant_reads.py")


def _sql_literals(path):
    tree = ast.parse((_AGENT / path).read_text())
    in_fstring = {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr)
                  for v in n.values}
    for n in ast.walk(tree):
        if id(n) in in_fstring:
            continue  # judged as part of its whole f-string below
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            yield n.lineno, n.value
        elif isinstance(n, ast.JoinedStr):
            yield n.lineno, "".join(
                v.value if isinstance(v, ast.Constant) else "{}" for v in n.values)


@pytest.mark.parametrize("path", _SCANNED)
def test_no_unscoped_atlas_sql_literal(path):
    bad = []
    for ln, s in _sql_literals(path):
        if not _SQL_RX.search(s) or "tenant_id" in s:
            continue
        if re.search(r"WHERE\s+\{\}", s):  # dynamic clause list → fake-cursor tests
            continue
        bad.append(f"{path}:{ln}: {' '.join(s.split())[:140]}")
    assert not bad, "atlas SQL without an explicit tenant_id filter:\n" + "\n".join(bad)


def test_dynamic_clause_lists_start_with_tenant():
    src = (_AGENT / "atlas" / "db.py").read_text()
    for m in re.finditer(r"clauses = \[\s*\n?\s*\"([a-z_]+) = %s\"", src):
        assert m.group(1) == "tenant_id", f"clause list starts with {m.group(1)}"


# ── atlas.tenant_reads ─────────────────────────────────────────────────────

@pytest.fixture
def tcur(monkeypatch):
    from atlas import tenant_reads as tr
    c = _Cur()

    @contextlib.contextmanager
    def fake_tc(tenant_id):
        assert tenant_id == T
        yield c

    monkeypatch.setattr(tr, "tenant_cursor", fake_tc)
    return c


def test_tenant_index_status_scoped(tcur):
    from atlas import tenant_reads as tr
    tr.tenant_index_status(T)
    _assert_scoped(tcur)


def test_tenant_candidates_scoped_and_filtered(tcur):
    from atlas import tenant_reads as tr
    out = tr.tenant_candidates(T, terms=["tamara", " ", "stripe"], kinds=["endpoint"],
                               project_ids=["p1"], limit=10)
    assert out == []
    _assert_scoped(tcur)
    sql, params = tcur.calls[0]
    assert "kind = ANY(%s)" in sql and "project_id = ANY(%s)" in sql
    assert params[1] == ["%tamara%", "%stripe%"]
    assert params[-1] == 11  # limit + 1 → truncation detection


def test_tenant_candidates_no_terms_no_query(tcur):
    from atlas import tenant_reads as tr
    assert tr.tenant_candidates(T, terms=["", None]) == []
    assert tcur.calls == []


@pytest.mark.parametrize("blank", ["", "  ", None])
def test_tenant_reads_reject_blank_tenant(blank):
    from atlas import tenant_reads as tr
    with pytest.raises(ValueError):
        tr.tenant_index_status(blank)
    with pytest.raises(ValueError):
        tr.tenant_candidates(blank, terms=["x"])


# ── integration: real Postgres, RLS bypassed (superuser, like prod) ────────

def _has_db():
    return bool(os.getenv("DATABASE_URL"))


@pytest.mark.integration
@pytest.mark.skipif(not _has_db(), reason="needs DATABASE_URL (real Postgres)")
def test_cross_tenant_rows_never_returned_same_workspace_ids():
    """Two tenants share workspace_id + project_id + ids space. Every atlas read
    for tenant A returns 0 rows of tenant B, even with RLS not applying."""
    import db as _db
    from atlas import db as adb
    from atlas import tenant_reads as tr

    a = f"tenant_it_a_{uuid.uuid4().hex[:8]}"
    b = f"tenant_it_b_{uuid.uuid4().hex[:8]}"
    ws, pid = f"ws_shared_{uuid.uuid4().hex[:6]}", f"proj_shared_{uuid.uuid4().hex[:6]}"
    ids = {}
    with _db.get_cursor() as c:
        for t in (a, b):
            c.execute(
                "INSERT INTO project_atlas (tenant_id, workspace_id, project_id, repo_name, "
                "kind, name, file_path, line_start, attrs_json) VALUES "
                "(%s,%s,%s,'repo','endpoint',%s,%s,1,'{}'::jsonb) RETURNING id",
                (t, ws, pid, f"GET /api/pay/{t}", f"src/{t}/Pay.cs"))
            ids[t] = c.fetchone()["id"]
    try:
        def tenants(nodes):
            return {getattr(n, "tenant_id", None) for n in nodes}

        assert tenants(adb.lookup(a, workspace_id=ws, name="pay")) == {a}
        assert tenants(adb.endpoint(a, workspace_id=ws, path="/api/pay")) == {a}
        assert tenants(adb.nodes_by_ids(a, workspace_id=ws, ids=[ids[a], ids[b]])) == {a}
        assert tenants(adb.nodes_in_files(a, workspace_id=ws,
                                          file_paths=[f"src/{a}/Pay.cs", f"src/{b}/Pay.cs"])) == {a}
        assert sum(n for _, n in adb.project_file_extensions(a, project_id=pid)) == 1
        assert tenants(tr.tenant_candidates(a, terms=["pay"])) == {a}
        st = tr.tenant_index_status(a)
        assert len(st) == 1 and st[0]["nodes"] == 1
        # a delete for A must not touch B
        adb.delete_project(a, project_id=pid)
        assert tenants(adb.lookup(b, workspace_id=ws, name="pay")) == {b}
    finally:
        with _db.get_cursor() as c:
            c.execute("DELETE FROM project_atlas WHERE tenant_id = ANY(%s)", ([a, b],))
