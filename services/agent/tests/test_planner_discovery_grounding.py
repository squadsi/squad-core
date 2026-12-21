"""2026-07-11 (spec_edf2db40) — planner must not re-hallucinate files.

Incident: discovery correctly localized a bug to ReportsService.cs:168 /
APIService.cs, but the planner IGNORED that and cited 4 C# files that
don't exist → PLAN_VERIFY_FAILED × 3 → spec failed on a bug we'd already
localized. This pins the three fixes:

  1. A `PLAN_VERIFY_FAILED` / "cites file(s) that do not exist" error is
     classified as `plan_hallucinated_files` (was `unknown`, so the
     cascade-abort detector skipped it and all 3 retries burned on the
     identical deterministic failure).
  2. The classifier does not mistake unrelated errors for it.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause


def test_plan_verify_failed_is_classified_not_unknown():
    err = ("PLAN_VERIFY_FAILED: plan cites file(s) that do not exist in "
           "the repo: MAS.Services/Services/BundleDealService.cs")
    assert _classify_failure_cause(err) == "plan_hallucinated_files"


def test_plan_does_not_match_codebase_classified():
    err = "Plan does not match the codebase — references files that do not exist"
    assert _classify_failure_cause(err) == "plan_hallucinated_files"


def test_cites_missing_files_phrase_classified():
    err = "plan cites file(s) that do not exist"
    assert _classify_failure_cause(err) == "plan_hallucinated_files"


def test_unrelated_error_not_misclassified():
    assert _classify_failure_cause("git clone timed out after 900s") != \
        "plan_hallucinated_files"
    assert _classify_failure_cause("") == "unknown"
