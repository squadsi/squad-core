"""A failed bounded repair pass must never eat the success it was asked to
improve (prod 2026-10-20, session f5eb791c — super-admin "add GitHub Actions
CI/CD + EB deploy config" for Example-Academy/superagent).

Prod sequence, every one of 6 DAG attempts:
  iter 1: executor writes .github/workflows/deploy.yml, GATE 3 PASSED, the
          super-admin bypass KEEPS the file, local commit (defer_push_and_pr)
          -> ok=True commit_sha=51f8fdf20bd5
  Jev:    real_work=False false_completion=True (judge saw diff_stat="")
  iter 2: repair pass, nothing left to change -> GATE 3 BLOCKED "execution
          produced 0 file changes" -> ok=False commit_sha=""  (REPLACED iter 1)
  finalize: "ok=False AND no commit_sha; nothing to push" -> prs=0.
"""
from __future__ import annotations

import inspect

import pytest

from v2.orchestration import repair_fallback as rf

pytestmark = pytest.mark.unit

_DEPLOY = ".github/workflows/deploy.yml"
_EB = ".ebextensions/01-environment.config"


def _iter1_ok():
    return {"ok": True, "branch": "squadcode/20261020-040142-add_cicd_workflow",
            "commit_sha": "51f8fdf20bd5aaaa", "files_changed": [_DEPLOY],
            "pr_url": None, "diff_stat": " .github/workflows/deploy.yml | 80 +++"}


def _iter2_gate3_block():
    # Exact shape claude_runner returns on GATE 3 BLOCKED.
    return {"ok": False, "response": "❌ Execution blocked: execution produced 0 file changes",
            "pr_url": None, "branch": "squadcode/20261020-040142-add_cicd_workflow",
            "files_changed": []}


@pytest.fixture
def resets(monkeypatch):
    from v2 import workspace_pool
    calls = []
    monkeypatch.setattr(workspace_pool, "reset_to_sha",
                        lambda path, sha: calls.append((path, sha)) or True)
    return calls


# ── keep_prior_ok contract ────────────────────────────────────────────────

def test_failed_repair_pass_ships_prior_success_with_commit(resets):
    out = rf.keep_prior_ok(_iter1_ok(), _iter2_gate3_block(), "/ws/spec/proj")
    assert out["ok"] is True
    assert out["commit_sha"] == "51f8fdf20bd5aaaa"
    assert out["files_changed"] == [_DEPLOY]
    assert out[rf.KEPT_PRIOR_KEY] is True
    # failed pass's leftovers can't leak into the next todo
    assert resets == [("/ws/spec/proj", "51f8fdf20bd5aaaa")]


def test_successful_repair_pass_wins(resets):
    better = {**_iter1_ok(), "commit_sha": "feedbeef", "files_changed": [_DEPLOY, _EB]}
    assert rf.keep_prior_ok(_iter1_ok(), better, "/ws") is better
    assert resets == []


def test_no_repair_in_flight_returns_current_untouched(resets):
    cur = _iter2_gate3_block()
    assert rf.keep_prior_ok(None, cur, "/ws") is cur
    assert rf.keep_prior_ok({"ok": False}, cur, "/ws") is cur
    assert resets == []


def test_legacy_mode_without_workspace_or_sha_never_resets(resets):
    prior = {**_iter1_ok(), "commit_sha": "", "pr_url": "https://github.com/o/r/pull/9"}
    out = rf.keep_prior_ok(prior, _iter2_gate3_block(), None)
    assert out["ok"] is True and out["pr_url"].endswith("/9")
    assert resets == []


def test_non_dict_current_and_reset_failure_never_raise(monkeypatch):
    from v2 import workspace_pool

    def _boom(*_a):
        raise OSError("disk gone")
    monkeypatch.setattr(workspace_pool, "reset_to_sha", _boom)
    # internal failure -> falls back to the current result, never raises
    assert rf.keep_prior_ok(_iter1_ok(), None, "/ws") is None


# ── end-to-end shape of the prod incident ─────────────────────────────────

def _finalize_would_push(ms: dict) -> bool:
    # spec_pipeline_v2 finalize rule (asserted against source below).
    return bool(ms.get("branch")) and (bool(ms.get("ok")) or bool(ms.get("commit_sha")))


