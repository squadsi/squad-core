"""2026-11-01 — route truth ties each call to a service by its BASE (Acme:
contract-compliance said "can't tell which service these calls go to" on every PR).

Generic shapes (no customer code): .NET named/typed HttpClient + BaseAddress from
config / IOptions / literal, wrapper helpers with a path parameter, Angular
environment members; third-party hosts are external (not a contract); whatever
stays untied is reported per call with file:line and why. Plus: the success gate
never reads our own "SquadCode contracts" check run as CI, and a deploy-only
workflow is not "the repo has CI".
"""
from __future__ import annotations

import asyncio
import io
import json
import tarfile

import pytest

from agent.ci import selftest
from v2.contracts import check_runs
from v2.contracts import contract_status as cs
from v2.contracts import route_targets as tg
from v2.contracts import route_truth as rt
from v2.orchestration import success_gate as sg

AI_CONTROLLER = '''
[ApiController]
[Route("ai/funnel")]
public class FunnelAiController : ControllerBase
{
    [HttpPost("generate")] public IActionResult Generate() => Ok();
    [HttpPost("compose-step")] public IActionResult Compose() => Ok();
}
'''

PROGRAM = '''
var builder = WebApplication.CreateBuilder(args);
builder.Services.Configure<AiOptions>(builder.Configuration.GetSection("AiOpts"));
builder.Services.AddHttpClient(Acme.Clients.AiClient.HttpClientName, (sp, c) =>
{
    var baseUrl = builder.Configuration["AiService:BaseUrl"]
        ?? throw new InvalidOperationException("missing");
    c.BaseAddress = new Uri(baseUrl);
});
builder.Services.AddHttpClient<IPayments, PaymentsService>(c =>
{
    c.BaseAddress = new Uri("https://api.payments-vendor.com/");
});
builder.Services.AddHttpClient("Meta", c => c.BaseAddress = new Uri("http://169.254.169.254/"));
builder.Services.AddHttpClient<IBare, BareService>();
'''

AI_CLIENT = '''
public sealed class AiClient : IAiClient
{
    public const string HttpClientName = "acme-ai";
    private readonly HttpClient _http;
    public AiClient(IHttpClientFactory f) { _http = f.CreateClient(HttpClientName); }
    public Task<GenRes> GenerateAsync(GenReq r, CancellationToken ct) =>
        Post<GenReq, GenRes>("ai/funnel/generate", r, ct);
    public Task<CRes> ComposeAsync(CReq r, CancellationToken ct) =>
        Post<CReq, CRes>("ai/funnel/COMPOSE", r, ct);
    private async Task<TRes> Post<TReq, TRes>(string path, TReq body, CancellationToken ct)
    {
        using var msg = new HttpRequestMessage(HttpMethod.Post, path);
        var res = await _http.SendAsync(msg, ct);
        return default!;
    }
}
'''

PAYMENTS = '''
public class PaymentsService : IPayments
{
    private readonly HttpClient _http;
    public PaymentsService(HttpClient http) { _http = http; }
    public Task Pay() => _http.PostAsync("v2/checkout/orders", null);
}
'''

META = '''
public class MetaService
{
    public MetaService(IHttpClientFactory f) { _c = f.CreateClient("Meta"); }
    public Task Id() => _c.GetAsync("latest/meta-data/instance-id");
}
'''

BARE = '''
public class BareService : IBare
{
    private readonly HttpClient _http;
    public BareService(HttpClient http) { _http = http; }
    public Task Ping() => _http.GetAsync("internal/ping");
}
'''

OPTS = '''
public class AiOptions { public string BaseUrl { get; set; } }
public class OptsConsumer
{
    private readonly IOptions<AiOptions> _opts;
    public OptsConsumer(IOptions<AiOptions> opts) { _opts = opts; }
    public Task Go(HttpClient h) => h.PostAsync($"{_opts.Value.BaseUrl}/ai/funnel/generate", null);
}
'''

APPSETTINGS = json.dumps({"AiService": {"BaseUrl": "https://ai.acme-co.com"},
                          "AiOpts": {"BaseUrl": "https://ai.acme-co.com"},
                          "Links": {"Site": "https://www.acme-co.com"}})
