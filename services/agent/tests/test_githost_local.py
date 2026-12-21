"""githost.local — a git host on disk: bare repos, PR records, merges (no network)."""
from __future__ import annotations

import asyncio
import subprocess

import pytest

import githost
from githost.local import LocalGitHost, parse_url


def _git(*a, cwd=None):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def host(tmp_path):
    return LocalGitHost(str(tmp_path / "git"))


def _push_branch(host, tmp_path, repo, branch, files):
    wd = tmp_path / ("wd-" + branch)
    _git("clone", "-q", host.clone_url(repo), str(wd))
    _git("checkout", "-q", "-b", branch, cwd=wd)
    for rel, body in files.items():
        (wd / rel).parent.mkdir(parents=True, exist_ok=True)
        (wd / rel).write_text(body)
    _git("add", "-A", cwd=wd)
    _git("-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q", "-m", "work", cwd=wd)
    _git("push", "-q", "origin", branch, cwd=wd)


def test_create_clone_pr_merge(host, tmp_path):
    host.create_repo("demo/api", {"app.py": "print('hi')\n"})
    assert host.default_branch("demo/api") == "main"
    assert host.clone_url("demo/api").startswith("file://")
    _push_branch(host, tmp_path, "demo/api", "squad/health", {"health.py": "OK = True\n"})

    pr = asyncio.run(host.open_pull_request("demo/api", head="squad/health", base="main", title="Add health",
                                            body="b", draft=True))
    assert pr and pr.number == 1 and pr.url == "local://demo/api/pull/1" and pr.draft and pr.head_sha
    assert parse_url(pr.url) == ("demo/api", 1)
    again = asyncio.run(host.open_pull_request("demo/api", head="squad/health", base="main", title="x"))
    assert again.number == 1                                          # idempotent per open head
    assert asyncio.run(host.find_open_pull_request("demo/api", "squad/health")).number == 1

    assert asyncio.run(host.merge_pull_request("demo/api", 1)) is True
    assert asyncio.run(host.get_pull_request("demo/api", 1)).state == "merged"
    log = _git("log", "--oneline", "main", cwd=str(host.repo_path("demo/api")))
    assert "Merge pull request #1" in log


def test_no_pushed_branch_no_pr(host):
    host.create_repo("demo/web")
    assert asyncio.run(host.open_pull_request("demo/web", head="nope", base="main", title="t")) is None


def test_selected_by_env(monkeypatch, tmp_path):
    monkeypatch.setenv("SQ_GIT_HOST", "local")
    monkeypatch.setenv("SQ_LOCAL_GIT_ROOT", str(tmp_path))
    assert githost.is_local() and githost.current().name == "local"
    monkeypatch.setenv("SQ_GIT_HOST", "github")
    assert not githost.is_local()


def test_pr_lifecycle_uses_local_host(monkeypatch, tmp_path):
    monkeypatch.setenv("SQ_GIT_HOST", "local")
    monkeypatch.setenv("SQ_LOCAL_GIT_ROOT", str(tmp_path / "g"))
    h = githost.current()
    h.create_repo("demo/api")
    _push_branch(h, tmp_path, "demo/api", "squad/x", {"x.txt": "x"})
    from pr_lifecycle import pr as prl
    ref = asyncio.run(prl.open_or_update_draft_pr(repo_full="demo/api", branch="squad/x", base="main",
                                                  title="T", body="B"))
    assert ref and ref.url == "local://demo/api/pull/1" and ref.is_draft
    assert asyncio.run(prl.resolve_default_branch("demo/api", "")) == "main"
    assert asyncio.run(prl._find_open_pr("demo/api", "squad/x", "")).number == 1
