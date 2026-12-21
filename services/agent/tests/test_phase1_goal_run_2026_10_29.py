"""Phase 1 D + E (2026-10-29): the end-of-goal real run (initiatives/goal_run.py) and
the goal-done verdict on evidence (initiatives/gates.judge_done / confirm_done)."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os

import pytest

from initiatives import gates, goal_run, store
from v2.goal_run import stack


def _w(root, rel, text=""):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


def _pair(root, *, cors=False, detail="details"):
    _w(root, "back/Api.csproj", '<Project Sdk="Microsoft.NET.Sdk.Web"></Project>')
    _w(root, "back/appsettings.json", json.dumps({
        "AppSettings": {"Secret": "x"}, "Catalog": {"BaseUrl": "https://v1.example.com/"},
        "Jwt": {"Issuer": "acad"}}))
    _w(root, "back/Program.cs", '''
var app = builder.Build();
app.MapGet("/tasks", (HttpContext c) => c.User.FindFirst("academyId")).RequireAuthorization();
app.MapGet("/tasks/{id}", (int id) => id);
public sealed class CatalogClient(HttpClient http) {
  public Task Items() => http.SendAsync(new HttpRequestMessage(HttpMethod.Get, "v1/catalog/missing"));
}
''')
    _w(root, "v1/Controllers/CatalogController.cs", '''
[ApiController]
[Route("v1/catalog")]
public class CatalogController : ControllerBase
{
    [HttpGet("items")]
    public IActionResult Items() => Ok();
}
''')
    _w(root, "front/package.json", json.dumps({"dependencies": {"react": "18"}, "devDependencies":
                                                {"vite": "5"}, "scripts": {"build": "vite build"}}))
    _w(root, "front/.env", "VITE_API_URL=http://localhost:5000\n")
    _w(root, "front/src/api.js", "const API = import.meta.env.VITE_API_URL;\n"
       "const TOKEN_KEY = 'access_token';\n"
       "const h = () => ({ Authorization: 'Bearer ' + sessionStorage.getItem(TOKEN_KEY) });\n"
       "export const list = () => fetch(`${API}/tasks`, { headers: h() });\n"
       "export const one = (id) => fetch(`${API}/tasks/${id}/DETAIL`, { headers: h() });\n"
       .replace("DETAIL", detail))
    _w(root, "front/src/main.jsx", '<Routes><Route path="/" element={<L/>} />'
       '<Route path="/tasks/:id" element={<D/>} /><Route path="/login" element={<X/>} /></Routes>')
    return {"o/back": "back", "o/front": "front", "o/v1": "v1"}


def test_d_plan_picks_pair_mocks_externals_and_logs_in(tmp_path):
    repos = _pair(str(tmp_path))
    plan = goal_run.plan_stack(str(tmp_path), repos, host="builder", base_port=47100, secret="s3cr3t")
    assert (plan["front"], plan["back"]) == ("o/front", "o/back")
    assert plan["mocked_from"] == ["o/v1"]          # route-faithful: V1's own routes only
    assert plan["stack"]["mock"]["routes"] == [{"method": "GET", "path": "/v1/catalog/items"}]
    env = plan["stack"]["back"]["env"]
    assert env["Catalog__BaseUrl"] == "http://127.0.0.1:47100/" and env["AppSettings__Secret"] == "s3cr3t"
    assert plan["stack"]["front"]["env"]["VITE_API_URL"] == "http://builder:47101"
    assert plan["flow"]["storage"]["key"] == "access_token"
    tok = plan["flow"]["storage"]["value"]
    claims = json.loads(__import__("base64").urlsafe_b64decode(tok.split(".")[1] + "=="))
    assert claims["academyId"] == "1" and claims["iss"] == "acad"
    assert plan["flow"]["pages"] == ["/", "/tasks/1"]           # login page skipped
    assert {(p["method"], p["url"]) for p in plan["flow"]["probes"]} == {
        ("GET", "http://builder:47101/tasks"), ("GET", "http://builder:47101/tasks/1/details")}


def test_d_not_runnable_is_explicit(tmp_path):
    _w(str(tmp_path), "lib/x.py", "print(1)")
    with pytest.raises(goal_run.NotRunnable):
        goal_run.plan_stack(str(tmp_path), {"o/lib": "lib"}, host="builder")


def _flow(cors_ok=True, detail_status=404):
    calls = [{"method": "GET", "url": "http://builder:47101/tasks", "status": 200 if cors_ok else None,
              "type": "fetch", "failure": None if cors_ok else "net::ERR_FAILED"}]
    return {"pages": [{"path": "/", "error": None, "title": "T", "text": "x",
                       "console_errors": [] if cors_ok else ["blocked by CORS policy"],
                       "api_calls": calls, "screenshot_b64": ""}],
            "probes": [{"method": "GET", "path": "/tasks", "status": 200} if cors_ok else
                       {"method": "GET", "path": "/tasks", "error": "TypeError: Failed to fetch"},
                       {"method": "GET", "path": "/tasks/{p}/details", "status": detail_status}]}


def test_d_evaluate_catches_cors_missing_route_external_404_empty_prod_url():
    plan = {"prod_api": {".env.production": {"VITE_API_URL": ""}}}
    ev = goal_run.evaluate(plan, {"ok": True}, _flow(cors_ok=False),
                           [{"method": "GET", "path": "/v1/catalog/missing", "status": 404}])
    bad = {c["id"] for c in ev["checks"] if c["ok"] is False}
    assert bad == {"prod_api_url", "cors", "ui_calls", "endpoints", "external"}
    assert goal_run.verdict_of(ev, []) == goal_run.FAILED


def test_d_stack_that_cannot_run_is_not_run_never_verified():
    ev = goal_run.evaluate({}, {"ok": False, "phase": "back_start", "error": "needs a database"}, None, [])
    assert goal_run.verdict_of(ev, []) == goal_run.NOT_RUN
    txt = goal_run.card_lines({"verdict": goal_run.NOT_RUN, "reason": "back_start: needs a database"}, "ar")
    assert "لم نجرّبه فعلياً" in txt
    assert "لم نجرّبه فعلياً" in goal_run.card_lines(None, "ar")


def test_d_criteria_verdicts_are_computed_from_evidence_not_the_llm():
    plan = {"prod_api": {"src/environments/environment.ts": {"apiUrl": "https://api.x"}}}
    ev = goal_run.evaluate(plan, {"ok": True}, _flow(cors_ok=True, detail_status=200), [])

    def call(system, prompt):
        items = json.loads(prompt)["items"]
        i_list = next(x["id"] for x in items if x["item"].startswith("probe:GET /tasks "))
        i_det = next(x["id"] for x in items if "details" in x["item"])
        return json.dumps({"map": [{"criterion": "C1", "evidence": [i_list]},
                                   {"criterion": "C2", "evidence": [i_det], "interaction": True},
                                   {"criterion": "C3", "evidence": []}]})
    rows = goal_run.map_criteria(["see the list", "edit a task", "magic"], ev, call=call)
    assert [r["verdict"] for r in rows] == [goal_run.PASSED, goal_run.NOT_VERIFIED, goal_run.NOT_VERIFIED]
    assert goal_run.verdict_of(ev, rows) == goal_run.NOT_VERIFIED
    ev2 = goal_run.evaluate(plan, {"ok": True}, _flow(cors_ok=True, detail_status=404), [])
    rows2 = goal_run.map_criteria(["see the list", "edit a task", "magic"], ev2, call=call)
    assert rows2[1]["verdict"] == goal_run.FAILED and goal_run.verdict_of(ev2, rows2) == goal_run.FAILED


def test_d_criteria_map_uses_explicit_ids_never_positional_guess():
    """Prod 2026-10-29: the model numbered criteria from 1 -> criterion 0 got no evidence
    and the others got their neighbour's -> a working pair came back not_verified."""
    plan = {"prod_api": {"src/environments/environment.ts": {"apiUrl": "https://api.x"}}}
    ev = goal_run.evaluate(plan, {"ok": True}, _flow(cors_ok=True, detail_status=200), [])
    seen = {}

    def call(system, prompt):
        p = json.loads(prompt)
        seen["crit_ids"] = [c["id"] for c in p["criteria"]]
        seen["page"] = next(x["item"] for x in p["items"] if x["item"].startswith("page:"))
        ids = {x["item"].split(" ")[0] + " " + x["item"].split(" ")[1]: x["id"] for x in p["items"]}
        e_list = next(v for k, v in ids.items() if k == "probe:GET /tasks")
        # out of order, criteria referenced by id; a bare integer is ignored (no guessing)
        return json.dumps({"map": [{"criterion": "C2", "evidence": [e_list], "interaction": False},
                                   {"criterion": "C1", "evidence": [e_list]},
                                   {"criterion": 3, "evidence": [e_list]}]})
    rows = goal_run.map_criteria(["see the list", "list loads from server", "x"], ev, call=call)
    assert seen["crit_ids"] == ["C1", "C2", "C3"]
    assert "calls=" in seen["page"]
    assert [r["verdict"] for r in rows] == [goal_run.PASSED, goal_run.PASSED, goal_run.NOT_VERIFIED]
    assert goal_run._ref("E12", "E") == 11 and goal_run._ref("0", "E") is None
    assert goal_run._ref("C0", "C") is None


