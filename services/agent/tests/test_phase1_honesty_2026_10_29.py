"""Phase 1 "honest results" (2026-10-29, Acme Funnels forensics, ini_e96eef638f).

B  contract-compliance verifies REAL routes on both sides (v2/contracts/route_truth.py);
   it can't-tell -> neutral "not verified", never success; our own status is never "CI".
C  self build+test for a repo without CI (agent/ci/selftest.py) feeds the success gate.
F  a paused/cancelled project step stops within seconds (halt_watch + initiatives/halt).
"""
from __future__ import annotations

import asyncio
import os
import time

import pytest

from agent.ci import selftest
from initiatives import halt, progress
from v2.contracts import contract_status as cs
from v2.contracts import route_truth as rt
from v2.orchestration import halt_watch
from v2.orchestration import success_gate as sg

# ── fixtures: replicas of the real funnels code (front#12 / back#24 / V1) ──────

FRONT_SERVICE = '''
import { Injectable } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { environment } from '../../environments/environment';
@Injectable({ providedIn: 'root' })
export class FunnelsService {
  constructor(private readonly http: HttpClient) {}
  private get baseUrl(): string { return (environment.funnelsApiUrl ?? '').trim(); }
  list() { return this.http.get<Funnel[]>(`${this.baseUrl}/funnels`); }
  create(name: string) { return this.http.post<Funnel>(`${this.baseUrl}/funnels`, { name }); }
  steps(funnelId: number) {
    return this.http.get<FunnelStep[]>(
      `${this.baseUrl}/funnels/${encodeURIComponent(String(funnelId))}/steps`);
  }
  compose(funnelId: number, stepId: number, body: unknown) {
    return this.http.post<ComposeStepResponse>(
      `${this.baseUrl}/funnels/${encodeURIComponent(String(funnelId))}/steps/${encodeURIComponent(String(stepId))}/COMPOSE`,
      body);
  }
}
'''

BACK_PROGRAM = '''
var app = builder.Build();
app.MapGet("/funnels", () => Results.Ok());
app.MapPost("/funnels", () => Results.Ok());
app.MapGet("/funnels/{id}/steps", (int id) => Results.Ok());
app.MapFunnelsStepsComposeEndpoint();
app.Run();
'''

BACK_COMPOSE = '''
public static class FunnelsStepsComposeEndpoint
{
    public static IEndpointRouteBuilder MapFunnelsStepsComposeEndpoint(this IEndpointRouteBuilder app)
    {
        app.MapPost("/funnels/{id}/steps/{stepId}/compose", Handle);
        return app;
    }
}
'''

BACK_V1_CLIENT = '''
public sealed class BackendV1Client
{
    public Task<V1Result> ListFunnelsAsync(CancellationToken ct = default) =>
        SendFunnelAsync(HttpMethod.Get, "v1/funnels", null, ct);
    public Task<V1Result> GetFunnelAsync(string funnelId, CancellationToken ct = default) =>
        SendFunnelAsync(HttpMethod.Get, $"v1/funnels/{Id(funnelId)}", null, ct);
    public Task<V1Result> SavePageAsync(string funnelId, JsonElement page, CancellationToken ct = default)
        => SendFunnelAsync(HttpMethod.Post, $"v1/funnels/{Id(funnelId)}/SAVE", page, ct);
}
'''

V1_CONTROLLER = '''
[ApiController]
[Route("v1/funnels")]
public class FunnelsController : ControllerBase
{
    [HttpGet] public IActionResult List() => Ok();
    [HttpGet("{funnelId}")] public IActionResult Get(int funnelId) => Ok();
    [HttpPost("{funnelId}/steps/{stepId}/save-generated-page")]
    public IActionResult SaveGenerated(int funnelId, int stepId) => Ok();
}
'''


def _repos(compose_seg="compose-step", save_seg="save-page"):
    front = {"src/app/funnels/funnels.service.ts": FRONT_SERVICE.replace("COMPOSE", compose_seg)}
    back = {"src/Api/Program.cs": BACK_PROGRAM,
            "src/Api/Funnels/FunnelsStepsComposeEndpoint.cs": BACK_COMPOSE,
            "src/Api/Integration/V1/BackendV1Client.cs": BACK_V1_CLIENT.replace("SAVE", save_seg)}
    v1 = {"ACA.API/Controllers/FunnelsController.cs": V1_CONTROLLER}
    return {"o/front": rt.extract_facts(front), "o/back": rt.extract_facts(back),
            "o/v1": rt.extract_facts(v1)}


