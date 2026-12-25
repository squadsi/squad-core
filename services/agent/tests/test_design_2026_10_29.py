"""Phase 4 design (2026-10-29, Acme Funnels forensics §2.6–2.7, §4): the parent's REAL
design-system files (initiatives/design_sources.py) and the automatic design check after each UI
step (initiatives/design_check.py; browser DESIGN_PROBE; front-only stack runner)."""
import asyncio
import json

from initiatives import design_check as dc
from initiatives import design_sources as ds

ANGULAR = json.dumps({"projects": {"app": {"architect": {"build": {"options": {"styles": [
    "src/design-system/tokens.css", "src/design-system/admin-colors.generated.css",
    "src/assets/css/bootstrap.css", "./node_modules/tippy.js/dist/tippy.css", "src/styles.scss"]}}}}}})
SHEET = ("| Selector | Inputs |\n|---|---|\n| \x60app-form-field\x60 | label |\n| \x60app-modal\x60 | open |\n"
         "| \x60app-page-header\x60 | title |\n| \x60button[dsButton], a[dsButton]\x60 | variant |\n")
PARENT_FILES = [
    "src/app/core/services/theme.service.ts", "src/app/shared/ui/accordion/accordion.component.ts",
    "src/design-system/admin-colors.generated.css", "tailwind.config.js",
    "MD_files/agents/tokens.md", "MD_files/agents/ds-components.md", "MD_files/agents/examples.md",
    "src/app/views/global/header/header.component.ts",
    "src/app/views/admin/page-edit/sidebar/sidebar.component.ts",
    "src/app/shared/components/navbar-search/navbar-search.component.ts",
    "ACA.API/wwwroot/theme1.html"] + [f"src/app/shared/ui/c{i}/c{i}.component.ts" for i in range(8)]
PARENT_CONTENTS = {
    "angular.json": ANGULAR, "MD_files/agents/ds-components.md": SHEET,
    "src/design-system/admin-colors.generated.css":
        ':root[data-platform="dashboard"] { --color-action-primary-bg: #6E2BA1; }',
    "tailwind.config.js": "module.exports = { prefix: 'tw-' }",
    "src/index.html": '<html lang="ar" dir="rtl"><link href="https://fonts.googleapis.com/css2?'
                      'family=Readex+Pro:wght@400" rel="stylesheet">'}


def _parent():
    p = ds.resolve("Acme Main App", PARENT_FILES, PARENT_CONTENTS)
    p["vars_needed"] = dc.needed_vars(PARENT_CONTENTS, p)
    return p


def test_resolve_finds_the_real_files_not_themes_or_accordions():
    p = _parent()
    assert p["has_design_system"]
    assert p["tokens"][0] == "src/design-system/tokens.css"            # from angular.json styles
    assert p["generated"] == ["src/design-system/admin-colors.generated.css"]
    assert p["root_attr"] == 'data-platform="dashboard"'
    assert p["tailwind"] == ["tailwind.config.js"] and p["tailwind_prefix"] == "tw-"
    assert p["components_dir"] == "src/app/shared/ui" and p["components_count"] >= 8
    assert {"app-form-field", "app-modal", "app-page-header", "dsButton"} <= set(p["selectors"])
    assert p["docs"][:2] == ["MD_files/agents/ds-components.md", "MD_files/agents/tokens.md"]
    assert p["shell"] == ["src/app/views/global/header/header.component.ts"]   # no page-edit / search
    assert p["font"] == "Readex Pro" and p["dir"] == "rtl" and p["lang"] == "ar"
    assert not any("bootstrap" in s or "tippy" in s for s in p["stylesheets"])
    flat = json.dumps({k: v for k, v in p.items() if k != "skipped"})
    assert "theme.service" not in flat and "accordion" not in flat and "theme1.html" not in flat
    assert any("theme.service" in s for s in p["skipped"])
    assert p["vars_needed"] == ["--color-action-primary-bg"]