APPSETTINGS_DEV = json.dumps({"AiService": {"BaseUrl": "http://localhost:5003"}})


def _v1(compose="compose-step", extra=None):
    files = {"Api/Program.cs": PROGRAM, "Services/AiClient.cs": AI_CLIENT.replace("COMPOSE", compose),
             "Services/PaymentsService.cs": PAYMENTS, "Services/MetaService.cs": META,
             "Api/appsettings.json": APPSETTINGS, "Api/appsettings.Development.json": APPSETTINGS_DEV}
    files.update(extra or {})
    return rt.extract_facts(files)


def _repos(**kw):
    return {"o/acmev1": _v1(**kw),
            "o/acmeAI": rt.extract_facts({"Controllers/FunnelAiController.cs": AI_CONTROLLER})}


NAMES = {"o/acmev1": "Acme Backend V1", "o/acmeAI": "Acme AI Project"}


def test_config_prefers_production_over_development():
    cfg = tg.config_urls({"a/appsettings.json": APPSETTINGS, "a/appsettings.Development.json": APPSETTINGS_DEV})
    assert cfg["aiservice:baseurl"] == "https://ai.acme-co.com"
    assert tg.config_lookup(cfg, "AiService:BaseUrl") == "https://ai.acme-co.com"


def test_named_client_wrapper_helper_calls_are_extracted_with_their_base():
    f = _v1()
    ai = [c for c in f["calls"] if c["file"] == "Services/AiClient.cs"]
    assert {(c["method"], c["path"]) for c in ai} == {("POST", "/ai/funnel/generate"),
                                                      ("POST", "/ai/funnel/compose-step")}
    assert all(c["base"]["url"] == "https://ai.acme-co.com" for c in ai)
    assert "AiService:BaseUrl" in ai[0]["base"]["how"]
    assert "Services/AiClient.cs" not in f["unresolved"]


def test_v1_change_ties_ai_client_to_ai_repo_and_verifies():
    res = rt.judge(_repos(), {"o/acmev1"}, NAMES)
    assert res["verdict"] == rt.VERIFIED, res
    assert res["bound"] == {"o/acmeAI": 2}
    hosts = {e["host"] for e in res["external"]}
    assert "api.payments-vendor.com" in hosts and "169.254.169.254" in hosts


def test_ai_only_change_still_checks_the_v1_client_against_it():
    """The AI repo makes no calls; V1's client of it is what proves its routes."""
    res = rt.judge(_repos(), {"o/acmeAI"}, NAMES)
    assert res["verdict"] == rt.VERIFIED and res["checked"] == 2


def test_route_mismatch_through_base_binding_is_red():
    res = rt.judge(_repos(compose="compose"), {"o/acmeAI"}, NAMES)
    assert res["verdict"] == rt.VIOLATED
    assert res["violations"][0]["path"] == "/ai/funnel/compose"
    assert res["violations"][0]["producer"] == "o/acmeAI"


def test_ioptions_interpolated_base_binds():
    f = _v1(extra={"Services/OptsConsumer.cs": OPTS})
    c = next(c for c in f["calls"] if c["file"] == "Services/OptsConsumer.cs")
    assert c["path"] == "/ai/funnel/generate" and c["base"]["url"] == "https://ai.acme-co.com"
    assert "AiOpts:BaseUrl" in c["base"]["how"]


def test_untied_call_is_reported_with_file_line_and_reason():
    repos = _repos()
    repos["o/acmev1"] = _v1(extra={"Services/BareService.cs": BARE})
    res = rt.judge(repos, {"o/acmev1"}, NAMES)
    assert res["verdict"] == rt.UNKNOWN
    u = next(u for u in res["unknown"] if u.get("file") == "Services/BareService.cs")
    assert u["method"] == "GET" and u["path"] == "/internal/ping" and u["line"] >= 1
    assert "no BaseAddress" in u["why"] and "served by no sibling" in u["why"]
    assert "BareService.cs:" in res["summary"] and "GET /internal/ping" in res["summary"]
    assert len(res["summary"]) <= 140
    md = rt.detail_markdown(res)
    assert "BareService.cs" in md and "External APIs" in md and "acmeAI (2 call(s))" in md