# ── B: route truth ─────────────────────────────────────────────────────────────

def test_b_extractors_see_both_sides():
    r = _repos()
    assert ("POST", "/funnels/{p}/steps/{p}/compose-step") in {
        (c["method"], c["path"]) for c in r["o/front"]["calls"]}
    assert ("POST", "/funnels/{id}/steps/{stepId}/compose") in {
        (x["method"], x["path"]) for x in r["o/back"]["routes"]}
    assert ("POST", "/v1/funnels/{p}/save-page") in {
        (c["method"], c["path"]) for c in r["o/back"]["calls"]}
    assert any(x["path"].startswith("/v1/funnels/") and "save-generated-page" in x["path"]
               for x in r["o/v1"]["routes"])


def test_b_compose_step_vs_compose_fails():
    """The funnelsfront#12 / funnelsback#24 pair: front /compose-step vs back /compose."""
    res = rt.judge(_repos(save_seg="steps/{Id(x)}/save-generated-page"), {"o/front", "o/back"})
    assert res["verdict"] == rt.VIOLATED
    bad = {(v["consumer"], v["path"]) for v in res["violations"]}
    assert ("o/front", "/funnels/{p}/steps/{p}/compose-step") in bad
    assert "compose-step" in res["summary"] and "route not served" in res["summary"]


def test_b_back_to_v1_save_page_fails():
    res = rt.judge(_repos(compose_seg="compose"), {"o/back"})
    assert res["verdict"] == rt.VIOLATED
    assert [v["path"] for v in res["violations"]] == ["/v1/funnels/{p}/save-page"]
    assert res["violations"][0]["producer"] == "o/v1"


def test_b_matching_pair_is_verified():
    res = rt.judge(_repos(compose_seg="compose", save_seg="steps/{Id(s)}/save-generated-page"),
                   {"o/front", "o/back"})
    assert res["verdict"] == rt.VERIFIED, res
    assert res["checked"] >= 6 and "verified" in res["summary"].lower()


def test_b_verb_mismatch_fails():
    r = _repos(compose_seg="compose", save_seg="steps/{Id(s)}/save-generated-page")
    r["o/front"]["calls"].append({"method": "DELETE", "path": "/funnels", "file":
                                  "src/app/funnels/funnels.service.ts", "line": 99})
    res = rt.judge(r, {"o/front"})
    assert res["verdict"] == rt.VIOLATED and "served only as" in res["violations"][0]["why"]


def test_b_dynamic_url_keeps_it_unknown():
    r = _repos(compose_seg="compose", save_seg="steps/{Id(s)}/save-generated-page")
    r["o/front"]["unresolved"] = {"src/app/funnels/funnels.service.ts": 1}
    res = rt.judge(r, {"o/front"})
    assert res["verdict"] == rt.UNKNOWN
    assert any("dynamic" in u["why"] for u in res["unknown"])


def test_b_combine():
    assert rt.combine("holds", {"verdict": rt.VIOLATED}) == "violated"
    assert rt.combine("holds", {"verdict": rt.UNKNOWN}) == "unverified"
    assert rt.combine("holds", {"verdict": rt.VERIFIED}) == "holds"
    assert rt.combine("unverified", {"verdict": rt.VERIFIED}) == "unverified"
    assert rt.combine("violated", {"verdict": rt.VERIFIED}) == "violated"


def _publish(monkeypatch, rt_res):
    posted, runs = [], []

    async def fake_eval(**kw):
        return rt_res

    async def fake_post(**kw):
        posted.append(kw)
        return True

    async def fake_run(**kw):
        runs.append(kw)
        return True
    monkeypatch.setattr(rt, "evaluate_for_targets", fake_eval)
    monkeypatch.setattr(cs, "post_commit_status", fake_post)
    from v2.contracts import check_runs
    monkeypatch.setattr(check_runs, "post_unknown", fake_run)
    res = asyncio.run(cs.publish_spec_contract_statuses(
        pr_targets=[{"project_id": "p1", "sha": "a" * 40, "repo_full": "o/front",
                     "github_token": "t"}],
        enforce_result={"resolved": True, "residual": []}, audit_catches=[],
        resolve_repo_token=None, spec_id="spec_x"))
    return res, posted, runs


