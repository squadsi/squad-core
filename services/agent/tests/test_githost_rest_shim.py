"""githost.rest_shim: the GitHub REST subset the PR gates use, answered by the local git host."""
from __future__ import annotations

import asyncio

import pytest

import githost
from githost import rest_shim
from githost.local import LocalGitHost


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setenv("SQ_GIT_HOST", "local")
    monkeypatch.setenv("SQ_LOCAL_GIT_ROOT", str(tmp_path / "git"))
    githost._CACHE.clear()
    h = githost.current()
    assert isinstance(h, LocalGitHost)
    h.create_repo("demo/api", {"app.py": "x = 1\n", "README.md": "# demo\n"})
    import subprocess
    wd = tmp_path / "wd"
    subprocess.run(["git", "clone", "-q", h.clone_url("demo/api"), str(wd)], check=True)
    subprocess.run(["git", "checkout", "-q", "-b", "feat"], cwd=wd, check=True)
    (wd / "app.py").write_text("x = 2\n")
    (wd / "tests").mkdir()
    (wd / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n")
    subprocess.run(["git", "add", "-A"], cwd=wd, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "c"], cwd=wd, check=True)
    subprocess.run(["git", "push", "-q", "origin", "feat"], cwd=wd, check=True)
    pr = asyncio.run(h.open_pull_request("demo/api", head="feat", base="main", title="t", body="> **🟡 Draft**",
                                         draft=True))
    yield h, pr
    githost._CACHE.clear()


def test_http_is_the_shim_on_a_local_host(host):
    assert isinstance(rest_shim.http(), rest_shim.LocalRest)


def test_http_is_httpx_on_github(monkeypatch):
    monkeypatch.setenv("SQ_GIT_HOST", "github")
    githost._CACHE.clear()
    import httpx
    assert rest_shim.http() is httpx
    githost._CACHE.clear()


def test_pr_read_files_checks_and_ready_flip(host):
    h, pr = host
    api = "https://api.github.com/repos/demo/api"
    c = rest_shim.LocalRest()
    j = c.get(f"{api}/pulls/{pr.number}").json()
    assert j["draft"] is True and j["head"]["ref"] == "feat" and j["head"]["sha"] == pr.head_sha
    assert j["state"] == "open" and j["node_id"].startswith("local-pr:")
    files = {f["filename"]: f["status"] for f in c.get(f"{api}/pulls/{pr.number}/files").json()}
    assert files == {"app.py": "modified", "tests/test_x.py": "added"}
    # a local host has no CI: empty check-runs / statuses (the gate's evidence is Squad's sandbox build)
    assert c.get(f"{api}/commits/{pr.head_sha}/check-runs?per_page=100").json()["check_runs"] == []
    assert c.get(f"{api}/commits/{pr.head_sha}/status").json()["statuses"] == []
    assert c.patch(f"{api}/pulls/{pr.number}", json={"body": "> **✅ Ready for review**"}).status_code == 200
    q = "mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) { pullRequest { isDraft } } }"
    r = c.post("https://api.github.com/graphql", json={"query": q, "variables": {"id": j["node_id"]}}).json()
    assert r["data"]["pullRequest"]["isDraft"] is False
    now = h.list_pull_requests("demo/api")[0]
    assert now.draft is False and now.body.startswith("> **✅ Ready")


def test_unknown_endpoints_are_404_never_fake_success(host):
    c = rest_shim.LocalRest()
    assert c.get("https://api.github.com/repos/demo/api/pulls/99").status_code == 404
    assert c.get("https://example.com/x").status_code == 404
    assert c.get("https://api.github.com/repos/demo/api/actions/runs").status_code == 404
    assert "errors" in c.post("https://api.github.com/graphql", json={"query": "x", "variables": {"id": "n"}}).json()


def test_success_gate_reads_local_pr_urls(host):
    from v2.orchestration import success_gate as sg
    _, pr = host
    assert sg.parse_pr(pr.url) == ("demo/api", pr.number)
    assert sg.parse_pr("https://github.com/o/r/pull/3") == ("o/r", 3)
    ci = sg.fetch_ci_sync(pr.url, token_for=lambda repo: "local")
    assert ci["state"] == "none" and ci["head"] == pr.head_sha and ci["pr_state"] == "open"


def test_install_routes_module_httpx_calls_to_the_local_host(host):
    import httpx
    _, pr = host
    assert getattr(httpx, "_sq_local_shim", False)        # installed by githost.current() on a local host
    j = httpx.get(f"https://api.github.com/repos/demo/api/pulls/{pr.number}", headers={}, timeout=5).json()
    assert j["head"]["ref"] == "feat"
    assert httpx.post("https://api.github.com/repos/demo/api/check-runs", json={}).status_code == 404
    rest_shim.uninstall()
    assert not getattr(httpx, "_sq_local_shim", False)
