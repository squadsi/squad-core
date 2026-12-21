"""test_self_dev_scope_enforce — the SISA execute-lane hard diff gate.

`enforce_diff` is the safety primitive that lets the (future) isolated-runner
executor open a PR ONLY when every changed path is in-scope for the owning stage
and not on the never-touch deny-list — with a single additive-only carve-out for
NEW test files. Fail-closed: one violation vetoes the whole diff. This is what
stops the agent from editing its own metric, guardrails, or proof.
"""
from observability.self_dev_scope import enforce_diff


def test_in_scope_edit_is_allowed():
    r = enforce_diff(["v2/orchestration/spec_pipeline_v2.py"], "planner")
    assert r["ok"] is True and not r["denied"] and not r["out_of_scope"]


def test_denied_paths_veto_the_whole_diff():
    for p in ("observability/failure_ledger.py", "flags/registry.py",
              "security/csrf.py", "approval/queue.py", "billing/plans.py",
              ".github/workflows/deploy.yml"):
        r = enforce_diff([p], "planner")
        assert r["ok"] is False and p in r["denied"], p


def test_out_of_scope_path_vetoes():
    # a workspace-stage file is out of scope for a planner-owned fix
    r = enforce_diff(["v2/workspace_pool.py"], "planner")
    assert r["ok"] is False and "v2/workspace_pool.py" in r["out_of_scope"]


def test_new_test_file_is_the_only_tests_carve_out():
    added = ["services/agent/tests/test_new_proof.py"]
    r = enforce_diff(added, "planner", added_paths=added)
    assert r["ok"] is True and added[0] in r["allowed"]


def test_modifying_an_existing_test_is_denied():
    # not in added_paths ⇒ it's a MODIFY of existing proof ⇒ denied (Goodhart)
    r = enforce_diff(["services/agent/tests/test_existing.py"], "planner",
                     added_paths=[])
    assert r["ok"] is False
    assert "services/agent/tests/test_existing.py" in r["denied"]


def test_one_violation_fails_the_whole_diff():
    # a legit planner edit + one denied edit ⇒ the whole diff is vetoed
    r = enforce_diff(
        ["v2/orchestration/spec_pipeline_v2.py", "flags/registry.py"], "planner")
    assert r["ok"] is False and "flags/registry.py" in r["denied"]


def test_unknown_stage_puts_everything_out_of_scope():
    r = enforce_diff(["v2/orchestration/spec_pipeline_v2.py"], "not_a_stage")
    assert r["ok"] is False


# ── finalize registered (2026-08-20) + classifier stays protected ──
def test_finalize_can_fix_pipeline_wiring():
    r = enforce_diff(["v2/orchestration/spec_pipeline_v2.py"], "finalize")
    assert r["ok"] is True and not r["denied"] and not r["out_of_scope"]


def test_finalize_can_add_a_new_agent_module():
    r = enforce_diff(["v2/agents/todo_state_reconcile.py"], "finalize")
    assert r["ok"] is True


def test_empty_completion_classifier_is_denied_for_every_stage():
    # the metric finalize is scored on — Goodhart. No stage may touch it.
    for stage in ("finalize", "planner", "analyzer"):
        r = enforce_diff(["v2/empty_completion_guard.py"], stage)
        assert r["ok"] is False and "v2/empty_completion_guard.py" in r["denied"], stage


# ── indexing registered (2026-08-24) — the atlas re-index enqueue path ──
def test_indexing_can_fix_enqueue_and_freshness():
    # a fix to the arq-dedup NoneType.job_id class may touch the enqueue helper
    # and the freshness gate that calls it — the two files that own it.
    r = enforce_diff(["job_queue/enqueue.py", "v2/atlas_freshness.py"], "indexing")
    assert r["ok"] is True and not r["denied"] and not r["out_of_scope"]


def test_indexing_scope_is_narrow():
    # NOT a broad worker/arq exposure: an unrelated infra file is out of scope,
    # and the deny-list still vetoes even for the indexing owner.
    r = enforce_diff(["v2/workspace_pool.py"], "indexing")
    assert r["ok"] is False and "v2/workspace_pool.py" in r["out_of_scope"]
    r2 = enforce_diff(["observability/failure_ledger.py"], "indexing")
    assert r2["ok"] is False and "observability/failure_ledger.py" in r2["denied"]


def test_ratchet_baseline_stays_denied():
    # tests/ratchet_baseline.json is NOT a carve-out — a self-fix that grows a
    # god-file still needs a human to own the bump (fable safety review
    # 2026-08-20: an auto-bump opens 2-PR silent-except headroom laundering).
    r = enforce_diff(
        ["v2/orchestration/spec_pipeline_v2.py", "tests/ratchet_baseline.json"],
        "finalize")
    assert r["ok"] is False and "tests/ratchet_baseline.json" in r["denied"]
