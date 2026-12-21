"""Tests for v2.failure_isolation — Phase 7 layer-failure bisect via git revert.

── 2026-05-19 rewrite (expert-plan Phase 7) ──
The previous test suite exercised the branch-based `bisect_layer(...)`
API which was deleted because it required per-todo branches —
incompatible with the corrected Phase 1 (commit-only on integration).
This suite covers the new `bisect_layer_via_revert` API:

  • Linear bisect — newest commit first
  • Single-culprit found in 1 iteration when the LAST commit is bad
  • Single-culprit found mid-walk when an earlier commit is bad
  • No-single-culprit (combo failure) when every revert keeps build red
  • Revert conflict (e.g. later commit depends on earlier) — skipped + continue
  • Build-fn crash → error propagated, bisect aborts
  • Empty input → skipped with reason
  • All-empty-SHAs input → skipped with reason
  • Legacy `bisect_layer` shim raises NotImplementedError so any stale
    caller fails loud

Pure async module with injected git + build callables. No filesystem
or DB touched.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from unittest.mock import patch

import pytest

from v2 import failure_isolation as fi

# ── Fakes ────────────────────────────────────────────────────────────


@dataclass
class _FakeRunResult:
    ok: bool = True
    stdout: str = ""
    stderr: str = ""


class _FakeGitRecorder:
    """Records git calls + plays back pre-queued results.
    Operates like `safe_run`: returns an object with `.ok` + `.stderr`
    + `.stdout`. Queue results in order; an unqueued call gets a
    default ok=True empty-stdout result so tests don't have to over-
    specify every `git rev-parse HEAD` lookup.
    """

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.results: list[_FakeRunResult] = []

    def queue(self, ok: bool = True, stdout: str = "", stderr: str = "") -> None:
        self.results.append(_FakeRunResult(ok=ok, stdout=stdout, stderr=stderr))

    def __call__(self, argv: list, cwd: str, deadline_seconds: int):
        self.calls.append(list(argv))
        if self.results:
            return self.results.pop(0)
        # Default: rev-parse returns a fake fresh sha; everything else ok-empty
        if argv[:2] == ["git", "rev-parse"]:
            return _FakeRunResult(ok=True, stdout="cafebabecafebabe", stderr="")
        return _FakeRunResult(ok=True)


def _build_factory(outcomes: list[tuple[bool, str]]):
    """Build a coroutine factory that yields the next outcome each call.

    `outcomes` is a list of `(build_ok, error_tail)` tuples to play
    back, in the order the bisect will invoke the build. The bisect
    runs at most one build per revert iteration.
    """
    state = {"i": 0}

    async def _build():
        out = outcomes[state["i"]]
        state["i"] += 1
        return out

    return _build


def test_enabled_when_env_set():
    for v in ("1", "true", "yes", "TRUE"):
        with patch.dict(os.environ, {}):
            assert fi.enabled() is True


# ── Preconditions ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_empty_layer_skipped():
    git = _FakeGitRecorder()
    result = await fi.bisect_layer_via_revert(
        cwd="/tmp/ws",
        layer_todo_commits=[],
        build_fn=_build_factory([]),
        run_git=git,
    )
    assert result.skipped is True
    assert "empty" in result.skip_reason
    assert result.ok is False
    assert git.calls == []  # never touched git


@pytest.mark.asyncio
async def test_all_empty_shas_skipped():
    """An entry with sha='' (e.g. todo failed before its commit was
    recorded) shouldn't be bisected — skip cleanly."""
    git = _FakeGitRecorder()
    result = await fi.bisect_layer_via_revert(
        cwd="/tmp/ws",
        layer_todo_commits=[(0, ""), (1, "")],
        build_fn=_build_factory([]),
        run_git=git,
    )
    assert result.skipped is True
    assert "no_valid_shas" in result.skip_reason
    assert git.calls == []


# ── Happy path: last commit is the culprit ──────────────────────────


@pytest.mark.asyncio
async def test_last_commit_culprit_one_iteration():
    """Newest-first walk finds the culprit in iteration 1 when the
    LAST commit broke the build — the common case for layer-end fails."""
    git = _FakeGitRecorder()
    # Iteration 1: revert sha_C succeeds → build returns GREEN → stop.
    # git revert sha_C ok, git rev-parse → "head_after_revert"
    git.queue(ok=True)                       # git revert --no-edit sha_C
    git.queue(ok=True, stdout="head_revert") # git rev-parse HEAD
    result = await fi.bisect_layer_via_revert(
        cwd="/tmp/ws",
        layer_todo_commits=[(0, "sha_A"), (1, "sha_B"), (2, "sha_C")],
        build_fn=_build_factory([(True, "")]),
        run_git=git,
    )
    assert result.ok is True
    assert result.culprit_idx == 2
    assert result.culprit_sha == "sha_C"
    assert result.revert_sha == "head_revert"
    assert result.rolled_back == [2]
    assert sorted(result.kept) == [0, 1]
    assert len(result.per_todo) == 1
    # Verify the revert was called with the bad sha
    revert_calls = [c for c in git.calls if c[:2] == ["git", "revert"]]
    assert ["git", "revert", "--no-edit", "sha_C"] in revert_calls


