"""test_local_repo_pull_race_guard — Tier B, 2026-05-26.

Pins the post-lock skip-redundant-pull guard added to
`LocalRepoManager.pull`. Real production failure mode this targets:

  When 3 concurrent `ensure_repo` calls all see `is_stale=True` before
  any of them gets the per-repo lock, the lock serializes them — but
  each then runs a full `git fetch + reset --hard origin/<branch>`
  even though sibling threads ALREADY refreshed in the same window.
  Observed 2026-05-26 in spec_0dc2c4cc log: `acmev1` pulled 3×
  back-to-back in 5 seconds.

The fix: pull() re-checks `is_stale` INSIDE the lock and returns False
(no-op) when a sibling has already refreshed. `force=True` bypasses
the check for callers that genuinely want a fresh fetch.

Tests bind `_run_git` to a counter so we can verify how many actual
git operations fired without spinning up a real repo.
"""
from __future__ import annotations

import threading

import pytest


@pytest.fixture
def stub_manager(tmp_path, monkeypatch):
    """Build a LocalRepoManager whose underlying git ops are mocked so
    we can count actual fetches and control is_stale state without
    standing up a real repo. The manager itself is the production class
    — we ONLY swap subprocess-level methods."""
    from workspace.local_repo import LocalRepoManager

    mgr = LocalRepoManager(
        project_id="proj_test",
        repos={"main": "owner/repo"},
        github_token="ghs_test",
        tenant_id="tenant_test",
    )

    # Pretend the repo is already cloned + freshness manageable.
    monkeypatch.setattr(mgr, "is_cloned", lambda alias: True)
    monkeypatch.setattr(
        mgr, "_get_repo_path",
        lambda alias: tmp_path / alias,
    )
    monkeypatch.setattr(
        mgr, "_get_remote_url",
        lambda alias: "https://github.com/owner/repo.git",
    )
    monkeypatch.setattr(mgr, "get_current_branch", lambda alias: "main")

    # Count git operations.
    git_calls: list[tuple[str, ...]] = []

    class _StubResult:
        stdout = ""
        stderr = ""

    def _stub_run_git(repo_path, *args, check=True, deadline=900):
        git_calls.append(args)
        return _StubResult()

    monkeypatch.setattr(mgr, "_run_git", _stub_run_git)

    # Make is_stale controllable from tests via a flag we toggle.
    state = {"stale": True}
    monkeypatch.setattr(mgr, "is_stale", lambda alias: state["stale"])

    return mgr, git_calls, state


def test_pull_skips_when_sibling_already_pulled(stub_manager):
    """The core fix: when is_stale flips to False AFTER another
    thread pulled, the second pull() inside the lock must return False
    and run ZERO git operations."""
    mgr, git_calls, state = stub_manager

    # First pull: stale=True, should actually fetch.
    result_a = mgr.pull("main")
    assert result_a is True
    # First pull fired the actual git commands.
    pre_count = len(git_calls)
    assert pre_count > 0, "first pull should issue git commands"

    # Sibling already updated _last_pull (simulate by flipping the
    # is_stale flag — production code does this via mgr._last_pull).
    state["stale"] = False

    # Second pull: must skip — no new git commands.
    result_b = mgr.pull("main")
    assert result_b is False, "second pull must skip when not stale"
    assert len(git_calls) == pre_count, (
        f"second pull should not issue git commands, "
        f"but call count went {pre_count} → {len(git_calls)}"
    )


def test_pull_force_bypasses_stale_check(stub_manager):
    """`force=True` callers must get a fresh fetch even when not stale.
    Webhook handlers reacting to a push event use this — the on-disk
    HEAD might match recent _last_pull, but the webhook signals new
    upstream commits beyond what we know about."""
    mgr, git_calls, state = stub_manager

    # Set stale=False to simulate "we just pulled, but caller insists".
    state["stale"] = False

    result = mgr.pull("main", force=True)
    assert result is True
    assert len(git_calls) > 0, "force=True must always run git commands"