def test_d_shot_endpoint_refuses_bad_token_and_serves_good(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api import goal_run_shots
    monkeypatch.setenv("INTERNAL_WA_SECRET", "k" * 64)
    monkeypatch.setenv("SQ_GOAL_RUN_ROOT", str(tmp_path))
    import integrations.aws_eb_account as eb

    def boom(svc):
        raise RuntimeError("no s3 in tests")
    monkeypatch.setattr(eb, "client", boom)
    (tmp_path / "run-1" / "shots").mkdir(parents=True)
    (tmp_path / "run-1" / "shots" / "01_home.png").write_bytes(b"\x89PNG")
    app = FastAPI()
    app.include_router(goal_run_shots.router)
    c = TestClient(app)
    good = goal_run.shot_token("goal-runs/run-1/01_home.png")
    assert c.get("/api/goal-run/shot/run-1/01_home.png?t=bad").status_code == 403
    assert c.get("/api/goal-run/shot/run-1/01_home.png").status_code == 403
    r = c.get(f"/api/goal-run/shot/run-1/01_home.png?t={good}")
    assert r.status_code == 200 and r.content == b"\x89PNG" and r.headers["content-type"] == "image/png"
    t2 = goal_run.shot_token("goal-runs/run-1/02_x.png")
    assert c.get(f"/api/goal-run/shot/run-1/02_x.png?t={t2}").status_code == 404


def _stack_runner():
    import importlib.util
    p = os.path.join(os.path.dirname(stack.__file__), "stack_runner.py")
    spec = importlib.util.spec_from_file_location("stack_runner_t", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_d_runner_picks_a_newer_node_when_the_toolchain_requires_it(tmp_path, monkeypatch):
    """Prod 2026-10-29: builder Node 20, Angular 22 CLI needs ^22.22.3 || ^24.15.0 ->
    'front_build' failed and the funnels run was 'not run'."""
    sr = _stack_runner()
    monkeypatch.setattr(sr, "LOG", str(tmp_path / "stack.log"))
    ang = "^22.22.3 || ^24.15.0 || >=26.0.0"
    assert sr._needs_major(ang, 20) == 22
    assert sr._needs_major(ang, 22) is None and sr._needs_major(ang, 24) is None
    assert sr._needs_major(">=18", 20) is None and sr._needs_major(">=22", 20) == 22
    assert sr._needs_major("*", 20) is None and sr._needs_major("^18 || ^20", 20) is None
    (tmp_path / "node_modules" / "@angular" / "core").mkdir(parents=True)
    (tmp_path / "node_modules" / "@angular" / "core" / "package.json").write_text(
        json.dumps({"engines": {"node": ang}}))
    (tmp_path / "package.json").write_text("{}")
    monkeypatch.setattr(sr, "_node_major", lambda: 20)
    assert sr.node_prefix(str(tmp_path)) == "npx -y -p node@22 -- "
    monkeypatch.setattr(sr, "_node_major", lambda: 24)
    assert sr.node_prefix(str(tmp_path)) == ""
    assert "--legacy-peer-deps" in sr.NPM_INSTALL and sr.NPM_INSTALL.startswith("npm ci")


def test_d_stack_read_of_missing_optional_file_is_silent(tmp_path):
    assert stack._read(str(tmp_path / "appsettings.Development.json")) == ""


def test_d_stack_helpers():
    assert stack.api_keys("export const environment = { production: true, funnelsApiUrl: '',"
                          " authServerUrl: 'https://sso' };") == {"funnelsApiUrl": ""}
    t = stack.mint_jwt("k", {"academyId": "1"})
    assert t.count(".") == 2


# ── E: goal-done verdict on evidence ──────────────────────────────────────────

class _Jev:
    def __init__(self, verdict="yes"):
        self.v = verdict
        self.evidence = None

    def decide(self, *a, **kw):
        self.evidence = a[2]
        return {"verdict": self.v, "confidence": 0.91, "outcome": "ok", "mode": "live"}


@pytest.fixture
def _flag_on(monkeypatch):
    monkeypatch.setattr(gates.flag, "is_active", lambda t: True)
    monkeypatch.setattr(gates, "_spec_states", lambda m: {"s1": "completed"})


def _m():
    return {"id": 49, "epic_id": 27, "outcome": "edit a step with AI", "acceptance": ["a"],
            "specs": [{"title": "t", "status": "merged", "spec_id": "s1", "pr_urls": ["u"]}]}


def test_e_no_run_evidence_jev_cannot_say_yes(_flag_on):
    j = _Jev("yes")
    out = gates.judge_done("t", "i", _m(), jev=j, run=None)
    assert out["verdict"] == "unverified" and "no real run" in out["capped_by"]
    assert any("real run: NONE" in e for e in j.evidence)


def test_e_failed_run_is_no(_flag_on):
    out = gates.judge_done("t", "i", _m(), jev=_Jev("yes"),
                           run={"verdict": goal_run.FAILED, "checks": [], "criteria": []})
    assert out["verdict"] == "no"


def test_e_passed_run_lets_jev_decide_unless_a_step_lacks_build_evidence(_flag_on, monkeypatch):
    run = {"verdict": goal_run.PASSED, "checks": [], "criteria": []}
    assert gates.judge_done("t", "i", _m(), jev=_Jev("yes"), run=run)["verdict"] == "yes"
    monkeypatch.setattr(gates, "_spec_states", lambda m: {"s1": "completed_unverified"})
    assert gates.judge_done("t", "i", _m(), jev=_Jev("yes"), run=run)["verdict"] == "unverified"


@pytest.mark.goal_run
def test_e_done_gate_waits_for_the_real_run(monkeypatch):
    monkeypatch.setenv("SQ_GOAL_RUN", "on")
    monkeypatch.setattr(gates, "_pending_for", lambda *a: False)

    async def running(*a, **k):
        return {"state": "running", "record": None}
    monkeypatch.setattr(goal_run, "gate", running)
    out = asyncio.run(gates.ensure_done("t", {"id": "i", "name": "n"}, _m(), [_m()], send=False))
    assert out == {"action": "goal_run_running"}


@pytest.mark.goal_run
def test_e_confirm_done_refused_after_a_failed_run(monkeypatch):
    monkeypatch.setenv("SQ_GOAL_RUN", "on")
    from initiatives import plan_store
    activated = []

    class _DB:
        @contextlib.contextmanager
        def get_cursor(self):
            yield object()
    monkeypatch.setattr(plan_store, "_db", lambda: _DB())
    monkeypatch.setattr(plan_store, "_lock_decision",
                        lambda *a: {"id": 9, "feature_id": 27, "milestone_id": 49})
    monkeypatch.setattr(plan_store, "_activate", lambda *a: activated.append(a))
    monkeypatch.setattr(plan_store, "set_phase", lambda *a, **k: None)
    monkeypatch.setattr(goal_run, "latest", lambda m: {"verdict": goal_run.FAILED})
    with pytest.raises(store.StoreError):
        gates.confirm_done("t", "i", 9, "u")
    assert not activated
    monkeypatch.setattr(goal_run, "latest", lambda m: {"verdict": goal_run.PASSED})
    assert gates.confirm_done("t", "i", 9, "u") == {"milestone_id": 49}
    assert activated
