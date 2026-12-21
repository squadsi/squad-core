"""test_projects_inventory_reads — R9.3 for the Phase 2a atlas reads and the
inventory store: every query is anchored on an explicit tenant_id = %s bound
to THIS tenant (the prod app role bypasses RLS)."""
from __future__ import annotations

import contextlib
import re

import pytest

from atlas import tenant_reads as tr
from initiatives import inventory_store as istore

T = "tenant_aaa"


class _Cur:
    def __init__(self, rows=None):
        self.calls, self.rows, self.rowcount = [], rows or [], 0

    def execute(self, sql, params=None):
        self.calls.append((" ".join(str(sql).split()), tuple(params or ())))

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None


@pytest.fixture
def tcur(monkeypatch):
    c = _Cur()

    @contextlib.contextmanager
    def fake_tc(tenant_id):
        assert tenant_id == T
        yield c
    monkeypatch.setattr(tr, "tenant_cursor", fake_tc)
    return c


def _scoped(c, n_min=1):
    assert len(c.calls) >= n_min
    for sql, params in c.calls:
        m = re.search(r"\btenant_id = %s", sql)
        assert m, sql[:160]
        assert params[sql[:m.start()].count("%s")] == T, sql[:160]


def test_sweep_scoped_escaped_bounded(tcur):
    assert tr.tenant_sweep(T, terms=["def_tap", "50%", " ", "stripe"], project_ids=["p1"],
                           limit=10) == []
    _scoped(tcur)
    sql, params = tcur.calls[0]
    assert params[2] == ["%def\\_tap%", "%50\\%%", "%stripe%"]   # LIKE wildcards escaped
    assert "attrs_json::text ILIKE ANY" in sql and "project_id = ANY(%s)" in sql
    assert params[-1] == 11


def test_sweep_no_terms_no_query(tcur):
    assert tr.tenant_sweep(T, terms=["", None]) == [] and tcur.calls == []


def test_file_symbols_link_counts_tables_endpoints_scoped(tcur):
    tr.tenant_file_symbols(T, keys=[("p1", "a.cs"), ("p2", "b.ts")])
    tr.tenant_link_counts(T, [3, 1, 2])
    tr.tenant_link_counts(T, [3], direction="out", link_types=("calls",))
    tr.tenant_endpoints_for_tables(T, [5])
    tr.tenant_endpoint_index(T)
    tr.tenant_route_index(T)
    _scoped(tcur, 6)
    sql_in = tcur.calls[1][0]
    assert "l.dst_atlas_id = ANY(%s)" in sql_in and "o.tenant_id = l.tenant_id" in sql_in
    assert "o.file_path <> m.file_path" in sql_in            # other files only
    assert tcur.calls[1][1][2] == list(tr.LINK_TYPES_STRONG)  # 'calls' not by default
    assert "calls" not in tr.LINK_TYPES_STRONG
    assert "l.src_atlas_id = ANY(%s)" in tcur.calls[2][0]


def test_name_references_scoped_word_bounded(tcur):
    tcur.rows = [{"project_id": "p1", "file_path": "C.cs", "node_name": "Delete", "ref": "FooCommand"},
                 {"project_id": "p1", "file_path": "F.cs", "node_name": "FooCommand",
                  "ref": "FooCommand"}]
    out = tr.tenant_name_references(T, ["FooCommand", "x", "bad name;", "FooCommand"],
                                    project_ids=["p1"])
    assert out == {"FooCommand": {("p1", "C.cs")}}           # self-definition ignored
    _scoped(tcur)
    sql, params = tcur.calls[0]
    assert params[0] == r"\m(FooCommand)\M" and "a.project_id = ANY(%s)" in sql
    assert tr.tenant_name_references(T, ["ab"]) == {}           # too short → no query
    assert len(tcur.calls) == 1


