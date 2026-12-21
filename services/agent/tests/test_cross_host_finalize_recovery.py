"""Regression for the 2026-06-03 cross-host finalize-push root fix.

Layout that bit spec_3b5663a588fe4eee:
  - Executor runs on host A, todo completes, per-todo push made the
    branch durable on GitHub.
  - Finalize runs on host B (load balancer picks freely).
  - B has no `/workspaces/<id>/.git` — `has_existing_checkout=False`.
  - Old code: failed with "workspace has no .git on this host" even
    though the work IS durable on GitHub. The customer's PR was lost.

The ROOT fix treats the local workspace as a CACHE and the remote
branch as the source of truth. When the cache is missing, finalize
calls `_lheavy_ensure_workspace` (the same helper preflight uses)
to rebuild the cache from the remote, then proceeds to push as
normal — which is a no-op fast-forward because local now mirrors
remote.

Tests lock the new contract:
  1. Reclone success → push proceeds (no-op fast-forward) → ok.
  2. Reclone failure + remote at expected sha → no-op (work durable).
  3. Reclone failure + remote at DIFFERENT sha → fail with both shas.
  4. Reclone failure + remote absent → fail with the truly-lost msg.
  5. Empty branch → fail immediately, no helpers consulted.
  6. Workspace present locally → reclone NOT called (happy path).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.mark.asyncio
async def test_reclone_success_falls_through_to_push():
    """Workspace gone locally → reclone succeeds → push runs (no-op
    fast-forward) → ok. This is the canonical cross-host success."""
    from v2.orchestration import spec_pipeline_v2 as sp

    fake_push = MagicMock()
    fake_push.returncode = 0
    fake_push.stderr = b""

    # has_existing_checkout: False on entry, True after reclone.
    checkout_states = iter([False, True, True])

    def _checkout_side(path):
        return next(checkout_states)

    with patch.object(sp._ws_pool, "has_existing_checkout", side_effect=_checkout_side), \
         patch.object(sp, "_lheavy_ensure_workspace",
                      new=AsyncMock(return_value=True)) as mock_reclone, \
         patch.object(sp, "_resolve_repo_full_and_token",
                      new=AsyncMock(return_value=("org/repo", "tok"))), \
         patch("subprocess.run", return_value=fake_push) as mock_subprocess:
        ok, err = await sp._lheavy_push_branch(
            spec_id="spec_X",
            project_id="proj_Y",
            project={"name": "P"},
            branch="squadcode/test-branch",
            expected_commit_sha="abc123",
        )
    assert ok is True
    assert err == ""
    assert mock_reclone.call_count == 1, "expected reclone to fire exactly once"
    # The push subprocess must have run after reclone.
    assert mock_subprocess.called


@pytest.mark.asyncio
async def test_reclone_fails_but_remote_at_expected_sha_is_noop():
    """Reclone hit a transient (disk, network) but the remote branch
    IS at the expected commit. Work is durable; no-op the push so the
    PR-open downstream still fires."""
    from v2.orchestration import spec_pipeline_v2 as sp

    with patch.object(sp._ws_pool, "has_existing_checkout", return_value=False), \
         patch.object(sp, "_lheavy_ensure_workspace",
                      new=AsyncMock(return_value=False)), \
         patch.object(sp._ws_pool, "remote_branch_head_sha", return_value="abc123def456"), \
         patch.object(sp, "_resolve_repo_full_and_token",
                      new=AsyncMock(return_value=("org/repo", "tok"))):
        ok, err = await sp._lheavy_push_branch(
            spec_id="spec_X",
            project_id="proj_Y",
            project={"name": "P"},
            branch="squadcode/test-branch",
            expected_commit_sha="abc123def456",
        )
    assert ok is True
    assert err == ""


@pytest.mark.asyncio
async def test_reclone_fails_remote_sha_mismatch_fails_with_both_shas():
    """Reclone failed AND remote is at a DIFFERENT sha than expected.
    Diverged state — operator must reconcile. Error must surface both
    shas so the divergence is visible."""
    from v2.orchestration import spec_pipeline_v2 as sp

    with patch.object(sp._ws_pool, "has_existing_checkout", return_value=False), \
         patch.object(sp, "_lheavy_ensure_workspace",
                      new=AsyncMock(return_value=False)), \
         patch.object(sp._ws_pool, "remote_branch_head_sha", return_value="oldsha1234"), \
         patch.object(sp, "_resolve_repo_full_and_token",
                      new=AsyncMock(return_value=("org/repo", "tok"))):
        ok, err = await sp._lheavy_push_branch(
            spec_id="spec_X",
            project_id="proj_Y",
            project={"name": "P"},
            branch="squadcode/test-branch",
            expected_commit_sha="newsha9999",
        )
    assert ok is False
    assert "diverged" in err.lower() or "does not match" in err.lower() or "while expected" in err.lower()
    assert "oldsha1234"[:10] in err
    assert "newsha9999"[:10] in err


@pytest.mark.asyncio
async def test_reclone_fails_remote_absent_fails_honestly():
    """Reclone failed AND remote has no branch — per-todo push never
    reached GitHub. Truly unrecoverable. The error must say so."""
    from v2.orchestration import spec_pipeline_v2 as sp

    with patch.object(sp._ws_pool, "has_existing_checkout", return_value=False), \
         patch.object(sp, "_lheavy_ensure_workspace",
                      new=AsyncMock(return_value=False)), \
         patch.object(sp._ws_pool, "remote_branch_head_sha", return_value=""), \
         patch.object(sp, "_resolve_repo_full_and_token",
                      new=AsyncMock(return_value=("org/repo", "tok"))):
        ok, err = await sp._lheavy_push_branch(
            spec_id="spec_X",
            project_id="proj_Y",
            project={"name": "P"},
            branch="squadcode/test-branch",
            expected_commit_sha="newsha9999",
        )
    assert ok is False
    assert "does not exist on the remote" in err.lower() or "unrecoverable" in err.lower()


@pytest.mark.asyncio
async def test_empty_branch_fails_immediately():
    """Empty branch is a programmer error — fail early without
    consulting reclone/remote helpers."""
    from v2.orchestration import spec_pipeline_v2 as sp
    ok, err = await sp._lheavy_push_branch(
        spec_id="spec_X",
        project_id="proj_Y",
        project={"name": "P"},
        branch="",
    )
    assert ok is False
    assert "no branch" in err.lower()


@pytest.mark.asyncio
async def test_workspace_present_does_not_reclone():
    """Happy path — workspace already exists locally → reclone must
    NOT fire. This guarantees the new code is zero-cost for the
    case where finalize lands on the executor's own host."""
    from v2.orchestration import spec_pipeline_v2 as sp

    fake_push = MagicMock()
    fake_push.returncode = 0
    fake_push.stderr = b""

    with patch.object(sp._ws_pool, "has_existing_checkout", return_value=True), \
         patch.object(sp, "_lheavy_ensure_workspace",
                      new=AsyncMock(return_value=True)) as mock_reclone, \
         patch.object(sp._ws_pool, "remote_branch_head_sha",
                      return_value="should-not-be-called") as mock_probe, \
         patch.object(sp, "_resolve_repo_full_and_token",
                      new=AsyncMock(return_value=("org/repo", "tok"))), \
         patch("subprocess.run", return_value=fake_push):
        ok, err = await sp._lheavy_push_branch(
            spec_id="spec_X",
            project_id="proj_Y",
            project={"name": "P"},
            branch="squadcode/test-branch",
            expected_commit_sha="abc",
        )
    assert ok is True
    assert err == ""
    assert mock_reclone.call_count == 0, (
        "Happy path called reclone — that wastes a fetch + checkout on "
        "every same-host finalize."
    )
    assert mock_probe.call_count == 0, (
        "Happy path called the remote-sha probe — that wastes a "
        "git ls-remote round-trip on every same-host finalize."
    )
