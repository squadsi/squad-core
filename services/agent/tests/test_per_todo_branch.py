"""Tests for v2.per_todo_branch — Phase 1 atomic per-todo branches.

The actual `git` calls are mocked via a callable; tests verify:
  - feature flag default-off + env-on
  - branch naming format
  - pr_meta extraction (incl. 0-based → 1-based conversion)
  - setup-workspace git sequence (fresh + persistent paths)
  - merge git sequence + "already up to date" tolerance
  - rejection of unclean branch names (defense vs. injection)
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from unittest.mock import patch

from v2 import per_todo_branch as ptb

# ── Fake `run_git` that records every call ──────────────────────────


@dataclass
class _FakeRunResult:
    ok: bool = True
    stdout: str = ""
    stderr: str = ""
    error: str = ""


class _FakeGitRecorder:
    """Records every (argv, cwd, deadline) tuple. Returns the next
    queued result; default OK if none queued."""

    def __init__(self):
        self.calls: list[tuple[list, str, int]] = []
        self.queue: list[_FakeRunResult] = []

    def queue_result(self, ok: bool = True, stderr: str = ""):
        self.queue.append(_FakeRunResult(ok=ok, stderr=stderr))

    def __call__(self, argv: list, cwd: str, deadline_seconds: int):
        self.calls.append((list(argv), cwd, deadline_seconds))
        if self.queue:
            return self.queue.pop(0)
        return _FakeRunResult(ok=True)


# ── feature flag ─────────────────────────────────────────────────────


def test_enabled_default_false():
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("SQ_PER_TODO_BRANCHES_ENABLED", None)
        assert ptb.enabled() is False


def test_enabled_when_env_set():
    with patch.dict(os.environ, {"SQ_PER_TODO_BRANCHES_ENABLED": "true"}):
        assert ptb.enabled() is True
    with patch.dict(os.environ, {"SQ_PER_TODO_BRANCHES_ENABLED": "1"}):
        assert ptb.enabled() is True
    with patch.dict(os.environ, {"SQ_PER_TODO_BRANCHES_ENABLED": "yes"}):
        assert ptb.enabled() is True


def test_enabled_when_env_unset_or_false():
    for v in ("", "false", "0", "no", "off"):
        with patch.dict(os.environ, {"SQ_PER_TODO_BRANCHES_ENABLED": v}):
            assert ptb.enabled() is False


# ── branch naming ───────────────────────────────────────────────────


def test_branch_naming_format():
    assert ptb.make_todo_branch_name("squadcode/spec-abc", 1) == "squadcode/spec-abc-todo-001"
    assert ptb.make_todo_branch_name("squadcode/S-4JDGP3", 12) == "squadcode/S-4JDGP3-todo-012"
    assert ptb.make_todo_branch_name("squadcode/spec-xyz", 999) == "squadcode/spec-xyz-todo-999"


# ── pr_meta extraction ──────────────────────────────────────────────


def test_extract_context_basic():
    ctx = ptb.extract_context_from_pr_meta(
        "squadcode/spec-abc",
        {"todo_index": 0, "todo_title": "Fix login bug"},
    )
    assert ctx is not None
    assert ctx.integration_branch == "squadcode/spec-abc"
    assert ctx.todo_branch == "squadcode/spec-abc-todo-001"  # 0-based → 001
    assert ctx.todo_idx == 1
    assert ctx.todo_title == "Fix login bug"


def test_extract_context_0_indexed_to_1_indexed():
    """v2 spec_pipeline uses 0-based todo_index. Customer-facing
    label is 1-based ("Todo 1/3" not "Todo 0/3"). Branch name must
    match the human label."""
    ctx = ptb.extract_context_from_pr_meta(
        "squadcode/spec", {"todo_index": 0},
    )
    assert ctx.todo_idx == 1
    assert ctx.todo_branch.endswith("-todo-001")

    ctx2 = ptb.extract_context_from_pr_meta(
        "squadcode/spec", {"todo_index": 5},
    )
    assert ctx2.todo_idx == 6
    assert ctx2.todo_branch.endswith("-todo-006")


def test_extract_context_returns_none_on_missing_inputs():
    assert ptb.extract_context_from_pr_meta("", {"todo_index": 0}) is None
    assert ptb.extract_context_from_pr_meta("squadcode/spec", None) is None
    assert ptb.extract_context_from_pr_meta("squadcode/spec", {}) is None
    assert ptb.extract_context_from_pr_meta(
        "squadcode/spec", {"todo_index": "not-a-number"},
    ) is None
    assert ptb.extract_context_from_pr_meta(
        "squadcode/spec", {"todo_index": -1},
    ) is None


def test_extract_context_uses_spec_title_when_todo_title_missing():
    """Some callers populate spec_title only — use it as fallback for
    the merge commit message label."""
    ctx = ptb.extract_context_from_pr_meta(
        "squadcode/spec",
        {"todo_index": 1, "spec_title": "Stripe Apple Pay support"},
    )
    assert ctx.todo_title == "Stripe Apple Pay support"


# ── unclean branch name rejection ───────────────────────────────────


def test_setup_refuses_unclean_branch_names():
    """Defense in depth — we generate these names ourselves but the
    helper still validates so a future bug can't shell-inject via
    branch arg."""
    recorder = _FakeGitRecorder()
    bad_names = [
        "squadcode/spec ; rm -rf /",
        "-evil-flag",
        "branch..name",  # git rejects '..' anyway
        "branch with spaces",
        "branch.lock",
    ]
    for bad in bad_names:
        ctx = ptb.PerTodoContext(
            integration_branch=bad,
            todo_branch="squadcode/spec-todo-001",
            todo_idx=1,
            todo_title="x",
        )
        assert ptb.setup_workspace_for_todo(
            "/tmp/x", ctx, is_persistent=False,
            has_existing_checkout=False, run_git=recorder,
        ) is False
    assert recorder.calls == [], "git should NEVER be invoked on bad names"


# ── setup_workspace_for_todo: fresh + persistent paths ──────────────


def test_setup_fresh_workspace_creates_child_branch():
    """Fresh workspace path: caller already did `checkout -b integration`.
    Our setup only needs to checkout -B the child off integration's tip."""
    recorder = _FakeGitRecorder()
    ctx = ptb.PerTodoContext(
        integration_branch="squadcode/spec-abc",
        todo_branch="squadcode/spec-abc-todo-001",
        todo_idx=1,
        todo_title="todo one",
    )
    ok = ptb.setup_workspace_for_todo(
        "/tmp/ws", ctx,
        is_persistent=False, has_existing_checkout=False,
        run_git=recorder,
    )
    assert ok is True
    # Fresh: no integration-branch checkout (caller already did it),
    # just the child branch creation.
    assert len(recorder.calls) == 1
    assert recorder.calls[0][0] == ["git", "checkout", "-B", "squadcode/spec-abc-todo-001"]