def test_empty_inputs_do_not_query(tcur):
    assert tr.tenant_file_symbols(T, keys=[]) == []
    assert tr.tenant_link_counts(T, []) == {}
    assert tr.tenant_endpoints_for_tables(T, []) == []
    assert tcur.calls == []


@pytest.mark.parametrize("blank", ["", "  ", None])
def test_blank_tenant_rejected(blank):
    for fn, kw in ((tr.tenant_sweep, {"terms": ["x"]}), (tr.tenant_file_symbols, {"keys": [("p", "f")]}),
                   (tr.tenant_endpoint_index, {})):
        with pytest.raises(ValueError):
            fn(blank, **kw)
    with pytest.raises(ValueError):
        tr.tenant_link_counts(blank, [1])


# ── inventory store ───────────────────────────────────────────────────────

class FakeDB:
    def __init__(self, one=None):
        self.cur = _Cur([one] if one else [])
        self.one = one

    def get_cursor(self):
        return contextlib.nullcontext(self.cur)

    def fetch_one(self, sql, params=None):
        self.cur.execute(sql, params)
        return dict(self.one) if self.one else None

    def fetch_all(self, sql, params=None):
        self.cur.execute(sql, params)
        return []

    def execute(self, sql, params=None):
        self.cur.execute(sql, params)
        return 1


@pytest.fixture
def fdb(monkeypatch):
    db = FakeDB({"id": 1, "v": 3, "version": 4})
    monkeypatch.setattr(istore, "_db", lambda: db)
    monkeypatch.setattr(istore, "_json", lambda v: v)
    return db


def test_store_queries_all_scoped(fdb):
    istore.tenant_projects(T)
    istore.contract_consumers(T)
    istore.start_run(tenant_id=T, initiative_id="ini", trigger="eval")
    istore.finish_run(tenant_id=T, run_id=1, status="done", report={}, summary={}, diff={},
                      stats={}, repos=[])
    istore.fail_run(tenant_id=T, run_id=1, error="x")
    istore.get_run(T, "ini")
    istore.get_run(T, "ini", 2)
    istore.list_runs(T, "ini")
    istore.running_run(T, "ini")
    istore.set_status(T, "ini", to="inventory_review", only_from=("inventory",))
    istore.persist_links(tenant_id=T, initiative_id="ini", run_id=9, items=[])
    for sql, params in fdb.cur.calls:
        assert re.search(r"\btenant_id = %s", sql) or sql.startswith("INSERT INTO"), sql[:120]
        assert T in params, sql[:120]


def test_start_run_next_version(fdb):
    row = istore.start_run(tenant_id=T, initiative_id="ini", trigger="auto")
    ins = [c for c in fdb.cur.calls if c[0].startswith("INSERT INTO initiative_inventory_runs")]
    assert ins and ins[0][1][2] == 4 and row["id"] == 1   # MAX(version)=3 → 4


def test_persist_links_never_overwrites_human_status(fdb):
    item = {"key": "ak1_x", "project_id": "p1", "repo": "acmev1", "file": "a.cs",
            "relevance": 0.9, "health": "working", "signals": [{"signal": "git_fresh"}],
            "line": 3, "evidence": ["e"]}
    out = istore.persist_links(tenant_id=T, initiative_id="ini", run_id=9, items=[item])
    assert out["upserted"] == 1
    up = fdb.cur.calls[0][0]
    tail = up.split("DO UPDATE SET", 1)[1]
    assert "status" not in tail.split("WHERE", 1)[0]          # lifecycle untouched (2b)
    assert "initiative_code_links.source = 'inventory'" in tail  # manual/spec rows untouched
    dele = fdb.cur.calls[1][0]
    assert "status = 'proposed'" in dele and "source = 'inventory'" in dele


def test_contract_consumers_tolerates_missing_registry(monkeypatch):
    class Boom(FakeDB):
        def fetch_all(self, sql, params=None):
            raise RuntimeError("no table")
    monkeypatch.setattr(istore, "_db", lambda: Boom())
    assert istore.contract_consumers(T) == []
