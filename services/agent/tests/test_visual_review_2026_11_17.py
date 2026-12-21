"""Fix B (2026-11-17, Alex): Squad LOOKS at the UI it changed — v2/journey/visual.py.

Changed UI files -> affected routes (Angular loadChildren/children/loadComponent, selector
users, i18n keys, global files, :id routes only via a visited path, React Router, Next app
dir), siblings for consistency, before/after capture through runner.browser(op=shots), one
vision call per route pair (bounded), measured regressions, the no-false-blocker policy (a
defect the base already has is a note), PR section with images, card line, the
visual_regression blocker, honest "not run", flag default on (off = rollback).
"""
import asyncio
import base64
import json
import os

from v2.journey import run, visual


def _w(root, rel, text):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


def _angular(tmp_path):
    f = str(tmp_path / "web")
    _w(f, "src/app/app.routes.ts", """
import { Routes } from '@angular/router';
import { HomeComponent } from './home/home.component';
export const routes: Routes = [
  { path: '', component: HomeComponent },
  { path: 'admin', canActivate: [authGuard], loadChildren: () => import('./views/admin/admin.module').then(m => m.AdminModule) },
  { path: 'f/:slug', loadComponent: () => import('./views/public/runner/runner.component').then(m => m.RunnerComponent) },
  { path: '**', redirectTo: '' },
];
""")
    _w(f, "src/app/home/home.component.ts", "@Component({selector: 'app-home', templateUrl: './home.component.html'})\nexport class HomeComponent {}\n")
    _w(f, "src/app/home/home.component.html", "<h1>{{ 'HOME.TITLE' | translate }}</h1>")
    _w(f, "src/app/views/admin/admin.module.ts", "import { AdminRoutingModule } from './admin-routing.module';\nexport class AdminModule {}\n")
    _w(f, "src/app/views/admin/admin-routing.module.ts", """
const routes: Routes = [
  { path: 'funnels', children: [
      { path: '', component: FunnelListComponent },
      { path: ':id/analytics', component: FunnelAnalyticsComponent },
      { path: 'templates', component: FunnelTemplatesComponent },
      { path: 'leads', component: LeadsComponent },
  ]},
  { path: 'courses', component: CoursesComponent },
];
@NgModule({ imports: [RouterModule.forChild(routes)] })
export class AdminRoutingModule {}
""")
    for name, cls, sel in (("funnel-list", "FunnelListComponent", "app-funnel-list"),
                           ("funnel-analytics", "FunnelAnalyticsComponent", "app-funnel-analytics"),
                           ("funnel-templates", "FunnelTemplatesComponent", "app-funnel-templates"),
                           ("leads", "LeadsComponent", "app-leads"), ("courses", "CoursesComponent", "app-courses")):
        _w(f, f"src/app/views/admin/{name}/{name}.component.ts",
           f"@Component({{selector: '{sel}', templateUrl: './{name}.component.html'}})\nexport class {cls} {{}}\n")
        _w(f, f"src/app/views/admin/{name}/{name}.component.html", f"<div class='{name}'></div>")
    _w(f, "src/app/views/admin/funnel-list/funnel-list.component.html", "<app-kpi-card></app-kpi-card><p>{{ 'FUNNEL.EMPTY' | translate }}</p>")
    _w(f, "src/app/shared/kpi-card/kpi-card.component.ts", "@Component({selector: 'app-kpi-card', templateUrl: './kpi-card.component.html'})\nexport class KpiCardComponent {}\n")
    _w(f, "src/app/shared/kpi-card/kpi-card.component.html", "<div class='kpi'></div>")
    _w(f, "src/app/views/public/runner/runner.component.ts", "@Component({selector: 'app-runner', template: '<div></div>'})\nexport class RunnerComponent {}\n")
    _w(f, "src/app/views/admin/funnel-list/funnel-list.component.spec.ts", "describe('x', () => {})")
    return f


