"""Atlas endpoint -> table linkage (2026-10-24).

Gap this pins: endpoint_reads/writes_table links only ever originated from
db_query nodes (raw SQL literals), never from endpoint nodes, so the atlas could
not say which tables an endpoint touches. atlas.links follows each handler
through services / repositories (bounded depth) down to data access, per stack.
"""
from __future__ import annotations

import contextlib
import importlib.util
import pathlib
import sys

_AGENT = pathlib.Path(__file__).resolve().parents[1]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, _AGENT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bench = _load("_atlas_links_bench_under_test", "scripts/atlas_links_bench.py")


# ── bench gate (CI): per stack recall >= 0.90, precision >= 0.95 ─────────────
def test_links_bench_gate_per_stack():
    stacks = bench.run()
    assert {"csharp", "python", "typescript"} <= set(stacks)
    fails = bench.gate(stacks)
    detail = {n: {c: (v["missing"], v["extra"]) for c, v in s["cases"].items() if v["missing"] or v["extra"]}
              for n, s in stacks.items()}
    assert not fails, f"{fails} {detail}"


def test_links_bench_negatives_carry_no_links():
    stacks = bench.run()
    for name, s in stacks.items():
        for cn, c in s["cases"].items():
            assert not c["none_violations"], f"{name}/{cn}: {c['none_violations']}"
    # every stack has at least one explicit negative endpoint
    for name in ("csharp", "python", "typescript"):
        cases = [(_AGENT / "tests" / "atlas_bench" / "links" / name / cn / "expected.json")
                 for cn in stacks[name]["cases"]]
        import json
        assert any(json.loads(p.read_text())["none"] for p in cases), name


def test_route_bench_ignores_links_dir():
    rb = _load("_atlas_route_bench_links_skip", "scripts/atlas_route_bench.py")
    assert "links" not in rb.run()


# ── SQL table extraction ───────────────────────────────────────────────────────
def test_sql_tables_read_write_split():
    from atlas.links import sql_tables
    assert sql_tables("UPDATE dbo.[Users] SET a = 1 WHERE id IN (SELECT uid FROM Orders o JOIN Items i ON 1=1)") == [
        ("Items", "read"), ("Orders", "read"), ("Users", "write")]
    assert sql_tables("DELETE FROM report_cache WHERE x = 1") == [("report_cache", "write")]
    assert sql_tables("WITH t AS (SELECT * FROM src) SELECT * FROM t JOIN b ON 1=1") == [("b", "read"), ("src", "read")]
    assert sql_tables("INSERT INTO audit (x) SELECT x FROM src") == [("audit", "write"), ("src", "read")]
    assert sql_tables("select the best option from the list") == []
    assert sql_tables("Please update your profile settings") == []


# ── C# specifics: DI registration disambiguates, unresolved stays honest ──────
def test_csharp_unregistered_impl_not_followed_and_unresolved_reported():
    from atlas.links import resolve_links
    from atlas.routes import resolve_repo
    files, _ = bench.load_case(_AGENT / "tests" / "atlas_bench" / "links" / "csharp" / "cs_di_services")
    routes = resolve_repo(files)
    els = resolve_links(files, routes)
    tables = {a.table for el in els for a in el.accesses}
    assert "Coupons" not in tables          # FakeInventoryService is not registered in DI
    src = {
        "Api/C.cs": ('[ApiController]\n[Route("api/x")]\npublic class XController : ControllerBase {\n'
                     '  private readonly IPaymentsRepository _repo;\n'
                     '  public XController(IPaymentsRepository repo) { _repo = repo; }\n'
                     '  [HttpGet] public IActionResult Get() => Ok(_repo.ListAll());\n}\n'
                     'public interface IPaymentsRepository { object ListAll(); }\n'),
    }
    routes = resolve_repo(src)
    el = resolve_links(src, routes)[0]
    assert el.status == "unresolved" and el.accesses == []
    assert any("IPaymentsRepository.ListAll" in u for u in el.unresolved)


