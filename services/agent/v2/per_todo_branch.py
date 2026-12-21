"""v2/per_todo_branch.py — Phase 1 of the build strategy: atomic per-todo branches.

Today's L-heavy mode accumulates ALL todos' commits onto a single
working branch per (spec, project). That means:
  - Customer's PR shows N raw commits with no obvious "todo K boundary"
  - Failure isolation is impossible — can't say "todo 3 broke the build,
    roll it back without losing todos 1, 2"
  - No clean revert target

Phase 1 introduces a 2-level branch model per (spec, project):

    origin/<default-branch>                ← repo's default (master | main)
        └─ <integration_branch>            ← caller-provided (one per spec+project)
              ├─ <integration>-todo-001    ← LOCAL only, executor commits here
              ├─ <integration>-todo-002    ← branched off integration after todo-001 merged
              └─ ...

After each todo's commit, the executor merges the todo branch back into
the integration branch via `git merge --no-ff` so each todo becomes one
clean merge commit on the integration history. Customer-facing PR still
opens on the integration branch — they see N merge commits, one per
todo, each labelled "[todo-{N}] {title}".

Failure isolation (future Phase 7) becomes a clean `git reset --hard
<pre-merge-sha>` to roll back ONE todo without touching the rest.

**Feature flag:** `SQ_PER_TODO_BRANCHES_ENABLED` (default false). Ships
behind a flag so we can canary on one tenant before turning on globally.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Callable, Optional

_log = logging.getLogger(__name__)


def enabled() -> bool:
    """Phase 1 feature flag. Default OFF during canary."""
    return os.getenv("SQ_PER_TODO_BRANCHES_ENABLED", "false").strip().lower() in {
        "1", "true", "yes",
    }


@dataclass
class PerTodoContext:
    """Captures the names + metadata needed to bracket a todo's
    execution with branch setup + merge-back."""
    integration_branch: str    # caller-provided branch — the spec's working branch
    todo_branch:        str    # `<integration_branch>-todo-{idx:03d}`
    todo_idx:           int    # 1-based for human-readable commit messages
    todo_title:         str    # for the merge commit message, trimmed


def make_todo_branch_name(integration_branch: str, todo_idx: int) -> str:
    """Stable, deterministic todo branch name. Same formula across
    fresh + persistent workspaces so re-runs land on the same branch.

    idx is 1-based for the customer-facing label; we zero-pad to 3
    digits so branches sort lexicographically and renderers don't have
    to special-case widths.
    """
    return f"{integration_branch}-todo-{int(todo_idx):03d}"


def extract_context_from_pr_meta(
    integration_branch: str, pr_meta: Optional[dict],
) -> Optional[PerTodoContext]:
    """Pull the todo idx + title from the executor's pr_meta payload.

    Returns None when:
      - integration_branch is empty (legacy callers, off-path entries)
      - pr_meta has no todo_index (e.g. one-shot V1 executions)
    Caller falls back to the legacy single-branch flow on None.
    """
    if not integration_branch:
        return None
    if not pr_meta:
        return None
    raw_idx = pr_meta.get("todo_index")
    if raw_idx is None:
        return None
    try:
        # `todo_index` is 0-based in v2 spec_pipeline. Convert to 1-based
        # for human-readable branch names + commit messages.
        idx_1 = int(raw_idx) + 1
    except (TypeError, ValueError):
        return None
    if idx_1 < 1:
        return None
    title = (pr_meta.get("todo_title") or pr_meta.get("spec_title") or "").strip()
    return PerTodoContext(
        integration_branch=integration_branch,
        todo_branch=make_todo_branch_name(integration_branch, idx_1),
        todo_idx=idx_1,
        todo_title=title,
    )


# ── git helpers — `run_git` callable lets caller plug in its own
#   safe_run wrapper (claude_runner has `safe_run`; tests use a mock). ──


def _is_clean_branch_name(name: str) -> bool:
    """git ref-name rules — refuse names containing '..', leading '-',
    spaces, or other shell-meta. Cheap belt-and-suspenders; we
    generate names ourselves so this should never fail in prod."""
    if not name:
        return False
    if name.startswith("-") or ".." in name:
        return False
    if re.search(r"[\s\\^:?*\[~@{]", name):
        return False
    if name.endswith(".lock") or name.endswith("/"):
        return False
    return True


def setup_workspace_for_todo(
    cwd: str,
    ctx: PerTodoContext,
    *,
    is_persistent: bool,
    has_existing_checkout: bool,
    run_git: Callable[[list, str, int], object],
) -> bool:
    """Prepare the workspace so the executor edits on a per-todo child
    branch off the integration branch.

    `run_git(argv, cwd, deadline_seconds)` is the caller's git runner
    — claude_runner passes its `safe_run` wrapper. Returns True on
    success, False on any git error (caller falls back to legacy
    single-branch flow).

    Required pre-state when this runs:
      - Fresh workspace: caller has already done `git checkout -b
        <integration_branch>` (or the integration branch is already
        the working branch).
      - Persistent workspace with existing checkout: HEAD is on
        `<integration_branch>` from the previous todo's merge.

    Post-state in either case:
      - `<todo_branch>` exists, branched off `<integration_branch>`'s
        current tip.
      - HEAD is checked out on `<todo_branch>`.
    """
    if not _is_clean_branch_name(ctx.integration_branch):
        _log.warning("per_todo_branch: refused integration_branch %r", ctx.integration_branch)
        return False
    if not _is_clean_branch_name(ctx.todo_branch):
        _log.warning("per_todo_branch: refused todo_branch %r", ctx.todo_branch)
        return False

    # In persistent-workspace mode the executor's last run finished
    # ON the integration branch (we merged back at the end of todo N-1).
    # Defensive: ensure HEAD is on integration before we branch off it.
    if is_persistent and has_existing_checkout:
        r = run_git(["git", "checkout", ctx.integration_branch], cwd, 60)
        if not getattr(r, "ok", True):
            _log.warning(
                "per_todo_branch: checkout(%s) failed (persistent ws): %s",
                ctx.integration_branch,
                getattr(r, "stderr", ""),
            )
            return False

    # Create the todo branch. If it already exists (e.g. a retry that
    # didn't get to merge — should be rare), reset it to integration's
    # tip so we start fresh.
    r = run_git(["git", "checkout", "-B", ctx.todo_branch], cwd, 60)
    if not getattr(r, "ok", True):
        _log.warning(
            "per_todo_branch: checkout -B %s failed: %s",
            ctx.todo_branch, getattr(r, "stderr", ""),
        )
        return False
    return True


def merge_todo_into_integration(
    cwd: str,
    ctx: PerTodoContext,
    *,
    run_git: Callable[[list, str, int], object],
) -> bool:
    """After the executor committed on the todo branch, merge it back
    into the integration branch with --no-ff so each todo is one merge
    commit on the integration history.

    Returns True on success. Failure paths:
      - Already-up-to-date (no commits on todo branch): logged as a
        warning + treated as success — nothing to merge, but state is
        consistent (HEAD on integration).
      - Merge conflict: should be IMPOSSIBLE because each todo branches
        off the integration tip (no divergence). If it happens, log
        loudly and return False; caller falls back to legacy flow.
    """
    # Checkout integration. After this, the workspace is on the
    # integration branch and ready to receive the merge.
    r = run_git(["git", "checkout", ctx.integration_branch], cwd, 60)
    if not getattr(r, "ok", True):
        _log.warning(
            "per_todo_branch: checkout(%s) for merge failed: %s",
            ctx.integration_branch, getattr(r, "stderr", ""),
        )
        return False

    short_title = (ctx.todo_title or "")[:80].strip()
    if short_title:
        msg = f"[todo-{ctx.todo_idx:03d}] {short_title}"
    else:
        msg = f"[todo-{ctx.todo_idx:03d}]"
    r = run_git(
        ["git", "merge", "--no-ff", "-m", msg, ctx.todo_branch],
        cwd, 120,
    )
    if not getattr(r, "ok", True):
        err = (getattr(r, "stderr", "") or "")[:200]
        # "Already up to date" is treated as success — happens if the
        # todo branch had no new commits (executor produced no diff).
        # The integration branch is unchanged but consistent.
        if "already up to date" in err.lower():
            _log.info(
                "per_todo_branch: merge of %s into %s reported "
                "already-up-to-date (no commits on todo branch)",
                ctx.todo_branch, ctx.integration_branch,
            )
            return True
        _log.warning(
            "per_todo_branch: merge --no-ff %s into %s failed: %s",
            ctx.todo_branch, ctx.integration_branch, err,
        )
        return False
    return True


__all__ = [
    "enabled",
    "PerTodoContext",
    "make_todo_branch_name",
    "extract_context_from_pr_meta",
    "setup_workspace_for_todo",
    "merge_todo_into_integration",
]
