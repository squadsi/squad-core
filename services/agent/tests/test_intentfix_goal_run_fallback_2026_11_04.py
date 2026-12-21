"""intent-fix F5 (2026-11-04): goal_run API-level fallback + default-branch clone.

Root cause report C2: every end-of-goal run of a made-up "front calls an unbound back"
project ended NOT_RUN «could not tell which back the front calls». Synthetic repos only.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess

import pytest

from initiatives import goal_run
from v2.goal_run import api_fallback as af


def _w(root, rel, text=""):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


def _unbound(root, back_routes=True):
    _w(root, "back/Api.csproj", '<Project Sdk="Microsoft.NET.Sdk.Web"></Project>')
    _w(root, "back/appsettings.json", json.dumps({"AppSettings": {"Secret": "x"}}))
    if back_routes:
        _w(root, "back/Program.cs", '''
var app = builder.Build();
app.MapGet("/tasks", () => 1);
app.MapGet("/tasks/{id}", (int id) => id);
app.MapPost("/compose-step", () => 2);
app.MapGet("/health", () => 3);
''')
    else:
        _w(root, "back/Program.cs", "var app = builder.Build();\n")
    _w(root, "front/package.json", json.dumps({"dependencies": {"react": "18"},
                                               "devDependencies": {"vite": "5"},
                                               "scripts": {"build": "vite build"}}))
    _w(root, "front/.env", "VITE_API_URL=http://localhost:5000\n")
    _w(root, "front/src/api.js", "const API = import.meta.env.VITE_API_URL;\n"
       "export const a = () => fetch(`${API}/orders/summary`);\n"
       "export const b = () => fetch(`${API}/billing/report`);\n")
    _w(root, "front/src/main.jsx", '<Routes><Route path="/" element={<L/>} /></Routes>')
    return {"o/back": "back", "o/front": "front"}


@pytest.fixture(autouse=True)
def _flag(monkeypatch):
    pass


TOUCHED = {"files": ["back/Program.cs"], "text": "Compose step endpoint for the wizard",
           "repos": ["o/back"]}


def test_unbound_front_gets_api_level_plan_on_touched_routes(tmp_path):
    repos = _unbound(str(tmp_path))
    plan = goal_run.plan_stack(str(tmp_path), repos, host="builder", base_port=47200, secret="s",
                               touched={"files": [], "text": "Compose step endpoint",
                                        "repos": []})
    assert (plan["front"], plan["back"]) == ("o/front", "o/back")
    assert plan["check_mode"] == af.MODE
    assert {(p["method"], p["url"]) for p in plan["flow"]["probes"]} == {
        ("POST", "http://builder:47201/compose-step")}
    assert plan["stack"]["front"]["env"]["VITE_API_URL"] == "http://builder:47201"


def test_touched_by_file_scope_probes_every_route_of_that_file(tmp_path):
    repos = _unbound(str(tmp_path))
    plan = goal_run.plan_stack(str(tmp_path), repos, host="builder", base_port=47200, secret="s",
                               touched=TOUCHED)
    paths = {p["path"] for p in plan["flow"]["probes"]}
    assert {"/tasks", "/tasks/{id}", "/compose-step", "/health"} <= paths


def test_nothing_touched_falls_back_to_the_route_index_gets_first(tmp_path):
    repos = _unbound(str(tmp_path))
    plan = goal_run.plan_stack(str(tmp_path), repos, host="builder", base_port=47200, secret="s")
    probes = plan["flow"]["probes"]
    assert plan["check_mode"] == af.MODE and probes
    assert probes[0]["method"] == "GET" and "{" not in probes[0]["path"]


def test_no_back_routes_at_all_still_not_runnable(tmp_path):
    repos = _unbound(str(tmp_path), back_routes=False)
    with pytest.raises(goal_run.NotRunnable, match="could not tell which back"):
        goal_run.plan_stack(str(tmp_path), repos, host="builder", touched=TOUCHED)


def test_bound_pair_unchanged_no_check_mode(tmp_path):
    root = str(tmp_path)
    repos = _unbound(root)
    _w(root, "front/src/api.js", "const API = import.meta.env.VITE_API_URL;\n"
       "export const a = () => fetch(`${API}/tasks`);\n")
    plan = goal_run.plan_stack(root, repos, host="builder", base_port=47200, secret="s",
                               touched=TOUCHED)
    assert "check_mode" not in plan
    assert [p["path"] for p in plan["flow"]["probes"]] == ["/tasks"]


def _info(**backs):
    info = {"o/web": {"dir": "web", "cls": {"kind": "front"}, "facts": {"routes": [], "calls": []}}}
    for name, routes in backs.items():
        info[name] = {"dir": name, "cls": {"kind": "back"}, "facts": {"routes": routes, "calls": []}}
    return info


def test_pick_prefers_the_back_the_steps_touched():
    a = [{"method": "GET", "path": "/users", "file": "a/Users.cs"}]
    b = [{"method": "ANY", "path": "/funnels/{id}/steps", "file": "b/FunnelsController.cs"}]
    info = _info(**{"o/a": a, "o/b": b})
    front, back, calls = af.pick(info, ["o/web"], ["o/a", "o/b"],
                                 {"files": [], "text": "fix funnel steps order", "repos": []})
    assert (front, back) == ("o/web", "o/b")
    assert calls == [{"method": "GET", "path": "/funnels/{id}/steps",
                      "file": "b/FunnelsController.cs", "fallback": af.MODE}]
    assert af.pick(_info(**{"o/a": []}), ["o/web"], ["o/a"], None) is None
    assert af.pick(info, [], ["o/a"], None) is None


def test_touched_of_reads_the_goal_steps():
    m = {"acceptance": ["Funnel steps keep order"], "outcome": "Funnels",
         "specs": [{"title": "Fix linking", "brief": "relink steps", "file_scopes": ["src/a.ts"],
                    "repo": "o/b", "status": "merged"},
                   {"title": "Dropped", "file_scopes": ["x.cs"], "repo": "o/z", "status": "skipped"}]}
    t = af.touched_of(m)
    assert t["files"] == ["src/a.ts"] and t["repos"] == ["o/b"]
    assert "Fix linking" in t["text"] and "Funnel steps keep order" in t["text"]
    assert "Dropped" not in t["text"]


def test_execute_passes_touched_and_keeps_not_runnable(monkeypatch, tmp_path):
    seen = {}

    def _plan(*a, **k):
        seen.update(k)
        raise goal_run.NotRunnable("nope")
    monkeypatch.setattr(goal_run, "plan_stack", _plan)
    rec = asyncio.run(goal_run.execute(str(tmp_path), {}, [], runner=goal_run.LocalRunner(),
                                       touched=TOUCHED))
    assert rec["verdict"] == goal_run.NOT_RUN and seen["touched"] == TOUCHED


def test_card_lines_say_api_level():
    rec = {"verdict": goal_run.NOT_VERIFIED, "front": "o/web", "back": "o/b",
           "check_mode": af.MODE, "criteria": [], "checks": []}
    assert "API-level" in goal_run.card_lines(rec, "en")
    assert "API-level" not in goal_run.card_lines({**rec, "check_mode": None}, "en")


# ── clone branch: never a hard-coded 'main' first ───────────────────────────
def _clone_args(monkeypatch, default):
    calls = []

    def _run(args, **k):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")
    monkeypatch.setattr(goal_run.subprocess, "run", _run)
    from workspace import branch_resolver
    monkeypatch.setattr(branch_resolver, "github_default_branch", lambda repo, tok=None: default)
    return calls


def test_clone_empty_branch_uses_repo_default(monkeypatch, tmp_path):
    calls = _clone_args(monkeypatch, "newversion")
    goal_run._clone("acme/legacy-api", "", str(tmp_path / "d"), "")
    assert calls[0][calls[0].index("--branch") + 1] == "newversion"


def test_clone_default_unknown_falls_back_to_main(monkeypatch, tmp_path):
    calls = _clone_args(monkeypatch, "")
    goal_run._clone("acme/legacy-api", None, str(tmp_path / "d"), "")
    assert calls[0][calls[0].index("--branch") + 1] == "main"
