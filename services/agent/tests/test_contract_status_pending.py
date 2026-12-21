"""Risk #7 (2026-07-22): pending-first contract status.

A RED status alone doesn't block a merge — the context must be a REQUIRED check
in branch protection (a repo-config step, documented in contract_status.py).
And a crash BEFORE the verdict must not leave the merge open: we post `pending`
first, so a dead worker leaves the merge BLOCKED, never silently allowed.
"""
import importlib

import pytest

cs = importlib.import_module("v2.contracts.contract_status")


@pytest.mark.asyncio()
async def test_pending_posted_before_verdict(monkeypatch):
    posted = []

    async def _fake_post(**kw):
        posted.append((kw.get("state"), kw.get("sha")))
        return True

    monkeypatch.setattr(cs, "post_commit_status", _fake_post)

    async def _resolve(pid):
        return ("Org/repo", "tok")

    out = await cs.publish_pending_statuses(
        pr_targets=[{"project_id": "p1", "sha": "abc"},
                    {"project_id": "p2", "sha": "def"}],
        resolve_repo_token=_resolve)
    assert out["state"] == "pending" and out["written"] == 2
    assert all(state == "pending" for state, _ in posted)
    assert {sha for _, sha in posted} == {"abc", "def"}


@pytest.mark.asyncio()
async def test_pending_dedupes_sha(monkeypatch):
    posted = []

    async def _fake_post(**kw):
        posted.append(kw.get("sha"))
        return True

    monkeypatch.setattr(cs, "post_commit_status", _fake_post)

    async def _resolve(pid):
        return ("Org/repo", "tok")

    await cs.publish_pending_statuses(
        pr_targets=[{"project_id": "p", "sha": "same"},
                    {"project_id": "p", "sha": "same"}],
        resolve_repo_token=_resolve)
    assert posted.count("same") == 1


@pytest.mark.asyncio()
async def test_explicit_state_wins_over_ok(monkeypatch):
    captured = {}

    async def _client_post(self, url, **kw):
        captured.update(kw.get("json") or {})

        class _R:
            status_code = 201
        return _R()

    import httpx
    monkeypatch.setattr(httpx.AsyncClient, "post", _client_post)
    await cs.post_commit_status(repo_full="O/r", sha="s", ok=True,
                                description="d", github_token="t", state="pending")
    assert captured["state"] == "pending"  # explicit state overrides ok=True