def test_front_file_detection_skips_tests_and_server():
    assert visual.is_front_file("src/app/a/a.component.scss")
    assert visual.is_front_file("src/assets/i18n/ar.json")
    assert not visual.is_front_file("src/app/a/a.component.spec.ts")
    assert not visual.is_front_file("e2e/flow.ts")
    assert not visual.is_front_file("Controllers/FunnelController.cs")
    assert not visual.is_front_file("Views/Emails/Welcome.cshtml", front_repo=False)
    assert visual.is_front_file("src/components/Hero.tsx", front_repo=False)
    assert not visual.is_front_file("src/server/db.ts", front_repo=False)
    ch = [{"repo": "Acme/app", "files": [{"path": "src/app/x/x.component.html", "status": "modified"},
                                         {"path": "src/app/x/x.component.spec.ts", "status": "added"},
                                         {"path": "src/app/y/y.component.scss", "status": "removed"}]},
          {"repo": "Acme/api", "files": [{"path": "Services/Funnel.cs", "status": "modified"}]}]
    out = visual.front_changes(ch, {"app"})
    assert [o["path"] for o in out] == ["src/app/x/x.component.html"]
    assert visual.front_changes([{"repo": "Acme/api", "files": [{"path": "Services/Funnel.cs"}]}]) == []


def test_route_table_follows_load_children_children_and_guards(tmp_path):
    f = _angular(tmp_path)
    t = {r["path"]: r for r in visual.route_table(f)}
    assert "" in t and t[""]["file"].endswith("home.component.ts") and not t[""]["guarded"]
    assert t["admin/funnels"]["file"].endswith("funnel-list.component.ts") and t["admin/funnels"]["guarded"]
    assert t["admin/funnels/:id/analytics"]["file"].endswith("funnel-analytics.component.ts")
    assert t["admin/courses"]["guarded"]
    assert t["f/:slug"]["file"].endswith("runner.component.ts")
    assert not any("**" in p for p in t)


def test_affected_routes_direct_selector_param_i18n_global(tmp_path):
    f = _angular(tmp_path)
    ch = [{"path": "src/app/views/admin/funnel-templates/funnel-templates.component.scss"},
          {"path": "src/app/shared/kpi-card/kpi-card.component.html"},
          {"path": "src/app/views/admin/funnel-analytics/funnel-analytics.component.scss"},
          {"path": "src/app/views/public/runner/runner.component.ts"}]
    a = visual.affected_routes(f, ch, visited=["/f/spring-sale?x=1", "/f/spring-sale/checkout"])
    paths = [r["path"] for r in a["routes"]]
    assert "/admin/funnels/templates" in paths                      # changed page itself
    assert "/admin/funnels" in paths                                # renders <app-kpi-card>
    assert "/f/spring-sale" in paths                                # :slug filled from the walk
    assert {"path": "/admin/funnels/:id/analytics", "why": "needs a record id the local copy did not visit"} in a["skipped"]
    assert all(r["auth"] for r in a["routes"] if r["path"].startswith("/admin"))
    via = {r["path"]: r["via"] for r in a["routes"]}
    assert via["/admin/funnels/templates"] == "direct" and via["/admin/funnels"] == "renders"
    sib = [s["path"] for s in a["siblings"]]
    assert sib and all(s not in paths for s in sib) and sib[0].startswith("/admin/funnels/")
    i = visual.affected_routes(f, [{"path": "src/assets/i18n/ar.json", "patch": '+  "FUNNEL.EMPTY": "لا يوجد"'}])
    assert [r["path"] for r in i["routes"]] == ["/admin/funnels"]
    g = visual.affected_routes(f, [{"path": "src/styles.scss"}], visited=["/f/a"])
    assert [r["path"] for r in g["routes"]] == ["/f/a"]
    g2 = visual.affected_routes(f, [{"path": "src/styles.scss"}])
    assert [r["path"] for r in g2["routes"]] == ["/"]


def test_route_cap_is_eight(tmp_path):
    f = str(tmp_path / "web")
    routes = ",\n".join(f"  {{ path: 'p{i}', component: P{i}Component }}" for i in range(12))
    _w(f, "src/app/app.routes.ts", "export const routes: Routes = [\n" + routes + "\n];\n")
    for i in range(12):
        _w(f, f"src/app/p{i}/p{i}.component.ts", f"export class P{i}Component {{}}\n")
    a = visual.affected_routes(f, [{"path": f"src/app/p{i}/p{i}.component.ts"} for i in range(12)])
    assert len(a["routes"]) == visual.MAX_ROUTES == 8
    assert sum(1 for s in a["skipped"] if "8-page limit" in s["why"]) == 4


