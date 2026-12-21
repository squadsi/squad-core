"""Regression for 2026-05-24 (spec_6782995e0946408b / S-DVBS9E).

Workspace-pool bundles N todos for one project onto ONE branch — one
PR per project. `_finalize_one_project` opened the PR but mutated
only `last_ms["pr_url"]`. Sibling milestones whose commits were on
the same branch kept `pr_url=""`, then `_format_final_summary`'s
bucketing routed them to the failure-singleton path:

    if r.get("ok") and pr_url: → pr_groups
    else:                       → singletons → ❌ <project> — failed

S-DVBS9E symptom: customer's PR #74 carried BOTH the default-tab fix
(todo_0a2cb83 / ms_8280af78) AND the transcript-sync fix
(todo_6cb6ac6 / ms_325f5f9e). Only ms_325f5f9e had pr_url=PR#74;
ms_8280af78 had pr_url='' → summary rendered "⚠️ Partly done — 1 PR
ready, 1 couldn't be completed" and a phantom "❌ Student Portal —
failed" line for code that DID ship.

Fix: `_propagate_pr_url_to_bundled_siblings` attributes the PR to
every milestone on the same branch (in-memory + DB).
"""
from __future__ import annotations


def _ms(*, mid: str, pid: str, branch: str, sha: str = "abc1234",
        ok: bool = True, pr_url: str = "") -> dict:
    return {
        "milestone_id": mid,
        "project_id":   pid,
        "branch":       branch,
        "commit_sha":   sha,
        "ok":           ok,
        "pr_url":       pr_url,
        "project_name": "Student Portal",
    }


# ── Core propagation behavior ──────────────────────────────────────────


def test_propagates_to_bundled_sibling_on_same_branch():
    """The exact S-DVBS9E shape: two ok=True milestones, same project,
    same branch, one has the PR. After propagation: both have the PR."""
    from v2.orchestration.spec_pipeline_v2 import (
        _propagate_pr_url_to_bundled_siblings,
    )

    sibling = _ms(mid="ms_8280af78c1b", pid="proj_x", branch="br_211907_fxze")
    last = _ms(mid="ms_325f5f9e41b", pid="proj_x", branch="br_211907_fxze",
               pr_url="https://github.com/x/y/pull/74")

    captured: list[tuple] = []

    def _capture(mid, **kw):
        captured.append((mid, kw))

    attributed = _propagate_pr_url_to_bundled_siblings(
        pr_url="https://github.com/x/y/pull/74",
        project_id="proj_x",
        branch="br_211907_fxze",
        last_ms=last,
        all_ms_results=[sibling, last],
        db_update=_capture,
    )

    assert sibling["pr_url"] == "https://github.com/x/y/pull/74"
    assert attributed == ["ms_8280af78c1b"]
    assert len(captured) == 1
    _mid, _kw = captured[0]
    assert _mid == "ms_8280af78c1b"
    assert _kw["status"] == "complete"
    assert _kw["pr_url"] == "https://github.com/x/y/pull/74"
    assert _kw["pr_branch"] == "br_211907_fxze"
    assert _kw["commit_sha"] == "abc1234"


def test_does_not_touch_last_ms_itself():
    """last_ms is identity-skipped — the caller already attributed it
    and we must not double-fire the DB update."""
    from v2.orchestration.spec_pipeline_v2 import (
        _propagate_pr_url_to_bundled_siblings,
    )

    last = _ms(mid="ms_last", pid="proj_x", branch="b1",
               pr_url="https://x/pull/1")
    captured = []

    attributed = _propagate_pr_url_to_bundled_siblings(
        pr_url="https://x/pull/1",
        project_id="proj_x", branch="b1",
        last_ms=last, all_ms_results=[last],
        db_update=lambda mid, **kw: captured.append((mid, kw)),
    )
    assert attributed == []
    assert captured == []


# ── Boundaries — what MUST NOT be attributed ──────────────────────────


def test_skips_milestone_on_different_branch():
    """Different branch = different PR. Don't cross-attribute."""
    from v2.orchestration.spec_pipeline_v2 import (
        _propagate_pr_url_to_bundled_siblings,
    )
    other = _ms(mid="ms_other", pid="proj_x", branch="DIFFERENT_BRANCH")
    last = _ms(mid="ms_last", pid="proj_x", branch="b1",
               pr_url="https://x/pull/1")
    attributed = _propagate_pr_url_to_bundled_siblings(
        pr_url="https://x/pull/1",
        project_id="proj_x", branch="b1",
        last_ms=last, all_ms_results=[other, last],
        db_update=None,
    )
    assert attributed == []
    assert other["pr_url"] == ""


def test_skips_milestone_for_different_project():
    from v2.orchestration.spec_pipeline_v2 import (
        _propagate_pr_url_to_bundled_siblings,
    )
    other = _ms(mid="ms_other", pid="proj_y", branch="b1")
    last = _ms(mid="ms_last", pid="proj_x", branch="b1",
               pr_url="https://x/pull/1")
    attributed = _propagate_pr_url_to_bundled_siblings(
        pr_url="https://x/pull/1",
        project_id="proj_x", branch="b1",
        last_ms=last, all_ms_results=[other, last],
        db_update=None,
    )
    assert attributed == []
    assert other["pr_url"] == ""


