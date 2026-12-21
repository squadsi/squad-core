"""Design-system inheritance (2026-10-28, Alex / Acme Funnels goal 1).

A project whose ACTIVE decision says "the design system is copied from the Main
App" must carry it plan -> check-in -> every UI step. Goal 1 shipped a placeholder
styles.scss because nothing enforced the decision after the replans.
"""
import asyncio

import pytest

from initiatives import design_inherit as di
from initiatives import execution, gates
from initiatives import plan as pl

D151 = {"id": 151, "decision_type": "charter_item", "outcome": None,
        "title": "نظام التصميم يُنسخ من Main App وBackend V1 ليبدو المنتج مثلهما"}
D_EN = {"id": 9, "title": "Reuse the design system of the Main App", "outcome": ""}
D_OTHER = {"id": 154, "title": "المستخدمين الأساسيين: أصحاب الأكمي", "outcome": None}
D_FEATURE = {"id": 7, "title": "Feature design review before building", "outcome": ""}


def _plan(titles, *, ui=True, first_specs=None):
    ms = [{"title": t, "outcome": t, "acceptance": ["ok"], "spec_estimate": 6}
          for t in titles]
    ms[0]["specs"] = first_specs or []
    return {"features": [{"title": "F", "goal": "g", "milestones": ms}], "assumptions": []}


# ── requirement detection ───────────────────────────────────────────────

def test_design_decisions_arabic_and_english():
    assert di.design_decisions([D_OTHER, D151, D_EN]) == [D151, D_EN]  # newest (highest id) first


def test_other_decisions_and_feature_design_are_not_design_system():
    assert di.design_decisions([D_OTHER, D_FEATURE]) == []


def test_mentioned_repos_picks_distinctive_names():
    names = ["Acme Main App", "Acme Backend V1", "FunnelsBack", "Funnels Front",
             "Acme AI Project"]
    got = di.mentioned_repos(names, D151["title"])
    assert "Acme Main App" in got and "Acme Backend V1" in got
    assert "Funnels Front" not in got and "Acme AI Project" not in got


# ── UI step detection ───────────────────────────────────────────────────

@pytest.mark.parametrize("repo,title,expected", [
    ("Funnels Front", "هيكل Angular", True),
    ("FunnelsBack", "التحقق من JWT", False),
    ("FunnelsBack", "Add a page component", False),   # backend repo never UI
    ("", "Build the login page component", True),
    ("", "Add EF Core migration", False),
])
def test_is_ui_spec(repo, title, expected):
    assert di.is_ui_spec(repo, title, "") is expected


# ── spec / plan validators ──────────────────────────────────────────────

def _spec(title, repo="Funnels Front", brief=""):
    return {"title": title, "repo": repo, "brief": brief}


def test_ui_milestone_without_design_step_fails():
    specs = [_spec("Angular scaffold"), _spec("Funnels list page")]
    assert "no design-system step" in di.spec_problems(specs)[0]


def test_ui_milestone_with_design_step_first_passes():
    specs = [_spec("Import the parent design system (tokens, fonts, RTL)"),
             _spec("Angular scaffold"), _spec("Funnels list page")]
    assert di.spec_problems(specs) == []


def test_design_step_after_first_ui_step_fails():
    specs = [_spec("Angular scaffold"), _spec("Design tokens import")]
    assert "must come before" in di.spec_problems(specs)[0]


def test_backend_only_milestone_needs_no_design_step():
    specs = [_spec("Auth middleware", "FunnelsBack"), _spec("List endpoint", "FunnelsBack")]
    assert di.spec_problems(specs) == []


def test_plan_without_design_anywhere_fails_with_decision_active():
    plan = _plan(["Sign in", "Create funnel"],
                 first_specs=[_spec("Auth middleware", "FunnelsBack"),
                              _spec("List endpoint", "FunnelsBack"),
                              _spec("Create endpoint", "FunnelsBack")])
    errs = di.plan_problems(plan)
    assert any("never mentions the design system" in e for e in errs)


def test_replan_that_dropped_the_design_milestone_is_caught():
    # plan #199 (the live one): 2 features, no design milestone, UI first step
    plan = _plan(["Secure foundation", "Create funnel with Magic Block"],
                 first_specs=[_spec("Remove private funnel DB", "FunnelsBack"),
                              _spec("Angular scaffold with login", "Funnels Front"),
                              _spec("Funnels list page", "Funnels Front")])
    assert di.plan_problems(plan)


def test_plan_with_design_milestone_passes():
    plan = _plan(["Design system matching the product", "Sign in"],
                 first_specs=[_spec("Import design tokens, fonts, RTL"),
                              _spec("Angular scaffold"), _spec("Funnels list page")])
    assert di.plan_problems(plan) == []


def test_empty_plan_is_not_judged():
    assert di.plan_problems({"features": []}) == []


# ── prompt block ────────────────────────────────────────────────────────