@pytest.mark.route_truth
def test_b_status_red_on_route_mismatch_even_when_treaty_saw_nothing(monkeypatch):
    res, posted, _ = _publish(monkeypatch, rt._out(rt.VIOLATED, 7, [
        {"consumer": "o/front", "producer": "o/back", "file": "f.ts", "line": 1,
         "method": "POST", "path": "/funnels/{p}/steps/{p}/compose-step",
         "why": "route not served"}], []))
    assert res["ok"] is False and posted[0]["ok"] is False and posted[0]["state"] == ""
    assert "compose-step" in posted[0]["description"]


@pytest.mark.route_truth
def test_b_status_unknown_is_neutral_never_success(monkeypatch):
    res, posted, runs = _publish(monkeypatch, rt._out(rt.UNKNOWN, 0, [], [
        {"why": "no cross-service HTTP calls found to check"}]))
    assert posted[0]["state"] == "pending"
    assert posted[0]["description"].startswith("Not verified")
    assert runs, "a neutral check run is posted too"
    assert "holds" not in posted[0]["description"]


@pytest.mark.route_truth
def test_b_status_green_needs_verified_routes(monkeypatch):
    res, posted, _ = _publish(monkeypatch, rt._out(rt.VERIFIED, 6, [], []))
    assert res["ok"] is True and posted[0]["ok"] is True and posted[0]["state"] == ""


def test_b_progress_card_never_reads_our_status_as_ci():
    own_ok = {"state": "success", "statuses": [{"context": "squadcode/contract-compliance",
                                                "state": "success"}]}
    assert progress.ci_state([], own_ok) == "none"
    own_pending = {"state": "pending", "statuses": [{"context": "squadcode/contract-compliance",
                                                     "state": "pending"}]}
    assert progress.ci_state([{"name": "SquadCode contracts", "status": "completed",
                               "conclusion": "neutral"}], own_pending) == "none"
    real = {"state": "failure", "statuses": [
        {"context": "squadcode/contract-compliance", "state": "failure"},
        {"context": "ci/build", "state": "success"}]}
    assert progress.ci_state([], real) == "passed"
    assert progress.ci_state([{"name": "build", "status": "completed",
                               "conclusion": "failure"}], own_ok) == "failed"


# ── C: self build+test ─────────────────────────────────────────────────────────

def _write(root, rel, text=""):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


def test_c_detects_ci_and_test_commands(tmp_path):
    d = str(tmp_path)
    _write(d, "FunnelsBack.sln", "Project")
    _write(d, "src/Api/Api.csproj", "<Project Sdk='Microsoft.NET.Sdk.Web'/>")
    _write(d, "tests/Api.Tests/Api.Tests.csproj", "<PackageReference Include='Microsoft.NET.Test.Sdk'/>")
    assert not selftest.has_ci(d)
    assert selftest.test_commands(d) == ["dotnet test FunnelsBack.sln -v q --nologo"]
    _write(d, ".github/workflows/ci.yml", "on: [push]")
    assert selftest.has_ci(d)


def test_c_node_commands(tmp_path):
    d = str(tmp_path)
    _write(d, "package.json", '{"scripts": {"test": "echo \\"Error: no test specified\\" && exit 1"}}')
    assert selftest.test_commands(d) == []
    _write(d, "package.json", '{"scripts": {"test": "ng test"}}')
    assert selftest.test_commands(d) == ["CI=true npm test -- --watch=false"]


def test_c_classify():
    assert selftest.classify(True, "") == "green"
    assert selftest.classify(False, "Foo.cs(39,45): error CS0535: 'FakeAiProjectClient' does not "
                                    "implement interface member") == "red"
    assert selftest.classify(False, "No binary for ChromeHeadless browser on your platform") \
        == "unavailable"
    assert selftest.classify(False, "Failed: 3, Passed: 20") == "red"
    assert selftest.aggregate(["green", "unavailable"]) == "unavailable"
    assert selftest.aggregate([]) == "none"