def test_skips_failed_sibling():
    """A milestone that legitimately failed (ok=False) must NOT be
    relabeled as a PR. The customer needs to see the real failure."""
    from v2.orchestration.spec_pipeline_v2 import (
        _propagate_pr_url_to_bundled_siblings,
    )
    failed = _ms(mid="ms_failed", pid="proj_x", branch="b1", ok=False)
    last = _ms(mid="ms_last", pid="proj_x", branch="b1",
               pr_url="https://x/pull/1")
    attributed = _propagate_pr_url_to_bundled_siblings(
        pr_url="https://x/pull/1",
        project_id="proj_x", branch="b1",
        last_ms=last, all_ms_results=[failed, last],
        db_update=None,
    )
    assert attributed == []
    assert failed["pr_url"] == ""


def test_idempotent_when_sibling_already_has_pr_url():
    """If a sibling already has a pr_url (e.g. opened via a different
    path), don't clobber it."""
    from v2.orchestration.spec_pipeline_v2 import (
        _propagate_pr_url_to_bundled_siblings,
    )
    sibling = _ms(mid="ms_sibling", pid="proj_x", branch="b1",
                  pr_url="https://x/pull/73")  # already attributed
    last = _ms(mid="ms_last", pid="proj_x", branch="b1",
               pr_url="https://x/pull/74")
    attributed = _propagate_pr_url_to_bundled_siblings(
        pr_url="https://x/pull/74",
        project_id="proj_x", branch="b1",
        last_ms=last, all_ms_results=[sibling, last],
        db_update=None,
    )
    assert attributed == []
    assert sibling["pr_url"] == "https://x/pull/73"  # preserved


# ── DB-write robustness ──────────────────────────────────────────────


def test_db_update_failure_is_non_fatal():
    """If the DB write fails, in-memory attribution MUST still happen
    so the summary renders correctly. The DB drift is logged but the
    customer is not punished for an infra hiccup."""
    from v2.orchestration.spec_pipeline_v2 import (
        _propagate_pr_url_to_bundled_siblings,
    )

    def _boom(_mid, **_kw):
        raise RuntimeError("DB unavailable")

    sibling = _ms(mid="ms_sibling", pid="proj_x", branch="b1")
    last = _ms(mid="ms_last", pid="proj_x", branch="b1",
               pr_url="https://x/pull/1")

    attributed = _propagate_pr_url_to_bundled_siblings(
        pr_url="https://x/pull/1",
        project_id="proj_x", branch="b1",
        last_ms=last, all_ms_results=[sibling, last],
        db_update=_boom,
    )
    # In-memory attribution still happened — that's what the summary reads.
    assert sibling["pr_url"] == "https://x/pull/1"
    assert attributed == ["ms_sibling"]


def test_no_db_update_when_db_update_is_none():
    """Caller can opt out of DB writes (e.g. dry-run path)."""
    from v2.orchestration.spec_pipeline_v2 import (
        _propagate_pr_url_to_bundled_siblings,
    )
    sibling = _ms(mid="ms_sibling", pid="proj_x", branch="b1")
    last = _ms(mid="ms_last", pid="proj_x", branch="b1",
               pr_url="https://x/pull/1")
    attributed = _propagate_pr_url_to_bundled_siblings(
        pr_url="https://x/pull/1",
        project_id="proj_x", branch="b1",
        last_ms=last, all_ms_results=[sibling, last],
        db_update=None,
    )
    assert sibling["pr_url"] == "https://x/pull/1"
    assert attributed == ["ms_sibling"]


# ── Integration — _format_final_summary on the corrected milestones ──


def test_summary_renders_bundled_milestones_as_one_success_block():
    """After propagation, the two milestones for the same project both
    have the SAME pr_url. `_format_final_summary` buckets them under
    one pr_group → ONE success block, ZERO failure singletons.

    Pre-fix this rendered: ONE success block + ONE phantom ❌ failed
    singleton (the S-DVBS9E customer experience).
    """
    from v2.orchestration.spec_pipeline import _format_final_summary

    pr = "https://github.com/Example-Academy/Studyportal/pull/74"
    results = [
        # Both bundled siblings now share pr_url (post-propagation state)
        {
            "milestone_id": "ms_8280af78c1b",
            "project_id":   "proj_7a66add3f9f1",
            "project_name": "Student Portal",
            "branch":       "br_211907_fxze",
            "ok":           True,
            "pr_url":       pr,
            "files_changed": ["src/.../lesson.component.html"],
        },
        {
            "milestone_id": "ms_325f5f9e41b",
            "project_id":   "proj_7a66add3f9f1",
            "project_name": "Student Portal",
            "branch":       "br_211907_fxze",
            "ok":           True,
            "pr_url":       pr,
            "files_changed": [
                "src/.../tabs-container.component.ts",
                "src/.../lesson.component.ts",
            ],
        },
    ]

    out = _format_final_summary(results)
    assert "❌" not in out, (
        "post-propagation, no failure singleton should render for a "
        "bundled-sibling milestone whose code shipped in the same PR"
    )
    assert "Partly done" not in out
    assert pr in out
