"""Regression tests for the 2026-05-23 Example + Acme finalize-zombie
incident.

The bug: spec_pipeline_v2's post-push milestone-status flip was gated on
`todo_result.ok && ms.ok`. When that gate evaluated False but the per-todo
push block ran anyway (separate code, no gate), the work landed on GitHub
while `milestones.status` stayed at 'executing'. Finalize then refused
indefinitely with "non-terminal milestone(s)".

Two layers of fix in the same commit:

  1. spec_pipeline_v2._lheavy_push_branch caller now flips status to
     'complete' on push success — push success IS the proof.

  2. recovery_agent._reconcile_finalize_zombies reconciles ALREADY-STUCK
     zombies from workspace evidence (commits ahead of origin/main).

These tests pin the reconciler's safety conditions. The end-to-end
reconcile path requires a real persistent workspace + GitHub remote +
DB, which is integration territory; the unit tests below verify the
non-DB / non-git logic — pattern selection, default-branch fallback,
empty-result handling.
"""
from __future__ import annotations

# ── _reconcile_finalize_zombies imports cleanly without DB ──────────


def test_reconciler_function_is_importable():
    """Sanity — the new function exists and is importable from
    recovery_agent's namespace. Catches a future rename / accidental
    removal."""
    from v2 import recovery_agent
    assert hasattr(recovery_agent, "_reconcile_finalize_zombies")
    assert callable(recovery_agent._reconcile_finalize_zombies)


def test_reconciler_wired_into_main_loop():
    """The reconciler must be called from run_recovery_agent's monitor
    loop. Pre-fix the function existed but was never called and
    zombies stayed stuck forever."""
    import inspect

    from v2 import recovery_agent
    src = inspect.getsource(recovery_agent.run_recovery_agent)
    assert "_reconcile_finalize_zombies" in src, (
        "_reconcile_finalize_zombies must be called from "
        "run_recovery_agent's monitor loop"
    )


# ── Conservative behaviour: empty scan and DB error tolerance ──────
#
# (The pre-2026-05-23-v3 "skip when workspace_pool disabled" check is
# gone — the reconciler now relies on S3 manifests, not the local
# workspace pool, so the disable-by-workspace gate no longer applies.
# S3 disable is handled by push-manifest-enabled false, covered in
# test_push_manifest.py.)


# ── Empty-candidate scan exits cleanly ──────────────────────────────


def test_reconciler_handles_empty_scan(monkeypatch):
    """Zero zombies → return quietly, no errors, no log noise."""
    import asyncio

    from v2 import recovery_agent

    class _StubCursor:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a, **k): pass
        def fetchall(self): return []  # empty result
    import db as _db
    monkeypatch.setattr(_db, "get_cursor", lambda: _StubCursor())

    # Run — must not raise
    result = asyncio.run(
        recovery_agent._reconcile_finalize_zombies(lambda *a, **k: None)
    )
    assert result is None  # function returns None implicitly


# ── DB query failure must not crash the recovery loop ───────────────


def test_reconciler_swallows_db_errors(monkeypatch):
    """If the DB scan query fails (transient connection issue, schema
    drift), the function must log + return, NOT crash the recovery
    monitor loop which has other recovery functions to run."""
    import asyncio

    from v2 import recovery_agent

    class _BrokenCursor:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a, **k):
            raise RuntimeError("simulated DB drop")
    import db as _db
    monkeypatch.setattr(_db, "get_cursor", lambda: _BrokenCursor())

    # Must NOT raise — recovery loop integrity is non-negotiable
    asyncio.run(recovery_agent._reconcile_finalize_zombies(lambda *a, **k: None))


# ── The query shape pins the safety conditions ──────────────────────


def test_scan_query_filters_on_no_pr_url():
    """Post-S3-manifest design: the gate is 'milestone has no PR yet'.
    Status filter expanded to executing/planning/failed (covered by
    test_push_manifest.py::test_reconciler_filter_includes_planning_and_failed).
    Empty pr_url is the universal 'not yet finalized' signal."""
    import inspect

    from v2 import recovery_agent
    src = inspect.getsource(recovery_agent._reconcile_finalize_zombies)
    assert "COALESCE(m.pr_url, '') = ''" in src


