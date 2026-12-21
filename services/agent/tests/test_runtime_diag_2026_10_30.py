"""Phase 9 (2026-10-30) — runtime self-diagnosis of front-end bug reports.

Synthetic fixtures only (no customer code). Covers the static UI-tree model, the
route-faithful mock, the observation → hypothesis classifier (incl. the negative
"data genuinely empty" case), the generic pitfall checklist, the diagnostic-build
plan, the sandbox edit applier, session seeding, the report/prompt blocks and the
wiring into the Phase 8A repeat step.
"""
from __future__ import annotations

import asyncio
import json
import os

import pytest

from v2.runtime_diag import hypotheses as hyp
from v2.runtime_diag import intake, knowledge, mock_contract, report, session_seed, ui_tree
from v2.runtime_diag import plan as dplan


@pytest.fixture(autouse=True)
def _legacy_repeat_flow(monkeypatch):
    """These tests pin the pre-2026-11-03 repeat flow (card / stop+ask / diagnoser) = the
    repeat-never-block off rollback path; the default is tested in test_repeat_never_block."""

BT = "\x60"


def _w(root, rel, text):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", newline="") as f:
        f.write(text)
    return p


@pytest.fixture()
def ng_app(tmp_path):
    r = str(tmp_path / "front")
    _w(r, "package.json", json.dumps({"dependencies": {"@angular/core": "15.2.10"}}))
    _w(r, "angular.json", json.dumps({"projects": {"x": {"architect": {"build": {"options": {"main": "src/main.ts"}},
                                                                     "test": {"options": {"tsConfig": "tsconfig.spec.json"}}}}}}))
    _w(r, "src/main.ts", "import { enableProdMode } from '@angular/core';\r\nif (environment.production) {\r\n  enableProdMode();\r\n}\r\n")
    _w(r, "src/app/app.module.ts", """import { NgModule } from '@angular/core';
import { RouterModule } from '@angular/router';
import { AppComponent } from './app.component';
import { ShellGuard } from './shell.guard';
@NgModule({
  declarations: [AppComponent],
  imports: [RouterModule.forRoot([
    { path: 'login', component: AppComponent },
    { path: 'shop', canActivate: [ShellGuard], loadChildren: () => import('./shop/shop.module').then(m => m.ShopModule) },
  ])],
  bootstrap: [AppComponent]
})
export class AppModule {}
""")
    _w(r, "src/app/app.component.ts", """import { ChangeDetectionStrategy, Component } from '@angular/core';
@Component({ selector: 'app-root', template: '<router-outlet></router-outlet>',
  changeDetection: ChangeDetectionStrategy.OnPush })
export class AppComponent {}
""")
    _w(r, "src/app/shop/shop.module.ts", """import { NgModule } from '@angular/core';
import { CommonModule } from '@angular/common';
import { RouterModule } from '@angular/router';
import { ItemComponent } from './item.component';
import { StatsComponent } from './stats.component';
@NgModule({
  declarations: [ItemComponent],
  imports: [CommonModule, RouterModule.forChild([
    { path: 'item/:itemId', component: ItemComponent, canActivate: [ItemGuard],
      children: [ { path: 'stats', component: StatsComponent } ] },
  ])]
})
export class ShopModule {}
""")
    _w(r, "src/app/shop/orphan.module.ts", """import { NgModule } from '@angular/core';
import { StatsComponent } from './stats.component';
@NgModule({ declarations: [StatsComponent] })
export class OrphanModule {}
""")
    _w(r, "src/app/shop/item.component.ts", """import { ChangeDetectionStrategy, ChangeDetectorRef, Component } from '@angular/core';
@Component({ selector: 'app-item', template: '<h2>Item</h2><router-outlet></router-outlet>',
  changeDetection: ChangeDetectionStrategy.OnPush })
export class ItemComponent { constructor(private cd: ChangeDetectorRef) {} }
""")
    _w(r, "src/app/shop/stats.service.ts", """import { Inject, Injectable } from '@angular/core';
import { HttpClient } from '@angular/common/http';
export const STATS_URL = '/api/items/{itemId}/stats';
@Injectable()
export class StatsService {
  constructor(private http: HttpClient, @Inject('API') private api: string) {}
  load(id) { return this.http.get<any>(this.api + STATS_URL.replace('{itemId}', String(id))); }
  other(id) { return this.http.post(this.api + '/api/never/' + id, {}); }
}
""")
    _w(r, "src/app/shop/stats.component.ts", """import { Component, OnInit } from '@angular/core';
import { StatsService } from './stats.service';
@Component({ selector: 'app-stats', templateUrl: './stats.component.html' })
export class StatsComponent implements OnInit {
  loading = true;
  stats: any = null;
  constructor(private svc: StatsService) {}
  ngOnInit() { this.svc.load(1).subscribe(s => { this.stats = s; this.loading = false; }); }
}
""")
    _w(r, "src/app/shop/stats.component.html", """<h3>Item statistics</h3>
<div *ngIf="loading">Loading statistics...</div>
<table *ngIf="!loading"><tr><td>{{ stats.views }}</td></tr></table>
""")
    _w(r, "src/app/auth.service.ts", """export class Auth {
  boot() { const s = JSON.parse(localStorage.getItem('sess')); const p = JSON.parse(atob(s.tk.split('.')[1]));
           return s.userId + p; }
}
""")
    return r