def test_evidence_has_file_line_and_via():
    from atlas.links import resolve_links
    from atlas.routes import resolve_repo
    files, _ = bench.load_case(_AGENT / "tests" / "atlas_bench" / "links" / "csharp" / "cs_di_services")
    routes = resolve_repo(files)
    els = resolve_links(files, routes)
    got = {(r.method, a.table): a for r, el in zip(routes, els) for a in el.accesses}
    a = got[("POST", "Products")]
    assert a.file == "Services/InventoryService.cs" and a.line == 17 and a.op == "write"
    assert a.via[0] == "OrdersController.Place" and a.via[-1] == "InventoryService.Reserve"
    d = a.to_dict()
    assert {"table", "op", "file", "line", "confidence", "source", "via"} <= set(d)


# ── extract_for_repo attaches attrs.data_access (flag default on) ─────────────
def _stub(monkeypatch, ex):
    calls = {"upserts": []}
    monkeypatch.setattr(ex, "upsert_node", lambda _t, **kw: calls["upserts"].append(kw))
    monkeypatch.setattr(ex, "delete_stale_endpoints_after_pass", lambda *_a, **kw: 0)
    monkeypatch.setattr(ex, "delete_stale_nodes_after_pass", lambda *_a, **kw: 0)
    monkeypatch.setattr(ex, "delete_nodes_for_files", lambda *_a, **kw: 0)

    class _C:
        def execute(self, *_a): pass
        def fetchone(self): return {"t": "2026-10-24T00:00:00Z"}

    @contextlib.contextmanager
    def _tc(_t):
        yield _C()
    monkeypatch.setattr(ex, "tenant_cursor", _tc)
    return calls


def _case_files(stack: str, case: str) -> list:
    files, _ = bench.load_case(_AGENT / "tests" / "atlas_bench" / "links" / stack / case)
    return list(files.items())


def test_extract_for_repo_attaches_data_access(monkeypatch):
    import atlas.extractors as ex
    calls = _stub(monkeypatch, ex)
    files = _case_files("csharp", "cs_ef_direct")
    ctrl = [f for f in files if f[0].startswith("Controllers/")]
    ex.extract_for_repo(tenant_id="t", workspace_id="w", project_id="p", repo_name="r",
                        files=ctrl, route_files=ctrl, routes_complete=True,
                        link_files=files, links_complete=True)
    eps = {u["name"]: u["attrs"] for u in calls["upserts"] if u["kind"] == "endpoint"}
    da = eps["GET api/users/{id}"]["data_access"]
    assert da["status"] == "resolved"
    assert {(t["table"], t["op"]) for t in da["tables"]} == {("tbl_users", "read"), ("orders_tbl", "read")}
    assert eps["GET api/users/ping"]["data_access"]["status"] == "none"


def test_extract_for_repo_without_link_files_is_unchanged(monkeypatch):
    import atlas.extractors as ex
    calls = _stub(monkeypatch, ex)
    files = _case_files("csharp", "cs_ef_direct")
    ex.extract_for_repo(tenant_id="t", workspace_id="w", project_id="p", repo_name="r",
                        files=files, route_files=files, routes_complete=True)
    eps = [u for u in calls["upserts"] if u["kind"] == "endpoint"]
    assert eps and all("data_access" not in u["attrs"] for u in eps)


def test_atlas_lane_link_files_walks_whole_repo(tmp_path):
    import indexer.atlas_lane as lane
    (tmp_path / "Api").mkdir()
    (tmp_path / "Api" / "Svc.cs").write_text("public class Svc {}")
    (tmp_path / "prisma").mkdir()
    (tmp_path / "prisma" / "schema.prisma").write_text("model User { id Int @id }")
    (tmp_path / "node_modules" / "x").mkdir(parents=True)
    (tmp_path / "node_modules" / "x" / "i.js").write_text("module.exports = 1")
    (tmp_path / "Migrations").mkdir()
    (tmp_path / "Migrations" / "Init.cs").write_text("class Init {}")
    (tmp_path / "README.md").write_text("x")
    files, complete = lane.link_files(tmp_path, skip_paths=())
    assert complete
    assert sorted(r for r, _ in files) == ["Api/Svc.cs", "prisma/schema.prisma"]
    files, complete = lane.link_files(tmp_path, skip_paths=(), total_cap=5)
    assert not complete
    lane_src = (_AGENT / "indexer" / "atlas_lane.py").read_text()
    assert "link_files=lfiles or None" in lane_src


