"""
test_plan_allow_creates.py — plan-verify must not hard-fail a NEW file.

Incident spec_0f25e2eb (2026-08-05): a "add docs + IAM config" todo had the
planner list `.ebextensions/*.config` + `docs/*.md` under files_to_modify. The
plan-verify gate flagged them "do not exist" → PLAN_VERIFY_FAILED → 3× cascade
abort on a legit create. Fix: a missing modify-target with NO close real-file
match is a mis-filed NEW file → reclassify + proceed; one that resembles a real
file stays a true hallucination and still fails.
"""
from __future__ import annotations

from claude_runner import _partition_missing_plan_paths, _plan_allow_create_reclassify


def test_new_files_split_from_hallucinations():
    missing = [
        ".ebextensions/iam-elastic-ip-policy.config",  # new, no match
        "docs/ec2-elastic-ip-iam-policy.md",           # new, no match
        "UserSvc.cs",                                   # resembles UserService.cs
    ]
    sugg = {"UserSvc.cs": ["UserService.cs"]}
    new_files, true_halluc = _partition_missing_plan_paths(missing, sugg)
    assert set(new_files) == {
        ".ebextensions/iam-elastic-ip-policy.config",
        "docs/ec2-elastic-ip-iam-policy.md",
    }
    assert true_halluc == ["UserSvc.cs"]


def test_all_new_no_true_hallucination():
    missing = ["a/new.config", "b/new.md"]
    new_files, true_halluc = _partition_missing_plan_paths(missing, {})
    assert new_files == missing
    assert true_halluc == []


def test_all_hallucinated_still_fails():
    missing = ["FooSvc.cs", "BarCtrl.cs"]
    sugg = {"FooSvc.cs": ["FooService.cs"], "BarCtrl.cs": ["BarController.cs"]}
    new_files, true_halluc = _partition_missing_plan_paths(missing, sugg)
    assert new_files == []
    assert true_halluc == missing


def test_reclassify_default_on(monkeypatch):
    assert _plan_allow_create_reclassify() is True