@pytest.fixture()
def api_repo(tmp_path):
    r = str(tmp_path / "api")
    _w(r, "Api/Controllers/ItemsController.cs", """using Microsoft.AspNetCore.Mvc;
namespace Api.Controllers {
  [ApiController]
  [Route("api/items")]
  public class ItemsController : ControllerBase {
    [HttpGet("{itemId}/stats")]
    public async Task<IActionResult> Stats(int itemId) {
      var data = await _svc.GetStats(itemId);
      return Ok(data);
    }
    [HttpGet("{itemId}/tags")]
    public async Task<ActionResult<List<TagDto>>> Tags(int itemId) { return Ok(await _svc.Tags(itemId)); }
  }
}
""")
    _w(r, "Api/Services/IStats.cs", """namespace Api.Services {
  public interface IStats { Task<ItemStats> GetStats(int itemId); Task<List<TagDto>> Tags(int id); }
  public class ItemStats { public int Views { get; set; } public double WatchSeconds { get; set; }
                           public List<TagDto> Tags { get; set; } public string AccessToken { get; set; } }
  public class TagDto { public string Name { get; set; } }
}
""")
    _w(r, "Api/Migrations/Huge.cs", "public class Migr { public int x { get; set; } }")
    return r


# ── ui_tree ────────────────────────────────────────────────────────────────

def test_route_chain_bootstrap_lazy_child_and_component_facts(ng_app):
    rt = ui_tree.RouteTable(ng_app)
    assert rt.framework == "angular" and rt.bootstrap.name == "AppComponent"
    ch = rt.component_chain("/shop/item/42/stats")
    assert ch["matched"] and ch["params"] == {"itemId": "42"}
    names = [c["meta"].name for c in ch["components"]]
    assert names == ["AppComponent", "ItemComponent", "StatsComponent"]
    root, item, leaf = (c["meta"] for c in ch["components"])
    assert root.change_detection.endswith(".OnPush") and root.hosts_router_outlet
    assert item.refresh_handle == "cd" and leaf.change_detection == "" and not leaf.hosts_router_outlet
    t = open(root.file, newline="").read()
    s, e = root.change_detection_span
    assert t[s:e] == root.change_detection


def test_route_array_imported_from_another_file(tmp_path):
    r = str(tmp_path / "f2")
    _w(r, "package.json", json.dumps({"dependencies": {"@angular/core": "15.2.10"}}))
    _w(r, "src/app/app.routes.ts", "import { Routes } from '@angular/router';\nimport { PageComponent } from './page.component';\n"
       "export const routes: Routes = [{ path: 'a/:id', component: PageComponent }];\n")
    _w(r, "src/app/app.module.ts", "import { RouterModule } from '@angular/router';\nimport { routes } from './app.routes';\n"
       "@NgModule({ imports: [RouterModule.forRoot(routes)] })\nexport class AppModule {}\n")
    _w(r, "src/app/page.component.ts", "@Component({ selector: 'x-page', template: '<p>hi</p>' })\nexport class PageComponent {}\n")
    ch = ui_tree.RouteTable(r).component_chain("/a/7")
    assert ch["matched"] and ch["params"] == {"id": "7"} and ch["components"][-1]["meta"].name == "PageComponent"


