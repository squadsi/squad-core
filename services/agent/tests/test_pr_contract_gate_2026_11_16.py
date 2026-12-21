"""Squad fix #4 (2026-11-16) — cross-repo front<->back contract gate at PR time.

Acme funnel lessons (acad-audit rootcause RC3, system-map §4): calls through a
class-member base, the public/ funnel runner never read, a typed {id:int} route
"serving" a literal, a browser call to a service behind a server key (401), and the
request's PRs judged one by one. pr-contract-gate (default on).
"""
from __future__ import annotations

import asyncio

import pytest

from v2.contracts import route_auth as ra
from v2.contracts import route_existence as rex
from v2.contracts import route_truth as rt
from v2.orchestration import pr_contract_gate as pcg


@pytest.fixture(autouse=True)
def _on(monkeypatch, tmp_path):
    monkeypatch.setenv("SQ_ROUTE_TRUTH_CACHE", str(tmp_path))


BT = chr(96)
DB = "$" + "{"
LEAD = "src/app/views/public/runner/lead.service.ts"
FRONT = {
    "angular.json": "{}",
    "package.json": '{"dependencies": {"@angular/core": "17"}}',
    "src/environments/environment.ts": "export const environment = {\n  API: 'https://api.example.com',\n"
                                       "  AIProjectEndpoint: 'https://ai.example.com',\n};\n",
    LEAD: (
        "import { environment } from '../../../../environments/environment';\n"
        "export class LeadService {\n"
        "  private baseUrl = " + BT + DB + "environment.API}/v1/leads" + BT + ";\n"
        "  constructor(private http: HttpClient) {}\n"
        "  byEmail(e: string) { return this.http.get(" + BT + DB + "this.baseUrl}/by-email?email=" + DB + "e}"
        + BT + "); }\n"
        "  convert(id: number) { return this.http.post(" + BT + DB + "this.baseUrl}/" + DB
        + "id}/convert-to-student" + BT + ", {}); }\n"
        "  one(id: number) { return this.http.get(" + BT + DB + "this.baseUrl}/" + DB + "id}" + BT + "); }\n"
        "  suggest(b: any) { return this.http.post(" + BT + DB
        + "environment.AIProjectEndpoint}/ai/magic/suggest-step-elements" + BT + ", b); }\n"
        "}\n"),
}
BACK = {
    "Controllers/LeadsController.cs": (
        "[ApiController]\n[Route(\"v1/leads\")]\npublic class LeadsController : ControllerBase {\n"
        "  [HttpGet(\"{id:int}\")] public IActionResult One(int id) => Ok();\n"
        "  [HttpPost(\"{id:int}/convert\")] public IActionResult Conv(int id) => Ok();\n}\n"),
}
AI = {
    "Program.cs": (
        "var app = builder.Build();\n"
        "app.Use(async (context, next) => {\n"
        "    if (context.Request.Path.StartsWithSegments(\"/health\")) { await next(); return; }\n"
        "    if (!context.Request.Headers.TryGetValue(\"X-Api-Key\", out var key) || key != cfg) {\n"
        "        context.Response.StatusCode = 401; return;\n    }\n    await next();\n});\n"
        "app.MapControllers();\n"),
    "Controllers/MagicController.cs": (
        "[ApiController]\n[Route(\"ai/magic\")]\npublic class MagicController : ControllerBase {\n"
        "  [HttpPost(\"suggest-step-elements\")] public IActionResult S() => Ok();\n}\n"),
}
NAMES = {"o/front": "Front", "o/v1": "V1", "o/ai": "AI"}


def _judge(front=None, back=None):
    repos = {"o/front": rt.extract_facts(front or FRONT), "o/v1": rt.extract_facts(back or BACK),
             "o/ai": rt.extract_facts(AI)}
    return rt.judge(repos, {"o/front"}, NAMES, None, {})


# ── route_auth pure helpers ──────────────────────────────────────────────
def test_member_base_inlined_on_the_same_line():
    src = FRONT[LEAD]
    out = ra.inline_member_bases(src)
    assert out.count("\n") == src.count("\n")
    assert DB + "environment.API}/v1/leads/by-email" in out