def test_prod_sequence_now_reaches_finalize_with_commit(resets):
    # iter 1: a deploy-only change counts as a real change for GATE 3 — the
    # changed-file collector filters secrets/build artefacts, NOT deploy files.
    from security import squadcode_artifacts as art
    from v2.gates import validate_execution_result
    assert not art.is_denied_path(_DEPLOY) and not art.is_denied_path(_EB)
    ok, reason = validate_execution_result([_DEPLOY], "done", inspect_tool_calls=1)
    assert ok, reason
    # iter 2 (Jev repair) finds nothing left -> GATE 3 blocks, as in prod
    ok2, _ = validate_execution_result([], "done", inspect_tool_calls=1)
    assert not ok2

    prior = _iter1_ok()
    result = rf.keep_prior_ok(prior, _iter2_gate3_block(), "/ws")
    ms = {"project_id": "proj_704a0869bc8c", "milestone_id": "ms_e77431c98d8",
          "ok": bool(result.get("ok")), "branch": result.get("branch"),
          "commit_sha": result.get("commit_sha")}
    assert _finalize_would_push(ms)                      # was: skipped, prs=0
    # pre-fix behaviour (result replaced) is exactly what finalize skipped
    old = _iter2_gate3_block()
    assert not _finalize_would_push({"ok": old["ok"], "branch": old["branch"],
                                     "commit_sha": old.get("commit_sha")})


def test_finalize_rule_matches_source():
    from v2.orchestration import spec_pipeline_v2
    src = inspect.getsource(spec_pipeline_v2)
    assert 'if not _ms_ok and not _has_commit:' in src
    assert '_has_commit = bool(ms.get("commit_sha") or "")' in src


# ── loop wiring (source inspection, repo precedent) ───────────────────────

def test_serial_loop_wires_keep_prior_ok_after_every_executor_run():
    from v2.orchestration import spec_pipeline
    src = inspect.getsource(spec_pipeline._run_one_serial_todo_inner)
    call = "result = _repair_fb.keep_prior_ok(_prior_ok, result, _persistent_ws_path)"
    assert call in src
    # applied BEFORE ok/commit_sha are derived from the result
    assert src.index(call) < src.index('ok = bool(result.get("ok"))')
    assert src.index(call) < src.index('commit_sha = (result.get("commit_sha") or "").strip()')
    # both bounded repair triggers remember the success they're repairing
    assert src.count("_prior_ok = result") == 2
    graft = src.index("if _gd:")
    jev = src.index('_jev_exec_verdict.get("false_completion") is True')
    assert graft < src.index("_prior_ok = result", graft) < jev
    assert src.index("_prior_ok = result", jev) > jev
    # a restored success is not re-judged (no extra LLM call / loop)
    assert "not result.get(_repair_fb.KEPT_PRIOR_KEY)" in src


# ── Jev gets the real diff_stat in deferred (L-heavy) mode ────────────────

def test_deferred_commit_reports_diff_stat_to_jev():
    import claude_runner
    src = inspect.getsource(claude_runner.run_claude_code)
    defer = src.index("skipping per-todo \"")
    else_ = src.index("else:", defer)
    block = src[defer:else_]
    assert '"git", "diff", "--cached", "--stat"' in block
    assert "_diff_stat = " in block


# ── unrelated prod errors seen in the same session ────────────────────────

@pytest.mark.parametrize("model", [
    "bedrock/global.anthropic.claude-haiku-5-5", "global.anthropic.claude-haiku-5-5",
    "bedrock/us.anthropic.claude-sonnet-5", "bedrock/global.anthropic.claude-sonnet-5-5",
])
def test_temperature_pinned_for_models_that_only_accept_1(model):
    from claude_runner import _safe_temperature
    assert _safe_temperature(model, 0) == 1.0


@pytest.mark.parametrize("model", [
    "bedrock/us.anthropic.claude-haiku-4-5", "bedrock/us.anthropic.claude-sonnet-4-6",
    "openai/deepseek-v4-pro",
])
def test_temperature_unchanged_for_other_models(model):
    from claude_runner import _safe_temperature
    assert _safe_temperature(model, 0) == 0


def test_tenant_skills_with_bayesian_keys_load(monkeypatch):
    from memory import tenant_learner as tl
    stored = {"skills": [{
        "id": "s1", "type": "pattern", "summary": "use pydantic settings",
        "context": {"framework": "python"}, "confidence": 0.6, "occurrences": 3,
        "created_at": "2026-10-01T00:00:00+00:00", "last_seen": "2026-10-19T00:00:00+00:00",
        "successes": 3, "failures": 1,   # written by add_skill's Bayesian update
    }]}
    monkeypatch.setattr(tl.TenantLearner, "_ensure_dirs", lambda self: None)
    monkeypatch.setattr(tl.TenantLearner, "_load_json", lambda self, fn: stored)
    skills = tl.TenantLearner("tenant_x").get_relevant_skills({"framework": "python"})
    assert [s.summary for s in skills] == ["use pydantic settings"]