def test_find_by_text_gives_url_pattern_and_http_calls(ng_app):
    rt = ui_tree.RouteTable(ng_app)
    hits = rt.find_by_text(["Item statistics", "nope nope"])
    assert [h["url"] for h in hits] == ["/shop/item/:itemId/stats"]
    leaf = rt.component_chain("/shop/item/1/stats")["components"][-1]["meta"]
    calls = ui_tree.http_calls_of(leaf, ng_app, rt.index)
    assert [(c["method"], c["path"]) for c in calls] == [("GET", "/api/items/{itemId}/stats")]   # only used methods


def test_module_scope_detects_orphan_declaration(ng_app):
    rt = ui_tree.RouteTable(ng_app)
    s = ui_tree.module_scope(rt, "StatsComponent")
    assert [d["module"] for d in s["declared_in"]] == ["OrphanModule"] and s["declared_in_loaded"] == []
    assert ui_tree.module_scope(rt, "ItemComponent")["declared_in_loaded"] == ["ShopModule"]


def test_intake_urls_quotes_symptoms():
    t = "صفحة <https://x.example.com/shop/item/9/stats|x.example.com/shop/item/9/stats> بتضل «Loading statistics...» فاضية"
    assert intake.url_paths([t])[0] == "/shop/item/9/stats"
    assert intake.quoted_texts([t]) == ["Loading statistics..."]
    assert intake.ui_symptoms(t)


# ── mock contract ──────────────────────────────────────────────────────────

def test_dotnet_contract_route_and_dto_sample(api_repo):
    c = mock_contract.DotnetContract(api_repo)
    hit = c.find("GET", "/api/items/{p}/stats")
    body, src = c.response_for(hit)
    assert src.startswith("dto:ItemStats") and body["views"] == 3 and body["watchSeconds"] == 3600
    assert isinstance(body["tags"], list) and body["tags"][0] == {"name": "Name 1"}
    assert body["accessToken"].count(".") == 2                       # token fields are JWT-shaped
    body2, src2 = c.response_for(c.find("GET", "/api/items/1/tags"))
    assert src2.startswith("dto:List<TagDto>") and len(body2) == 2
    assert not any("Migrations" in f for f in c.files)


def test_build_mock_har_wins_and_unknown_is_unresolved(ng_app, api_repo):
    har = json.dumps({"log": {"entries": [{"request": {"method": "GET", "url": "https://h/api/items/5/stats"},
                                           "response": {"status": 200, "content": {"mimeType": "application/json",
                                                                                  "text": "{}"}}}]}})
    m = mock_contract.build_mock(ng_app, api_repo, har=har)
    st = [r for r in m["routes"] if "stats" in r["path"]]
    assert st[0]["source"] == "har" and st[0]["body"] == {}
    assert any("never" in u["call"]["path"] for u in m["unresolved"])
    assert mock_contract.is_empty_body({"a": [], "b": 0}) and not mock_contract.is_empty_body({"a": [1]})
    big = {"x": [{"y": [{"z": [{"w": list(range(50))}] * 9}] * 9}] * 9}
    small = mock_contract._trim(big)
    assert len(json.dumps(small)) < len(json.dumps(big)) and isinstance(small["x"], list) and len(small["x"]) == 2


# ── hypotheses ─────────────────────────────────────────────────────────────

TPL = '<h3>T</h3><div *ngIf="loading">Loading statistics...</div><table *ngIf="!loading"></table>'
CALLS = [{"method": "GET", "path": "/api/items/{itemId}/stats"}]


def _flow(*, state, final_text, refresh_text=None, body='{"views": 3}', status=200, console=(), timeline=None):
    comp = lambda txt: {"available": True, "components": [{"name": "StatsComponent", "found": True,
                                                           "text": txt, "state": state}]}
    tl = timeline or [{"t": 500, "text": "", "probe": comp("T Loading statistics...")},
                      {"t": 3000, "text": "", "probe": comp(final_text)},
                      {"t": 8000, "text": "", "probe": comp(final_text)}]
    f = {"timeline": tl, "requests": [{"method": "GET", "url": "http://m:1/api/items/42/stats", "type": "xhr",
                                       "status": status, "t_end": 1200, "body_excerpt": body, "bytes": len(body)}],
         "console": list(console), "page_errors": []}
    if refresh_text is not None:
        f["refresh"] = {"applied": True, "probe_after": comp(refresh_text)}
    return f


def _cls(flow, variants=None):
    return hyp.classify({"flow": flow, "calls": CALLS, "leaf": {"name": "StatsComponent", "template": TPL},
                         "variants": variants or {}})