def test_react_router_and_next_app_dir(tmp_path):
    r = str(tmp_path / "r")
    _w(r, "src/App.tsx", "import Pricing from './pages/Pricing';\n<Routes><Route path=\"/pricing\" element={<Pricing />} /></Routes>")
    _w(r, "src/pages/Pricing.tsx", "export default function Pricing() { return null }")
    a = visual.affected_routes(r, [{"path": "src/pages/Pricing.tsx"}])
    assert [x["path"] for x in a["routes"]] == ["/pricing"]
    n = str(tmp_path / "n")
    _w(n, "package.json", '{"dependencies": {"next": "14.0.0"}}')
    _w(n, "app/(shop)/checkout/page.tsx", "export default function Page() { return null }")
    _w(n, "app/blog/[slug]/page.tsx", "export default function Page() { return null }")
    t = {x["path"] for x in visual.route_table(n)}
    assert {"checkout", "blog/:slug"} <= t
    b = visual.affected_routes(n, [{"path": "app/(shop)/checkout/page.tsx"}])
    assert [x["path"] for x in b["routes"]] == ["/checkout"]


def test_base_front_port_and_plan():
    for p in (47000, 47001, 47499, 47500, 47898, 47999):
        b = visual.base_port_for(p)
        assert 47000 <= b <= 47999 and b != p
    plan = {"front": {"dir": "web", "port": 47101, "patches": [{"file": "src/env.ts", "key": "apiUrl", "value": "http://builder:47101"}]}}
    v = {"base_dir": "web__base"}
    visual.plan_base_front(plan, v, {"front_url": "http://builder:47101"})
    base = plan["front"]["base"]
    assert base["dir"] == "web__base" and base["port"] == 47601 and base["reuse_node_modules"] == "web"
    assert base["patches"][0]["value"] == "http://builder:47601" and v["base_url"] == "http://builder:47601"
    plan2 = {"front": {"dir": "web", "port": 47101}}
    visual.plan_base_front(plan2, {"reason": "x"}, {})
    assert "base" not in plan2["front"]


_PNG = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()


class _Runner:
    def __init__(self, overflow_after=0, overflow_before=0):
        self.reqs = []
        self.oa, self.ob = overflow_after, overflow_before

    def browser(self, req):
        self.reqs.append(req)
        before = "47601" in req["front_url"]
        out = []
        for vp in req["viewports"]:
            for p in req["pages"]:
                ov = (self.ob if before else self.oa) if vp["name"] == "mobile" else 0
                out.append({"path": p["path"], "viewport": vp["name"], "auth": p["auth"], "png_b64": _PNG,
                            "facts": {"h_overflow_px": ov, "text_len": 900, "dir": "rtl",
                                      "offscreen": [{"el": "تصدير CSV", "left": 300, "right": 420}] if ov else []}})
        return {"shots": out}


def _vctx(tmp_path, f):
    return {"front_root": f, "changed": [{"path": "src/app/views/admin/funnel-templates/funnel-templates.component.scss"}],
            "changed_files": ["web:src/app/views/admin/funnel-templates/funnel-templates.component.scss"],
            "base_dir": "web__base", "base_url": "http://127.0.0.1:47601", "shots_dir": str(tmp_path / "visual-run1"),
            "base_ref": "review"}


