"""v2/failure_isolation.py — Phase 7 of the build strategy (REWRITTEN 2026-05-19).

Per the expert architecture (project_build_strategy_expert.md):
> If layer N's build fails:
>   1. Check last integrated layer (last green checkpoint)
>   2. Identify todos in failing layer
>   3. Run build against each todo commit if needed
>   4. Mark bad todo as FAILED_INTEGRATION
>   5. **Roll back that todo only (`git revert <commit>`)**
>   6. Keep the rest
>   7. Send failed todo back to agent with error context

The original (pre-2026-05-19) implementation used per-todo branches +
merge-bisect. That approach required Phase 1 to create per-todo
BRANCHES on top of the integration branch, which conflicts with the
expert's Phase 1 spec ("Each todo produces exactly one commit on the
integration branch"). After the Phase 1 rewrite to commit-only
(commit a146f26), per-todo branches no longer exist and the merge-
bisect approach can't run.

This rewrite uses `git revert <commit>` per the expert plan:

  Linear scan, NEWEST commit first (most layer-end failures are
  caused by the last commit, so this finds the culprit in ONE
  build-iteration on average):
    1. State on entry: integration branch HAS all layer commits;
       the L2/L3 build is RED.
    2. Pop the layer's commit list — for each `(todo_idx, sha)` from
       newest to oldest:
         a. `git revert --no-edit <sha>` (creates a revert commit)
         b. Re-run the L2/L3 build via the caller-provided async fn
         c. If GREEN → this sha IS the culprit. Stop. The revert
            stays in place; the bad todo is permanently rolled back.
         d. If still RED → `git reset --hard HEAD~1` to drop the
            revert commit, try the next sha.
    3. If no single revert turns the build green → combo failure.
       Caller marks the layer ambiguous-fail.
    4. On success: integration branch has all layer commits PLUS the
       revert commit for the culprit. The bad todo's data persists in
       git history (auditable) but is functionally rolled back.

Why linear newest-first (not git-bisect's O(log N)):
  - Typical layer size is 1-5 todos. Linear constant factors dominate
    log N for N < ~8.
  - Empirically, layer-end builds usually fail because of the
    most-recent commit (the just-added work). Newest-first finds the
    culprit in ONE iteration on average.
  - Simpler code path — fewer git operations + no need to remember
    which commits were good vs bad mid-traversal.

Why `git revert` not `git reset --hard` to drop the bad commit:
  - History stays linear + auditable. Customer's PR shows the bad
    commit AND its revert with explanation.
  - No state loss across the persistent workspace pool — all commits
    survive in reflog.
  - Compatible with the per-spec-per-project branch model (no force-
    push, no rebase).

**Pure module — async + accepts injected git/build callables.**
No I/O dependencies; testable end-to-end with mocks.

(default false).
Requires Phase 5 OR Phase 6
 to produce L2/L3 build signals
for this module to consume.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

_log = logging.getLogger(__name__)


def enabled() -> bool:
    """Phase 7 feature flag. Default OFF — needs Phase 5/6 firing
    layer-boundary builds before this is useful."""
    return True


# ── Result shapes ───────────────────────────────────────────────────


@dataclass
class TodoRevertResult:
    """The outcome of reverting ONE todo commit + re-running the build.

    `revert_sha` is the SHA of the NEW commit produced by `git revert`.
    `build_ok=True` means this todo IS the culprit — its revert turned
    the build green. `build_ok=False` means the revert didn't help;
    caller un-reverts via `git reset --hard HEAD~1` and tries the next.
    """
    todo_idx:     int
    bad_sha:      str                # the commit the bad todo originally landed
    revert_sha:   str = ""           # the new `git revert` commit, if created
    revert_ok:    bool = False       # `git revert` itself succeeded
    build_ok:     bool = False       # post-revert build passed (= this is the culprit)
    error_tail:   str = ""           # build stderr tail when build_ok=False


@dataclass
class IsolationResult:
    """The outcome of `bisect_layer_via_revert`.

    `ok=True` means we either found a single culprit (`culprit_idx`
    populated, the revert commit stays in place on integration) OR
    we definitively determined no single commit is responsible
    (`culprit_idx=None, rolled_back=[]` → combo failure).

    `skipped=True` means the bisect didn't run for a configuration
    reason (flag off, no commits provided, etc.). Caller falls back
    to the existing whole-layer failure handler.

    `error` is set on infrastructure failure (git crashed, build_fn
    raised an unexpected exception). Same caller fallback applies.
    """
    ok:           bool
    culprit_idx:  Optional[int] = None
    culprit_sha:  str = ""
    revert_sha:   str = ""                                # the kept revert commit
    rolled_back:  list[int] = field(default_factory=list)
    kept:         list[int] = field(default_factory=list)
    skipped:      bool = False
    skip_reason:  str = ""
    error:        str = ""
    per_todo:     list[TodoRevertResult] = field(default_factory=list)


# ── Git helpers ─────────────────────────────────────────────────────


async def _git_revert(
    cwd: str,
    sha: str,
    run_git: Callable[[list, str, int], Any],
) -> tuple[bool, str, str]:
    """Run `git revert --no-edit <sha>`. Returns (ok, new_head_sha, err).

    Captures the post-revert HEAD so the caller can later `git reset
    --hard HEAD~1` precisely if the build doesn't go green.
    """
    r = run_git(["git", "revert", "--no-edit", sha], cwd, 60)
    if not getattr(r, "ok", True):
        stderr = (getattr(r, "stderr", "") or "")[:200]
        # If revert produced a conflict, abort it so the workspace is
        # clean for the next iteration.
        run_git(["git", "revert", "--abort"], cwd, 30)
        return False, "", stderr
    # Capture the new HEAD sha so the un-revert step can target it.
    r_head = run_git(["git", "rev-parse", "HEAD"], cwd, 30)
    head_sha = (getattr(r_head, "stdout", "") or "").strip()
    return True, head_sha, ""


async def _git_reset_head_back_one(
    cwd: str,
    run_git: Callable[[list, str, int], Any],
) -> bool:
    """Drop the most recent commit (used to un-revert when the revert
    didn't make the build green). Equivalent to `git reset --hard
    HEAD~1`."""
    r = run_git(["git", "reset", "--hard", "HEAD~1"], cwd, 60)
    return bool(getattr(r, "ok", True))


# ── Public API ──────────────────────────────────────────────────────


async def bisect_layer_via_revert(
    *,
    cwd: str,
    layer_todo_commits: list[tuple[int, str]],
    build_fn: Callable[[], Awaitable[tuple[bool, str]]],
    run_git: Callable[[list, str, int], Any],
) -> IsolationResult:
    """Linear bisect via `git revert` (newest commit first) per the
    expert build-strategy plan.

    `layer_todo_commits`: ordered list of `(todo_idx, sha)` pairs.
    Order should be COMMIT order on the integration branch (oldest
    first). The bisect walks in REVERSE — newest commit first —
    since layer-end build failures are usually caused by the most
    recent commit.

    `build_fn`: async callable returning `(ok, error_tail)`. Plugs in
    the L2/L3 build the caller wants to verify against. Called ONCE
    per revert iteration.

    `run_git`: callable matching the `safe_run` interface in
    claude_runner: `(argv, cwd, deadline_seconds) -> obj_with_ok+stderr`.

    Returns IsolationResult:
      ok=True, culprit_idx=int → revert commit stays. Bad todo
        rolled back; rest of layer's commits remain. Caller marks
        the culprit todo ROLLED_BACK + queues retry.
      ok=True, culprit_idx=None → no single revert turned the build
        green. Combo failure. Caller falls back to existing whole-
        layer fail handler.
      ok=False, error="..." → infrastructure problem.
      skipped=True → empty input or precondition fail.
    """
    if not layer_todo_commits:
        return IsolationResult(
            ok=False, skipped=True,
            skip_reason="empty_layer_todo_commits",
        )

    # Filter out empty SHAs defensively — Phase 1 always stamps a
    # commit_sha after `git commit`, but an in-flight todo without a
    # recorded SHA can't be bisected.
    valid = [(idx, sha) for idx, sha in layer_todo_commits if sha]
    if not valid:
        return IsolationResult(
            ok=False, skipped=True,
            skip_reason="no_valid_shas_in_layer",
        )

    per_todo: list[TodoRevertResult] = []

    # Walk NEWEST first. The expert's hot case (last commit broke
    # the build) finds the culprit in iteration 1.
    for todo_idx, bad_sha in reversed(valid):
        revert_ok, revert_sha, revert_err = await _git_revert(
            cwd, bad_sha, run_git,
        )
        if not revert_ok:
            # Revert conflict — record + skip. Most often happens when
            # a later commit depends on the bad commit's changes; we
            # can't revert just one without conflict. Move on; another
            # commit's revert may resolve it.
            per_todo.append(TodoRevertResult(
                todo_idx=todo_idx, bad_sha=bad_sha,
                revert_ok=False, error_tail=revert_err,
            ))
            _log.info(
                "failure_isolation: revert of todo %d (%s) "
                "conflicted (skipping): %s",
                todo_idx, bad_sha[:8], revert_err[:120],
            )
            continue

        # Re-run the build against the now-reverted integration.
        try:
            build_ok, build_err = await build_fn()
        except Exception as build_exc:
            # Build infrastructure crashed — abort the bisect. The
            # current revert is left in place; caller decides whether
            # to keep it (probably should drop and fall through).
            per_todo.append(TodoRevertResult(
                todo_idx=todo_idx, bad_sha=bad_sha,
                revert_sha=revert_sha, revert_ok=True,
                build_ok=False,
                error_tail=f"build_fn crashed: {type(build_exc).__name__}: {build_exc}",
            ))
            return IsolationResult(
                ok=False,
                error=f"build_fn crashed during bisect: {build_exc}",
                per_todo=per_todo,
            )

        per_todo.append(TodoRevertResult(
            todo_idx=todo_idx, bad_sha=bad_sha,
            revert_sha=revert_sha, revert_ok=True,
            build_ok=build_ok,
            error_tail=(build_err or "")[:1000] if not build_ok else "",
        ))

        if build_ok:
            # Found the culprit. Keep this revert; declare success.
            kept = [i for (i, _) in valid if i != todo_idx]
            _log.info(
                "failure_isolation: culprit found — todo %d (sha %s); "
                "revert stays on integration as %s",
                todo_idx, bad_sha[:8], revert_sha[:8],
            )
            return IsolationResult(
                ok=True,
                culprit_idx=todo_idx,
                culprit_sha=bad_sha,
                revert_sha=revert_sha,
                rolled_back=[todo_idx],
                kept=kept,
                per_todo=per_todo,
            )

        # Build still red. Drop this revert and try the next-newest.
        reset_ok = await _git_reset_head_back_one(cwd, run_git)
        if not reset_ok:
            # Couldn't undo our own revert — workspace is in a
            # weird state. Abort the bisect; caller falls back.
            return IsolationResult(
                ok=False,
                error="un-revert failed mid-bisect — workspace state inconsistent",
                per_todo=per_todo,
            )

    # No single revert turned the build green → combo failure.
    _log.info(
        "failure_isolation: no single-commit culprit; %d todos tried, "
        "build still red — combo failure",
        len(per_todo),
    )
    return IsolationResult(
        ok=True,
        culprit_idx=None,
        rolled_back=[],
        kept=[idx for (idx, _) in valid],
        per_todo=per_todo,
    )


# ── Compatibility shim ─────────────────────────────────────────────
# The pre-2026-05-19 implementation exposed `bisect_layer(...)` with a
# branch-based signature. Keep the name pointing at a clear "this is
# no longer the API" error so any stray caller fails loud instead of
# silently producing wrong bisect results. The new API is
# `bisect_layer_via_revert` above. If your call site still uses the
# old signature: update to the new revert-based API.


async def bisect_layer(*args, **kwargs):
    """REMOVED: the old per-todo-branch bisect-by-merge API was
    deleted in the 2026-05-19 Phase 7 rewrite. Use
    `bisect_layer_via_revert` instead — it takes layer_todo_commits
    (list of (todo_idx, sha) pairs) and reverts via `git revert`.

    Per the expert build-strategy plan: there are no per-todo
    branches; failure isolation reverts the single bad commit on the
    integration branch.
    """
    raise NotImplementedError(
        "bisect_layer (branch-based) is removed as of 2026-05-19. "
        "Use bisect_layer_via_revert(cwd=..., layer_todo_commits=[(idx, sha), ...], "
        "build_fn=..., run_git=...) per the expert build-strategy plan."
    )


__all__ = [
    "enabled",
    "TodoRevertResult",
    "IsolationResult",
    "bisect_layer_via_revert",
    # bisect_layer retained as a deliberate raise-on-call shim for
    # back-compat detection — do NOT remove until every caller is
    # migrated.
    "bisect_layer",
]