def test_setup_persistent_workspace_checks_out_integration_first():
    """Persistent workspace path: prior todo left us on integration,
    but defensively we re-checkout integration before branching off it."""
    recorder = _FakeGitRecorder()
    ctx = ptb.PerTodoContext(
        integration_branch="squadcode/spec-abc",
        todo_branch="squadcode/spec-abc-todo-002",
        todo_idx=2,
        todo_title="todo two",
    )
    ok = ptb.setup_workspace_for_todo(
        "/tmp/ws", ctx,
        is_persistent=True, has_existing_checkout=True,
        run_git=recorder,
    )
    assert ok is True
    # Persistent: 2 git calls — checkout integration, then checkout -B child.
    assert len(recorder.calls) == 2
    assert recorder.calls[0][0] == ["git", "checkout", "squadcode/spec-abc"]
    assert recorder.calls[1][0] == ["git", "checkout", "-B", "squadcode/spec-abc-todo-002"]


def test_setup_returns_false_when_checkout_b_fails():
    """git failure → return False (caller falls back to single-branch)."""
    recorder = _FakeGitRecorder()
    recorder.queue_result(ok=False, stderr="fatal: invalid ref name")
    ctx = ptb.PerTodoContext(
        integration_branch="squadcode/spec",
        todo_branch="squadcode/spec-todo-001",
        todo_idx=1,
        todo_title="t",
    )
    ok = ptb.setup_workspace_for_todo(
        "/tmp/ws", ctx,
        is_persistent=False, has_existing_checkout=False,
        run_git=recorder,
    )
    assert ok is False


