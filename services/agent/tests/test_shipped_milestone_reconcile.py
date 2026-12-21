"""Regression: an individually-shipped milestone (ms.ok + real commit/PR) must
reach terminal `complete` even when a SIBLING milestone in the same todo failed
(todo_result.ok=False) — the case both aggregate-ok-gated completion blocks in
spec_pipeline_v2._after_todo_pipeline_result_v2 skip, stranding it at 'executing'
until the zombie sweep reaps it `failed` (prod spec_fb293485784141dc).
"""
from __future__ import annotations

import sys
import types

from v2.agents.shipped_milestone_reconcile import (
    plan_shipped_completions,
    reconcile_shipped_milestones,
)


def _ms(ok, *, mid="ms_1", commit="", pr="", no_diff=False):
    return {
        "milestone_id": mid, "ok": ok, "commit_sha": commit, "pr_url": pr,
        "branch": "feat/x" if (commit or pr) else "", "no_diff": no_diff,
        "no_diff_reason": "",
    }


# ── plan_shipped_completions: the pure selection rule ────────────────────────

def test_ok_shipped_sibling_is_selected():
    """ms.ok + real commit/PR under a failed sibling → selected for completion."""
    shipped = _ms(True, mid="ms_v1api", commit="ac45d15", pr="https://x/pull/247")
    failed_sibling = _ms(False, mid="ms_panel")
    assert plan_shipped_completions([shipped, failed_sibling]) == [shipped]


def test_ok_but_no_artifact_is_left_alone():
    """ms.ok but NO commit/PR = empty-completion territory (finalize/human) —
    NEVER fabricate a completion for a milestone that shipped nothing."""
    assert plan_shipped_completions([_ms(True, commit="", pr="")]) == []


def test_not_ok_is_never_selected():
    """A milestone the executor marked NOT ok is never flipped complete, even
    if it happens to carry an artifact (never fabricate success)."""
    assert plan_shipped_completions([_ms(False, commit="deadbeef")]) == []


def test_missing_milestone_id_skipped():
    assert plan_shipped_completions([_ms(True, mid="", commit="ac45d15")]) == []


# ── reconcile_shipped_milestones: the DB write, mocked ───────────────────────

def _install_fake_spec(monkeypatch):
    """Stub v2.spec.update_milestone_status; record (mid, status) flips."""
    calls: list[tuple] = []

    def _ums(mid, status, **kw):
        calls.append((mid, status, kw.get("commit_sha", ""), kw.get("pr_url", "")))
        return {"id": mid, "status": status}

    fake = types.ModuleType("v2.spec")
    fake.update_milestone_status = _ums
    monkeypatch.setitem(sys.modules, "v2.spec", fake)
    return calls


def test_reconcile_flips_only_shipped_sibling(monkeypatch):
    calls = _install_fake_spec(monkeypatch)
    milestones = [
        _ms(True, mid="ms_v1api", commit="ac45d15", pr="https://x/pull/247"),
        _ms(False, mid="ms_panel"),            # failed sibling → makes todo not-ok
        _ms(True, mid="ms_empty", commit="", pr=""),  # ok but shipped nothing
    ]
    n = reconcile_shipped_milestones(milestones)
    assert n == 1
    assert calls == [("ms_v1api", "complete", "ac45d15", "https://x/pull/247")]


def test_reconcile_noop_when_nothing_shipped(monkeypatch):
    calls = _install_fake_spec(monkeypatch)
    assert reconcile_shipped_milestones([_ms(False, mid="ms_a")]) == 0
    assert calls == []


# ── The bug, demonstrated: current double-gate strands it (RED) → reconcile
#    rescues it (GREEN). Simulates the two ok-gated completion blocks. ────────

def _current_completion_blocks(todo_result):
    """The behaviour of spec_pipeline_v2's two completion paths BEFORE this fix:
    both flip milestones ONLY when the aggregate todo_result.ok is True."""
    flipped = set()
    if todo_result.get("ok"):
        for ms in todo_result["milestones"]:
            if ms.get("ok") and ms.get("milestone_id"):
                flipped.add(ms["milestone_id"])
    return flipped


def test_red_then_green_shipped_sibling(monkeypatch):
    todo_result = {
        "ok": False,  # a sibling failed → aggregate not-ok
        "milestones": [
            _ms(True, mid="ms_shipped", commit="ac45d15", pr="https://x/pull/247"),
            _ms(False, mid="ms_failed"),
        ],
    }
    # RED: the current ok-gated blocks flip NOTHING — ms_shipped strands.
    assert "ms_shipped" not in _current_completion_blocks(todo_result)

    # GREEN: the reconciler rescues exactly the shipped milestone.
    calls = _install_fake_spec(monkeypatch)
    n = reconcile_shipped_milestones(todo_result["milestones"])
    assert n == 1
    assert calls[0][0] == "ms_shipped" and calls[0][1] == "complete"
