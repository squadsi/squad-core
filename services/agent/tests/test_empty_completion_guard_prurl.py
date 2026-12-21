"""Regression: a milestone that opened a real PR/commit is NOT 'empty'.

The `empty_completion` false-positive (spec_12542639, founder rating 1/5): finalize
milestone rows carry pr_url+commit_sha but files_changed=[]/diff_per_file={} (the
DB-reconcile never restores them), so `_has_output` — which only looked at
files_changed/diff_per_file — flagged PR-bearing, genuinely-shipped work as
`unjustified_empty`, polluting the self-backlog and wrongly downgrading it to
partial_success. Fix: a landed PR/commit counts as output (the pipeline's own
canonical `commit_sha` signal).
"""
from __future__ import annotations

from v2.empty_completion_guard import scan


def test_pr_bearing_milestone_not_flagged_empty():
    r = [{"ok": True, "status": "complete", "project_name": "Studyportal",
          "pr_url": "https://github.com/x/Studyportal/pull/175",
          "commit_sha": "d2c531276ecee63ec02ff35e4bdaf0bf074d1ac2",
          "files_changed": [], "diff_per_file": {}}]
    assert scan(r) == []


def test_genuinely_empty_still_flagged():
    r = [{"ok": True, "status": "complete", "project_name": "ghost",
          "files_changed": [], "diff_per_file": {}}]
    assert scan(r) == [{"project": "ghost", "class": "unjustified_empty"}]


def test_mixed_pr_sibling_flips_no_diff_sibling_to_suspect():
    # After the fix any_output=True (the PR sibling shipped), so the no_diff
    # sibling is correctly surfaced as suspect_no_change (intended semantics — a
    # sibling genuinely shipped — not a regression; can't trigger the terminal
    # downgrade, which filters unjustified_empty only).
    r = [{"ok": True, "status": "complete", "project_name": "api",
          "pr_url": "https://github.com/x/api/pull/242", "commit_sha": "abc123",
          "files_changed": [], "diff_per_file": {}},
         {"ok": True, "status": "complete", "project_name": "portal",
          "no_diff": True, "files_changed": []}]
    # suspect findings now carry the milestone's no_diff_reason (for the honest
    # customer copy); portal has none → "" (grounded-no-change-verifier PR).
    assert scan(r) == [{"project": "portal", "class": "suspect_no_change",
                        "no_diff_reason": ""}]
