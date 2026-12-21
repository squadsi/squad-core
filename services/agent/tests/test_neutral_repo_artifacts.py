"""Branding + hygiene in customer repos (first live PR, 2026-12-21, squadsi/sandbox #1)."""
import subprocess

import branding
from pr_lifecycle import branch as prb
from pr_lifecycle import commits
from workspace import local_exclude


def test_branch_prefix_default_and_configurable(monkeypatch):
    monkeypatch.delenv("SQ_BRANCH_PREFIX", raising=False)
    assert branding.branch_prefix() == "squad/" and branding.branch("x-1") == "squad/x-1"
    monkeypatch.setenv("SQ_BRANCH_PREFIX", "bots/ai")
    assert branding.branch("x") == "bots/ai/x"
    assert branding.is_own_branch("bots/ai/x") and branding.is_own_branch("squadcode/old")
    assert not branding.is_own_branch("feature/x")


def test_pr_branch_name_is_neutral(monkeypatch):
    monkeypatch.delenv("SQ_BRANCH_PREFIX", raising=False)
    names = [v for k, v in vars(prb).items() if callable(v) and not k.startswith("_")]
    assert names  # module still exposes its helpers
    import inspect
    assert "squadcode/" not in inspect.getsource(prb).split('"""', 2)[2]


def test_commit_type_by_intent_and_neutral_scope():
    assert branding.commit_subject("Add script printing Hello from squad-core.") == \
        "feat(squad): Add script printing Hello from squad-core."
    assert branding.commit_type("Add unit test for the script.") == "test"
    assert branding.commit_type("Add a short README section documenting the script and its test") == "docs"
    assert branding.commit_type("Fix the login crash") == "fix"
    assert branding.commit_type("Add a hello.py script with a unit test") == "feat"
    assert branding.commit_type("anything", "chore") == "chore"


def test_structured_commit_message_scope():
    msg = commits.build_commit_message(title="Add a greeting script", commit_type="feat", todo_index=1)
    assert msg.splitlines()[0] == "feat(squad): [todo-001] Add a greeting script"
    assert "squadcode" not in msg.lower()
    assert commits.build_commit_message(title="Fix crash", commit_type="feat").startswith("fix(squad): ")


def test_own_contexts_new_and_legacy():
    for n in ("squad-core contracts", "squad-core/contract-compliance", "SquadCode contracts",
              "squadcode/contract-compliance"):
        assert branding.is_own_context(n), n
    assert not branding.is_own_context("build (ubuntu-latest)")
    from v2.contracts import check_runs, contract_status
    assert check_runs.NAME == "squad-core contracts"
    assert contract_status.CONTEXT == "squad-core/contract-compliance"


def test_success_gate_ignores_own_check_run():
    from v2.orchestration import success_gate as sg
    v = sg.classify_ci([{"name": "squad-core contracts", "status": "completed", "conclusion": "neutral"}], [])
    assert v["state"] == "none"


def test_local_exclude_never_touches_gitignore(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    added = local_exclude.add(str(tmp_path), ["obj/", "__pycache__/", "obj/"])
    assert added == ["obj/", "__pycache__/"]
    assert not (tmp_path / ".gitignore").exists()
    ex = (tmp_path / ".git" / "info" / "exclude").read_text()
    assert "obj/" in ex and local_exclude.HEADER in ex and "SquadCode" not in ex
    assert local_exclude.add(str(tmp_path), ["obj/"]) == []
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "x.pyc").write_text("x")
    st = subprocess.run(["git", "status", "--porcelain"], cwd=tmp_path, capture_output=True, text=True).stdout
    assert "__pycache__" not in st


def test_local_exclude_without_git_is_a_noop(tmp_path):
    assert local_exclude.add(str(tmp_path), ["obj/"]) == []


def test_commit_type_uses_title_prefix_and_chore():
    assert branding.commit_subject("docs: add Hello script section to README", "feat") == \
        "docs(squad): add Hello script section to README"
    assert branding.commit_type("Add minimal Python project setup for running tests", "feat") == "chore"
    assert branding.commit_type("Add subprocess unit test asserting hello.py output", "feat") == "test"
    assert branding.commit_type("Add hello.py script that prints Hello", "feat") == "feat"
    assert commits.build_commit_message(title="docs: README section").startswith("docs(squad): README section")