def test_view_not_refreshed_confirmed_by_forced_check_and_bisection():
    fl = _flow(state={"loading": False, "stats": {"views": 3}}, final_text="T Loading statistics...",
               refresh_text="T 3")
    var = {"ancestors_default": _flow(state={"loading": False}, final_text="T 3")}
    out = _cls(fl, var)
    assert out["confirmed"] == "view_not_refreshed"
    h = next(h for h in out["hypotheses"] if h["cls"] == "view_not_refreshed")
    assert any("forced check" in e for e in h["evidence"]) and any("renders the data" in e for e in h["evidence"])
    assert next(h for h in out["hypotheses"] if h["cls"] == "async_never_settles")["status"] == "ruled_out"


def test_async_never_settles_when_instance_still_loading():
    fl = _flow(state={"loading": True, "stats": {"views": 3}}, final_text="T Loading statistics...",
               refresh_text="T Loading statistics...")
    out = _cls(fl)
    assert out["confirmed"] == "async_never_settles"
    assert next(h for h in out["hypotheses"] if h["cls"] == "view_not_refreshed")["status"] == "ruled_out"


def test_negative_empty_data_is_not_a_rendering_bug():
    tl = [{"t": 500, "text": "", "probe": {"available": True, "components": [
        {"name": "StatsComponent", "found": True, "text": "T Loading statistics...", "state": {"loading": True}}]}},
          {"t": 3000, "text": "", "probe": {"available": True, "components": [
              {"name": "StatsComponent", "found": True, "text": "T No data", "state": {"loading": False}}]}}]
    fl = _flow(state={"loading": False}, final_text="T No data", refresh_text="T No data", body="[]", timeline=tl)
    out = _cls(fl, {"ancestors_default": _flow(state={}, final_text="T No data", body="[]")})
    assert out["confirmed"] == "data_empty"
    for c in ("view_not_refreshed", "async_never_settles"):
        assert next(h for h in out["hypotheses"] if h["cls"] == c)["status"] == "ruled_out"


def test_template_scope_missing_from_dev_warning_masks_the_rest():
    msg = "NG0303: Can't bind to 'ngIf' since it isn't a known property of 'div' (used in the 'StatsComponent' component template)."
    fl = _flow(state={"loading": False}, final_text="T", refresh_text="T", console=[{"t": 900, "type": "error", "text": msg}])
    out = hyp.classify({"flow": fl, "calls": CALLS, "leaf": {"name": "StatsComponent", "template": TPL},
                        "module_scope": {"declared_in": [{"module": "OrphanModule"}], "declared_in_loaded": []}})
    assert out["confirmed"] == "template_scope_missing"
    assert any("OrphanModule" in e for h in out["hypotheses"] for e in h["evidence"])


def test_request_failed_and_never_sent_and_not_reproduced():
    assert _cls(_flow(state={}, final_text="x", status=500))["confirmed"] == "request_failed"
    fl = _flow(state={}, final_text="x")
    fl["requests"] = []
    assert hyp.classify({"flow": fl, "calls": CALLS, "leaf": {"name": "StatsComponent", "template": TPL}})[
        "confirmed"] is None
    ok = _flow(state={"loading": False}, final_text="T 3", refresh_text="T 3")
    assert _cls(ok)["confirmed"] == "not_reproduced"


def test_errors_during_checks_need_bisection_to_confirm_refresh_class():
    fl = _flow(state={"loading": False, "stats": {"views": 3}}, final_text="T Loading statistics...",
               refresh_text="T 3", console=[{"t": 1500, "type": "error", "text": "ERROR TypeError: x is null"}])
    assert _cls(fl)["confirmed"] is None                              # supported, not confirmed
    var = {"ancestors_default": _flow(state={}, final_text="T 3")}
    assert _cls(fl, var)["confirmed"] == "view_not_refreshed"


# ── knowledge ──────────────────────────────────────────────────────────────

def test_checklist_is_framework_generic():
    blob = json.dumps([p.__dict__ for p in knowledge.CHECKLIST], ensure_ascii=False).lower()
    for w in ("example", "course", "report", "399", "panel", "example", "coupon", "funnel", "squad"):
        assert w not in blob, w
    ang = knowledge.entries_for("angular", ["view_not_refreshed"])
    assert ang and all(p.framework in ("angular", "any") for p in ang)
    assert knowledge.entries_for("react", ["view_not_refreshed"])[0].framework == "react"
    assert {p.cls for p in knowledge.CHECKLIST} <= set(hyp.CLASSES)


