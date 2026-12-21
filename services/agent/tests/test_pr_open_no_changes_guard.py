"""Guard: a finalize/zombie milestone whose branch has NO commits ahead of
base must settle as no_changes_needed — NOT burn PR-open retries and retire
as a scary failure.

Incident 2026-07-14 (CoachAI spec_03ee7067): TODO 0 "finalize Bedrock config"
was a verify/ops todo on already-existing config. The design itself said
"config/ops verification rather than feature creation". The executor produced
no code delta; its branch pointed at an existing main commit (0 ahead). GitHub
422'd "No commits between base and head" on every PR-create → 8 retries →
pr_open_zombie_retired. This pins the deterministic fix: 0-commits-ahead is
detected up front and settled honestly.
"""
import asyncio
import sys
import types

import pytest

from v2.orchestration import finalize_recovery as fr


def _patch_gh(monkeypatch, *, repo="Example-Academy/v1API", token="tok",
              base="main", status=200, data=None):
    """Stub the GitHub App stack that _branch_has_commits_vs_base imports."""
    pr_mod = types.ModuleType("pr_lifecycle.pr")
    pr_mod._GH_API = "https://api.github.com"
    pr_mod._gh_token = lambda repo_full: token

    async def _default_branch(repo_full, tok):
        return base
    pr_mod.resolve_default_branch = _default_branch

    async def _get_with_status(url, tok):
        return status, data
    pr_mod._gh_get_with_status = _get_with_status

    sp_mod = types.ModuleType("v2.orchestration.spec_pipeline")
    sp_mod._project_repo_slug = lambda project: repo

    monkeypatch.setitem(sys.modules, "pr_lifecycle.pr", pr_mod)
    monkeypatch.setitem(sys.modules, "v2.orchestration.spec_pipeline", sp_mod)


def test_zero_commits_ahead_is_false(monkeypatch):
    _patch_gh(monkeypatch, data={"ahead_by": 0, "status": "identical"})
    assert asyncio.run(fr._branch_has_commits_vs_base({"id": "p"}, "br")) is False


def test_real_delta_is_true(monkeypatch):
    _patch_gh(monkeypatch, data={"ahead_by": 3})
    assert asyncio.run(fr._branch_has_commits_vs_base({"id": "p"}, "br")) is True


def test_ambiguous_falls_through_to_none(monkeypatch):
    # non-200 → None (only settle on proof)
    _patch_gh(monkeypatch, status=404, data=None)
    assert asyncio.run(fr._branch_has_commits_vs_base({"id": "p"}, "br")) is None
    # 200 but no ahead_by field → None
    _patch_gh(monkeypatch, status=200, data={"status": "identical"})
    assert asyncio.run(fr._branch_has_commits_vs_base({"id": "p"}, "br")) is None


def test_no_repo_slug_is_none(monkeypatch):
    _patch_gh(monkeypatch, repo="", data={"ahead_by": 0})
    assert asyncio.run(fr._branch_has_commits_vs_base({"id": "p"}, "br")) is None


def test_base_equals_branch_is_none(monkeypatch):
    # comparing a branch to itself is meaningless → don't settle
    _patch_gh(monkeypatch, base="br", data={"ahead_by": 0})
    assert asyncio.run(fr._branch_has_commits_vs_base({"id": "p"}, "br")) is None
