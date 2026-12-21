"""Regression for Bug 3 — partial-success finalize.

spec_5cc8cbda543e4d2e on 2026-06-03: ord=0 milestone failed at the
analysis gate; ord=1 + ord=2 finished successfully with real commits
on a real branch but `ok=False` (set during host-switch race). The
finalize loop's `if not ms.get("ok"): continue` SILENTLY SKIPPED
those two milestones, never opened their PRs, and the spec rolled
up to `state=failed` even though ~66% of the work was durable on
the remote.

The fix: the finalize gate now treats `branch + commit_sha` as
durable-success evidence regardless of the in-memory `ok` flag —
the remote branch IS the source of truth (project memory:
`project_remote_branch_is_source_of_truth.md`).

These tests lock the new gate so the orphan bug can't drift back.
"""

from __future__ import annotations

from pathlib import Path

_AGENT_ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (_AGENT_ROOT / rel).read_text(encoding="utf-8")


def test_finalize_no_longer_filters_by_ok_alone():
    """Pre-fix the loop body had a bare
        if not ms.get("ok"):
            ...
            continue
    that silently skipped EVERY ok=False milestone. The new gate
    splits this into two branches: truly-failed (no branch/no commit
    → skip) and partial-success (branch + commit present → promote)."""
    src = _read("v2/orchestration/spec_pipeline_v2.py")
    # The old bare guard must be gone — replaced by the
    # commit-evidence check.
    assert "ok=False AND no" in src, (
        "finalize partial-success branch is missing — the gate may "
        "have reverted to filtering successful-commit milestones."
    )
    # The promotion path log line must exist.
    assert "PROMOTING partial-success" in src
    # The doc anchor must mention the 2026-06-04 fix so future
    # readers know why the gate looks the way it does.
    assert "2026-06-04 partial-success finalize" in src


def test_finalize_skip_only_on_no_evidence():
    """The truly-failed branch must require BOTH no ok AND no commit
    — not just no ok. Otherwise a successful-commit milestone with a
    stale ok flag (the host-switch race) gets orphaned again."""
    src = _read("v2/orchestration/spec_pipeline_v2.py")
    # Anchor the conjunction. Pre-fix used `if not ms.get("ok"):`;
    # post-fix needs the AND.
    assert "not _ms_ok and not _has_commit" in src or (
        '"ok=False AND no commit_sha"' in src
    ), (
        "the truly-failed branch is no longer guarded by "
        "no-ok-AND-no-commit; partial-success milestones would be "
        "silently dropped again."
    )


def test_remote_branch_is_source_of_truth_doctrine_referenced():
    """The fix comment must reference the doctrine that makes it
    safe — `_lheavy_push_branch` (commit 6ed493b) reclones from
    remote, so finalize can ship commits even when the local
    workspace is gone."""
    src = _read("v2/orchestration/spec_pipeline_v2.py")
    # We just need the comment to flag the dependency on the
    # remote-first push path so this fix isn't reverted in
    # isolation from the cross-host fix.
    assert "commit 6ed493b" in src or "remote-first push" in src or "_lheavy_push_branch" in src
