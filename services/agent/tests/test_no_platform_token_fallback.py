"""No platform-token fallback for tenant repo jobs (ONBOARDING-CAPABILITY-LEVELS L1 #3)."""
from __future__ import annotations

import asyncio
import pathlib

import pytest

pytestmark = pytest.mark.unit

PLATFORM = "ghp_platform_token_must_never_be_used"


@pytest.fixture()
def gh(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", PLATFORM)
    monkeypatch.setenv("GH_TOKEN", PLATFORM)
    import api.github_app
    import identity.github_token as gt
    state = {"app": None, "app_raises": False, "pat": ""}

    async def fake_app(tenant_id, repo_full_name=None):
        if state["app_raises"]:
            raise RuntimeError("mint failed")
        return state["app"]
    monkeypatch.setattr(api.github_app, "get_token_for_tenant", fake_app)
    monkeypatch.setattr(gt, "_get_tenant_pat", lambda tid: state["pat"])
    return state


def run(coro):
    return asyncio.run(coro)


def test_app_token_preferred(gh):
    from background.repo_token import resolve_tenant_repo_token
    gh["app"], gh["pat"] = "ghs_app", "ghp_tenant"
    assert run(resolve_tenant_repo_token("t1", "acme/x")) == "ghs_app"


def test_tenant_pat_when_app_fails(gh):
    from background.repo_token import resolve_tenant_repo_token
    gh["app_raises"], gh["pat"] = True, "ghp_tenant"
    assert run(resolve_tenant_repo_token("t1", "acme/x")) == "ghp_tenant"


def test_no_tenant_credential_fails_honestly(gh):
    from background.repo_token import RepoAccessError, resolve_tenant_repo_token
    gh["app_raises"] = True
    with pytest.raises(RepoAccessError) as e:
        run(resolve_tenant_repo_token("t1", "acme/x"))
    assert "GitHub App" in str(e.value) and PLATFORM not in str(e.value)
    assert run(resolve_tenant_repo_token("t1", "acme/x", required=False)) is None


def test_empty_tenant_refused(gh):
    from background.repo_token import RepoAccessError, resolve_tenant_repo_token
    with pytest.raises(RepoAccessError):
        run(resolve_tenant_repo_token("", "acme/x"))


def test_full_repo_setup_never_uses_platform_token(gh, monkeypatch):
    import background.jobs as jobs
    import workspace.repo_manager as rm
    calls = []
    monkeypatch.setattr(rm, "enrich_repo", lambda *a, **k: calls.append(a) or {"ok": True})
    monkeypatch.setattr(jobs, "update_job_status", lambda *a, **k: None)
    from background.repo_token import RepoAccessError
    with pytest.raises(RepoAccessError):
        run(jobs.process_full_repo_setup("j", "t1", "p1", "r", {"full_repo": "acme/x"}))
    assert calls == []
    gh["app"] = "ghs_app"
    run(jobs.process_full_repo_setup("j", "t1", "p1", "r", {"full_repo": "acme/x"}))
    assert calls and calls[0][3] == "ghs_app"


def test_index_repo_job_passes_none_not_platform(gh, monkeypatch):
    import background.jobs as jobs
    import indexer.scanner as sc
    seen = {}
    monkeypatch.setattr(sc, "index_repo", lambda *a, **k: seen.update(k) or {"ok": True, "files_indexed": 0})
    monkeypatch.setattr(jobs, "update_job_status", lambda *a, **k: None)
    run(jobs.process_index_repo("j", "t1", "p1", "r", {"full_repo": "acme/x"}))
    assert seen["token"] is None


def test_get_github_token_without_tenant_is_empty(gh):
    from identity.github_token import get_github_token
    assert get_github_token() == ""
    assert get_github_token("", "acme/x") == ""


def test_jobs_module_has_no_platform_token_call():
    src = (pathlib.Path(__file__).resolve().parents[1] / "background" / "jobs.py").read_text()
    assert "get_github_token(" not in src
