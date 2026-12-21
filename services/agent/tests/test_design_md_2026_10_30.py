"""DESIGN.md (2026-10-30) — built from the repo CLONE at the indexed commit.

Prod 10-29: build_design_md(proj_dir) scanned the project-FILES dir (never the code) →
0 DESIGN.md for any project; a Funnels Front step never saw tokens.css /
admin-colors.generated.css (+ data-platform="dashboard"), the shared UI library or the
app shell. Every test pins one part of the fix.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

_AGENT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_AGENT))

COMPS = ("button", "form-field", "modal", "page-header", "table", "empty-state", "card")


def _git_repo(root: Path, files: dict) -> Path:
    for rel, txt in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(txt, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x"], cwd=root, check=True)
    return root


def _main_app(tmp_path: Path) -> Path:
    files = {
        "package.json": json.dumps({"dependencies": {"@angular/core": "^22.1.2", "@ngx-translate/core": "^15",
                                                      "bootstrap": "^5"},
                                    "devDependencies": {"tailwindcss": "^3.4.18"}}),
        "angular.json": json.dumps({"projects": {"app": {"architect": {"build": {"options": {"styles": [
            "src/design-system/tokens.css", "src/design-system/admin-colors.generated.css",
            "src/assets/css/bootstrap.css", "src/assets/css/rtl.css", "src/styles.scss"]}}}}}}),
        "src/index.html": '<!doctype html><html lang="ar" dir="rtl"><head><link href="https://fonts.googleapis.com/'
                          'css2?family=Readex+Pro:wght@300;400&display=swap" rel="stylesheet"></head><body></body></html>',
        "src/design-system/tokens.css": ":root{--ds-brand-50:#F8F3FF;--ds-space-4:16px;--ds-radius-md:8px;"
                                        "--ds-font-family-sans:'Readex Pro', sans-serif;}",
        "src/design-system/admin-colors.generated.css": '/* generated */\n:root[data-platform="dashboard"]{'
                                                        "--color-action-primary-bg:#65398D;--color-text-primary:#111;}",
        "src/assets/css/bootstrap.css": ".btn{}", "src/assets/css/rtl.css": "[dir=rtl] .x{}",
        "src/styles.scss": "body{margin:0}",
        "tailwind.config.js": "module.exports = { prefix: 'tw-', darkMode: 'class', theme: { extend: { colors: "
                              "{ brand: 'var(--ds-brand-50)' } } } };",
        "MD_files/agents/ds-components.md": "| a | b |\n| " + " | ".join("\x60app-%s\x60" % c for c in COMPS)
                                            + " |\n[dsButton]\n",
        "MD_files/agents/tokens.md": "# tokens",
        "src/app/views/global/header/header.component.ts": "@Component({selector: 'app-header'})",
        "src/app/views/global/nav-header/nav-header.component.ts": "@Component({selector: 'app-nav-header'})",
        "src/app/views/admin/admin.component.ts": "document.documentElement.setAttribute('data-platform', 'dashboard');",
        "src/app/core/services/direction.service.ts": "document.documentElement.dir = 'rtl';",
        "src/app/core/services/theme.service.ts": "export class ThemeService {}",
        "src/assets/i18n/ar.json": "{}", "src/assets/i18n/en.json": "{}",
        "Api/Controllers/X.cs": "class X {}",
    }
    for c in COMPS:
        files[f"src/app/shared/ui/{c}/{c}.component.ts"] = "@Component({selector: 'app-%s', template: ''})" % c
    files["src/app/shared/ui/button/ds-button.directive.ts"] = "@Directive({selector: '[dsButton]'})"
    return _git_repo(tmp_path / "acmeapp", files)


def test_front_repo_design_md_names_every_real_design_file(tmp_path):
    from indexer import design_md as dm
    content, facts = dm.build(_main_app(tmp_path), "acmeapp", "Acme Main App")
    assert facts["front"] and facts["framework"] == "Angular"
    for needle in ("src/design-system/tokens.css", "src/design-system/admin-colors.generated.css",
                   'data-platform="dashboard"', "src/app/views/admin/admin.component.ts",   # where the attr is set
                   "Readex Pro", "RTL", "src/app/core/services/direction.service.ts",
                   "src/app/shared/ui", "app-modal", "app-form-field", "dsButton",
                   "src/app/views/global/header/header.component.ts", "tw-",
                   "src/assets/i18n/ar.json", "src/assets/i18n/en.json", "MD_files/agents/ds-components.md"):
        assert needle in content, needle
    # stylesheet ORDER from angular.json, vendor marked
    order = [o["path"] for o in facts["styles"]["order"]]
    assert order.index("src/design-system/tokens.css") < order.index("src/design-system/admin-colors.generated.css") \
        < order.index("src/styles.scss")
    assert "src/assets/css/bootstrap.css" + chr(96) + " (vendor)" in content
    # rules come first (the prompt block is the head of the file), theme service never offered
    assert content.index("## Rules") < content.index("## Global stylesheets") < content.index("## Shared UI")
    assert "theme.service.ts" not in content.split("## Not the design system")[0]
    assert "never <input>/<select>/<textarea>" in content and "never <button>" in content


def test_backend_repo_gets_no_design_md_and_is_marked_backend(tmp_path, monkeypatch):
    from indexer import design_md as dm
    monkeypatch.setenv("SQ_DESIGN_MD_STATE_DIR", str(tmp_path / "state"))
    repo = _git_repo(tmp_path / "v1API", {"MAS.APII/Controllers/ReportsController.cs": "class R {}",
                                          "MAS.APII/MAS.APII.csproj": "<Project/>",
                                          "MAS.APII/wwwroot/css/site.css": ":root{--x:#fff}"})
    writes = []
    import workspace.store as store
    monkeypatch.setattr(store, "write_file", lambda *a, **k: writes.append(a))
    content, facts = dm.build(repo, "v1API")
    assert content == "" and not facts["front"]
    res = dm.build_repo("proj_v1", {"name": "Backend v1"}, "v1API", repo, tenant_id="tenant_b")
    assert res["status"] == "backend" and writes == []
    assert dm.read_state("proj_v1", "v1API")["kind"] == "backend"


def test_build_repo_stores_a_stamped_file_and_state(tmp_path, monkeypatch):
    from indexer import design_md as dm
    from indexer import vibe_stamp as vs
    monkeypatch.setenv("SQ_DESIGN_MD_STATE_DIR", str(tmp_path / "state"))
    repo = _main_app(tmp_path)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    stored = {}
    import workspace.store as store
    monkeypatch.setattr(store, "write_file", lambda t, s, p, f, c, **k: stored.update({(t, s, p, f): c}))
    res = dm.build_repo("proj_main", {"name": "Acme Main App"}, "acmeapp", repo, tenant_id="tenant_a")
    assert res["status"] == "built" and res["summary"]["components"] == len(COMPS)
    body = stored[("tenant_a", "project", "proj_main", "DESIGN.md")]
    assert vs.parse(body) == {"acmeapp": sha[:8]}
    assert vs.freshness(body, {"acmeapp": sha[:8]})[0] == "fresh"
    st = dm.read_state("proj_main", "acmeapp")
    assert st["kind"] == "front" and st["sha"] == sha and st["summary"]["root_attr"] == 'data-platform="dashboard"'


def test_legacy_panel_without_a_ds_gets_its_real_styles(tmp_path):
    """Old Angular admin panel: no tokens dir, CSS vars in styles.scss, tailwind theme colours,
    Material + Bootstrap, reusable components under views/components."""
    from indexer import design_md as dm
    files = {
        "package.json": json.dumps({"dependencies": {"@angular/core": "^15.2", "@angular/material": "^15",
                                                      "bootstrap": "^4", "@ngx-translate/core": "^14"}}),
        "angular.json": json.dumps({"projects": {"p": {"architect": {"build": {"options": {"styles": [
            "node_modules/bootstrap/dist/css/bootstrap.min.css",
            "src/assets/bower_components/dropzone/dist/dropzone.css", "src/styles.scss"]}}}}}}),
        "src/index.html": "<html><head><link href='https://fonts.googleapis.com/css?family=Rubik:300,400'></head></html>",
        "src/styles.scss": ":root{--ui-1:#17161b;--ui-2:#747376;--border-color:#d8d6de;--brand-font:'DINNextLTArabic';}",
        "tailwind.config.js": "module.exports = { prefix: 'tw-', theme: { extend: { colors: { primary: "
                              "'var(--PrimaryMainColor)', ui: { 1: 'var(--ui-1)' } }, fontFamily: { brand: "
                              "['DINNextLTArabic', 'sans-serif'] } } } };",
        "src/app/core/services/system.service.ts": "document.documentElement.style.setProperty('--PrimaryMainColor', c);"
                                                    " link.href = 'assets/css/rtl.css';",
        "src/app/core/i18n/ar.ts": "x", "src/app/core/i18n/en.ts": "x",
        "src/app/views/x/x.component.html": '<mat-card></mat-card><button class="btn btn-primary"></button>',
    }
    for c in ("header", "topbar", "sidebar-menu", "loader", "pager", "confirm"):
        files[f"src/app/views/components/{c}/{c}.component.ts"] = "@Component({selector: 'app-%s'})" % c
    content, facts = dm.build(_git_repo(tmp_path / "Panel", files), "Panel", "Admin Panel")
    for needle in ("src/styles.scss", "--ui-", "tw-bg-primary", "DINNextLTArabic", "Rubik",
                   "src/app/views/components", "Angular Material", "Bootstrap",
                   "src/app/core/services/system.service.ts", "src/app/core/i18n/ar.ts",
                   "src/app/views/components/header/header.component.ts"):
        assert needle in content, needle
    assert "No shared design-system library" in content
    assert "dropzone.css" + chr(96) + " (vendor)" in content           # bower assets are not the design system


def test_prompt_block_is_capped_and_rules_first(monkeypatch, tmp_path):
    from indexer import design_md as dm
    content, _ = dm.build(_main_app(tmp_path), "acmeapp", "Main")
    big = content + "\n".join(f"- filler line {i}" for i in range(2000))
    blk = dm.prompt_block(big)
    assert len(blk) <= dm.cap() + 80 and blk.startswith("# DESIGN.md") and "## Rules" in blk
    monkeypatch.setenv("SQ_DESIGN_MD_CAP", "1200")
    assert len(dm.prompt_block(big)) <= 1200 + 80


def _loader_env(monkeypatch, design_text, mode="on"):
    import best_practices.loaders as L
    import workspace.store as store
    from indexer import vibe_stamp as vs
    from observability import brain_metrics as bm
    hits = []
    monkeypatch.setattr(bm, "hit", lambda *a, **k: hits.append((a, k)))
    body = vs.apply(design_text, {"acmeapp": "ab211fd5"})
    files = {("proj_front", "DESIGN.md"): body, ("proj_front", "CLAUDE.md"): "# front claude",
             ("proj_back", "CLAUDE.md"): "# back claude"}
    monkeypatch.setattr(store, "read_file", lambda t, s, p, f, **k: files.get((p, f), ""))
    monkeypatch.setattr(store, "read_file_meta", lambda *a, **k: None)
    monkeypatch.setattr(L, "_detect_framework_for_best_practices", lambda p: "")
    monkeypatch.setattr(vs, "current_shas", lambda pid: {"acmeapp": "ab211fd5"} if pid == "proj_front" else {})
    monkeypatch.setattr(L, "_vibe_memo_on", lambda t: False)
    return L, hits


FRONT = {"id": "proj_front", "name": "Acme Main App", "repos": {"acmeapp": "Acme/acmeapp"}}
BACK = {"id": "proj_back", "name": "Backend v1", "repos": {"v1API": "Example-Academy/v1API"}}


def test_ui_step_gets_the_block_backend_step_does_not(monkeypatch):
    L, hits = _loader_env(monkeypatch, "# DESIGN.md — Main\n## Rules — use these, never hand-roll\n1. tokens.css")
    ui = L._load_project_vibe_context(FRONT, "tenant_a", consumer="executor")
    assert "Acme Main App — DESIGN.md (built from the indexed commit acmeapp@ab211fd5 — fresh)" in ui
    assert ui.index("— DESIGN.md") < ui.index("— CLAUDE.md")          # first, survives the executor's slice
    back = L._load_project_vibe_context(BACK, "tenant_a", consumer="executor")
    assert "DESIGN.md" not in back and "# back claude" in back
    ref = L._load_project_vibe_context(FRONT, "tenant_a", design=False, consumer="analyzer_ref")
    assert "DESIGN.md" not in ref and "# front claude" in ref
    ops = [(a[0], a[1], k.get("stage"), (k.get("detail") or {}).get("reason")) for a, k in hits]
    assert ("design", "inject", "executor", None) in ops
    assert ("design", "skip", "executor", "no_design_md") in ops
    assert ("design", "skip", "analyzer_ref", "not_ui_step") in ops


def test_analyzer_context_reference_projects_never_carry_design(monkeypatch):
    _loader_env(monkeypatch, "# DESIGN.md — Main\n1. tokens.css")
    from v2.orchestration import spec_pipeline as sp
    ctx = sp._build_analyzer_context(user_message="fix the report endpoint", primary_project=BACK,
                                     tenant_id="tenant_a", other_projects=[FRONT])
    assert "DESIGN.md" not in ctx and "# back claude" in ctx and "# front claude" in ctx
    ctx = sp._build_analyzer_context(user_message="add a coupons page", primary_project=FRONT, tenant_id="tenant_a")
    assert "— DESIGN.md (" in ctx


def test_spec_gen_only_when_the_spec_touches_the_front_repo(monkeypatch):
    from indexer import design_md as dm
    assert dm.want_for_spec("ReportsController returns 500 on /api/report", FRONT) is False
    assert dm.want_for_spec("أضف صفحة الكوبونات", FRONT) is None          # UI words (AR)
    assert dm.want_for_spec("add a button to the coupons page", FRONT) is None
    assert dm.want_for_spec("in acmeapp the totals are wrong", FRONT) is None
    L, _ = _loader_env(monkeypatch, "# DESIGN.md — Main\n1. x")
    assert "DESIGN.md" not in L._load_project_vibe_context(FRONT, "tenant_a", spec_message="fix the SQL timeout")
    assert "— DESIGN.md (" in L._load_project_vibe_context(FRONT, "tenant_a", spec_message="new dashboard page")


def test_context_builder_builds_from_the_clone_not_the_project_dir():
    src = (_AGENT / "indexer/context_builder.py").read_text()
    assert "build_design_md(proj_dir" not in src and "indexer.design_md" in src


def test_design_sweep_marks_backend_by_index_without_cloning(tmp_path, monkeypatch):
    import asyncio

    from indexer import design_md as dm
    from job_queue import brain_sweeps as bs
    monkeypatch.setenv("SQ_DESIGN_MD_STATE_DIR", str(tmp_path / "state"))
    import job_queue.cron_lock as cl
    monkeypatch.setattr(cl, "try_acquire_cron_lock", lambda *a, **k: True)
    monkeypatch.setattr(bs, "_index_rows", lambda: [{"project_id": "proj_v1", "repo_name": "v1API", "tenant_id": "t",
                                                     "last_indexed_sha": "82fbd657aa", "indexed_at": "x"}])
    monkeypatch.setattr(dm, "backend_by_index", lambda pid: True)
    import identity.resolver as ir
    monkeypatch.setattr(ir, "load_json", lambda n: {})
    out = asyncio.run(bs.design_md_sweep())
    assert out["backend"] == 1 and dm.read_state("proj_v1", "v1API")["kind"] == "backend"
    assert bs._design_candidates() == []                       # verdict at the indexed commit → not again


def test_detect_front_by_package_or_config():
    from indexer import design_md as dm
    assert dm.detect_front(["package.json"], {"package.json": json.dumps({"dependencies": {"react": "18"}})})["front"]
    assert dm.detect_front(["web/next.config.js"], {})["framework"] == "Next.js"
    assert not dm.detect_front(["Api/Program.cs", "package.json"],
                               {"package.json": json.dumps({"devDependencies": {"gulp": "4"}})})["front"]


def test_brain_card_has_a_design_row():
    from api.ops_v2 import brain_health as bh
    rows = [{"project_id": "a", "repo": "acmeapp", "kind": "front", "freshness": "fresh"},
            {"project_id": "b", "repo": "v1API", "kind": "backend"}, {"project_id": "c", "repo": "x", "kind": ""}]
    metrics = [{"stage": "design.inject", "ok": True, "n": 5}, {"stage": "design.skip", "ok": True, "n": 9}]
    d = bh.design_shape(rows, metrics, metrics, stale_min=120)
    assert (d["front"], d["backend"], d["pending"], d["injections_24h"], d["skips_24h"]) == (1, 1, 1, 5, 9)
    assert d["status"] == "amber"
    page = (_AGENT.parents[1] / "apps/admin/src/app/(ops)/infra/indexing/page.tsx").read_text()
    assert '"design"' in page and "DESIGN.md (front repos)" in page
    from observability import brain_metrics as bm
    assert "design" in bm.SUBSYSTEMS
