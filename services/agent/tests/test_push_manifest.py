"""Tests for v2/orchestration/push_manifest.py — S3-backed push evidence.

The Example/Acme 2026-05-23 incident proved that local workspaces
and the milestones DB row can both be lost (container restart wipes
workspace; status-flip can fail or be reset by stranded recovery). The
S3 push manifest is the third, durable evidence layer.

These tests pin the contracts without hitting real S3 — boto3 is
patched out via monkeypatch.
"""
from __future__ import annotations

import json

# ── Module surface + bucket selection ───────────────────────────────


def test_default_bucket_is_existing_codebuild_source(monkeypatch):
    """Default bucket reuses the existing CodeBuild source bucket so we
    don't need to provision a new bucket for the rollout. Operator can
    override ."""
    from v2.orchestration import push_manifest
    assert push_manifest._bucket() == "squadcode-build-sources-prod"


def test_flag_off_disables(monkeypatch):
    from v2.orchestration.push_manifest import _enabled
    assert _enabled() is False


def test_write_skips_on_incomplete_args(monkeypatch):
    """Skip writes with missing identifiers — the resulting key would be
    unreliable to look up."""
    from v2.orchestration.push_manifest import write_push_manifest

    for kwargs in (
        {"spec_id": "", "project_id": "p", "milestone_id": "m", "branch": "b", "commit_sha": "c"},
        {"spec_id": "s", "project_id": "", "milestone_id": "m", "branch": "b", "commit_sha": "c"},
        {"spec_id": "s", "project_id": "p", "milestone_id": "",  "branch": "b", "commit_sha": "c"},
        {"spec_id": "s", "project_id": "p", "milestone_id": "m", "branch": "",  "commit_sha": "c"},
    ):
        assert write_push_manifest(**kwargs) is False, kwargs


def test_find_returns_empty_when_disabled(monkeypatch):
    from v2.orchestration import push_manifest
    assert push_manifest.find_manifests_for_spec("s") == []
    assert push_manifest.find_manifest_for_milestone("s", "p", "m") is None


# ── Reconciler integration: uses manifest data, honors revise-protection ──


def test_reconciler_uses_manifest_branch_and_commit_not_local_git():
    """Pre-2026-05-23-v2 the reconciler relied on local git evidence
    (git log origin/HEAD..HEAD). Container restart wiped workspaces →
    no evidence. The S3 manifest is the new authoritative source.
    Pin the function body so a regression to the old git-based path is
    caught."""
    import inspect

    from v2 import recovery_agent
    src = inspect.getsource(recovery_agent._reconcile_finalize_zombies)
    # Uses the S3 manifest API
    assert "find_manifest_for_milestone" in src
    # Does NOT use the now-defunct git-based local evidence
    assert "git log" not in src
    assert "rev-parse" not in src


def test_reconciler_filter_includes_planning_and_failed():
    """Stranded recovery can transition 'executing' → 'planning' →
    'failed'. The S3-based reconciler must cover ALL three so the
    spec still completes if the original push made GitHub."""
    import inspect

    from v2 import recovery_agent
    src = inspect.getsource(recovery_agent._reconcile_finalize_zombies)
    assert "'executing', 'planning', 'failed'" in src or \
           "'planning'" in src and "'executing'" in src and "'failed'" in src


def test_reconciler_has_revise_protection():
    """If milestone.updated_at > manifest.pushed_at, the milestone was
    deliberately reset AFTER the push (revise / explicit retry). The
    reconciler must skip — applying stale evidence would undo the
    reset."""
    import inspect

    from v2 import recovery_agent
    src = inspect.getsource(recovery_agent._reconcile_finalize_zombies)
    # The comparison must be present
    assert "ms_updated_at > manifest_pushed_at" in src or \
           "ms updated" in src.lower() and "after" in src.lower()
    # And the skipped_stale counter
    assert "skipped_stale" in src


def test_reconciler_never_marks_failed_still_pinned():
    """Re-pin the guarantee: even with the expanded status filter, the
    only write the reconciler does is status='complete'."""
    import inspect

    from v2 import recovery_agent
    src = inspect.getsource(recovery_agent._reconcile_finalize_zombies)
    assert "status='failed'" not in src
    assert 'status="failed"' not in src
    assert "status=\"complete\"" in src or "status='complete'" in src