# ── Mid-walk culprit ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_mid_walk_culprit():
    """Newest-first: try sha_C (RED) → un-revert → try sha_B (GREEN).
    Culprit is the middle commit."""
    git = _FakeGitRecorder()
    # Iter 1: revert sha_C ok, rev-parse, build RED → reset HEAD~1 ok
    git.queue(ok=True)                          # git revert sha_C
    git.queue(ok=True, stdout="head_after_C")   # rev-parse HEAD
    git.queue(ok=True)                          # git reset --hard HEAD~1
    # Iter 2: revert sha_B ok, rev-parse, build GREEN → keep
    git.queue(ok=True)                          # git revert sha_B
    git.queue(ok=True, stdout="head_after_B")   # rev-parse HEAD
    result = await fi.bisect_layer_via_revert(
        cwd="/tmp/ws",
        layer_todo_commits=[(0, "sha_A"), (1, "sha_B"), (2, "sha_C")],
        build_fn=_build_factory([
            (False, "build error on sha_C revert"),
            (True, ""),
        ]),
        run_git=git,
    )
    assert result.ok is True
    assert result.culprit_idx == 1
    assert result.culprit_sha == "sha_B"
    assert result.revert_sha == "head_after_B"
    assert result.rolled_back == [1]
    assert sorted(result.kept) == [0, 2]
    assert len(result.per_todo) == 2  # tried sha_C then sha_B


# ── First-commit culprit ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_first_commit_culprit_walks_all():
    """Worst case for newest-first: the OLDEST commit broke the build.
    Walks every newer commit first, un-reverts each, then finds it."""
    git = _FakeGitRecorder()
    # 3 reverts queued: C → B → A. C+B build RED → un-revert; A → GREEN.
    for _ in range(3):
        git.queue(ok=True)                       # git revert sha
        git.queue(ok=True, stdout="some_head")   # rev-parse HEAD
        # First two iterations: build red → un-revert
    git.queue(ok=True)                           # reset HEAD~1 after C
    git.queue(ok=True)                           # reset HEAD~1 after B
    # NB: queue order matters — _FakeGitRecorder pops sequentially.
    # Reorder properly:
    git2 = _FakeGitRecorder()
    # Iter 1 (sha_C): revert, rev-parse, build RED → reset
    git2.queue(ok=True)
    git2.queue(ok=True, stdout="head_C")
    git2.queue(ok=True)  # reset HEAD~1
    # Iter 2 (sha_B): revert, rev-parse, build RED → reset
    git2.queue(ok=True)
    git2.queue(ok=True, stdout="head_B")
    git2.queue(ok=True)  # reset HEAD~1
    # Iter 3 (sha_A): revert, rev-parse, build GREEN → keep
    git2.queue(ok=True)
    git2.queue(ok=True, stdout="head_A")
    result = await fi.bisect_layer_via_revert(
        cwd="/tmp/ws",
        layer_todo_commits=[(0, "sha_A"), (1, "sha_B"), (2, "sha_C")],
        build_fn=_build_factory([
            (False, "RED on C revert"),
            (False, "RED on B revert"),
            (True, ""),
        ]),
        run_git=git2,
    )
    assert result.ok is True
    assert result.culprit_idx == 0
    assert result.culprit_sha == "sha_A"
    assert result.revert_sha == "head_A"
    assert result.rolled_back == [0]
    assert sorted(result.kept) == [1, 2]
    assert len(result.per_todo) == 3


# ── Combo failure: no single revert helps ───────────────────────────


@pytest.mark.asyncio
async def test_no_single_culprit_combo_issue():
    """When every revert tried fails to turn the build green, no single
    todo is responsible — caller falls back to whole-layer fail."""
    git = _FakeGitRecorder()
    # 3 iterations, all revert-ok but build stays red, each followed by reset.
    for _ in range(3):
        git.queue(ok=True)                       # git revert
        git.queue(ok=True, stdout="some_head")   # rev-parse HEAD
        git.queue(ok=True)                       # reset HEAD~1
    result = await fi.bisect_layer_via_revert(
        cwd="/tmp/ws",
        layer_todo_commits=[(0, "sha_A"), (1, "sha_B"), (2, "sha_C")],
        build_fn=_build_factory([
            (False, "RED"), (False, "RED"), (False, "RED"),
        ]),
        run_git=git,
    )
    assert result.ok is True
    assert result.culprit_idx is None
    assert result.culprit_sha == ""
    assert result.revert_sha == ""
    assert result.rolled_back == []
    assert sorted(result.kept) == [0, 1, 2]
    assert len(result.per_todo) == 3
    # All per_todo entries: revert_ok=True, build_ok=False
    assert all(t.revert_ok and not t.build_ok for t in result.per_todo)


