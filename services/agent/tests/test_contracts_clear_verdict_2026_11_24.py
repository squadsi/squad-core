"""sq-contracts-verify (2026-11-24, owner 08:51): every Squad PR showed a grey «SquadCode contracts —
Couldn't verify». 58 of 63 Squad PRs in 7 days (both tenants) said "no calls to the project's other services
found" although the PR touched no cross-repo call; Python services (superagent) had no call read at all; the
joint PR-time gate set the status green but left the grey check run. contract-py-calls +
contract-clear-verdict (default on; off = before).
"""
from __future__ import annotations

import asyncio

import pytest

from v2.contracts import clear_verdict as cv
from v2.contracts import py_calls as pyc
from v2.contracts import route_truth as rt


@pytest.fixture(autouse=True)
def _on(monkeypatch, tmp_path):
    monkeypatch.setenv("SQ_ROUTE_TRUTH_CACHE", str(tmp_path))


SA = {   # a superagent-like Python service: pydantic settings + httpx with f-strings
    "app/config.py": (
        "from pydantic_settings import BaseSettings\n"
        "class Settings(BaseSettings):\n"
        "    V1_BASE_URL: str = 'https://api.brand-x.com'\n"
        "    AGENT_ORBIT_BASE_URL: str = 'https://orbit.vendor-y.io'\n"
        "settings = Settings()\n"),
    "app/agent/v1_client.py": (
        "import httpx\n"
        "from app.config import settings\n"
        "async def search(q):\n"
        "    async with httpx.AsyncClient() as client:\n"
        "        r = await client.get(f'{settings.V1_BASE_URL}/api/advisor/courses/search', params={'q': q})\n"
        "    return r.json()\n"
        "async def course(cid):\n"
        "    async with httpx.AsyncClient(base_url=settings.V1_BASE_URL) as c:\n"
        "        return (await c.get(f'/api/courses/{cid}')).json()\n"),
    "app/agent/orbit.py": (
        "import os, requests\n"
        "BASE = os.getenv('AGENT_ORBIT_BASE_URL', 'https://orbit.vendor-y.io')\n"
        "def lessons(uid):\n"
        "    return requests.get(BASE + f'/orbit/lessons/{uid}').json()\n"),
    "app/main.py": (
        "from fastapi import FastAPI\napp = FastAPI()\n"
        "@app.post('/chat')\nasync def chat(): return {}\n"),
    "tests/test_x.py": "import requests\nrequests.get('http://localhost/api/nope')\n",
    "mcp_server/tests.py": "import httpx\nasync def t(c):\n    await c.post('/mcp/')\n",
    "app/agent/notify.py": (
        "import httpx\nfrom app.config import settings\n"
        "async def send(m):\n"
        "    async with httpx.AsyncClient() as client:\n"
        "        await client.get(getattr(settings, 'V1_BASE_URL', '') + '/api/advisor/courses/search')\n"),
}
V1 = {
    "Controllers/AdvisorController.cs": (
        "[ApiController]\n[Route(\"api/advisor\")]\npublic class AdvisorController : ControllerBase {\n"
        "  [HttpGet(\"courses/search\")] public IActionResult S() => Ok();\n}\n"),
    "Controllers/CoursesController.cs": (
        "[ApiController]\n[Route(\"api/courses\")]\npublic class CoursesController : ControllerBase {\n"
        "  [HttpGet(\"{id}\")] public IActionResult One(int id) => Ok();\n}\n"),
}
NAMES = {"Org-Z/superagent": "Super Agent", "Org-Z/v1API": "v1API"}
ORBIT = [{"name": "Orbit", "keys": {"agentorbitbaseurl"}, "hosts": set()}]


# ── py_calls: Python calls are read, with the setting they start at ─────────
def test_python_calls_are_read_with_their_setting_base():
    calls, unres = pyc.consumer_calls(SA, is_test=rt._is_test)
    got = {(c["method"], c["path"]): c.get("base") or {} for c in calls}
    assert ("GET", "/api/advisor/courses/search") in got
    b = got[("GET", "/api/advisor/courses/search")]
    assert b["key"] == "V1_BASE_URL" and b["url"] == "https://api.brand-x.com"
    assert got[("GET", "/api/courses/{cid}")]["key"] == "V1_BASE_URL"            # AsyncClient(base_url=...)
    assert got[("GET", "/orbit/lessons/{uid}")]["key"] == "AGENT_ORBIT_BASE_URL"   # os.getenv(name, default)
    assert not any("test" in c["file"] for c in calls) and unres == {}
    assert [c["base"]["key"] for c in calls if c["file"] == "app/agent/notify.py"] == ["V1_BASE_URL"]   # getattr


def test_route_truth_facts_carry_python_calls_and_routes():
    f = rt.extract_facts(SA)
    assert any(c["path"] == "/api/advisor/courses/search" for c in f["calls"])
    assert any(r["path"] == "/chat" for r in f["routes"])