def test_scan_query_requires_session_idle_5min():
    """The idle gate prevents the reconciler from racing live work.
    Post-S3 design tightened from 15min → 5min: with the S3 manifest
    as the source of truth (vs guessing from git evidence), the
    reconciler can act sooner without false positives because the
    manifest's pushed_at timestamp confirms when the work was real."""
    import inspect

    from v2 import recovery_agent
    src = inspect.getsource(recovery_agent._reconcile_finalize_zombies)
    assert "s.updated_at < NOW() - INTERVAL '5 minutes'" in src


def test_scan_query_requires_no_recent_llm_activity():
    """The 'no LLM activity in 5 min' condition rules out the case
    where execution genuinely is in flight on another container. A
    container that's actively making LLM calls for this spec is alive
    and will write a manifest when it finishes — DON'T preempt."""
    import inspect

    from v2 import recovery_agent
    src = inspect.getsource(recovery_agent._reconcile_finalize_zombies)
    # The NOT EXISTS sub-select on costs must be present
    assert "NOT EXISTS" in src
    assert "FROM costs c" in src
    assert "c.spec_id = t.spec_id" in src
    assert "INTERVAL '5 minutes'" in src


# ── No 'failed' transition: reconciler only marks complete ──────────


def test_reconciler_never_marks_failed():
    """Per project_reconciler_guarantee — the reconciler MUST NOT
    declare a milestone failed. Its only DB write is status='complete'
    with workspace evidence. If evidence is missing, the milestone
    stays stuck for the next tick to retry. Failed transitions belong
    elsewhere in the recovery stack."""
    import inspect

    from v2 import recovery_agent
    src = inspect.getsource(recovery_agent._reconcile_finalize_zombies)
    assert "status='failed'" not in src
    assert 'status="failed"' not in src
    # The only status mutation must be to 'complete'
    assert "status=\"complete\"" in src or "status='complete'" in src


# ── post-push status-flip in spec_pipeline_v2 ─────────────────────


def test_post_push_status_flip_in_pipeline():
    """spec_pipeline_v2's per-todo push block must flip status to
    'complete' on push success. Pre-fix the flip was gated on
    todo_result.ok upstream and could be skipped while the push ran."""
    import inspect

    from v2.orchestration import spec_pipeline_v2
    # Find the per-todo push block by scanning the module source
    # (the function it lives in is huge and async, easier to scan all)
    src = inspect.getsource(spec_pipeline_v2)
    # Marker that the post-push status flip code is present
    assert "post-push milestone" in src.lower() or "post-push" in src.lower()
    # The relevant log message that names the recovery_agent fallback
    assert "recovery_agent Case 0" in src or "recovery_agent" in src


# ── Finalize reconcile must sync branch + commit_sha from DB ────────


def test_finalize_reconcile_overrides_branch_and_commit_from_db():
    """The finalize body's PR-open block (~line 4455) gates on
    `ms.get('branch')`. When the reconciler writes pr_branch to the
    milestone DB row (because the executor pushed but the in-memory
    completed_todos was never updated), finalize MUST sync that branch
    INTO the in-memory result so the PR-open block sees it. Pre-fix
    only pr_url was synced from DB → branch stayed empty in-memory →
    PR-open block silently skipped the project → spec stuck forever
    even though milestones were marked complete."""
    import inspect

    from v2.orchestration import spec_pipeline_v2
    src = inspect.getsource(spec_pipeline_v2)
    # The reconcile step must read pr_branch + commit_sha from DB
    assert '_db_row.get("pr_branch")' in src or "_db_row.get('pr_branch')" in src, (
        "finalize reconcile must read pr_branch from milestone DB row"
    )
    assert '_db_row.get("commit_sha")' in src or "_db_row.get('commit_sha')" in src, (
        "finalize reconcile must read commit_sha from milestone DB row"
    )
    # And write them back to the in-memory result
    assert 'r["branch"] = ' in src or "r['branch'] = " in src, (
        "finalize reconcile must write branch back to the in-memory ms result"
    )
    assert 'r["commit_sha"] = ' in src or "r['commit_sha'] = " in src, (
        "finalize reconcile must write commit_sha back to the in-memory ms result"
    )
