"""test_finalize_pr_surface.py — FIX A: a spec that opened a PR ALWAYS
surfaces it, and a partial/failed spec reports what WAS built (+ PR link)
and what it couldn't finish — never a bare "failed" that buries the PR.

Regression anchor: spec_fb6330dad6f04071 (MCP-server request, 3 projects)
opened Example-Academy/b2bService#35, recorded on the spec row, then 3/11
todos hit planner_blocked and it ended `state=failed`. The customer was never
told the PR existed.
"""
from __future__ import annotations

from unittest.mock import patch

from v2.orchestration import finalize_pr_surface as fps
from v2.orchestration.spec_pipeline import _format_final_summary

# ── helpers ──────────────────────────────────────────────────────────────

def _ms(pr_url="", ok=True, project="Backend", project_id="proj_a",
        error="", **kw):
    return {
        "pr_url": pr_url, "ok": ok, "project_name": project,
        "project_id": project_id, "error": error,
        "files_changed": kw.pop("files", []),
        "milestone_id": kw.pop("milestone_id", "ms_x"),
        **kw,
    }


def _fakes(spec_pr="", milestones=None):
    """(get_spec, list_milestones_for_spec) doubles for collect_durable_prs."""
    def _get_spec(_sid):
        return {"pr_url": spec_pr}

    def _lmfs(_sid):
        return list(milestones or [])
    return _get_spec, _lmfs


PR35 = "https://github.com/Example-Academy/b2bService/pull/35"


# ── collect_durable_prs: union of spec-level + milestone-level ──────────────

def test_collect_union_spec_and_milestone_prs():
    gs, lm = _fakes(
        spec_pr=PR35,
        milestones=[
            {"pr_url": PR35, "project_id": "proj_b2b"},
            {"pr_url": "https://github.com/o/r/pull/2", "project_id": "proj_x"},
            {"pr_url": "", "project_id": "proj_blocked"},  # blocked → no PR
        ],
    )
    prs = fps.collect_durable_prs("s1", get_spec=gs, list_milestones_for_spec=lm)
    # Both real PRs present; the milestone attribution beats the spec-level "".
    assert prs[PR35] == "proj_b2b"
    assert prs["https://github.com/o/r/pull/2"] == "proj_x"
    assert len(prs) == 2


def test_collect_spec_pr_only_when_no_milestone_carries_it():
    gs, lm = _fakes(spec_pr=PR35, milestones=[{"pr_url": "", "project_id": "p"}])
    prs = fps.collect_durable_prs("s1", get_spec=gs, list_milestones_for_spec=lm)
    assert prs == {PR35: ""}


def test_collect_never_raises_on_db_error():
    def _boom(_):
        raise RuntimeError("db down")
    prs = fps.collect_durable_prs("s1", get_spec=_boom,
                                  list_milestones_for_spec=_boom)
    assert prs == {}


# ── (1) a FAILED spec WITH a pr_url surfaces the PR + honest partial ───────

def test_failed_spec_with_durable_pr_surfaces_it_and_reads_partial():
    # Reproduce spec_fb6330dad6f04071: the PR's project has ONLY failed rows.
    results = [
        _ms(ok=False, project="b2bService", project_id="proj_b2b",
            error="planner_blocked: couldn't localize the MCP server entrypoint"),
        _ms(ok=False, project="b2bService", project_id="proj_b2b",
            error="planner_blocked: transport wiring unclear"),
        _ms(ok=False, project="b2bService", project_id="proj_b2b",
            error="planner_blocked: tool registration ambiguous"),
    ]
    # BEFORE: 0 PRs represented → the summary would say "❌ Couldn't finish".
    assert fps._represented_prs(results) == set()

    n = fps.surface_durable_prs(results, {PR35: "proj_b2b"})
    assert n == 1
    # Exactly one failed row was CONVERTED to the PR-bearing success row; the
    # other two stay failed so the honest partial header still fires.
    ok_rows = [r for r in results if r.get("ok")]
    assert len(ok_rows) == 1 and ok_rows[0]["pr_url"] == PR35
    assert sum(1 for r in results if r.get("ok") is False) == 2

    with patch("v2.orchestration.spec_pipeline._milestone_customer_summary",
               return_value=""):
        out = _format_final_summary(results)
    assert PR35 in out                     # the PR link is surfaced
    assert "🔗 Review & merge:" in out
    assert "⚠️ Partly done" in out         # honest partial, NOT a bare "failed"
    assert "1 pull request ready" in out
    assert "couldn't be completed" in out
    assert "no pull request was opened" not in out