def test_own_domain_host_that_matches_no_project_is_unknown_not_external():
    prog = PROGRAM + ('\nbuilder.Services.AddHttpClient("Site", c => '
                      'c.BaseAddress = new Uri("https://www.acme-co.com/"));\n')
    site = ('public class SiteSvc { public SiteSvc(IHttpClientFactory f){ _c = f.CreateClient("Site"); }\n'
            ' public Task X() => _c.GetAsync("nothing/here"); }')
    repos = _repos()
    repos["o/acmev1"] = _v1(extra={"Api/Program.cs": prog, "Services/SiteSvc.cs": site})
    res = rt.judge(repos, {"o/acmev1"}, NAMES)
    u = next(u for u in res["unknown"] if u.get("file") == "Services/SiteSvc.cs")
    assert "www.acme-co.com matches no project" in u["why"]


def test_angular_environment_base_binds_to_the_service():
    env = ("export const environment = { production: true, aiUrl: 'https://ai.acme-co.com', "
           "apiUrl: 'https://api.acme-co.com' };")
    svc = ("import { environment } from '../environments/environment';\n"
           "export class AiSvc { constructor(private http: HttpClient) {}\n"
           "  gen() { return this.http.post(`${environment.aiUrl}/ai/funnel/generate`, {}); } }\n")
    front = rt.extract_facts({"src/environments/environment.prod.ts": env, "src/app/ai.service.ts": svc})
    c = front["calls"][0]
    assert c["base"]["url"] == "https://ai.acme-co.com"
    repos = {"o/front": front, **_repos()}
    res = rt.judge(repos, {"o/front"}, {**NAMES, "o/front": "Acme Main App"})
    assert res["verdict"] == rt.VERIFIED and res["bound"] == {"o/acmeAI": 1}


def test_cs_file_base_typed_client_without_base():
    w = tg.cs_world({"P.cs": PROGRAM})
    b = tg.cs_file_base("B.cs", BARE, w)
    assert b and b.get("none") and "IBare/BareService" in b["how"]


def test_join_base_follows_httpclient_rules():
    assert tg.join_base("https://h/api/", "x/y", False) == "/api/x/y"
    assert tg.join_base("https://h/api", "x/y", False) == "/x/y"
    assert tg.join_base("https://h/api/", "/x", True) == "/x"


def test_streamed_tarball_and_cap():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, text in (("r/a/X.cs", AI_CONTROLLER), ("r/a/appsettings.json", APPSETTINGS),
                           ("r/a/logo.png", "x")):
            data = text.encode()
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    raw = buf.getvalue()
    chunks = iter([raw[i:i + 100] for i in range(0, len(raw), 100)])
    files = rt.files_from_tarball(io.BufferedReader(rt._IterStream(chunks, 10_000_000)))
    assert set(files) == {"a/X.cs", "a/appsettings.json"}
    try:
        rt.files_from_tarball(io.BufferedReader(rt._IterStream(iter([raw]), 10)))
        raise AssertionError("cap not enforced")
    except rt._TooBig:
        pass


def test_cache_key_is_versioned():
    assert rt._FACTS_VERSION in rt._cache_path("o/r", "a" * 40)


def test_success_gate_never_reads_our_check_run_as_ci():
    runs = [{"name": "SquadCode contracts", "status": "completed", "conclusion": "neutral"}]
    sts = [{"context": "squadcode/contract-compliance", "state": "pending"}]
    assert sg.classify_ci(runs, sts)["state"] == "none"
    runs.append({"name": "build", "status": "completed", "conclusion": "success"})
    assert sg.classify_ci(runs, sts)["state"] == "green"