def test_capture_takes_head_and_base_at_both_viewports(tmp_path):
    f = _angular(tmp_path)
    rn = _Runner()
    v = asyncio.run(visual.capture(rn, _vctx(tmp_path, f), front_url="http://127.0.0.1:47101",
                                   ready={"front_base_port": 47601}, storage=[{"key": "token", "value": "t"}]))
    assert v["status"] == visual.CAPTURED
    assert [r["front_url"] for r in rn.reqs] == ["http://127.0.0.1:47101", "http://127.0.0.1:47601"]
    assert all(r["op"] == "shots" and [x["width"] for x in r["viewports"]] == [1280, 390] for r in rn.reqs)
    assert rn.reqs[0]["storage"] == [{"key": "token", "value": "t"}]
    after = [s for s in v["shots"] if s["side"] == "after" and not s["sibling"]]
    before = [s for s in v["shots"] if s["side"] == "before"]
    sib = [s for s in v["shots"] if s["sibling"]]
    assert len(after) == 2 and len(before) == 2 and sib and all(os.path.isfile(s["file"]) for s in v["shots"])
    assert not any("png_b64" in s for s in v["shots"])
    v2 = asyncio.run(visual.capture(rn, _vctx(tmp_path, f), front_url="http://127.0.0.1:47101",
                                    ready={"front_base_error": "the base branch front did not build: npm"}, storage=[]))
    assert v2["status"] == visual.CAPTURED and "did not build" in v2["base_error"]
    assert not any(s["side"] == "before" for s in v2["shots"])
    v3 = asyncio.run(visual.capture(rn, {"reason": "the front repository web is not part of the local copy"},
                                    front_url="http://x", ready={}, storage=[]))
    assert v3["status"] == visual.NOT_RUN and "not part" in v3["reason"]
    assert asyncio.run(visual.capture(rn, None, front_url="x", ready={}, storage=[])) is None


def _fake_call(answers):
    calls = []

    def call(model, prompt, images):
        calls.append({"model": model, "prompt": prompt, "labels": [x[0] for x in images]})
        return json.dumps(answers[min(len(calls) - 1, len(answers) - 1)]), 9000, 400
    return call, calls


def test_review_defect_is_a_blocker_and_clean_is_not(tmp_path):
    f = _angular(tmp_path)
    vr = asyncio.run(visual.capture(_Runner(overflow_after=130), _vctx(tmp_path, f), front_url="http://127.0.0.1:47101",
                                    ready={"front_base_port": 47601}, storage=[]))
    call, calls = _fake_call([{"findings": [{"severity": "high", "category": "overflow", "viewport": "mobile", "side": "after",
                                             "what": "the CSV and reload buttons sit outside the card", "where": "header"}],
                               "does_what_asked": "yes", "summary": "header broken at 390"}])
    out = visual.review(vr, request_text="Add an export button to the analytics header", goals=[], call=call)
    assert out["status"] == visual.FAILED and len(calls) == 1
    labels = calls[0]["labels"]
    assert any(x.startswith("BEFORE") for x in labels) and any(x.startswith("AFTER") for x in labels)
    assert any(x.startswith("SIBLING") for x in labels) and "Add an export button" in calls[0]["prompt"]
    hi = [x for x in out["findings"] if x["severity"] == "high"]
    assert len(hi) == 1 and hi[0]["page"] == "/admin/funnels/templates"      # measured overflow merged into the model's
    assert out["cost_usd"] > 0 and out["calls"] == 1 and out["model"] == visual.DEFAULT_MODEL
    # clean change: nothing new; the model's "both" high (pre-existing) is a note, never a blocker
    vc = asyncio.run(visual.capture(_Runner(overflow_after=130, overflow_before=130), _vctx(tmp_path, f),
                                    front_url="http://127.0.0.1:47101", ready={"front_base_port": 47601}, storage=[]))
    call2, calls2 = _fake_call([{"findings": [{"severity": "high", "category": "overflow", "viewport": "mobile",
                                               "side": "both", "what": "table overflows", "where": "revenue table"}],
                                 "does_what_asked": "yes", "summary": "ok"}])
    out2 = visual.review(vc, request_text="x", goals=[], call=call2)
    assert out2["status"] == visual.PASSED
    assert out2["findings"][0]["severity"] == "medium" and "base branch" in out2["findings"][0]["note"]


def test_policy_without_before_needs_measurement():
    after = {"mobile": {"facts": {"h_overflow_px": 0}}, "desktop": {"facts": {}}}
    out = visual.apply_policy([{"severity": "high", "category": "contrast", "viewport": "desktop", "side": "after", "what": "x"},
                               {"severity": "high", "category": "overflow", "viewport": "mobile", "side": "after", "what": "y"}],
                              has_before=False, after=after)
    assert [o["severity"] for o in out] == ["medium", "medium"]
    after2 = {"mobile": {"facts": {"h_overflow_px": 80}}}
    out2 = visual.apply_policy([{"severity": "high", "category": "overflow", "viewport": "mobile", "side": "after", "what": "y"}],
                               has_before=False, after=after2)
    assert out2[0]["severity"] == "high"
    out3 = visual.apply_policy([{"severity": "high", "category": "contrast", "viewport": "desktop", "side": "after", "what": "z"}],
                               has_before=True, after={})
    assert out3[0]["severity"] == "high"
    assert visual.measured_findings({"mobile": {"facts": {"h_overflow_px": 40}}}, {}) == []
    m = visual.measured_findings({"mobile": {"facts": {"broken_images": ["/a.png"], "text_len": 5}}},
                                 {"mobile": {"facts": {"broken_images": [], "text_len": 900}}})
    assert {x["category"] for x in m} == {"broken_image", "cta"} and all(x["severity"] == "high" for x in m)


