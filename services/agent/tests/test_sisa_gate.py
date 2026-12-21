"""test_sisa_gate — the SISA execute-lane diff-gate CLI (scripts/sisa_gate.py).

The fail-closed boundary that decides whether a SISA-authored diff may become /
stay a PR: every changed path in-scope + not denied (+ additive-only new tests),
AND the diff small enough for a human to review. Runs in the isolated runner (J2)
and again at merge (sisa-gate.yml). Pure logic (`evaluate`/`parse_name_status`).
"""
from scripts.sisa_gate import evaluate, parse_name_status


def test_parse_name_status_handles_a_m_d_and_rename():
    changed, added = parse_name_status(
        "A\ttests/test_x.py\n"
        "M\tv2/orchestration/spec_pipeline_v2.py\n"
        "D\tv2/agents/old.py\n"
        "R096\tv2/agents/a.py\tv2/agents/b.py")
    assert "tests/test_x.py" in changed and "tests/test_x.py" in added
    assert "v2/orchestration/spec_pipeline_v2.py" in changed
    assert "v2/agents/old.py" in changed  # delete is a change
    assert "v2/agents/b.py" in added       # rename target is added


def test_in_scope_edit_plus_new_test_passes():
    ns = ("M\tv2/orchestration/spec_pipeline_v2.py\n"
          "A\tservices/agent/tests/test_proof.py")
    v = evaluate(ns, "planner", changed_lines=60)
    assert v["ok"] is True


def test_denied_path_vetoes():
    for p in ("flags/registry.py", "observability/failure_ledger.py",
              "security/csrf.py", ".github/workflows/deploy.yml"):
        v = evaluate(f"M\t{p}", "planner", changed_lines=5)
        assert v["ok"] is False and p in v["denied"]


def test_out_of_scope_vetoes():
    v = evaluate("M\tv2/workspace_pool.py", "planner", changed_lines=5)
    assert v["ok"] is False and "v2/workspace_pool.py" in v["out_of_scope"]


def test_modifying_existing_test_vetoes():
    # M (not A) on a test = rewriting its own proof → denied
    v = evaluate("M\tservices/agent/tests/test_old.py", "planner", changed_lines=5)
    assert v["ok"] is False


def test_diff_too_big_vetoes():
    v = evaluate("M\tv2/orchestration/spec_pipeline_v2.py", "planner",
                 changed_lines=999, max_lines=300)
    assert v["ok"] is False and v["too_big"] is True


def test_empty_diff_vetoes():
    assert evaluate("", "planner", changed_lines=0)["ok"] is False


def test_one_violation_fails_the_whole_diff():
    ns = ("M\tv2/orchestration/spec_pipeline_v2.py\n"   # ok
          "M\tflags/registry.py")                        # denied
    v = evaluate(ns, "planner", changed_lines=40)
    assert v["ok"] is False and "flags/registry.py" in v["denied"]