class _Res:
    def __init__(self, passed, out=""):
        self.passed, self.error_output = passed, out


def test_c_run_fails_on_test_project_that_does_not_compile(tmp_path):
    d = str(tmp_path)
    _write(d, "FunnelsBack.sln", "x")
    _write(d, "tests/T/T.Tests.csproj", "x")
    seen = []

    def runner(cwd, cmd, timeout):
        seen.append(cmd)
        return _Res(False, "error CS0535: 'FakeAiProjectClient' does not implement interface member "
                           "'IAiProjectClient.ComposeStepAsync'\nBuild FAILED.")
    out = asyncio.run(selftest.run(d, runner=runner))
    assert out["tests"] == "red" and seen == ["dotnet test FunnelsBack.sln -v q --nologo"]
    assert "CS0535" in out["error"]


def test_c_repo_with_ci_leaves_tests_to_ci(tmp_path):
    d = str(tmp_path)
    _write(d, ".github/workflows/ci.yml", "on: pull_request")
    out = asyncio.run(selftest.run(d, runner=lambda *a: pytest.fail("must not run")))
    assert out["tests"] == "ci"


class _PF:
    def __init__(self, tests):
        self.tests = tests


def test_c_sandbox_verdicts_feed_the_success_gate():
    assert selftest.sandbox_verdict(_PF("red"), "green") == "red_tests"
    assert selftest.sandbox_verdict(_PF("unavailable"), "green") == "tests_unavailable"
    assert selftest.sandbox_verdict(_PF("ci"), "green") == "green_build"
    assert selftest.sandbox_verdict(_PF("none"), "green") == "green"
    assert selftest.sandbox_verdict(_PF("green"), "red") == "red"
    pr = [{"url": "https://github.com/o/r/pull/1", "project_id": "p"}]
    none_ci = {pr[0]["url"]: {"state": "none"}}
    old = time.time() - 4000
    v = sg.evaluate(prs=pr, builds={"p": {"verdict": "red_tests"}}, ci=none_ci, blockers=[],
                    started_at=old)
    assert v["status"] == sg.CI_RED and v["failing"][0]["checks"] == ["sandbox tests"]
    v = sg.evaluate(prs=pr, builds={"p": {"verdict": "tests_unavailable"}}, ci=none_ci,
                    blockers=[], started_at=old)
    assert v["status"] == sg.VERIFIED   # sq-why-draft built green, tests could not run
    v = sg.evaluate(prs=pr, builds={"p": {"verdict": "green"}}, ci=none_ci, blockers=[],
                    started_at=old)
    assert v["status"] == sg.VERIFIED
    v = sg.evaluate(prs=pr, builds={"p": {"verdict": "green_build"}},
                    ci={pr[0]["url"]: {"state": "pending"}}, blockers=[], started_at=time.time())
    assert v["status"] == sg.AWAITING_CI


def test_c_preflight_runs_tests_only_at_finalize(monkeypatch, tmp_path):
    from agent.ci import preflight as pf
    monkeypatch.setattr(pf, "detect_test_command", lambda cwd, p: {"build_cmd": "dotnet build x.sln"})

    async def fake_verify(**kw):
        return True, "", [], 0, ""
    monkeypatch.setattr(pf, "_verify_with_ratchet", fake_verify)
    calls = []

    async def fake_run(cwd, **kw):
        calls.append(cwd)
        return {"tests": "red", "command": "dotnet test x.sln", "why": "", "details": {"x": "error CS0535"},
                "summary": "Repo tests (dotnet test x.sln): FAILED — 1 new failure(s)"}

    async def nothing(cwd, **kw):
        return {}
    from agent.ci import pkg_import, repo_tests
    from v2 import requirements_coverage
    monkeypatch.setattr(repo_tests, "run", fake_run)          # 2026-12-22: the strict «ready» gate (repo_tests)
    monkeypatch.setattr(pf, "_static_checks", nothing)
    monkeypatch.setattr(requirements_coverage, "run", nothing)
    monkeypatch.setattr(pkg_import, "run", nothing)
    r = asyncio.run(pf.run_preflight(cwd=str(tmp_path), project={}, project_id="p",
                                     original_task="t", spec_id="spec_1"))
    assert r.green and r.tests == "red" and calls == [str(tmp_path)] and "error CS0535" in r.test_error
    r = asyncio.run(pf.run_preflight(cwd=str(tmp_path), project={}, project_id="p",
                                     original_task="t", spec_id="spec_1", todo_idx=2))
    assert r.tests == "not_run" and len(calls) == 1


