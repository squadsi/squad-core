"""Contract-engine P1 (2026-10-21): tri-state verdict + AST Python extraction.

RED only with proof; UNKNOWN (no facts / unresolvable / checker error) is a
neutral "Couldn't verify" status, never RED, never re-executed.
"""
from __future__ import annotations

import asyncio

import pytest

from v2.contracts import contract_registry as cr
from v2.contracts import contract_status as cs
from v2.contracts import drift_explain as dx
from v2.contracts import py_ast
from v2.contracts import python as py
from v2.contracts import verdict as v3
from v2.contracts.dto_guard import producer_response_fields


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    pass


@pytest.fixture(autouse=True)
def _sq_output_root_legacy_sq_owner_card_short(monkeypatch):
    pass


def _new(path, body):
    lines = body.strip("\n").splitlines()
    return (f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
            f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{x}\n" for x in lines))


def _calls(files: dict) -> list:
    return sorted((f.method, f.url) for f in py.extract_consumer_facts(
        {p: _new(p, b) for p, b in files.items()}))


# ── taxonomy ──────────────────────────────────────────────────────────────

def test_one_taxonomy_and_defaults():
    assert v3.tristate_on() and v3.py_ast_on()
    assert v3.classify_reason("wrong_endpoint") is v3.Verdict.PROVEN_DRIFT
    for r in ("unverifiable", "no_facts", "checker_error", "enforce_crashed", None, "weird"):
        assert v3.classify_reason(r) is v3.Verdict.UNKNOWN
    # the two legacy sets are now derived from ONE module
    assert dx._PROVEN == v3.LEGACY_EXPLAIN_PROVEN
    assert cs._PROVEN_REASONS == set(v3.LEGACY_STATUS_PROVEN)


# ── status mapping ────────────────────────────────────────────────────────

_NO_FACTS = {"resolved": False, "residual": [
    {"contract_id": "c", "side": "consumer", "reason": "unverifiable", "unverifiable": True,
     "no_facts": True, "treaty_endpoint": ("GET", "/api/x")}]}


def _post(er, catches, diverged=False):
    seen = []

    async def fake(**kw):
        seen.append(kw)
        return True
    orig = cs.post_commit_status
    cs.post_commit_status = fake
    try:
        res = asyncio.run(cs.publish_spec_contract_statuses(
            pr_targets=[{"project_id": "p", "repo_full": "o/r", "github_token": "t", "sha": "a"}],
            enforce_result=er, audit_catches=catches, resolve_repo_token=None,
            finalize_diverged=diverged))
    finally:
        cs.post_commit_status = orig
    return res, seen[-1]


def test_unknown_is_neutral_never_failure():
    assert cs.contract_verdict(_NO_FACTS, []) == "unverified"
    assert cs.contracts_ok(_NO_FACTS, []) is True
    res, kw = _post(_NO_FACTS, [])
    assert kw["ok"] is True and not kw.get("state")
    assert kw["description"].startswith("Couldn't verify")
    assert "لم نتمكن من التحقق" in kw["description"]
    assert "don't merge" not in kw["description"]
    assert res["verdict"] == "unknown"


def test_proven_drift_stays_red():
    er = {"resolved": False, "residual": [
        {"contract_id": "c", "side": "consumer", "reason": "wrong_endpoint",
         "treaty_endpoint": ("GET", "/api/x"), "emitted_endpoint": ("GET", "/api/y")}]}
    assert cs.contracts_ok(er, []) is False
    _res, kw = _post(er, [])
    assert kw["ok"] is False


def test_checker_crash_is_unknown_not_red():
    er = {"resolved": False, "residual": [{"reason": "enforce_crashed", "contract_id": ""}]}
    assert cs.contract_verdict(er, []) == "unverified"
    assert cs.contracts_ok(er, []) is True


def test_finalize_divergence_from_cant_see_only_is_unknown():
    catches = [{"reason": "producer_unverifiable", "source": "finalize_gate", "contract_id": "c"}]
    assert cs.contract_verdict(None, catches, finalize_diverged=True) == "unverified"
    catches2 = [{"reason": "finalize_divergence", "source": "finalize_gate", "contract_id": "c"}]
    assert cs.contract_verdict(None, catches2, finalize_diverged=True) == "violated"


# ── repair loop ───────────────────────────────────────────────────────────

def _repair(rows, monkeypatch=None):
    calls = []

    async def re_execute(**kw):
        calls.append(kw["party_key"])
        return None

    def verify(**_kw):
        return {"checked": 1, "drift": [dict(r) for r in rows]}
    res = asyncio.run(cr.run_finalize_enforce_repair(
        tenant_id="t", contracts=[], todo_diffs={}, todo_projects={}, re_execute=re_execute,
        re_verify=verify, max_attempts=2))
    return res, calls


def test_no_facts_is_never_re_executed():
    res, calls = _repair([{"contract_id": "c", "side": "consumer", "party_key": "todo_x",
                           "reason": "unverifiable", "unverifiable": True, "no_facts": True}])
    assert calls == [] and res["attempted"] == 0 and res["resolved"] is False


def test_proven_drift_is_re_executed():
    _res, calls = _repair([{"contract_id": "c", "side": "consumer", "party_key": "todo_x",
                            "reason": "wrong_endpoint"}])
    assert calls == ["todo_x"]


# ── fail-open holes closed ────────────────────────────────────────────────

_CONTRACT = {"id": "c1", "type": "http_api", "status": "locked",
             "endpoint": {"method": "GET", "path": "/api/short-courses"},
             "producer": {"todo_id": "tp", "todo_idx": 0, "project_id": "pp"},
             "consumers": [{"todo_id": "tc", "todo_idx": 1, "project_id": "pc"}]}


def test_treaty_side_exception_is_checker_error(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("extractor exploded")
    monkeypatch.setattr(cr, "_cons_facts_from_diff", boom)
    out = cr.verify_endpoints_against_treaty(
        tenant_id="t", contracts=[_CONTRACT],
        todo_diffs={"tp": {"a.py": _new("a.py", '@router.get("/api/short-courses")\ndef f(): pass')},
                    "tc": {"b.py": _new("b.py", "x = 1")}},
        todo_projects={"tp": {"id": "pp"}, "tc": {"id": "pc"}},
        producer_lookup=lambda *_a: [])
    rows = [d for d in out["drift"] if d["side"] == "consumer"]
    assert rows and rows[0]["reason"] == "checker_error" and rows[0]["unverifiable"]
    assert not v3.repairable(rows[0])


# ── AST extraction ────────────────────────────────────────────────────────

def test_ast_base_plus_constant_case_study_shape():
    assert _calls({"app/client.py": '''
import httpx

LIST_SHORT_COURSES = "/api/short-courses"
class B2B:
    def __init__(self, base_url):
        self._base_url = base_url.rstrip("/")
    async def list(self):
        async with httpx.AsyncClient() as client:
            return await client.get(self._base_url + LIST_SHORT_COURSES)
'''}) == [("GET", "/api/short-courses")]


def test_ast_constant_from_other_module_and_ctx_module():
    files = {"app/b2b/endpoints.py": 'LIST = "/api/short-courses"\n',
             "app/b2b/client.py": "from .endpoints import LIST\n"
                                  "def f(c, base):\n    return c.get(base + LIST)\n"}
    assert _calls(files) == [("GET", "/api/short-courses")]
    diffs = {"app/b2b/client.py": _new("app/b2b/client.py",
                                       "from app.b2b import endpoints as ep\n"
                                       "def f(client, base):\n"
                                       "    return client.get(f'{base}{ep.LIST}')\n"),
             "@ctx/app/b2b/endpoints.py": _new("app/b2b/endpoints.py", 'LIST = "/api/x"\n')}
    assert [(f.method, f.url) for f in py.extract_consumer_facts(diffs)] == [("GET", "/api/x")]


def test_ast_shapes():
    assert _calls({"a.py": '''
from urllib.parse import urljoin
import requests
class C:
    PATH = "/api/a"
    def __init__(self, http, base):
        self._http = http
        self._base = base
    def _get(self, path, **kw):
        return self._http.get(self._base + path, **kw)
    def one(self):
        return self._http.get(self._base + self.PATH)
    def two(self, cid):
        return self._http.request("POST", f"{self._base}/api/b/{cid}/x", json={})
    def three(self):
        return self._get("/api/c")
def four(base):
    url = base + "/api/d"
    return requests.delete(url)
def five(b):
    return requests.put(urljoin(b, "/api/e"))
'''}) == [("DELETE", "/api/d"), ("GET", "/api/a"), ("GET", "/api/c"),
           ("POST", "/api/b/{cid}/x"), ("PUT", "/api/e")]


def test_ast_dynamic_url_is_unresolved_not_a_fact():
    diffs = {"a.py": _new("a.py", "def f(self, op):\n    return requests.get(self._routes[op])\n"
                                  "import requests\n")}
    assert py.extract_consumer_facts(diffs) == []
    assert py.unresolved_consumer_calls(diffs) == 1


def test_ast_ignores_non_http_get():
    assert _calls({"a.py": "import os\nx = os.environ.get('HOME')\nd = {}.get('k')\n"}) == []


def test_django_include_prefix_across_files():
    files = {"config/urls.py": 'from django.urls import include, path\n'
                               'urlpatterns = [path("integration/", include("integrations.urls"))]\n',
             "integrations/urls.py": 'from django.urls import path\nfrom . import views\n'
                                     'urlpatterns = [path("short-courses", views.lst)]\n'}
    urls = {f.url for f in py.extract_producer_facts({p: _new(p, b) for p, b in files.items()})}
    assert urls == {"/integration/short-courses"}


def test_fastapi_include_router_prefix_across_files():
    files = {"app/main.py": "from fastapi import FastAPI\nfrom app.routers import courses\n"
                            "app = FastAPI()\napp.include_router(courses.router, prefix='/api')\n",
             "app/routers/courses.py": "from fastapi import APIRouter\nrouter = APIRouter()\n"
                                       "@router.get('/short-courses')\nasync def f():\n    return []\n"}
    facts = py.extract_producer_facts({p: _new(p, b) for p, b in files.items()})
    assert {(f.method, f.url) for f in facts} == {("GET", "/api/short-courses")}


def test_ctx_module_never_emits():
    diffs = {"@ctx/app/x.py": _new("app/x.py", "import requests\nrequests.get('/api/zz')\n")}
    assert py.extract_consumer_facts(diffs) == []
    assert py_ast.is_ctx("@ctx/app/x.py")


# ── producer DTO shorthand ────────────────────────────────────────────────

def test_csharp_anonymous_shorthand_members():
    d = {"C.cs": "+ return Ok(new { courseId, c.Title, count = items.Count(x => x.A), });\n"}
    assert producer_response_fields(d) == {"courseId", "Title", "count"}


def test_bench_thresholds_after_p1():
    import importlib.util
    import os
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "scripts", "contract_bench.py")
    spec = importlib.util.spec_from_file_location("contract_bench_p1", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    s = mod.run_bench()["summary"]
    assert s["overall"]["red_precision"] >= 0.9
    assert s["python_route_recall"] >= 0.9
    assert s["overall"]["false_red_on_unknown"] == 0
    assert s["repair_attempts_on_unknown_or_match"] == 0