def test_pull_runs_when_stale_and_not_forced(stub_manager):
    """Sanity: stale=True + force=False (the normal path) still runs."""
    mgr, git_calls, _state = stub_manager

    result = mgr.pull("main")
    assert result is True
    assert len(git_calls) > 0


def test_ensure_repo_threads_force_pull_through_to_pull(monkeypatch, tmp_path):
    """`ensure_repo(force_pull=True)` must pass force=True down to
    pull() — otherwise the new staleness guard would silently no-op
    the force request when a recent sibling pull masked staleness."""
    from workspace.local_repo import LocalRepoManager

    mgr = LocalRepoManager(
        project_id="proj_test",
        repos={"main": "owner/repo"},
        github_token="ghs_test",
        tenant_id="tenant_test",
    )
    monkeypatch.setattr(mgr, "is_cloned", lambda alias: True)
    monkeypatch.setattr(
        mgr, "_get_repo_path",
        lambda alias: tmp_path / alias,
    )
    monkeypatch.setattr(mgr, "default_branch", lambda alias: "main")
    monkeypatch.setattr(mgr, "is_stale", lambda alias: False)  # NOT stale
    monkeypatch.setattr(mgr, "get_current_branch", lambda alias: "main")

    # Record what pull was called with.
    seen_kwargs = {}

    def _stub_pull(alias, branch=None, force=False):
        seen_kwargs["alias"] = alias
        seen_kwargs["branch"] = branch
        seen_kwargs["force"] = force
        return True

    monkeypatch.setattr(mgr, "pull", _stub_pull)

    mgr.ensure_repo("main", force_pull=True)
    assert seen_kwargs.get("force") is True, (
        "ensure_repo(force_pull=True) must invoke pull(force=True). "
        "Without that, the new staleness guard inside pull() would "
        "silently skip the requested force fetch."
    )


def test_concurrent_pulls_serialize_and_skip(stub_manager):
    """Integration: 3 threads racing into pull() should produce
    exactly ONE git-call burst — the first thread does the work, the
    other two see _last_pull was just updated and skip.

    Without the guard, this test would observe 3 separate git
    fetch+reset sequences (the exact 3×Pulled production symptom)."""
    mgr, git_calls, state = stub_manager

    # All three threads start with stale=True.
    # The first thread to acquire the lock will update _last_pull
    # (production code does this in the success path); we simulate by
    # having the stub set state["stale"]=False after the first fetch.
    first_done = threading.Event()

    original_run_git = mgr._run_git

    def _flip_stale_after_first_pull(repo_path, *args, check=True, deadline=900):
        result = original_run_git(repo_path, *args, check=check, deadline=deadline)
        if not first_done.is_set() and args and args[0] == "reset":
            # First pull just finished its reset → mark fresh.
            state["stale"] = False
            first_done.set()
        return result

    import types
    mgr._run_git = types.MethodType(
        lambda self, *a, **kw: _flip_stale_after_first_pull(*a, **kw),
        mgr,
    )

    results = [None, None, None]

    def _try_pull(idx):
        results[idx] = mgr.pull("main")

    threads = [threading.Thread(target=_try_pull, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    # Exactly one pull should report True; the rest False.
    truthy = [r for r in results if r is True]
    falsy = [r for r in results if r is False]
    assert len(truthy) == 1, f"expected 1 actual pull, got {len(truthy)}: {results}"
    assert len(falsy) == 2, f"expected 2 skipped pulls, got {len(falsy)}: {results}"

    # Git ops: exactly one fetch+reset sequence, not three.
    fetches = [c for c in git_calls if c and c[0] == "fetch"]
    resets = [c for c in git_calls if c and c[0] == "reset"]
    assert len(fetches) == 1, f"expected 1 git fetch, got {len(fetches)}"
    assert len(resets) == 1, f"expected 1 git reset, got {len(resets)}"