def test_review_is_bounded_to_one_call_per_route_and_survives_failures(tmp_path):
    shots, routes = [], []
    for i in range(10):
        p = f"/p{i}"
        routes.append({"path": p, "auth": False, "why": ["x"]})
        fp = tmp_path / f"{i}.png"
        fp.write_bytes(b"png")
        shots += [{"path": p, "side": "after", "viewport": vp, "file": str(fp), "facts": {}} for vp in ("desktop", "mobile")]
    vr = {"status": visual.CAPTURED, "routes": routes, "shots": shots}
    call, calls = _fake_call([{"findings": [], "does_what_asked": "yes", "summary": "fine"}])
    out = visual.review(vr, request_text="x", goals=[], call=call)
    assert len(calls) == visual.MAX_ROUTES and out["status"] == visual.PASSED

    def boom(model, prompt, images):
        raise RuntimeError("bedrock down")
    vr2 = {"status": visual.CAPTURED, "routes": routes[:2], "shots": shots[:4]}
    out2 = visual.review(vr2, request_text="x", goals=[], call=boom)
    assert out2["status"] == visual.NOT_RUN and "vision review failed" in out2["reason"]


def test_section_card_and_blocker():
    vr = {"status": visual.FAILED, "has_before": True, "calls": 2, "cost_usd": 0.0612, "model": visual.DEFAULT_MODEL,
          "pages": [{"path": "/admin/funnels/7/analytics", "verdict": "high", "does_what_asked": "yes"},
                    {"path": "/admin/funnels", "verdict": "clean", "does_what_asked": "not_visible_here"}],
          "findings": [{"severity": "high", "category": "overflow", "viewport": "mobile", "side": "after", "source": "measured",
                        "what": "the page is 130 px wider than the mobile screen", "where": "تصدير CSV", "page": "/admin/funnels/7/analytics"},
                       {"severity": "medium", "category": "untranslated", "viewport": "desktop", "what": "Export", "page": "/admin/funnels"}],
          "shots": [{"path": "/admin/funnels/7/analytics", "side": s, "viewport": v, "url": f"https://squad.example.com/api/goal-run/shot/x/{s}{v}.png?t=1"}
                    for s in ("before", "after") for v in ("desktop", "mobile")],
          "siblings": [{"path": "/admin/funnels/templates"}], "skipped": [{"path": "/f/:slug", "why": "needs a record id"}]}
    sec = visual.section(vr)
    assert sec.startswith(visual.SECTION_START) and sec.rstrip().endswith(visual.SECTION_END)
    assert "❌ 1 high finding" in sec and "stays a draft" in sec and sec.count("<img ") == 4
    assert "Desktop — before" in sec and "🔴 HIGH" in sec and "_(measured)_" in sec and "$0.06" in sec
    assert "/admin/funnels/templates" in sec and "/f/:slug" in sec
    body = visual.with_section("Hello\n\n" + visual.section({"status": "not_run", "reason": "old"}), sec)
    assert body.count(visual.SECTION_START) == 1 and "old" not in body
    assert visual.with_section(body, "").strip() == "Hello"
    assert "high finding" in visual.card_line(vr, "en") and "مشكلة كبيرة" in visual.card_line(vr, "ar")
    assert "130 px" in visual.blocker_detail(vr)
    nr = {"status": visual.NOT_RUN, "reason": "the local copy of the product did not run — not enough memory"}
    assert "Visual check not run:" in visual.section(nr) and visual.card_line(nr).startswith("👁️ Visual check not run")
    ok = {**vr, "status": visual.PASSED, "findings": vr["findings"][1:]}
    assert "✅ no high findings" in visual.section(ok) and "no high findings" in visual.card_line(ok)
    assert visual.blocker_detail(ok) == ""