def test_deploy_only_workflow_is_not_pr_ci(tmp_path):
    assert not selftest.workflow_checks_prs("on:\n  push:\n    branches: [main]\njobs: {}\n")
    assert not selftest.workflow_checks_prs("on:\n  workflow_dispatch:\njobs: {}\n")
    assert selftest.workflow_checks_prs("on:\n  pull_request:\n    branches: [main]\n")
    assert selftest.workflow_checks_prs("on: [push]\n")
    assert selftest.workflow_checks_prs("on:\n  push:\n    paths: ['src/**']\n")
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "deploy.yml").write_text("on:\n  push:\n    branches: [main]\n")
    assert selftest.has_ci(str(tmp_path)) is False
    (wf / "ci.yml").write_text("on: pull_request\n")
    assert selftest.has_ci(str(tmp_path)) is True


@pytest.mark.route_truth
def test_check_run_carries_the_full_report(monkeypatch):
    runs, posted = [], []

    async def fake_eval(**kw):
        return rt.judge({"o/acmev1": _v1(extra={"Services/BareService.cs": BARE}),
                         "o/acmeAI": rt.extract_facts({"C.cs": AI_CONTROLLER})}, {"o/acmev1"}, NAMES)

    async def fake_post(**kw):
        posted.append(kw)
        return True

    async def fake_run(**kw):
        runs.append(kw)
        return True
    monkeypatch.setattr(rt, "evaluate_for_targets", fake_eval)
    monkeypatch.setattr(cs, "post_commit_status", fake_post)
    monkeypatch.setattr(check_runs, "post_unknown", fake_run)
    asyncio.run(cs.publish_spec_contract_statuses(
        pr_targets=[{"project_id": "p1", "sha": "a" * 40, "repo_full": "o/acmev1", "github_token": "t"}],
        enforce_result={"resolved": True, "residual": []}, audit_catches=[],
        resolve_repo_token=None, spec_id="spec_x"))
    assert posted[0]["state"] == "pending" and len(posted[0]["description"]) <= 140
    assert "BareService.cs" in runs[0]["summary"] and "no BaseAddress" in runs[0]["summary"]


@pytest.mark.route_truth
def test_recheck_posts_a_success_run_when_now_verified(monkeypatch):
    runs = []

    async def fake_eval(**kw):
        return rt.judge(_repos(), {"o/acmev1"}, NAMES)

    async def fake_post(**kw):
        return True

    async def fake_verdict(**kw):
        runs.append(kw)
        return True
    monkeypatch.setattr(rt, "evaluate_for_targets", fake_eval)
    monkeypatch.setattr(cs, "post_commit_status", fake_post)
    monkeypatch.setattr(check_runs, "post_verdict", fake_verdict)
    res = asyncio.run(cs.publish_spec_contract_statuses(
        pr_targets=[{"project_id": "p1", "sha": "a" * 40, "repo_full": "o/acmev1", "github_token": "t"}],
        enforce_result={"resolved": True, "residual": []}, audit_catches=[],
        resolve_repo_token=None, spec_id="spec_x", all_check_runs=True))
    assert res["ok"] is True and runs and runs[0]["conclusion"] == "success"


def test_rerequested_webhook_routes_to_recheck(monkeypatch):
    from webhooks import github as gh
    seen = []

    async def fake_recheck(repo, sha):
        seen.append((repo, sha))

    import v2.contracts.recheck as rc
    monkeypatch.setattr(rc, "recheck_head", fake_recheck)

    async def go():
        await gh.handle_check_run({"action": "rerequested", "repository": {"full_name": "o/r"},
                                   "check_run": {"name": "SquadCode contracts", "head_sha": "b" * 40,
                                                 "status": "completed", "conclusion": "neutral"}})
        await asyncio.sleep(0)
    asyncio.run(go())
    assert seen == [("o/r", "b" * 40)]


