"""Contract-compliance RED status check (founder directive 2026-07-13:
"مخالفة العقد ممنوع — حط احمر").

A spec whose cross-project contract is still violated after enforce-repair must
post a FAILING `squadcode/contract-compliance` status on EVERY PR it produced,
so branch protection blocks the merge. A clean spec posts success. The write is
best-effort (never raises) and kill-switchable .
"""
from __future__ import annotations

import pytest

from v2.contracts import contract_status as cs


def test_audit_catch_is_red():
    for reason in ("no_registered_producer", "no_producer_impl", "field_drift"):
        assert cs.contracts_ok({"resolved": True},
                               [{"reason": reason}]) is False, reason


def test_clean_is_green():
    assert cs.contracts_ok({"resolved": True, "residual": []}, []) is True


def test_unknown_result_defaults_green_no_false_red():
    # malformed / missing → don't fabricate a RED (audits carry real evidence)
    assert cs.contracts_ok(None, None) is True
    assert cs.contracts_ok({}, []) is True


def test_nonblocking_catch_reason_stays_green():
    assert cs.contracts_ok({"resolved": True},
                           [{"reason": "some_advisory_note"}]) is True


# ── the write ──────────────────────────────────────────────────────────
class _FakeResp:
    def __init__(self, code): self.status_code = code


@pytest.mark.asyncio
async def test_publish_writes_red_on_every_pr(monkeypatch):
    posts: list = []

    async def _fake_post(**kw):
        posts.append(kw)
        return True

    monkeypatch.setattr(cs, "post_commit_status", _fake_post)

    async def _resolve(pid):
        return (f"org/{pid}", "tok_" + pid)

    res = await cs.publish_spec_contract_statuses(
        pr_targets=[
            {"project_id": "backend", "sha": "aaa", "target_url": "u1"},
            {"project_id": "frontend", "sha": "bbb"},
        ],
        enforce_result={"resolved": False, "residual": [{"contract_id": "c"}]},
        audit_catches=[{"reason": "no_producer_impl"}],
        resolve_repo_token=_resolve,
    )
    assert res["ok"] is False and res["state"] == "failure"
    assert res["written"] == 2
    assert {p["repo_full"] for p in posts} == {"org/backend", "org/frontend"}
    assert all(p["ok"] is False for p in posts)


@pytest.mark.asyncio
async def test_publish_green_on_clean_spec(monkeypatch):
    posts: list = []

    async def _fake_post(**kw):
        posts.append(kw)
        return True

    monkeypatch.setattr(cs, "post_commit_status", _fake_post)
    res = await cs.publish_spec_contract_statuses(
        pr_targets=[{"project_id": "x", "sha": "aaa",
                     "repo_full": "org/x", "github_token": "t"}],
        enforce_result={"resolved": True, "residual": []},
        audit_catches=[], resolve_repo_token=None)
    assert res["ok"] is True and res["state"] == "success"
    assert posts and posts[0]["ok"] is True


@pytest.mark.asyncio
async def test_post_commit_status_never_raises_on_bad_input():
    # missing repo/sha/token → False, no exception
    assert await cs.post_commit_status(
        repo_full="", sha="", ok=False, description="x",
        github_token="") is False
