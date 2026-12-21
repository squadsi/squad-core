"""Regression for the 2026-10-04 non-fast-forward finalize-push recovery.

Layout that bit spec_df11857563a44903 (Acme / Example-Academy/b2bService):
  - The SAME remote branch (squadcode/<ts>-<slug>) is pushed repeatedly —
    per-todo AND at finalize — sometimes from DIFFERENT EB hosts.
  - A host with a STALE local checkout (workspace_pool reuses the checkout
    without fetching) pushes a branch the remote is already AHEAD of.
  - GitHub rejects the push "non-fast-forward" even though the work is fully
    durable on the remote (an earlier / sibling push carried a SUPERSET).
  - Old code: ANY push failure was terminal → the milestone died → the whole
    spec was wrongly downgraded to `partial_success`.

The fix completes the OTHER half of the 2026-06-03 cross-host recovery: on a
non-fast-forward rejection, fetch the remote branch and — if it PROVABLY
contains the local branch tip (and, for the finalize caller, the
executor-recorded `expected_commit_sha`) — treat the push as a durable no-op
success. NON-DESTRUCTIVE: fetch + ancestry reads only, NEVER a force-push. A
genuinely diverged branch (neither side contains the other) fails honestly.

Tests lock the contract:
  1. non-ff + remote contains local tip (+ expected)      → durable success.
  2. non-ff + genuine divergence                          → honest fail, NO force.
  3. non-ff + expected_commit_sha NOT on remote           → honest fail (R1).
  4. a NON-non-ff push error                              → terminal, no fetch.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

_NONFF_STDERR = (
    b"To https://github.com/Example-Academy/b2bService.git\n"
    b" ! [rejected]        squadcode/x -> squadcode/x (non-fast-forward)\n"
    b"error: failed to push some refs to '...'\n"
)
_LOCAL_TIP = b"a" * 40
_EXPECTED = "b" * 40


def _mk(returncode=0, stdout=b"", stderr=b""):
    m = MagicMock()
    m.returncode = returncode
    m.stdout = stdout
    m.stderr = stderr
    return m


def _run_factory(*, push_rc=1, push_err=_NONFF_STDERR,
                 fetch_rc=0, revparse_rc=0,
                 ancestor_ok_for=("tip", "expected")):
    """Build a subprocess.run side_effect that dispatches on the git verb.

    `ancestor_ok_for` names which merge-base --is-ancestor <sha> calls return 0
    (contained). 'tip' = the local branch tip, 'expected' = expected_commit_sha.
    """
    def _side(cmd, *a, **kw):
        c = list(cmd)
        if c[:3] == ["git", "push", "origin"]:
            return _mk(returncode=push_rc, stderr=push_err if push_rc else b"")
        if c[:2] == ["git", "fetch"]:
            return _mk(returncode=fetch_rc,
                       stderr=b"" if fetch_rc == 0 else b"fatal: fetch failed")
        if c[:2] == ["git", "rev-parse"]:
            return _mk(returncode=revparse_rc,
                       stdout=_LOCAL_TIP if revparse_rc == 0 else b"")
        if c[:3] == ["git", "merge-base", "--is-ancestor"]:
            sha = c[3]
            which = "expected" if sha == _EXPECTED else "tip"
            return _mk(returncode=0 if which in ancestor_ok_for else 1)
        # remote set-url (token inject / scrub) and anything else: ok.
        return _mk(returncode=0)
    return _side


def _call(branch="squadcode/x", expected_commit_sha=""):
    """Drive the coroutine to completion. Plain `asyncio.run` so the suite
    needs no pytest-asyncio plugin and the recovery's `asyncio.to_thread`
    calls have a real running loop."""
    from v2.orchestration import spec_pipeline_v2 as sp

    async def _run():
        with patch.object(sp._ws_pool, "has_existing_checkout",
                          return_value=True), \
             patch.object(sp, "_resolve_repo_full_and_token",
                          new=AsyncMock(return_value=("org/repo", "tok"))):
            return await sp._lheavy_push_branch(
                spec_id="spec_X", project_id="proj_Y", project={"name": "P"},
                branch=branch, expected_commit_sha=expected_commit_sha,
            )
    return asyncio.run(_run())


def test_nonff_remote_contains_work_is_durable_success():
    """Remote proven to contain the local tip + expected sha → no-op success,
    flipping the false partial_success into a clean completion."""
    with patch("subprocess.run",
               side_effect=_run_factory(ancestor_ok_for=("tip", "expected"))):
        ok, err = _call(expected_commit_sha=_EXPECTED)
    assert ok is True
    assert err == ""


def test_nonff_divergence_fails_honestly_without_force():
    """Remote has commits the local tip is NOT an ancestor of → genuine
    divergence → honest fail. CRITICALLY: never a force-push."""
    side = _run_factory(ancestor_ok_for=())  # tip not contained
    with patch("subprocess.run", side_effect=side) as mock_run:
        ok, err = _call()
    assert ok is False
    assert "diverged" in err.lower()
    for call in mock_run.call_args_list:
        cmd = call.args[0] if call.args else []
        joined = " ".join(cmd)
        assert "--force" not in joined and "-f" not in cmd, (
            f"recovery must NEVER force-push, saw: {joined}"
        )


def test_nonff_expected_sha_not_on_remote_fails():
    """The local tip is contained but the executor-recorded expected commit is
    NOT → the milestone's credited work is unshipped → MUST fail, not claim a
    false completion (fable R1: strictly no weaker than the durable precedent)."""
    with patch("subprocess.run",
               side_effect=_run_factory(ancestor_ok_for=("tip",))):
        ok, err = _call(expected_commit_sha=_EXPECTED)
    assert ok is False
    assert "diverged" in err.lower()


def test_non_nonfastforward_error_stays_terminal_no_fetch():
    """A push failure that is NOT a non-fast-forward (e.g. auth) keeps the
    pre-fix terminal behavior and never triggers the fetch-based recovery."""
    side = _run_factory(push_rc=1, push_err=b"fatal: Authentication failed")
    with patch("subprocess.run", side_effect=side) as mock_run:
        ok, err = _call()
    assert ok is False
    assert "push exited" in err.lower()
    for call in mock_run.call_args_list:
        cmd = call.args[0] if call.args else []
        assert cmd[:2] != ["git", "fetch"], (
            "non-ff recovery fired on a non-non-ff error"
        )