def test_c_record_build_stores_tests():
    got = {}
    sg.record_build("spec_1", "p", "green", update_spec=lambda sid, analysis: got.update(analysis),
                    pf=_PF("red"))
    rec = got["sg_build:p"]
    assert rec["verdict"] == "red_tests" and rec["tests"] == "red"


# ── F: pause stops immediately ─────────────────────────────────────────────────

def test_f_epic_halted_reads_project_status():
    halt.clear()
    assert halt.epic_halted(7, status_of=lambda e: "paused") == "paused"
    halt.clear()
    assert halt.epic_halted(7, status_of=lambda e: "executing") == ""
    halt.clear()

    def boom(e):
        raise RuntimeError("db down")
    assert halt.epic_halted(7, status_of=boom) == ""


def test_f_epic_messages_suppressed_after_pause(monkeypatch):
    from v2.epics import driver
    monkeypatch.setattr(halt, "epic_halted", lambda epic_id, **kw: "paused")
    import db
    monkeypatch.setattr(db, "get_cursor", lambda *a, **k: pytest.fail("must not write"))
    driver.record_epic_msg(27, "epic:27:78", "still working")


def test_f_no_pr_opens_for_a_paused_project(monkeypatch):
    from initiatives import gate_guard
    monkeypatch.setattr(halt, "epic_halted", lambda epic_id, **kw: "paused")
    held = gate_guard.pr_hold({"phone": "epic:27:78"})
    assert gate_guard.is_held(held) and "paused" in held
    opened = []

    async def open_fn(**kw):
        opened.append(kw)
        return "https://github.com/o/r/pull/9", ""
    url, err = asyncio.run(gate_guard.open_pr_gated(open_fn, session={"phone": "epic:27:78"}))
    assert url == "" and gate_guard.is_held(err) and not opened


def test_f_halted_sessions_rule():
    rows = [{"id": "s1", "state": "cancelled", "phone": "x"},
            {"id": "s2", "state": "spec_executing_parallel", "phone": "epic:27:78"},
            {"id": "s3", "state": "spec_executing_parallel", "phone": "epic:28:80"}]
    got = halt_watch.halted_sessions(rows, epic_halted=lambda p: "paused" if p == "epic:27:78" else "")
    assert got == {"s1": "session cancelled", "s2": "project paused"}


@pytest.mark.halt_watch
def test_f_watcher_cancels_running_step_within_seconds(monkeypatch):
    monkeypatch.setenv("SQ_HALT_WATCH", "on")
    monkeypatch.setenv("SQ_HALT_POLL_S", "0.5")
    state = {"paused": False}
    monkeypatch.setattr(halt_watch, "_rows", lambda sids: [
        {"id": s, "state": "spec_executing_parallel", "phone": "epic:27:78"} for s in sids])
    monkeypatch.setattr(halt, "epic_halted_by_phone",
                        lambda p: "paused" if state["paused"] else "")
    sent = []

    async def step():
        while True:
            sent.append(time.time())
            await asyncio.sleep(0.1)

    async def main():
        t = asyncio.get_running_loop().create_task(step())
        halt_watch.register("sess-78", t)
        await asyncio.sleep(1.2)
        assert not t.done()
        state["paused"] = True
        paused_at = time.time()
        for _ in range(40):
            if t.done():
                break
            await asyncio.sleep(0.1)
        assert t.cancelled()
        assert time.time() - paused_at < 2.0
        assert not [x for x in sent if x > paused_at + 1.5]
        for w in list(halt_watch._watchers.values()):
            w.cancel()
    asyncio.run(main())
    halt_watch._watchers.clear()