def test_render_names_source_decision_and_rules():
    # 2026-10-29 phase 4: the sources are the resolved REAL files (design_sources.resolve)
    from initiatives import design_sources as ds
    src = ds.resolve("Acme Main App", ["src/design-system/tokens.css"], {})
    out = di.render([D151], [src])
    assert "#151" in out and "READ-ONLY" in out and "tokens.css" in out
    assert "placeholder" in out and "RTL" in out


def test_render_empty_without_requirement():
    assert di.render([], []) == ""


# ── DB-backed with fakes ────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _clean_cache():
    di.clear_cache()
    yield
    di.clear_cache()


def test_block_uses_active_decision_and_any_role_repo(monkeypatch):
    from initiatives import kickoff_context as kc
    from initiatives import memory, store
    monkeypatch.setattr(memory, "active_decisions", lambda t, i, limit=300: [D151, D_OTHER])
    # the parent repos are linked as TARGET (role None = all) in the live project
    monkeypatch.setattr(store, "initiative_repos",
                        lambda t, i, role="target": [
                            {"project_id": "p_main", "repo_name": "Acme Main App",
                             "role": "target"},
                            {"project_id": "p_ff", "repo_name": "Funnels Front",
                             "role": "target"}])
    monkeypatch.setattr(store, "tenant_repos", lambda t: [
        {"project_id": "p_main", "name": "Acme Main App"},
        {"project_id": "p_ff", "name": "Funnels Front"}])
    assert kc   # (pre-phase-4 the kickoff atlas facts were used — first alphabetical hits)
    from initiatives import design_sources as ds
    monkeypatch.setattr(ds, "repo_index", lambda t, pid: (
        (["src/design-system/tokens.css", "src/app/core/services/theme.service.ts"], {})
        if pid == "p_main" else (["src/main.ts", "src/app/app.ts"], {})))
    out = di.block("t", "i")
    assert out["decision_ids"] == [151] and out["sources"] == ["Acme Main App"]
    assert "tokens.css" in out["block"]


def test_block_empty_without_design_decision(monkeypatch):
    from initiatives import memory
    monkeypatch.setattr(memory, "active_decisions", lambda t, i, limit=300: [D_OTHER])
    assert di.block("t", "i")["block"] == ""


def test_block_never_raises(monkeypatch):
    from initiatives import memory

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(memory, "active_decisions", boom)
    assert di.block("t", "i")["block"] == ""


def test_spec_block_only_for_ui_steps(monkeypatch):
    monkeypatch.setattr(di, "block", lambda t, i: {"block": "DESIGN SYSTEM x"})
    assert di.spec_block("t", "i", {"repo": "Funnels Front", "title": "Scaffold"})
    assert di.spec_block("t", "i", {"repo": "FunnelsBack", "title": "JWT"}) == ""


# ── wiring ──────────────────────────────────────────────────────────────

def test_validate_adds_design_errors_only_when_flagged():
    plan = _plan(["Sign in", "Create"],
                 first_specs=[_spec("Angular scaffold"), _spec("List page"),
                              _spec("Create form")])
    base = gates._validate(plan, {}, {"design": False})
    flagged = gates._validate(plan, {}, {"design": True})
    assert not any("design" in e.lower() for e in base["errors"])
    assert flagged["ok"] is False and any("design" in e.lower() for e in flagged["errors"])


def test_prepare_injects_design_block_into_ui_step_brief(monkeypatch):
    monkeypatch.setattr(di, "block", lambda t, i: {"block": "DESIGN SYSTEM (binding) x"})
    from initiatives import architecture, memory, plan_store, vibe
    monkeypatch.setattr(memory, "select", lambda *a, **k: {"block": "", "ids": [], "tokens": 0,
                                                            "decisions": []})
    monkeypatch.setattr(memory, "check_contradiction", lambda *a, **k: {})
    monkeypatch.setattr(architecture, "binding_line", lambda t, i: "")
    monkeypatch.setattr(vibe, "block", lambda *a, **k: {"block": ""})
    monkeypatch.setattr(plan_store, "event", lambda *a, **k: None)
    ini = {"id": "i", "name": "P"}
    ui = {"id": 1, "epic_id": 1, "title": "Angular scaffold", "repo": "Funnels Front",
          "brief": "scaffold"}
    be = {"id": 2, "epic_id": 1, "title": "JWT", "repo": "FunnelsBack", "brief": "jwt"}
    out_ui = asyncio.run(execution.prepare("t", ini, {"outcome": "g", "specs": []}, ui))
    out_be = asyncio.run(execution.prepare("t", ini, {"outcome": "g", "specs": []}, be))
    assert "DESIGN SYSTEM (binding)" in out_ui["brief"]
    assert "DESIGN SYSTEM" not in out_be["brief"]


def test_auth_token_step_is_not_a_design_step():
    specs = [_spec("Store the auth token after login", brief="save the JWT token in memory"),
             _spec("Funnels list page")]
    assert "no design-system step" in di.spec_problems(specs)[0]