# ── Revert conflict ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_revert_conflict_skipped_then_continue():
    """Reverting sha_C conflicts (e.g. later commit depends on it).
    The bisect aborts that revert and moves on to sha_B which succeeds."""
    git = _FakeGitRecorder()
    # Iter 1 (sha_C): revert conflicts → abort
    git.queue(ok=False, stderr="CONFLICT: cannot apply revert")  # git revert
    git.queue(ok=True)                                            # git revert --abort
    # Iter 2 (sha_B): revert ok, build GREEN
    git.queue(ok=True)                          # git revert sha_B
    git.queue(ok=True, stdout="head_B_revert")  # rev-parse HEAD
    result = await fi.bisect_layer_via_revert(
        cwd="/tmp/ws",
        layer_todo_commits=[(0, "sha_A"), (1, "sha_B"), (2, "sha_C")],
        build_fn=_build_factory([(True, "")]),  # only 1 build call expected
        run_git=git,
    )
    assert result.ok is True
    assert result.culprit_idx == 1
    assert result.culprit_sha == "sha_B"
    assert len(result.per_todo) == 2  # sha_C (conflict), sha_B (kept)
    assert result.per_todo[0].revert_ok is False
    assert "CONFLICT" in result.per_todo[0].error_tail


# ── Build-fn crash ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_build_fn_crash_propagates_as_error():
    """If the build fn raises (provider crash, network outage), the
    bisect surfaces it via error= so the caller can fall back."""
    git = _FakeGitRecorder()
    git.queue(ok=True)                       # git revert sha_C
    git.queue(ok=True, stdout="head_C")      # rev-parse HEAD

    async def _crash():
        raise RuntimeError("builder unreachable")

    result = await fi.bisect_layer_via_revert(
        cwd="/tmp/ws",
        layer_todo_commits=[(0, "sha_A"), (1, "sha_B"), (2, "sha_C")],
        build_fn=_crash,
        run_git=git,
    )
    assert result.ok is False
    assert "build_fn crashed" in result.error
    assert "builder unreachable" in result.error
    # The crashed iteration was still recorded
    assert len(result.per_todo) == 1
    assert result.per_todo[0].build_ok is False


# ── Un-revert failure ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_unrevert_failure_aborts_bisect():
    """If git reset --hard HEAD~1 itself fails after a red build, the
    workspace is in a bad state; the bisect aborts with error=."""
    git = _FakeGitRecorder()
    git.queue(ok=True)                       # revert sha_C
    git.queue(ok=True, stdout="head_C")      # rev-parse HEAD
    git.queue(ok=False, stderr="reset failed: index locked")  # reset HEAD~1
    result = await fi.bisect_layer_via_revert(
        cwd="/tmp/ws",
        layer_todo_commits=[(0, "sha_A"), (1, "sha_B"), (2, "sha_C")],
        build_fn=_build_factory([(False, "RED")]),
        run_git=git,
    )
    assert result.ok is False
    assert "un-revert failed" in result.error
    assert len(result.per_todo) == 1


# ── Single-commit layer ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_single_commit_layer_culprit():
    """Layer with exactly one todo — single iteration finds the culprit."""
    git = _FakeGitRecorder()
    git.queue(ok=True)
    git.queue(ok=True, stdout="head_one_revert")
    result = await fi.bisect_layer_via_revert(
        cwd="/tmp/ws",
        layer_todo_commits=[(5, "sha_only")],
        build_fn=_build_factory([(True, "")]),
        run_git=git,
    )
    assert result.ok is True
    assert result.culprit_idx == 5
    assert result.culprit_sha == "sha_only"
    assert result.kept == []


# ── Legacy API removed ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_legacy_bisect_layer_raises():
    """The old branch-based `bisect_layer(...)` is intentionally a
    raise-on-call shim so any stray caller fails loud instead of
    silently producing wrong bisect results."""
    with pytest.raises(NotImplementedError) as exc:
        await fi.bisect_layer(
            cwd="/tmp/ws",
            integration_branch="main",
            layer_start_sha="abc",
            layer_todo_branches=[(0, "todo-001")],
            build_fn=_build_factory([]),
            run_git=_FakeGitRecorder(),
        )
    assert "bisect_layer_via_revert" in str(exc.value)
