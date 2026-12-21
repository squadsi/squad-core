"""Atlas accuracy (2026-10-22): repo-level route resolver, bench gate, complete
reads, large-file lane, incremental correctness.

Root causes this pins (measured on prod, read-only):
  * reads capped at LIMIT 500 with no ORDER BY (v1API 542 endpoints -> 42 random
    rows dropped per read; spec-gen grounding used the default cap too);
  * files > 100 KB never reached the atlas (API.cs 199 KB with 253 routes under a
    class-level [Route("v1")], CourseController 426 KB, a 146 KB DataContext);
  * class-level [Route] searched only 6 lines above the class; commented-out
    attributes and route strings inside JS literals indexed as live routes;
  * Django include() prefixes / urls modules not named urls.py, DRF routers,
    FastAPI include_router prefixes, Express mounts never composed;
  * delta re-index never removed atlas rows of deleted files, and a changed
    file that grew past the cap kept its stale rows forever.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import time

_AGENT = pathlib.Path(__file__).resolve().parents[1]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, _AGENT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


import atlas.routes as routes  # noqa: E402

bench = _load("_atlas_route_bench_under_test", "scripts/atlas_route_bench.py")


# ── bench gate (CI): per-stack recall >= 0.95, precision >= 0.98 ─────────────
def test_route_bench_gate_per_stack():
    stacks = bench.run()
    assert {"csharp", "python", "typescript"} <= set(stacks)
    fails = bench.gate(stacks)
    detail = {n: {c: (v["missing"], v["extra"]) for c, v in s["cases"].items() if v["missing"] or v["extra"]}
              for n, s in stacks.items()}
    assert not fails, f"{fails} {detail}"


def test_bench_has_negative_cases_with_zero_routes():
    stacks = bench.run()
    assert stacks["typescript"]["cases"]["frontend_negative"]["got"] == 0
    assert stacks["csharp"]["cases"]["negatives"]["got"] == 0


# ── large files (the API.cs shape): far class route, regions, > 100 KB ───────
def _big_controller(n_actions: int) -> str:
    doc = "".join(f"    /// doc line {i} describing the controller\n" for i in range(30))
    body = []
    for i in range(n_actions):
        if i % 50 == 0:
            body.append(f"        #region Block{i}\n")
        body.append(
            f'        [HttpPost("item{i}/{{id:int}}")]\n'
            f"        [ProducesResponseType(typeof(Dto{i}), 200)]\n"
            f"        public async Task<IActionResult> Item{i}([FromRoute] int id, [FromBody] Dto{i} body)\n"
            "        {\n"
            f'            var js = "{{ \\"k\\": {i} }}"; // [HttpGet("not-a-route-{i}")]\n'
            "            if (id > 0) { return Ok(js); }\n"
            "            return BadRequest();\n"
            "        }\n")
        if i % 50 == 49:
            body.append("        #endregion\n")
    return ("using Microsoft.AspNetCore.Mvc;\nnamespace Big.Api.Controllers\n{\n    /// <summary>\n" + doc +
            "    /// </summary>\n    [Route(\"v1\")]\n    [ApiController]\n    [Authorize]\n    [EnableCors(\"x\")]\n"
            "    public class API : ControllerBase\n    {\n" + "".join(body) + "    }\n}\n")


def test_large_controller_all_routes_resolved_fast():
    text = _big_controller(400)
    assert len(text) > 100_000
    t0 = time.time()
    got = routes.resolve_repo({"Big.Api/Controllers/API.cs": text})
    elapsed = time.time() - t0
    keys = {routes.route_key(r.method, r.path) for r in got}
    want = {routes.route_key("POST", f"v1/item{i}/{{id}}") for i in range(400)}
    assert keys == want
    assert elapsed < 10, elapsed


def test_commented_and_string_attributes_are_not_routes():
    src = (
        "[Route(\"api/x\")] public class XController : ControllerBase {\n"
        "  // [HttpGet(\"dead\")]\n"
        "  /* [HttpPost(\"dead2\")] */\n"
        "  private string s = \"[HttpGet(\\\"in-string\\\")]\";\n"
        "  [HttpGet(\"live\")] public IActionResult Live() => Ok();\n}\n")
    got = {(r.method, r.path) for r in routes.resolve_repo({"X.cs": src})}
    assert got == {("GET", "api/x/live")}


def test_norm_and_compare_semantics():
    assert routes.norm_path("/api/Items/{id:int}/") == "api/items/{}"
    assert routes.norm_path("items/<int:pk>/") == "items/{}"
    assert routes.norm_path("/users/:id") == "users/{}"
    res = routes.compare({("GET", "a/{}"), ("POST", "b")}, {("ANY", "a/{}"), ("GET", "c")})
    assert res["recall"] == 0.5 and res["precision"] == 0.5


def test_is_candidate_prefilter():
    assert routes.is_candidate("A/Controllers/X.cs", "public class XController : ControllerBase {}")
    assert routes.is_candidate("app/urls.py", "urlpatterns = []")
    assert routes.is_candidate("app/api/x/route.ts", "export async function GET() {}")
    assert not routes.is_candidate("src/app/util.ts", "export const x = 1;")
    assert not routes.is_candidate("tests/test_api.py", "urlpatterns = []")
    assert not routes.is_candidate("node_modules/x/index.js", "express()")


# ── read paths: complete + deterministic + explicit truncation ───────────────
_DB = (_AGENT / "atlas" / "db.py").read_text()


def _fn_src(src: str, name: str) -> str:
    import ast
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(src, node)
    raise AssertionError(name)


def test_enumerating_reads_are_ordered_and_uncapped_by_default():
    for fn in ("producer_routes_for", "http_calls_for"):
        body = _fn_src(_DB, fn)
        assert "ORDER BY" in body, fn
        assert "limit: Optional[int] = None" in body, fn
        assert "_resolve_bound(limit, 500)" in body, fn
        assert "TruncatedList" in body, fn
    look = _fn_src(_DB, "lookup")
    assert "ORDER BY indexed_at DESC" not in look and "_bounded(" in look
    assert "_bounded(" in _fn_src(_DB, "nodes_in_files")


class _Cur:
    def __init__(self, rows):
        self.rows, self.sql, self.args = rows, None, None

    def execute(self, sql, args=None):
        self.sql, self.args = sql, args

    def fetchall(self):
        bound = self.args[-1]
        return self.rows[:bound]


def _patch_cursor(monkeypatch, mod, rows):
    import contextlib
    cur = _Cur(rows)

    @contextlib.contextmanager
    def _tc(_t):
        yield cur
    monkeypatch.setattr(mod, "tenant_cursor", _tc)
    return cur


def test_atlas_trust_still_sees_partial(monkeypatch):
    import atlas.db as adb
    from v2.contracts import atlas_trust
    rows = [{"name": f"GET api/r{i}", "attrs_json": {}, "indexed_at": None} for i in range(5005)]
    _patch_cursor(monkeypatch, adb, rows)
    got = atlas_trust.mark(atlas_trust.read_routes(adb.producer_routes_for, "t", workspace_id="w", project_id="p"))
    assert atlas_trust.is_partial(got)


def test_tools_report_truncation_instead_of_implying_absence():
    from atlas import tools
    p = tools._with_miss_note({"nodes": [1], "count": 1, "truncated": True})
    assert p["index_complete"] is False and "ATLAS_TRUNCATED" in p["note"]
    p = tools._with_miss_note({"nodes": [], "count": 0})
    assert p["atlas_miss"] is True and p["index_complete"] is False


def test_scanner_wires_removed_and_route_files():
    src = (_AGENT / "indexer" / "scanner.py").read_text()
    lane = (_AGENT / "indexer" / "atlas_lane.py").read_text()
    assert "removed=_atlas_removed" in src and "_atlas_lane.run_atlas_pass(" in src
    assert "_atlas_removed.append(rel_path)" in src          # grew past cap / gone
    assert "_atlas_lane.read_large(" in src                  # oversized -> atlas-only lane
    assert "route_files=rfiles if complete else None" in lane
    assert "removed_files=removed" in lane


# ── extract_for_repo: resolver replaces legacy endpoints; prune semantics ────
def _stub(monkeypatch, ex, *, upsert_fail=False):
    calls = {"upserts": [], "endpoint_prune": [], "ghost_prune": [], "removed": []}

    def _up(_t, **kw):
        if upsert_fail and kw.get("kind") == "endpoint":
            raise RuntimeError("boom")
        calls["upserts"].append(kw)
    monkeypatch.setattr(ex, "upsert_node", _up)
    monkeypatch.setattr(ex, "delete_stale_endpoints_after_pass", lambda *_a, **kw: calls["endpoint_prune"].append(kw) or 3)
    monkeypatch.setattr(ex, "delete_stale_nodes_after_pass", lambda *_a, **kw: calls["ghost_prune"].append(kw) or 0)
    monkeypatch.setattr(ex, "delete_nodes_for_files", lambda *_a, **kw: calls["removed"].append(kw) or 1)
    import contextlib

    class _C:
        def execute(self, *_a): pass
        def fetchone(self): return {"t": "2026-10-22T00:00:00Z"}

    @contextlib.contextmanager
    def _tc(_t):
        yield _C()
    monkeypatch.setattr(ex, "tenant_cursor", _tc)
    return calls


_CTRL = ('using Microsoft.AspNetCore.Mvc;\n[Route("v1")]\n[ApiController]\npublic class API : ControllerBase\n{\n'
         '    [Authorize]\n    [HttpPost("mylecturecontents")]\n    public IActionResult MyLectureContents([FromBody] Q q) { return Ok(); }\n}\n')


def test_extract_for_repo_uses_resolver_and_prunes_when_complete(monkeypatch):
    import atlas.extractors as ex
    calls = _stub(monkeypatch, ex)
    ex.extract_for_repo(tenant_id="t", workspace_id="w", project_id="p", repo_name="r",
                        files=[("Api/Controllers/API.cs", _CTRL)],
                        route_files=[("Api/Controllers/API.cs", _CTRL)], routes_complete=True,
                        removed_files=["Old/Gone.cs"])
    eps = [u for u in calls["upserts"] if u["kind"] == "endpoint"]
    assert [e["name"] for e in eps] == ["POST v1/mylecturecontents"]      # was 'POST mylecturecontents'
    assert eps[0]["attrs"]["resolver"].startswith("atlas.routes")
    assert calls["endpoint_prune"] and calls["endpoint_prune"][0]["repo_name"] == "r"
    assert calls["removed"][0]["file_paths"] == ["Old/Gone.cs"]
    assert calls["ghost_prune"][0]["keep_kinds"] == ()


def test_extract_for_repo_no_prune_when_incomplete_or_failed(monkeypatch):
    import atlas.extractors as ex
    calls = _stub(monkeypatch, ex)
    ex.extract_for_repo(tenant_id="t", workspace_id="w", project_id="p", repo_name="r",
                        files=[("Api/Controllers/API.cs", _CTRL)])
    assert not calls["endpoint_prune"]                       # route set not proven complete
    calls = _stub(monkeypatch, ex, upsert_fail=True)
    ex.extract_for_repo(tenant_id="t", workspace_id="w", project_id="p", repo_name="r",
                        files=[("Api/Controllers/API.cs", _CTRL)],
                        route_files=[("Api/Controllers/API.cs", _CTRL)], routes_complete=True)
    assert not calls["endpoint_prune"]
    assert calls["ghost_prune"][0]["keep_kinds"] == ("endpoint",)   # never lose endpoints on a bad pass