# ── (2) a multi-project spec lists ALL PRs ─────────────────────────────────

def test_multi_project_spec_lists_all_prs():
    pr1 = "https://github.com/o/r/pull/1"
    pr2 = "https://github.com/o/r/pull/2"
    # One project shipped a surviving PR row; two others' PRs live only in the
    # durable record (their milestones were re-driven / cleared). A THIRD
    # project (proj_stuck) genuinely failed with no PR → stays a visible ❌.
    results = [
        _ms(ok=True, pr_url=pr1, project="Frontend", project_id="proj_fe"),
        _ms(ok=False, project="Backend", project_id="proj_be",
            error="planner_blocked: cleared on redo"),
        _ms(ok=False, project="Odoo", project_id="proj_stuck",
            error="planner_blocked: nothing to build"),
    ]
    n = fps.surface_durable_prs(
        results, {pr1: "proj_fe", pr2: "proj_be", PR35: "proj_mcp"})
    assert n == 2  # pr1 already represented; pr2 + PR35 newly surfaced
    with patch("v2.orchestration.spec_pipeline._milestone_customer_summary",
               return_value=""):
        out = _format_final_summary(results)
    for link in (pr1, pr2, PR35):
        assert link in out
    # 3 PRs surfaced + 1 genuine failure (proj_stuck) still visible → partial.
    assert "⚠️ Partly done" in out
    assert "3 pull requests ready" in out
    assert "1 couldn't be completed" in out


# ── (3) a FAILED spec with NO pr surfaces an honest failure (no fake success)

def test_failed_spec_no_pr_stays_honest_failure():
    results = [
        _ms(ok=False, project="Backend", project_id="proj_be",
            error="planner_blocked: nothing to build"),
    ]
    # No durable PR anywhere.
    n = fps.surface_durable_prs(results, {})
    assert n == 0
    assert all(r.get("ok") is False for r in results)
    with patch("v2.orchestration.spec_pipeline._milestone_customer_summary",
               return_value=""):
        out = _format_final_summary(results)
    assert "❌ Couldn't finish — no pull request was opened." in out
    assert "🔗 Review & merge:" not in out
    assert "✅ Done" not in out


# ── (4) a clean completion still works (no double-surface, no synthetic row) ─

def test_clean_completion_unchanged():
    pr = "https://github.com/o/r/pull/9"
    results = [_ms(ok=True, pr_url=pr, project="Backend", project_id="proj_be")]
    # The PR is already represented → durable pass is a no-op.
    n = fps.surface_durable_prs(results, {pr: "proj_be"})
    assert n == 0
    assert len(results) == 1  # no synthetic row appended
    with patch("v2.orchestration.spec_pipeline._milestone_customer_summary",
               return_value=""):
        out = _format_final_summary(results)
    assert "✅ Done — your pull request is ready for review." in out
    assert pr in out


# ── robustness: durable PR with UNKNOWN project → synthetic row appended ────

def test_durable_pr_unknown_project_appends_synthetic_row():
    results = [
        _ms(ok=False, project="Backend", project_id="proj_be",
            error="planner_blocked"),
    ]
    # spec-level PR with no project attribution (project_id == "").
    n = fps.surface_durable_prs(results, {PR35: ""})
    assert n == 1
    synth = [r for r in results if r.get("surfaced_from_durable_pr")]
    assert len(synth) == 1 and synth[0]["pr_url"] == PR35 and synth[0]["ok"]
    with patch("v2.orchestration.spec_pipeline._milestone_customer_summary",
               return_value=""):
        out = _format_final_summary(results)
    assert PR35 in out
    assert "⚠️ Partly done" in out


def test_idempotent_second_pass_is_noop():
    results = [
        _ms(ok=False, project="b2bService", project_id="proj_b2b",
            error="planner_blocked"),
    ]
    assert fps.surface_durable_prs(results, {PR35: "proj_b2b"}) == 1
    # Running again must NOT re-surface (already represented) nor duplicate.
    assert fps.surface_durable_prs(results, {PR35: "proj_b2b"}) == 0
    assert sum(1 for r in results if r.get("pr_url") == PR35) == 1