def _finish(rec, monkeypatch, *, changes, enabled="on", call=None):
    got = {"rec": [], "clr": [], "patch": [], "up": []}

    def up(v, key):
        got["up"].append(key)
        for s in v.get("shots") or []:
            s["url"] = "https://squad.example.com/api/goal-run/shot/k/" + os.path.basename(s.get("file") or "x.png") + "?t=1"
    out = asyncio.run(visual.on_finish("spec_123456789abc", rec, {"prs": [{"url": "https://github.com/A/web/pull/5"}]},
                                       spec={"tenant_id": "t1", "user_message": "fix the analytics header on mobile"},
                                       call=call, changes=changes,
                                       record_blocker=lambda *a: got["rec"].append(a), clear_blocker=lambda *a: got["clr"].append(a),
                                       patch=lambda prs, sec: got["patch"].append(sec), upload=up))
    return out, got


def test_on_finish_reviews_blocks_and_patches(tmp_path, monkeypatch, stub_model_resolver):
    f = _angular(tmp_path)
    vr = asyncio.run(visual.capture(_Runner(overflow_after=130), _vctx(tmp_path, f), front_url="http://127.0.0.1:47101",
                                    ready={"front_base_port": 47601}, storage=[]))
    call, _calls = _fake_call([{"findings": [], "does_what_asked": "yes", "summary": "s"}])
    out, got = _finish({"status": "passed", "visual": vr}, monkeypatch, changes=[], call=call)
    v = out["visual"]
    assert v["status"] == visual.FAILED and got["rec"] and got["rec"][0][1] == "visual_regression" and not got["clr"]
    assert got["patch"] and "<img " in got["patch"][0] and got["up"][0].startswith("goal-runs/visual-")
    assert not any("file" in s or "png_b64" in s for s in v["shots"])
    assert not os.path.isdir(str(tmp_path / "visual-run1"))          # screenshots never stay locally


def test_execute_signature_and_stack_base_front(tmp_path):
    import inspect

    from v2.journey import stack_journey as sj
    assert "visual" in inspect.signature(run.execute).parameters
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "package-lock.json").write_text("{1}")
    (b / "package-lock.json").write_text("{1}")
    assert sj.same_lock(str(a), str(b))
    (b / "package-lock.json").write_text("{2}")
    assert not sj.same_lock(str(a), str(b))
    assert sj.build_base_front({"front": {"dir": "x"}}) == (None, "")


def test_stack_builds_and_serves_the_base_front_without_failing_the_stack(tmp_path, monkeypatch):
    import socket
    import urllib.request

    from v2.journey import stack_journey as sj
    monkeypatch.setattr(sj, "RUN", str(tmp_path))
    monkeypatch.setattr(sj, "phase", lambda name: None)
    monkeypatch.setattr(sj, "log", lambda msg: None)
    dist = tmp_path / "basedist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>BASE</html>")
    plan = {"front": {"dir": "web", "port": 1, "build": "x", "base": {"dir": "web__base", "prebuilt_dist": str(dist)}}}
    d, err = sj.build_base_front(plan)
    assert d == str(dist) and err == ""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    fe = {**plan["front"], "base": {**plan["front"]["base"], "port": port}, "proxy_prefixes": ["/api"]}
    assert sj.serve_base_front(fe, d, {"port": 9}) == port
    assert b"BASE" in urllib.request.urlopen(f"http://127.0.0.1:{port}/admin/x", timeout=5).read()   # SPA fallback
    bad = {"front": {"dir": "web", "port": 1, "build": "x", "base": {"dir": "web__base", "prebuilt_dist": str(tmp_path / "nope")}}}
    d2, err2 = sj.build_base_front(bad)      # a broken base build never stops the stack
    assert d2 is None and "base branch front did not build" in err2


