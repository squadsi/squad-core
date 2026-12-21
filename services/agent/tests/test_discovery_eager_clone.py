"""test_discovery_eager_clone — Plan B, 2026-05-26.

Pins the eager pre-clone behavior at discovery start:
- One clone task per SINGLE-repo project (covered by project_default_repos).
- Multi-repo projects are skipped (no default to pre-pick).
- Errors in eager clone are swallowed (caught + logged) so a flaky git
  remote can't kill the discovery loop.
- ensure_repo runs in a thread executor (not the event loop) — the
  blocking subprocess can't starve the LLM call or Slack keepalives.

Tests target the extracted `_spawn_eager_clones` method directly so we
don't have to stand up a full DiscoveryAgent run (which would need
litellm + Bedrock + a real project graph).
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest


def _stub_agent(projects):
    """Build a minimal object that has only what _spawn_eager_clones touches:
    self.projects, self.github_token. The method binds via __get__ so it
    sees `self` correctly without instantiating the real DiscoveryAgent
    (which needs DB-backed atlas + litellm config).
    """
    from v2.agents.discovery.agent import DiscoveryAgent

    stub = SimpleNamespace(
        projects=projects,
        github_token="ghs_test_token",
    )
    # Bind the method to the stub instance so `self` resolves correctly.
    stub._spawn_eager_clones = DiscoveryAgent._spawn_eager_clones.__get__(stub)
    return stub


def _project(pid, repos, tenant_id="tenant_test"):
    return SimpleNamespace(id=pid, repos=repos, tenant_id=tenant_id)


@pytest.mark.asyncio
async def test_spawn_one_task_per_single_repo_project():
    """Single-repo projects get one task each; multi-repo skipped."""
    ensure_calls = []

    class StubMgr:
        def ensure_repo(self, alias, branch=None, force_pull=False):
            ensure_calls.append(alias)
            return "/fake/path"

    projects = [
        _project("proj_alpha", {"api": "owner/api"}),                # 1 repo → eager
        _project("proj_beta",  {"web": "owner/web", "api2": "owner/api2"}),  # 2 repos → lazy
        _project("proj_gamma", {"svc": "owner/svc"}),                # 1 repo → eager
    ]
    project_default_repos = {
        "proj_alpha": "api",
        "proj_gamma": "svc",
        # proj_beta intentionally absent — multi-repo, no default
    }

    with patch(
        "workspace.local_repo.get_manager",
        return_value=StubMgr(),
    ):
        agent = _stub_agent(projects)
        spawned = agent._spawn_eager_clones(project_default_repos)
        # Drain background tasks so the executor calls run before assert.
        await asyncio.sleep(0)
        await asyncio.gather(
            *[t for t in asyncio.all_tasks()
              if t.get_name().startswith("discovery_eager_clone_")
              and t is not asyncio.current_task()],
            return_exceptions=True,
        )

    assert spawned == 2, "expected 2 eager-clone tasks (single-repo projects)"
    assert sorted(ensure_calls) == ["api", "svc"], (
        f"expected ensure_repo to be called once per single-repo project, "
        f"got {ensure_calls}"
    )


@pytest.mark.asyncio
async def test_clone_failure_does_not_propagate():
    """If ensure_repo raises (e.g. network flake), the task swallows it
    and the discovery loop never sees the exception. This is critical:
    one unreachable repo must not crash the whole discovery run."""
    class FlakeyMgr:
        def ensure_repo(self, alias, branch=None, force_pull=False):
            raise RuntimeError("simulated network flake")

    projects = [_project("proj_flake", {"api": "owner/api"})]
    project_default_repos = {"proj_flake": "api"}

    with patch(
        "workspace.local_repo.get_manager",
        return_value=FlakeyMgr(),
    ):
        agent = _stub_agent(projects)
        spawned = agent._spawn_eager_clones(project_default_repos)
        # Drain so the exception path inside _eager_clone is executed.
        await asyncio.sleep(0)
        for t in list(asyncio.all_tasks()):
            if t.get_name().startswith("discovery_eager_clone_") and t is not asyncio.current_task():
                # gather catches the (already-swallowed) result — must
                # NOT re-raise. The test passes iff this returns cleanly.
                await t

    assert spawned == 1
    # No assertion on side-effects — the point is "no exception escaped."


@pytest.mark.asyncio
async def test_empty_project_default_repos_spawns_nothing():
    """If every project is multi-repo (no default), we spawn zero tasks
    — no work to do, no exceptions either."""
    projects = [
        _project("proj_x", {"a": "o/a", "b": "o/b"}),  # multi → skipped
    ]
    agent = _stub_agent(projects)
    spawned = agent._spawn_eager_clones({})  # empty defaults map
    assert spawned == 0
    # Sanity: no orphan clone tasks lingering.
    leftover = [
        t for t in asyncio.all_tasks()
        if t.get_name().startswith("discovery_eager_clone_")
    ]
    assert leftover == []


@pytest.mark.asyncio
async def test_ensure_repo_runs_in_executor_not_event_loop():
    """The blocking ensure_repo must run in the thread executor — if it
    ran inline on the event loop, a 30 s git clone would starve every
    other coroutine (Slack keepalives, the LLM call, the timer)."""
    import threading

    main_thread_id = threading.get_ident()
    seen_thread_ids: list[int] = []

    class ThreadProbeMgr:
        def ensure_repo(self, alias, branch=None, force_pull=False):
            seen_thread_ids.append(threading.get_ident())
            return "/fake/path"

    projects = [_project("proj_thread", {"api": "owner/api"})]
    with patch(
        "workspace.local_repo.get_manager",
        return_value=ThreadProbeMgr(),
    ):
        agent = _stub_agent(projects)
        agent._spawn_eager_clones({"proj_thread": "api"})
        # Drain.
        await asyncio.sleep(0)
        for t in list(asyncio.all_tasks()):
            if t.get_name().startswith("discovery_eager_clone_") and t is not asyncio.current_task():
                await t

    assert len(seen_thread_ids) == 1
    assert seen_thread_ids[0] != main_thread_id, (
        "ensure_repo ran on the event-loop thread — would block other "
        "coroutines. Must run via run_in_executor."
    )