# ── merge_todo_into_integration ─────────────────────────────────────


def test_merge_basic_path():
    recorder = _FakeGitRecorder()
    ctx = ptb.PerTodoContext(
        integration_branch="squadcode/spec-abc",
        todo_branch="squadcode/spec-abc-todo-001",
        todo_idx=1,
        todo_title="Fix login bug",
    )
    ok = ptb.merge_todo_into_integration(
        "/tmp/ws", ctx, run_git=recorder,
    )
    assert ok is True
    assert len(recorder.calls) == 2
    # 1: checkout integration
    assert recorder.calls[0][0] == ["git", "checkout", "squadcode/spec-abc"]
    # 2: merge --no-ff with [todo-NNN] prefix
    argv = recorder.calls[1][0]
    assert argv[0:3] == ["git", "merge", "--no-ff"]
    assert argv[3] == "-m"
    assert argv[4].startswith("[todo-001]")
    assert "Fix login bug" in argv[4]
    assert argv[5] == "squadcode/spec-abc-todo-001"


def test_merge_already_up_to_date_treated_as_success():
    """If executor produced no diff, the merge says 'Already up to
    date' — that's not a failure, it just means the todo committed
    nothing. State is consistent (HEAD on integration)."""
    recorder = _FakeGitRecorder()
    recorder.queue_result(ok=True)  # checkout integration succeeds
    recorder.queue_result(ok=False, stderr="Already up to date.")  # merge "fails"
    ctx = ptb.PerTodoContext(
        integration_branch="squadcode/spec",
        todo_branch="squadcode/spec-todo-001",
        todo_idx=1,
        todo_title="t",
    )
    ok = ptb.merge_todo_into_integration(
        "/tmp/ws", ctx, run_git=recorder,
    )
    assert ok is True


def test_merge_real_conflict_returns_false():
    recorder = _FakeGitRecorder()
    recorder.queue_result(ok=True)  # checkout integration succeeds
    recorder.queue_result(
        ok=False,
        stderr="CONFLICT (content): Merge conflict in src/foo.py",
    )
    ctx = ptb.PerTodoContext(
        integration_branch="squadcode/spec",
        todo_branch="squadcode/spec-todo-001",
        todo_idx=1,
        todo_title="t",
    )
    ok = ptb.merge_todo_into_integration(
        "/tmp/ws", ctx, run_git=recorder,
    )
    assert ok is False


def test_merge_uses_clean_msg_when_title_empty():
    recorder = _FakeGitRecorder()
    ctx = ptb.PerTodoContext(
        integration_branch="squadcode/spec",
        todo_branch="squadcode/spec-todo-007",
        todo_idx=7,
        todo_title="",  # no title
    )
    ok = ptb.merge_todo_into_integration("/tmp/ws", ctx, run_git=recorder)
    assert ok is True
    merge_call = recorder.calls[1]
    assert merge_call[0][4] == "[todo-007]"


def test_merge_truncates_long_titles_to_80():
    recorder = _FakeGitRecorder()
    long_title = "x" * 200
    ctx = ptb.PerTodoContext(
        integration_branch="squadcode/spec",
        todo_branch="squadcode/spec-todo-001",
        todo_idx=1,
        todo_title=long_title,
    )
    ptb.merge_todo_into_integration("/tmp/ws", ctx, run_git=recorder)
    # The message should contain a truncated title (80 chars max).
    msg = recorder.calls[1][0][4]
    assert msg.startswith("[todo-001] ")
    title_part = msg[len("[todo-001] "):]
    assert len(title_part) <= 80