def test_id_routes_open_with_the_journey_records_and_focus_the_changed_part(tmp_path):
    f = _angular(tmp_path)
    vals = visual.param_values([{"vars": {"fid": 7031, "slug": "spring", "noise": {"a": 1}}}], {"product_ids": [5, 6]})
    assert vals["fid"] == "7031" and vals["product"] == "5" and "noise" not in vals
    assert visual._fill("admin/funnels/:id/analytics", vals) == "/admin/funnels/7031/analytics"
    assert visual._fill("admin/products/:productId", vals) == "/admin/products/5"
    assert visual._fill("admin/funnels/:id/steps/:stepId", vals) is None
    _w(f, "src/app/views/admin/funnel-list/funnel-list.component.html", "<app-kpi-card></app-kpi-card>")
    a = visual.affected_routes(f, [{"path": "src/app/shared/kpi-card/kpi-card.component.scss"},
                                   {"path": "src/app/views/admin/funnel-analytics/funnel-analytics.component.html"}],
                               values=vals)
    by = {r["path"]: r for r in a["routes"]}
    assert by["/admin/funnels"]["focus"] == "app-kpi-card" and by["/admin/funnels"]["via"] == "renders"
    assert "/admin/funnels/7031/analytics" in by and "focus" not in by["/admin/funnels/7031/analytics"]
    m = visual.measured_findings({"mobile": {"facts": {"focus": "app-x", "focus_found": True,
                                                       "focus_overflow": [{"el": "CSV"}, {"el": "reload"}]}}},
                                 {"mobile": {"facts": {"focus": "app-x", "focus_found": True, "focus_overflow": []}}})
    assert m and m[0]["category"] == "overflow" and "stick out" in m[0]["what"] and "CSV" in m[0]["where"]
    same = visual.measured_findings({"mobile": {"facts": {"focus_found": True, "focus_overflow": [{"el": "CSV"}]}}},
                                    {"mobile": {"facts": {"focus_found": True, "focus_overflow": [{"el": "CSV"}]}}})
    assert same == []


def test_bedrock_vision_payload_is_one_call_with_images_and_temperature_one(monkeypatch):
    import types

    import litellm
    seen = []

    def fake(**kw):
        seen.append(kw)
        msg = types.SimpleNamespace(content='{"findings": [], "does_what_asked": "yes", "summary": "ok"}')
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)],
                                     usage=types.SimpleNamespace(prompt_tokens=7000, completion_tokens=300))
    monkeypatch.setattr(litellm, "completion", fake)
    text, i, o = visual.bedrock_vision("bedrock/global.anthropic.claude-sonnet-5-5", "rubric", [("AFTER desktop", b"png1"), ("AFTER mobile", b"png2")])
    assert len(seen) == 1 and seen[0]["model"] == "bedrock/global.anthropic.claude-sonnet-5-5"
    assert seen[0]["temperature"] == 1.0
    parts = seen[0]["messages"][0]["content"]
    assert sum(1 for p in parts if p["type"] == "image_url") == 2 and parts[-1]["text"] == "rubric"
    assert (i, o) == (7000, 300) and "findings" in text
    assert 0.01 < visual.cost_usd(visual.DEFAULT_MODEL, 7000, 300) < 0.05

def test_a_page_that_stops_opening_is_caught_and_refused_login_costs_nothing(tmp_path):
    m = visual.measured_findings({"desktop": {"redirected": "/", "facts": {"text_len": 0}}},
                                 {"desktop": {"facts": {"text_len": 3400}}})
    assert m and m[0]["severity"] == "high" and "does not open any more" in m[0]["what"]
    fp = tmp_path / "a.png"
    fp.write_bytes(b"png")
    shots = [{"path": "/x", "side": side, "viewport": vp, "file": str(fp), "redirected": "/login", "facts": {}}
             for side in ("after", "before") for vp in ("desktop", "mobile")]
    shots += [{"path": "/y", "side": side, "viewport": vp, "file": str(fp),
               "facts": {"focus": "app-chart", "focus_found": False, "text_len": 900}}
              for side in ("after", "before") for vp in ("desktop", "mobile")]
    call, calls = _fake_call([{"findings": [], "does_what_asked": "yes", "summary": "s"}])
    out = visual.review({"status": visual.CAPTURED, "routes": [{"path": "/x"}, {"path": "/y"}], "shots": shots},
                        request_text="x", goals=[], call=call)
    assert calls == [] and out["status"] == visual.NOT_RUN
    assert "login was not accepted" in out["pages"][0]["summary"] and "<app-chart> is not shown" in out["pages"][1]["summary"]