def test_python_producer_routes_are_read_and_static_field_bases_resolve():
    consts = ('public static class Constants {\n'
              '    public static string PyBaseUrl = "https://v2.acme-co.com";\n'
              '    public static string Vendor = "https://api.vendor-x.io/v1";\n}\n')
    svc = ('public class AutoSvc { private readonly string _baseUrl;\n'
           ' public AutoSvc() { _baseUrl = Helpers.Constants.PyBaseUrl; }\n'
           ' public Task Run(HttpClient h) => h.PostAsync($"{_baseUrl}/api/automations/execute", null);\n'
           ' public Task V(HttpClient h) => h.GetAsync($"{Helpers.Constants.Vendor}/things");\n}\n')
    py = ('from fastapi import APIRouter\nrouter = APIRouter(prefix="/api/automations")\n'
          '@router.post("/execute")\ndef execute():\n    return {}\n')
    v1 = rt.extract_facts({"K.cs": consts, "S.cs": svc})
    v2 = rt.extract_facts({"app/routers/automations.py": py, "docs/old.ts": "fetch('/x')"})
    assert any(r["path"].endswith("/api/automations/execute") for r in v2["routes"])
    res = rt.judge({"o/acmev1": v1, "o/v2": v2}, {"o/acmev1"}, {"o/acmev1": "Acme V1", "o/v2": "Acme Python Backend V2"})
    assert res["verdict"] == rt.VERIFIED, res
    assert res["bound"] == {"o/v2": 1} and {e["host"] for e in res["external"]} == {"api.vendor-x.io"}


def test_archived_specs_are_not_consumers():
    f = rt.extract_facts({"specs/feature/archive/x.component.ts": "a(){ return this.http.get('/nothing'); }"})
    assert f["calls"] == []


def test_untouched_file_mismatch_is_preexisting_not_red():
    """A PR that changed only the AI client must not go RED on an old, untouched file."""
    repos = _repos()
    repos["o/acmev1"]["calls"].append({"method": "POST", "path": "/ai/funnel/gone", "file": "Services/Old.cs",
                                       "line": 3, "base": {"url": "https://ai.acme-co.com", "how": "x"}})
    changed = {"o/acmev1": {"Services/AiClient.cs"}}
    res = rt.judge(repos, {"o/acmev1"}, NAMES, changed, {})
    assert res["verdict"] == rt.VERIFIED, res
    assert res["preexisting"] and res["preexisting"][0]["kind"] == "mismatch"
    assert "Already in the code before this PR" in rt.detail_markdown(res)
    assert rt.judge(repos, {"o/acmev1"}, NAMES)["verdict"] == rt.VIOLATED      # no PR context: legacy


def test_producer_pr_that_breaks_a_served_route_is_red_else_preexisting():
    repos = _repos(compose="compose")                     # V1 calls /ai/funnel/compose
    before_ok = [{"method": "POST", "path": "/ai/funnel/compose", "file": "x"}]
    res = rt.judge(repos, {"o/acmeAI"}, NAMES, {"o/acmeAI": {"Controllers/FunnelAiController.cs"}},
                   {"o/acmeAI": before_ok})
    assert res["verdict"] == rt.VIOLATED and "served before this PR" in res["violations"][0]["why"]
    res = rt.judge(repos, {"o/acmeAI"}, NAMES, {"o/acmeAI": {"Controllers/FunnelAiController.cs"}},
                   {"o/acmeAI": rt.extract_facts({"C.cs": AI_CONTROLLER})["routes"]})
    assert res["verdict"] == rt.VERIFIED and res["preexisting"]


def test_missing_configured_branch_falls_back_to_repo_default(monkeypatch, tmp_path):
    monkeypatch.setenv("SQ_ROUTE_TRUTH_CACHE", str(tmp_path))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = AI_CONTROLLER.encode()
        ti = tarfile.TarInfo("r/C.cs")
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
    raw = buf.getvalue()
    sha = "c" * 40
    asked = []

    class R:
        def __init__(self, code, text="", js=None):
            self.status_code, self.text, self._js = code, text, js

        def json(self):
            return self._js

        def iter_bytes(self):
            yield raw

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class C:
        def get(self, url, headers=None, params=None):
            asked.append(url)
            if url.endswith("/commits/main"):
                return R(404)
            if url.endswith("/commits/newversion"):
                return R(200, sha)
            if url.endswith("/repos/o/v1"):
                return R(200, js={"default_branch": "newversion"})
            return R(404)

        def stream(self, method, url, headers=None):
            return R(200)
    f = rt.fetch_repo_facts("o/v1", "main", "tok", http=C())
    assert f and f["sha"] == sha and f["routes"]
    assert any(u.endswith("/commits/newversion") for u in asked)