def test_public_ts_is_source_but_public_assets_stay_generated():
    gen = frozenset({"public", "dist", "assets"})
    assert ra.generated_dir("src/app/views/public/funnel-runner/x.service.ts", gen) is False
    assert ra.generated_dir("public/js/app.js", gen) is True
    assert ra.generated_dir("dist/main.ts", gen) is True


def test_key_gate_csharp_app_use_with_exempt_health():
    g = ra.key_gate(AI)
    assert g["header"] == "X-Api-Key" and g["file"] == "Program.cs"
    assert ra.gate_applies(g, "/ai/magic/suggest-step-elements")
    assert not ra.gate_applies(g, "/health")


def test_key_gate_ignores_usewhen_and_plain_auth():
    files = {"Program.cs": "app.UseWhen(c => c.Request.Path.StartsWithSegments(\"/int\"), b => b.Use(async (context, "
                           "next) => { if (!context.Request.Headers.ContainsKey(\"X-Api-Key\")) "
                           "{ context.Response.StatusCode = 401; return; } await next(); }));"}
    assert ra.key_gate(files) == {}
    assert ra.key_gate({"Startup.cs": "app.UseAuthentication(); app.UseAuthorization();"}) == {}


def test_key_gate_express_and_fastapi():
    js = {"server.js": "app.use((req, res, next) => {\n if (req.headers['x-api-key'] !== KEY) "
                       "return res.status(401).end();\n next();\n});\n"}
    assert ra.key_gate(js)["header"] == "x-api-key"
    py = {"main.py": "api_key = APIKeyHeader(name=\"X-Service-Key\")\n"
                     "app = FastAPI(dependencies=[Depends(verify_key)])\n"}
    assert ra.key_gate(py)["header"] == "X-Service-Key"


def test_browser_repo_and_file():
    assert ra.browser_repo(FRONT)
    assert not ra.browser_repo({"package.json": '{"dependencies": {"react-dom": "18", "express": "4"}}'})
    assert ra.browser_file("src/app/x.service.ts")
    assert not ra.browser_file("app/api/leads/route.ts")
    assert not ra.browser_file("server/proxy.ts")


def test_call_headers_and_interceptor():
    t = "a\nconst h = { 'X-Api-Key': k };\nthis.http.post(url, b, { headers: h });\n"
    assert ra.call_headers(t, 3) == ["x-api-key"]
    assert ra.interceptor_headers({"i.ts": "class A implements HttpInterceptor { x('x-api-key') }"}) == ["x-api-key"]


def test_type_routes_reattaches_int_constraint():
    routes = [{"method": "GET", "path": "/v1/leads/{id}", "file": "Controllers/LeadsController.cs"},
              {"method": "POST", "path": "/v1/leads/{id}/convert", "file": "Controllers/LeadsController.cs"}]
    out = ra.type_routes(routes, BACK)
    assert [r["path"] for r in out] == ["/v1/leads/{id:int}", "/v1/leads/{id:int}/convert"]


def test_type_routes_ambiguous_stays_untyped():
    files = {"C.cs": "[HttpGet(\"{id:int}\")] A() {}\n[HttpGet(\"{slug}\")] B() {}\n"}
    out = ra.type_routes([{"method": "GET", "path": "/x/{id}", "file": "C.cs"}], files)
    assert out[0]["path"] == "/x/{id}"


def test_typed_param_never_binds_a_word_literal():
    assert rex.route_existence_verdict("/v1/leads/by-email", ["/v1/leads/{id:int}"]) != "match"
    assert rex.route_existence_verdict("/v1/leads/7", ["/v1/leads/{id:int}"]) == "match"
    assert rex.route_existence_verdict("/v1/leads/{p}", ["/v1/leads/{id:int}"]) == "match"
    assert rex.route_existence_verdict("/v1/leads/by-email", ["/v1/leads/{id}"]) == "match"   # untyped: legacy