def test_backend_with_only_website_themes_is_no_source():
    p = ds.resolve("Acme Backend V1", ["ACA.API/wwwroot/theme1.html", "ACA.API/Program.cs"], {})
    assert not p["has_design_system"] and p["skipped"]


def test_card_lines_arabic_and_owner_correction():
    p = _parent()
    ar = "\n".join(ds.card_lines([p], "ar"))
    assert "🎨 مصادر نظام التصميم" in ar and "admin-colors.generated.css" in ar
    assert "data-platform" in ar and "مصادر التصميم: + مسار" in ar
    corr = ds.parse_correction("بدي هيك. مصادر التصميم: + src/design-system/extra.css, - tailwind.config.js")
    assert corr == {"add": ["src/design-system/extra.css"], "remove": ["tailwind.config.js"]}
    q = ds.apply_correction(p, corr)
    assert "src/design-system/extra.css" in q["tokens"] and q["tailwind"] == [] and q["corrected"]
    assert ds.parse_correction("design sources: src/app/shared/ui2")["add"] == ["src/app/shared/ui2"]


def test_render_prompt_names_every_stylesheet():
    from initiatives import design_inherit as di
    blk = di.render([{"id": 151, "title": "نظام التصميم يُنسخ من Main App"}], [_parent()])
    assert "admin-colors.generated.css" in blk and "src/design-system/tokens.css" in blk
    assert "app shell" in blk and "hand-rolled" in blk


CHILD = {
    "angular.json": json.dumps({"projects": {"f": {"architect": {"build": {"options": {
        "styles": ["src/design-system/tokens.css", "src/styles.scss"]}}}}}}),
    "src/index.html": '<html lang="ar" dir="rtl" data-platform="dashboard"><link href="https://'
                      'fonts.googleapis.com/css2?family=Readex+Pro" rel="stylesheet">',
    "src/app/app.ts": "@Component({selector: 'app-root', template: \x60<router-outlet />\x60})",
    "src/app/funnels/funnels.component.ts":
        "@Component({template: \x60<h1 class=\"ff-page__title\">القمعات</h1>"
        "<input [(ngModel)]=\"name\" /><button dsButton variant=\"primary\">Create funnel</button>\x60})",
    "src/app/funnels/add-step-dialog.component.ts":
        "@Component({template: \x60<app-custom-dialog-shell><select></select></app-custom-dialog-shell>\x60})",
    "src/app/shared/ui/dialog/custom-dialog-shell.component.ts": "@Component({template: \x60<div role=\"dialog\"></div>\x60})",
}


def test_static_flags_the_funnelsfront_defects():
    v = {x["check"]: x for x in dc.static_problems(CHILD, _parent(), arabic=True)}
    assert "admin-colors.generated.css" in v["stylesheets"]["en"] and "dsButton" in v["stylesheets"]["en"]
    comps = [x for x in dc.static_problems(CHILD, _parent()) if x["check"] == "components"]
    texts = " ".join(c["en"] for c in comps)
    assert "app-form-field" in texts and "app-modal" in texts and "app-page-header" in texts
    assert "no app shell" in v["shell"]["en"]
    assert any("Create funnel" in e for e in v["i18n"]["evidence"])
    assert "rtl_font" not in v


def test_static_passes_a_conforming_front():
    good = dict(CHILD)
    good["angular.json"] = json.dumps({"projects": {"f": {"architect": {"build": {"options": {
        "styles": ["src/design-system/tokens.css", "src/design-system/admin-colors.generated.css",
                   "src/styles.scss"]}}}}}})
    good["src/app/app.ts"] = "@Component({template: \x60<app-header></app-header><router-outlet />\x60})"
    good["src/app/funnels/funnels.component.ts"] = (
        "@Component({template: \x60<app-page-header title=\"القمعات\"></app-page-header>"
        "<app-form-field label=\"الاسم\"><input /></app-form-field>"
        "<button dsButton variant=\"primary\">إنشاء قمع</button>\x60})")
    del good["src/app/funnels/add-step-dialog.component.ts"]
    del good["src/app/shared/ui/dialog/custom-dialog-shell.component.ts"]
    assert dc.static_problems(good, _parent()) == []