# ── linker: endpoint-sourced edges + stale cleanup ─────────────────────────────
def test_linker_endpoint_tables_pass(monkeypatch):
    import atlas.linker as lk

    endpoints = [{"id": 1, "project_id": "p1", "name": "GET api/users", "da": {
        "status": "resolved", "analyzer": "atlas.links/1",
        "tables": [{"table": "tbl_users", "entity": "User", "op": "read", "file": "C.cs", "line": 9,
                    "confidence": 1.0, "source": "ef", "via": ["UsersController.List"]},
                   {"table": "Users", "op": "write", "file": "R.cs", "line": 3, "confidence": 0.95, "source": "sql"},
                   {"table": "ghost", "op": "read", "file": "R.cs", "line": 4, "confidence": 0.95}]}}]
    tables = [{"id": 10, "project_id": "p1", "name": "User", "prop": "Users", "tbl": None, "cls": None},
              {"id": 11, "project_id": "p2", "name": "User", "prop": None, "tbl": None, "cls": None}]
    existing = [{"id": 99, "src_atlas_id": 1, "dst_atlas_id": 12, "link_type": "endpoint_reads_table"}]
    deleted, upserts = [], []

    class _Cur:
        def __init__(self):
            self.q = ""

        def execute(self, q, args=None):
            self.q = q
            if q.strip().startswith("DELETE"):
                deleted.extend(args[0])

        def fetchall(self):
            if "kind = 'endpoint'" in self.q:
                return endpoints
            if "kind = 'db_table'" in self.q:
                return tables
            if "project_atlas_links" in self.q:
                return existing
            return []

    @contextlib.contextmanager
    def _tc(_t):
        yield _Cur()

    monkeypatch.setattr(lk.adb, "tenant_cursor", _tc)
    monkeypatch.setattr(lk.adb, "upsert_link", lambda _t, **kw: upserts.append(kw))
    reads, writes, unmatched = lk._link_endpoints_to_tables("t", "w")
    assert (reads, writes, unmatched) == (1, 1, 1)
    assert deleted == [99]                                   # stale endpoint edge removed
    got = {(u["src_atlas_id"], u["dst_atlas_id"], u["link_type"]) for u in upserts}
    assert got == {(1, 10, "endpoint_reads_table"), (1, 10, "endpoint_writes_table")}   # same project wins
    ev = next(u for u in upserts if u["link_type"] == "endpoint_reads_table")["evidence"]
    assert ev["file"] == "C.cs" and ev["line"] == 9 and ev["match"] == "endpoint-call-graph"


def test_linker_runs_endpoint_pass():
    src = (_AGENT / "atlas" / "linker.py").read_text()
    assert "_link_endpoints_to_tables(tenant_id, workspace_id)" in src


# ── tools: compact data_access ─────────────────────────────────────────────────
def test_tools_data_access_summary():
    from atlas.tools import data_access_summary
    da = {"status": "resolved", "tables": [
        {"table": "orders", "op": "read", "file": "a.py", "line": 3, "confidence": 1.0, "via": ["v", "svc.get"]},
        {"table": "orders", "op": "write", "file": "a.py", "line": 5, "confidence": 0.9}]}
    out = data_access_summary(da)
    assert out["reads"] == ["orders"] and out["writes"] == ["orders"]
    assert out["evidence"][0]["at"] == "a.py:3" and out["evidence"][0]["via"] == "v > svc.get"
    un = data_access_summary({"status": "unresolved", "reason": "handler not found", "tables": []})
    assert "verify" in un["note"] and "handler not found" in un["note"]
    assert data_access_summary(None) is None


def test_relink_job_runs_linker_off_the_event_loop():
    """relink_workspace_job ran link_workspace() inline on the ARQ event loop; a
    multi-minute sweep starved worker_heartbeat and the deadman force-exited the
    worker (2026-10-24). It must go through asyncio.to_thread like the cron."""
    import ast
    src = (_AGENT / "job_queue" / "worker.py").read_text()
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.AsyncFunctionDef) and n.name == "relink_workspace_job")
    body = ast.unparse(fn)
    assert "asyncio.to_thread(link_workspace" in body
    assert "= link_workspace(" not in body