# ── route_truth end to end ───────────────────────────────────────────────
def test_judge_catches_member_base_typed_and_401_calls():
    res = _judge()
    got = {(v["path"].split("?")[0], v["why"][:24]) for v in res["violations"]}
    assert res["verdict"] == rt.VIOLATED
    assert ("/v1/leads/by-email", "route not served") in got
    assert ("/v1/leads/{p}/convert-to-student", "route not served") in got
    assert any(p == "/ai/magic/suggest-step-elements" and w.startswith("needs the server key") for p, w in got)
    assert not any(p == "/v1/leads/{p}" for p, _w in got)            # served → fine


def test_judge_passes_the_fixed_pair():
    front = dict(FRONT)
    front[LEAD] = (front[LEAD].replace("/by-email?email=" + DB + "e}", "/" + DB + "e}")
                   .replace("convert-to-student", "convert")
                   .replace(DB + "environment.AIProjectEndpoint}/ai/magic/", DB + "environment.API}/v1/funnel-ai/"))
    back = dict(BACK)
    back["Controllers/FunnelAiController.cs"] = (
        "[ApiController]\n[Route(\"v1/funnel-ai\")]\npublic class FunnelAiController : ControllerBase {\n"
        "  [HttpPost(\"suggest-step-elements\")] public IActionResult S() => Ok();\n}\n")
    res = _judge(front, back)
    assert res["violations"] == [], res["violations"]


def test_untouched_call_in_a_touched_file_is_preexisting():
    f = rt.extract_facts(FRONT)
    repos = {"o/front": f, "o/v1": rt.extract_facts(BACK), "o/ai": rt.extract_facts(AI)}
    changed = {"o/front": {LEAD}}
    base = [c for c in f["calls"] if "by-email" not in c["path"]]      # the PR added only by-email
    res = rt.judge(repos, {"o/front"}, NAMES, changed, {}, {"o/front": base})
    assert [v["path"].split("?")[0] for v in res["violations"]] == ["/v1/leads/by-email"]
    assert {p["path"] for p in res["preexisting"]} >= {"/v1/leads/{p}/convert-to-student",
                                                         "/ai/magic/suggest-step-elements"}
    legacy = rt.judge(repos, {"o/front"}, NAMES, changed, {})           # no base calls: whole file
    assert len(legacy["violations"]) == 3


# ── the PR-time gate ─────────────────────────────────────────────────────
def _res(violations, verdict=None):
    return {"verdict": verdict or (rt.VIOLATED if violations else rt.VERIFIED), "checked": 4,
            "violations": violations, "unknown": [], "summary": "s"}


V401 = {"consumer": "o/front", "producer": "o/ai", "file": "src/a.service.ts", "line": 8, "method": "POST",
        "path": "/ai/magic/suggest-step-elements",
        "why": "needs the server key header X-Api-Key (Program.cs); a browser call without it gets 401"}
V404 = {"consumer": "o/front", "producer": "o/v1", "file": "src/b.service.ts", "line": 32, "method": "POST",
        "path": "/v1/funnel-ai/guide-step", "why": "route not served"}


def test_call_line_is_plain_language():
    assert pcg.call_line(V404) == "POST /v1/funnel-ai/guide-step (src/b.service.ts:32) — v1 has no such route"
    assert "401 without the server key header X-Api-Key" in pcg.call_line(V401)
    removed = {**V404, "why": "route not served (served before this PR)"}
    assert "removed or renamed" in pcg.call_line(removed)
    d = pcg.detail([V404] * 9)
    assert len(d) <= 300 and "and 6 more" in d


def test_violations_for_scopes_to_the_pr_repo():
    removed = {**V404, "why": "route not served (served before this PR)"}
    res = _res([V401, removed])
    assert pcg.violations_for(res, "o/front") == [V401, removed]
    assert pcg.violations_for(res, "o/v1") == [removed]
    assert pcg.violations_for(res, "o/ai") == []


class _Store:
    def __init__(self, analysis=None):
        self.spec = {"id": "spec_x", "tenant_id": "t", "analysis": dict(analysis or {})}

    def get(self, _sid):
        return self.spec

    def update(self, _sid, analysis=None, **_k):
        for k, v in (analysis or {}).items():
            self.spec["analysis"][k] = v