def test_static_only_touched_files_for_components():
    v = dc.static_problems(CHILD, _parent(), touched=["src/app/app.ts"])
    assert not [x for x in v if x["check"] in ("components", "i18n")]
    assert [x for x in v if x["check"] == "stylesheets"]          # app-level, always


def _page(path, **d):
    base = {"dir": "rtl", "lang": "ar", "bodyFont": "\"Readex Pro\", sans-serif",
            "bodyColor": "rgb(43, 42, 48)", "dsVars": 120, "vars": {}, "shell": {}, "latin": [],
            "buttons": []}
    return {"path": path, "design": {**base, **d}}


def test_runtime_flags_unstyled_buttons_shell_and_english():
    pages = [_page("/funnels", vars={"--color-action-primary-bg": ""}, latin=["Create funnel"],
                   buttons=[{"text": "Create funnel", "bg": "rgba(0, 0, 0, 0)",
                             "border": "1px solid rgba(0, 0, 0, 0)", "color": "rgb(43, 42, 48)"},
                            {"text": "رجوع", "bg": "rgba(0, 0, 0, 0)",
                             "border": "1px solid rgba(0, 0, 0, 0)", "color": "rgb(110, 43, 161)"}])]
    v = {x["check"]: x for x in dc.runtime_problems(pages, _parent(),
                                                     vars_needed=["--color-action-primary-bg"])}
    assert "1/2 button(s) unstyled" in v["rendered_buttons"]["evidence"][0]     # ghost not flagged
    assert "--color-action-primary-bg" in v["rendered_buttons"]["evidence"][-1]
    assert v["rendered_shell"]["evidence"] == ["/funnels"]
    assert "Create funnel" in v["rendered_i18n"]["evidence"][0]


def test_runtime_passes_styled_page_with_shell():
    pages = [_page("/funnels", vars={"--color-action-primary-bg": "#6E2BA1"},
                   shell={"header": True}, buttons=[{"text": "إنشاء", "bg": "rgb(101, 57, 141)",
                                                     "border": "1px solid rgba(0, 0, 0, 0)",
                                                     "color": "rgb(255, 255, 255)"}])]
    assert dc.runtime_problems(pages, _parent(), vars_needed=["--color-action-primary-bg"]) == []


def test_owner_card_arabic_with_shots_and_not_run_line():
    v = dc.static_problems(CHILD, _parent())
    en, ar = dc.card("صفحة القمعات", v, ["https://squad.example.com/api/goal-run/shot/x/01.png?t=1"],
                     ran=False, lang="ar")
    assert ar.startswith("🎨 الخطوة «صفحة القمعات» ما خلصت") and "📸 الصور:" in ar
    assert "ما قدر Squad يشغّل الواجهة" in ar and "🔧 صلّحها" in ar
    assert "NOT done" in en


def test_front_only_plan_has_catch_all_mock_and_design_probe(tmp_path, monkeypatch):
    from v2.goal_run import stack
    (tmp_path / "front").mkdir()
    monkeypatch.setattr(stack, "classify", lambda d: {"kind": "front", "framework": "angular"})
    monkeypatch.setattr(stack, "front_plan", lambda d, f, api: {"build": "npx ng build",
                                                               "patches": [], "env": {}, "dist": ""})
    monkeypatch.setattr(stack, "token_storage", lambda d: {"kind": "sessionStorage", "key": "tok"})
    monkeypatch.setattr(stack, "front_routes", lambda d, limit=6: ["/", "/funnels"])
    plan = dc.front_only_plan(str(tmp_path), "front", host="builder", base_port=47900,
                              parent=_parent(), vars_needed=["--color-action-primary-bg"])
    assert plan["stack"]["back"] is None and plan["stack"]["mock"]["catch_all"] is True
    assert plan["flow"]["design"]["vars"] == ["--color-action-primary-bg"]
    assert plan["flow"]["storage"]["value"].count(".") == 2