# ── judge: settings name -> sibling, registered external, no-cross success ─
def _repos(sa=None):
    return {"Org-Z/superagent": rt.extract_facts(sa or SA), "Org-Z/v1API": rt.extract_facts(V1)}


def test_setting_name_ties_the_call_to_the_sibling_and_external_is_out_of_scope():
    res = rt.judge(_repos(), {"Org-Z/superagent"}, NAMES, None, {}, externals=ORBIT)
    assert res["verdict"] == rt.VERIFIED, res
    assert res["bound"].get("Org-Z/v1API") == 3
    assert [e["host"] for e in res["external"]] == ["Orbit"]


def test_missing_sibling_route_from_python_is_red():
    sa = dict(SA)
    sa["app/agent/v1_client.py"] = sa["app/agent/v1_client.py"].replace("courses/search", "courses/find")
    res = rt.judge(_repos(sa), {"Org-Z/superagent"}, NAMES, None, {}, externals=ORBIT)
    assert res["verdict"] == rt.VIOLATED
    assert res["violations"][0]["path"] == "/api/advisor/courses/find"


def test_pr_touching_no_cross_repo_call_is_success():
    sa = {k: v for k, v in SA.items() if k not in ("app/agent/v1_client.py", "app/agent/notify.py")}   # only Orbit
    changed = {"Org-Z/superagent": {"app/agent/advisor.py", "tests/test_advisor_search.py"}}
    base = {"Org-Z/superagent": _repos(sa)["Org-Z/superagent"]["calls"]}
    res = rt.judge(_repos(sa), {"Org-Z/superagent"}, NAMES, changed, {}, base, externals=ORBIT)
    assert res["verdict"] == rt.VERIFIED and res.get("no_cross") is True
    assert res["summary"] == "No cross-repo calls changed (external services out of scope: Orbit)."


def test_unchanged_sibling_calls_still_verified():
    changed = {"Org-Z/superagent": {"app/agent/advisor.py"}}
    base = {"Org-Z/superagent": _repos()["Org-Z/superagent"]["calls"]}
    res = rt.judge(_repos(), {"Org-Z/superagent"}, NAMES, changed, {}, base, externals=ORBIT)
    assert res["verdict"] == rt.VERIFIED and res["checked"] == 3


def test_a_changed_go_file_is_named_never_a_silent_pass():
    changed = {"Org-Z/superagent": {"svc/main.go"}}
    res = rt.judge(_repos(), {"Org-Z/superagent"}, NAMES, changed, {}, {"Org-Z/superagent": []},
                   externals=ORBIT)
    assert res["verdict"] == rt.UNKNOWN
    assert res["unknown"][0]["file"] == "svc/main.go" and "Go" in res["unknown"][0]["why"]


def test_own_domain_is_never_a_third_party_api():
    own = cv.own_names({"Acmeco/acmecoapp": {}, "Acmeco/acmecov1": {}}, {})
    assert cv.own_host("api.acmeco.test", own)
    assert cv.own_host("app.example-academy.test", cv.own_names({"Example-Academy/v1API": {}}))
    assert not cv.own_host("api.stripe.com", own) and not cv.own_host("googleapis.com", own)


def test_changed_call_to_own_domain_unserved_is_named_not_external():
    sa = dict(SA)
    sa["app/agent/v1_client.py"] = ("import httpx\nasync def x():\n    async with httpx.AsyncClient() as client:\n"
                                    "        return await client.get('https://api.org-zed.com/api/nothing/here')\n")
    repos = {"Org-Zed/superagent": rt.extract_facts(sa), "Org-Zed/v1API": rt.extract_facts(V1)}
    changed = {"Org-Zed/superagent": {"app/agent/v1_client.py"}}
    res = rt.judge(repos, {"Org-Zed/superagent"}, {}, changed, {}, {"Org-Zed/superagent": []}, externals=ORBIT)
    assert res["verdict"] == rt.UNKNOWN
    u = [x for x in res["unknown"] if x.get("path") == "/api/nothing/here"]
    assert u and "api.org-zed.com" in u[0]["why"]


# ── titles / summaries: never a vague "Couldn't verify" ─────────────────────
def test_titles_name_the_decision_or_the_exact_call():
    assert cv.title("holds", {"no_cross": True}) == "No cross-repo calls changed"
    assert cv.title("holds", {"no_cross": True}, "ar") == "لا تغيير في الاستدعاءات بين الخدمات"   # 11-26 MSA wording
    one = {"unknown": [{"repo": "o/a", "file": "app/x.py", "line": 7, "method": "GET", "path": "/a/b",
                        "why": "setting FOO_URL: no URL configured for it and its name matches no project"}]}
    t = cv.title("unverified", one)
    assert t == "Can't verify GET /a/b (x.py:7)" and "Couldn't verify" not in t
    assert cv.title("unverified", one, "ar").startswith("تعذّر التحقق من GET /a/b")
    s = cv.summary("unverified", one, rt.detail_markdown({**one, "verdict": "unknown"}), "en")
    assert "app/x.py:7" in s and "FOO_URL" in s