# ── plan + sandbox edits ───────────────────────────────────────────────────

def test_plan_edits_only_the_reported_path_and_ancestors(ng_app):
    rt = ui_tree.RouteTable(ng_app)
    ch = rt.component_chain("/shop/item/1/stats")
    edits, notes = dplan.base_edits(ng_app, "angular", ch["routes"])
    files = {e["file"] for e in edits}
    assert files == {"src/main.ts", "src/app/app.module.ts", "src/app/shop/shop.module.ts"}
    assert all(e.get("sha") for e in edits) and any("production mode off" in n for n in notes)
    v, vn = dplan.strategy_variant(ng_app, ch["components"])
    assert {e["file"] for e in v} == {"src/app/app.component.ts", "src/app/shop/item.component.ts"}
    assert all(e["text"] == "ChangeDetectionStrategy.Default" for e in v)   # leaf untouched


def test_sandbox_apply_edits_atomic_crlf_and_drift(tmp_path, monkeypatch, ng_app):
    import importlib.util
    import sys
    here = os.path.join(os.path.dirname(ui_tree.__file__))
    monkeypatch.setattr(sys, "argv", ["sandbox.py", "plan.json", str(tmp_path)])
    sys.path.insert(0, os.path.join(here, "..", "goal_run"))
    spec = importlib.util.spec_from_file_location("sq_sandbox_t", os.path.join(here, "sandbox.py"))
    sb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sb)
    rt = ui_tree.RouteTable(ng_app)
    edits, _ = dplan.base_edits(ng_app, "angular", rt.component_chain("/shop/item/1/stats")["routes"])
    main_before = open(os.path.join(ng_app, "src/main.ts"), newline="").read()
    bk = sb.apply_edits(ng_app, edits)
    now = open(os.path.join(ng_app, "src/main.ts"), newline="").read()
    assert "enableProdMode();" not in now and "\r\n" in now
    assert "canActivate: []" in open(os.path.join(ng_app, "src/app/app.module.ts")).read()
    with pytest.raises(RuntimeError):
        sb.apply_edits(ng_app, edits)                                # drifted → refused, nothing written
    sb.restore(bk)
    assert open(os.path.join(ng_app, "src/main.ts"), newline="").read() == main_before
    with pytest.raises(RuntimeError):
        sb.apply_edits(ng_app, [{"file": "src/main.ts", "find": "NOPE", "text": "x"}])
    sb.apply_edits(ng_app, edits)                                    # a run killed before restore …
    assert "enableProdMode();" not in open(os.path.join(ng_app, "src/main.ts"), newline="").read()
    sb.recover()                                                     # … is undone by the next start
    assert open(os.path.join(ng_app, "src/main.ts"), newline="").read() == main_before


def test_green_tolerates_only_preexisting_global_errors():
    from v2.runtime_diag import engine
    before = "  Uncaught ReferenceError: jQuery is not defined\nExecuted 1 of 1 (1 FAILED)"
    same = "  Uncaught ReferenceError: jQuery is not defined\nExecuted 1 of 1 SUCCESS"
    new = same + "\n  Uncaught TypeError: x is undefined"
    assert not (engine._global_errors(same) - engine._global_errors(before))
    assert engine._global_errors(new) - engine._global_errors(before)


def test_session_seed_infers_shapes(ng_app):
    items = {i["key"]: i for i in session_seed.infer(ng_app)}
    v = json.loads(items["sess"]["value"])
    assert v["tk"].count(".") == 2 and v["userId"] == 1


# ── report / prompts ───────────────────────────────────────────────────────

def _rep(outcome, cls="view_not_refreshed"):
    return {"outcome": outcome, "confirmed": cls, "url": "/shop/item/1/stats", "located_by": "URL",
            "observations": {"targets": [{"status": 200, "t_end": 1200, "bytes": 2}],
                             "leaf_text_final": "Loading statistics..."},
            "hypotheses": [{"cls": cls, "status": "confirmed", "evidence": ["e1"], "against": []}],
            "root_cause": "rc", "fix_edits": [{"file": "a.ts", "find": "x", "text": "y"}],
            "test_file": {"path": "a.spec.ts", "content": "it()"}, "diff": "--- a\n+++ b\n",
            "chain": [{"name": "StatsComponent", "file": "a.ts", "line": 3}],
            "verification_attempts": [{"red": True, "green": True}], "after": {"leaf_text_final": "3"},
            "ask": ["the page URL", "a HAR export or the response"]}