MS = [{"pr_url": "https://github.com/o/front/pull/7", "project_id": "p_front"},
      {"pr_url": "https://github.com/o/v1/pull/3", "project_id": "p_v1"}]


def _run(store, res, drafted, posted, ms=None):
    async def ev(**_k):
        return res

    async def post(repo, sha, text, url, state="failure"):
        posted.append((repo, state, text))

    return asyncio.run(pcg.run(
        spec_id="spec_x", get_spec=store.get, update_spec=store.update, evaluate=ev,
        head=lambda url: "sha1", draft=lambda url: drafted.append(url) or True, post_status=post,
        ms_results=MS if ms is None else ms))


def test_run_records_blocker_and_drafts_bot_ready_pr(monkeypatch):
    from v2.orchestration import pr_ready_gate as prg
    from v2.orchestration import success_gate as sg
    monkeypatch.setattr(rt, "mode", lambda: "on")
    store = _Store({pcg.BOT_READY_PREFIX + "p_front": 1})
    drafted, posted = [], []
    out = _run(store, _res([V404]), drafted, posted)
    b = store.spec["analysis"][sg.blocker_key(pcg.KIND, "p_front")]
    assert b["kind"] == "contract_mismatch" and "guide-step" in b["detail"] and b["calls"][0]["line"] == 32
    assert out["held"] == ["https://github.com/o/front/pull/7"]
    assert drafted == ["https://github.com/o/front/pull/7"]
    states = [(r, s) for r, s, _t in posted]
    # contract-pr-scoped (11-26): the front's broken call is the front PR's, never the back-end PR's
    assert ("o/front", "failure") in states and ("o/v1", "success") in states
    rs = prg.reasons(store.spec["analysis"], pr_url=MS[0]["pr_url"], project_id="p_front")
    row = next(r for r in rs if r["kind"] == "contract_mismatch")
    assert "guide-step" in prg.what_line(row) and "src/b.service.ts:32" in prg.what_line(row)


def test_run_clean_rerun_clears_blocker(monkeypatch):
    monkeypatch.setattr(rt, "mode", lambda: "on")
    store = _Store({"sg_blocker:contract_mismatch:p_front": {"kind": "contract_mismatch", "detail": "x"}})
    drafted, posted = [], []
    out = _run(store, _res([]), drafted, posted)
    assert store.spec["analysis"]["sg_blocker:contract_mismatch:p_front"] is None
    assert out["held"] == [] and drafted == []
    assert {s for _r, s, _t in posted} == {"success"}


def test_run_never_raises(monkeypatch):
    monkeypatch.setattr(rt, "mode", lambda: "on")

    async def boom(**_k):
        raise RuntimeError("github down")

    store = _Store()
    out = asyncio.run(pcg.run(spec_id="spec_x", get_spec=store.get, update_spec=store.update, evaluate=boom,
                              head=lambda u: "s", ms_results=MS))
    assert out is None and store.spec["analysis"] == {}


def test_run_times_out_without_a_blocker(monkeypatch):
    monkeypatch.setattr(rt, "mode", lambda: "on")
    monkeypatch.setattr(pcg, "_timeout", lambda: 0.05)

    async def slow(**_k):
        await asyncio.sleep(1)

    store = _Store()
    out = asyncio.run(pcg.run(spec_id="spec_x", get_spec=store.get, update_spec=store.update, evaluate=slow,
                              head=lambda u: "s", ms_results=MS))
    assert out is None and store.spec["analysis"] == {}


def test_finalize_hold_runs_the_joint_check_first(monkeypatch):
    from v2.orchestration import success_gate as sg
    calls = []

    async def fake_run(**kw):
        calls.append(("contract", kw.get("spec_id")))

    async def fake_gate(**kw):
        calls.append(("gate", kw.get("spec_id")))
        return {"status": "verified", "positive": True}

    monkeypatch.setattr(pcg, "run", fake_run)
    monkeypatch.setattr(sg, "finalize_gate", fake_gate)
    asyncio.run(sg.finalize_hold(n_pr=1, spec_id="spec_x", ms_results=[]))
    assert calls[:2] == [("contract", "spec_x"), ("gate", "spec_x")]