def test_stack_runner_mock_catch_all_cors(tmp_path):
    import importlib.util
    import os
    import sys
    import threading
    import urllib.request
    spec = importlib.util.spec_from_file_location(
        "sr", os.path.join(os.path.dirname(dc.__file__), "..", "v2", "goal_run", "stack_runner.py"))
    old = sys.argv
    sys.argv = ["x", "plan.json", str(tmp_path)]
    try:
        sr = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sr)
    finally:
        sys.argv = old
    sr.MockHandler.routes, sr.MockHandler.catch_all = [], True
    srv = sr.TServer(("127.0.0.1", 0), sr.MockHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        r = urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/funnels",
                                                          headers={"Origin": "http://x"}))
        assert r.status == 200 and json.loads(r.read()) == []
        assert r.headers["Access-Control-Allow-Origin"] == "http://x"
    finally:
        srv.shutdown()


def test_constraints_schedule_design_check_for_ui_steps(monkeypatch):
    from initiatives import constraints as cs
    cons = [{"kind": "design_system", "id": 151, "text": "نظام التصميم يُنسخ من Main App"}]
    ui = {"id": 60, "repo": "Funnels Front", "title": "صفحة قائمة القمعات", "brief": ""}
    be = {"id": 58, "repo": "FunnelsBack", "title": "GET funnels", "brief": ""}
    assert cs.needs_design_check(ui, cons) and not cs.needs_design_check(be, cons)
    seen = {}

    class DQ:
        @staticmethod
        def enqueue(job, payload, **kw):
            seen.update(job=job, payload=payload, key=kw["idempotency_key"])
            return {"id": "aj_1"}
    import sys
    import types
    mod = types.ModuleType("job_queue.durable")
    mod.enqueue = DQ.enqueue
    monkeypatch.setitem(sys.modules, "job_queue.durable", mod)
    import job_queue
    monkeypatch.setattr(job_queue, "durable", mod, raising=False)
    assert cs.schedule_design_check("t", "i", {**ui, "pr_urls": ["https://github.com/a/b/pull/6"]}) == "aj_1"
    assert seen["job"] == dc.JOB and seen["key"].startswith("initiative.design_check:60:")


def test_run_job_blocks_step_with_screenshots(monkeypatch):
    from initiatives import constraints as cs
    from initiatives import design_inherit, design_sources, plan_store, store
    monkeypatch.setattr(store, "get", lambda t, i: {"id": i, "charter_json": {"kickoff": {"lang": "ar"}}})
    monkeypatch.setattr(plan_store, "epic_spec", lambda t, i: {
        "id": i, "epic_id": 5, "status": "pr_open", "title": "صفحة القمعات",
        "repo": "Funnels Front", "brief": "b", "pr_urls": ["https://github.com/a/b/pull/6"]})
    monkeypatch.setattr(design_inherit, "requirement", lambda t, i: [{"id": 151}])
    monkeypatch.setattr(design_sources, "resolve_for", lambda *a, **k: [_parent()])

    async def chk(*a, **k):
        return {"ok": False, "ran": True, "shots": ["https://x/s1.png"],
                "violations": dc.static_problems(CHILD, _parent())}
    monkeypatch.setattr(dc, "check_step", chk)
    events, blocked = [], []
    monkeypatch.setattr(plan_store, "event", lambda e, k, d: events.append((k, d)))

    async def block(t, ini, es, viol, en, ar, **kw):
        blocked.append((viol, ar, kw))
        return {"held": True}
    monkeypatch.setattr(cs, "block_step", block)
    asyncio.run(dc.run_job({"payload": {"tenant_id": "t", "initiative_id": "i", "epic_spec": 60}},
                           None))
    assert events[0][0] == dc.EVENT and events[0][1]["prs"] == ["https://github.com/a/b/pull/6"]
    viol, ar, kw = blocked[0]
    assert "📸 الصور: https://x/s1.png" in ar and kw["extra"]["design_shots"] == ["https://x/s1.png"]
    assert {v["check"] for v in viol} >= {"stylesheets", "components", "shell", "i18n"}
