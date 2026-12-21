"""Empty repository (no commit yet) — onboarding + first request get a clear message (SQ_GIT_HOST=local simulation)."""
import asyncio
import subprocess

import pytest

import githost
from githost.local import LocalGitHost
from v2 import empty_repo as er


@pytest.fixture(autouse=True)
def _clear_cache():
    er._HAS_COMMITS.clear()
    yield
    er._HAS_COMMITS.clear()


@pytest.fixture()
def host(tmp_path, monkeypatch):
    h = LocalGitHost(str(tmp_path))
    monkeypatch.setattr(githost, "current", lambda: h)
    return h


def _empty_bare(h, repo_full):
    bare = h.repo_path(repo_full)
    bare.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    return bare


def _first_commit(h, repo_full, tmp_path):
    wd = tmp_path / "wd"
    subprocess.run(["git", "clone", "-q", h.clone_url(repo_full), str(wd)], check=True, capture_output=True)
    (wd / "README.md").write_text("# sandbox\n")
    subprocess.run(["git", "add", "-A"], cwd=wd, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q", "-m", "init"],
                   cwd=wd, check=True)
    subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=wd, check=True, capture_output=True)


PROJECTS = {"proj_1": {"name": "sandbox", "repos": {"app": "squadsi/sandbox"}}}


def test_local_host_is_empty(host, tmp_path):
    _empty_bare(host, "squadsi/sandbox")
    assert host.is_empty("squadsi/sandbox")
    host.create_repo("squadsi/other")
    assert not host.is_empty("squadsi/other")
    assert not host.is_empty("squadsi/missing")


def test_request_on_empty_repo_gets_clear_message_then_works(host, tmp_path):
    _empty_bare(host, "squadsi/sandbox")
    msg = asyncio.run(er.gate(PROJECTS, "Add a goodbye.py script", "", "en"))
    assert msg.startswith("📭 squadsi/sandbox has no commits yet") and "first commit" in msg
    _first_commit(host, "squadsi/sandbox", tmp_path)
    assert asyncio.run(er.gate(PROJECTS, "Add a goodbye.py script", "", "en")) == ""
    assert "squadsi/sandbox" in er._HAS_COMMITS          # non-empty is cached, empty never is


def test_unrelated_empty_repo_does_not_block(host):
    _empty_bare(host, "squadsi/new-thing")
    host.create_repo("squadsi/sandbox")
    projects = {**PROJECTS, "proj_2": {"name": "new thing", "repos": {"app": "squadsi/new-thing"}}}
    assert asyncio.run(er.gate(projects, "Add a goodbye.py script to sandbox", "", "en")) == ""
    assert "squadsi/new-thing" in asyncio.run(er.gate(projects, "add a page to new-thing", "", "en"))


def test_onboarding_flags_empty_repo(host):
    _empty_bare(host, "squadsi/sandbox")
    out = er.onboarding({"app": "squadsi/sandbox"})
    assert out["empty_repos"] == ["squadsi/sandbox"] and "first commit" in out["empty_repo_hint"]
    host.create_repo("squadsi/full")
    assert er.onboarding({"app": "squadsi/full"}) == {}


def test_repo_full_forms():
    assert er.repo_full("https://github.com/squadsi/sandbox.git") == "squadsi/sandbox"
    assert er.repo_full("git@github.com:squadsi/sandbox.git") == "squadsi/sandbox"
    assert er.repo_full("squadsi/sandbox") == "squadsi/sandbox"
    assert er.repo_full("not a repo") == ""


def test_arabic_notice():
    assert "squadsi/sandbox" in er.notice(["squadsi/sandbox"], "ar")


def test_github_host_409_is_empty(monkeypatch):
    from githost import github as gh

    class _R:
        status_code = 409
    monkeypatch.setattr(gh.httpx, "get", lambda *a, **k: _R())
    assert gh.GitHubHost().is_empty("squadsi/sandbox", "t")
    _R.status_code = 200
    assert not gh.GitHubHost().is_empty("squadsi/sandbox", "t")


def test_gate_never_raises(monkeypatch):
    monkeypatch.setattr(githost, "current", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert asyncio.run(er.gate(PROJECTS, "x", "", "en")) == ""