def test_lang_of_pr_text():
    assert cv.lang_of_text("Squad · إصلاح بحث المستشار عن الدورات (Super Agent)") == "ar"
    assert cv.lang_of_text("Fix advisor search") == "en"


# ── posting: the verdict is the check run (green replaces grey) ─────────────
def test_contract_status_posts_success_check_run_for_no_cross(monkeypatch):
    from v2.contracts import check_runs as cr
    from v2.contracts import contract_status as cs
    posted, statuses = [], []

    async def _post_verdict(**kw):
        posted.append(kw)
        return True

    async def _status(**kw):
        statuses.append(kw)
        return True

    async def _rtv(spec_id, pr_targets, legacy, log=None, fresh=False):
        res = {"verdict": rt.VERIFIED, "checked": 0, "violations": [], "unknown": [], "external": [],
               "bound": {}, "preexisting": [], "no_cross": True, "summary": "No cross-repo calls changed."}
        return res, rt.combine(legacy, res)

    monkeypatch.setattr(cr, "post_verdict", _post_verdict)
    monkeypatch.setattr(cs, "post_commit_status", _status)
    monkeypatch.setattr(cs, "_route_truth", _rtv)
    monkeypatch.setattr(cv, "pr_lang", lambda url, tok: "en")
    out = asyncio.run(cs.publish_spec_contract_statuses(
        pr_targets=[{"project_id": "p", "repo_full": "o/a", "sha": "a" * 40, "github_token": "t",
                     "target_url": "https://github.com/o/a/pull/1"}],
        enforce_result={}, audit_catches=[], resolve_repo_token=None, spec_id="s"))
    assert out["ok"] and posted[0]["conclusion"] == "success"
    assert posted[0]["title"] == "No cross-repo calls changed"
    assert statuses[0]["description"].rstrip(".") == "No cross-repo calls changed"   # 11-26: the title


# ── Dart / Flutter calls (parent 10:25: mainapp / example_courses were neutral "Dart not read") ──────
FLUTTER = {
    "lib/core/api_config.dart": "class ApiConfig {\n  static const String baseUrl = 'https://api.brand-x.com';\n}\n",
    "lib/features/cart/cart_api.dart": (
        "import 'package:http/http.dart' as http;\n"
        "class CartApi {\n"
        "  Future<void> search(String q) async {\n"
        "    final r = await http.get(Uri.parse('DL{ApiConfig.baseUrl}/api/advisor/courses/search?q=DLq'));\n"
        "  }\n"
        "  Future<void> one(int id) async {\n"
        "    final url = 'DL{ApiConfig.baseUrl}/api/courses/DLid';\n"
        "    await http.get(Uri.parse(url));\n"
        "  }\n"
        "  Future<void> dyn(String u) async { await _dio.post(u); }\n"
        "}\n"),
    "lib/models/cart.g.dart": "// generated\nvoid x() { http.get(Uri.parse('/api/nope')); }\n",
}.copy()
FLUTTER = {k: v.replace("DL", "$") for k, v in FLUTTER.items()}


def test_dart_calls_are_read_with_their_base():
    from v2.contracts import dart_calls as dc
    calls, unres = dc.consumer_calls(FLUTTER, is_test=rt._is_test)
    got = {(c["method"], c["path"]): c.get("base") or {} for c in calls}
    assert got[("GET", "/api/advisor/courses/search")]["key"] == "baseUrl"
    assert got[("GET", "/api/advisor/courses/search")]["url"] == "https://api.brand-x.com"
    assert ("GET", "/api/courses/{p}") in got
    assert not any(c["file"].endswith(".g.dart") for c in calls)
    assert unres == {"lib/features/cart/cart_api.dart": 1}


def test_flutter_pr_without_http_change_is_success_and_its_calls_verified():
    repos = {"Org-Z/mainapp": rt.extract_facts(FLUTTER), "Org-Z/v1API": rt.extract_facts(V1)}
    changed = {"Org-Z/mainapp": {"lib/nav_page.dart"}}
    base = {"Org-Z/mainapp": repos["Org-Z/mainapp"]["calls"]}
    res = rt.judge(repos, {"Org-Z/mainapp"}, {"Org-Z/mainapp": "Main App", "Org-Z/v1API": "v1API"}, changed, {}, base)
    assert res["verdict"] == rt.VERIFIED and res["checked"] == 2


def test_repo_outside_the_workspace_is_never_neutral():
    res = rt.judge({}, set(), {}, {}, {})
    assert res["verdict"] == rt.VERIFIED and res.get("no_cross")
    assert "check manually" not in res["summary"]


def test_no_pr_scope_and_no_cross_calls_at_all_is_success():
    sa = {"app/main.py": SA["app/main.py"], "app/config.py": SA["app/config.py"]}
    res = rt.judge({"Org-Z/superagent": rt.extract_facts(sa), "Org-Z/v1API": rt.extract_facts(V1)},
                   {"Org-Z/superagent"}, NAMES, None, {})
    assert res["verdict"] == rt.VERIFIED and res.get("no_cross")