def test_cards_prompt_block_root_cause_pr_section():
    ok = _rep("fixed_verified")
    assert "🔬" in report.customer_card(ok, "ar") and "PR" in report.customer_card(ok, "ar")
    blk = report.prompt_block(ok)
    assert blk.startswith("RUNTIME DIAGNOSIS") and "a.spec.ts" in blk and "--- a" in blk
    assert report.root_cause(ok)["source"] == "reproduced"
    assert "🔴 fails" in report.pr_section(ok) and "🟢 passes" in report.pr_section(ok)
    nr = _rep("not_reproduced", cls="not_reproduced")
    card = report.customer_card(nr, "ar")
    assert "HAR" in card and "ما رح خمّن" in card
    assert report.prompt_block(nr) == "" and report.root_cause(nr) is None and report.pr_section(nr) == ""
    de = _rep("data_empty", cls="data_empty")
    assert "do NOT change front-end rendering" in report.prompt_block(de)
    assert "بدون بيانات" in report.customer_card(de, "ar")


# ── wiring into the Phase 8A repeat step ───────────────────────────────────

class _R:
    force_repro = True
    stop_ask = True
    symptoms = ["لا يعرض"]
    attempts = []
    counted = 3
    unverified = 3
    failed = 0
    ordinal = 4
    decision = "stop_ask"
    followup_of = ""
    followup_ref = ""


def test_should_run_gate():
    assert __import__("v2.runtime_diag.wiring", fromlist=["x"]).should_run("الصفحة لا يعرض البيانات", _R())
    class N(_R):
        force_repro = False
    assert not __import__("v2.runtime_diag.wiring", fromlist=["x"]).should_run("x", N())


def _step(monkeypatch, decision):
    from v2 import memory_wiring as mw
    from v2 import prior_attempts as pa
    from v2.orchestration import spec_orchestrator as so
    from v2.runtime_diag import wiring as w

    class RR(_R):
        def to_dict(self):
            return {"counted": 3, "stop_ask": True, "attempts": []}

    async def _run(**kw):
        return RR(), "GENERIC CARD", "PRIOR_ATTEMPTS block"
    monkeypatch.setattr(pa, "run", _run)
    monkeypatch.setattr(pa, "compact", lambda r, card, block: {"counted": 3, "card": card, "prompt_block": block})
    monkeypatch.setattr(mw, "_link_history", lambda *a, **k: None)
    calls = []

    async def _rfr(orch, **kw):
        calls.append(kw)
        return decision
    monkeypatch.setattr(w, "run_for_repeat", _rfr)
    opened, closed = [], []
    monkeypatch.setattr(so.session_manager, "update", lambda sid, **kw: None)
    monkeypatch.setattr(so.session_manager, "close", lambda sid, st: closed.append(st))
    monkeypatch.setattr(so.session_manager, "reply_lang", lambda *a, **k: "ar")
    monkeypatch.setattr("clarification.state.open_clarification", lambda **kw: opened.append(kw) or "clar_1")

    class _Orch:
        sent = []

        async def wa_send(self, p, m, c, ch):
            self.sent.append(m)
    o = _Orch()
    out = asyncio.run(mw.run_prior_attempts_step(o, sid="s1", session={"data": {}}, text="لا يعرض البيانات",
                                                 phone="9", channel="slack", chat_id="D", tenant_id="t",
                                                 workspace_id="w", session_manager=so.session_manager))
    return out, o.sent, opened, closed, calls


def test_prompt_blocks_reach_spec_gen_planner_executor():
    from v2 import memory_wiring as mw
    data = {report.SESSION_KEY: _rep("fixed_verified")}
    assert mw.apply_spec_gen_hints("USER", data).startswith("RUNTIME DIAGNOSIS")
    assert mw.planner_parts({"data": data})[0].startswith("RUNTIME DIAGNOSIS")
    assert mw.executor_parts({"data": data})[0].startswith("RUNTIME DIAGNOSIS")


def test_pr_body_carries_section():
    # importing pr_lifecycle.pr here would install the success-gate update_spec
    # chokepoint for the rest of the session — check the hook statically instead
    src = open(os.path.join(os.path.dirname(report.__file__), "..", "..", "pr_lifecycle", "pr.py")).read()
    body = src[src.index("def render_pr_body("):]
    assert "pr_section_for(spec_id)" in body.split("legacy_body =")[0]
