"""Planner-half of the discovery project-prefix false-positive (#514 companion).

Discovery hands the planner evidence paths shaped
``proj_<hex>/<repo-label>/<repo-relative>`` and the planner frequently copies
that prefixed shape verbatim into ``machine_plan.files_to_modify`` (the #492 /
#514 trap). `_extract_plan_file_paths` USED to return those paths unstripped,
while every consumer compares them against git's ``files_changed`` — which is
ALWAYS repo-relative (the executor clones a single project into the repo root).

The load-bearing consumer is the per-milestone coverage attribution in
`_execute_project_group`:

    ms_covered = bool(ms_files & files_changed_set)   # RAW set intersection

A still-prefixed ``ms_files`` entry NEVER intersects the repo-relative
``files_changed_set`` on a cross-project spec, so a milestone whose file the
executor genuinely edited was scored ``ms_covered=False`` — a false
"didn't land" ❌ shown to the customer (the empty_completion / correct-work-as-
failure class). #514 fixed the executor's plan-VERIFY (existence) half; this
pins the planner's COMPLETION/coverage half.

RED before the fix: `_extract_plan_file_paths` returns the prefixed path, so the
intersection with the repo-relative ``files_changed`` is empty. GREEN after: it
returns the repo-relative form and the intersection is non-empty.

Pure + I/O-free — no DB. The heavy pipeline import is kept alive with a dummy
DATABASE_URL (config.py sys.exits on missing required env at import).
"""
from __future__ import annotations

import json
import os

os.environ.setdefault(
    "DATABASE_URL", "postgresql://probe:probe@127.0.0.1:1/probe"
)
os.environ.setdefault("INTERNAL_WA_SECRET", "probe")
os.environ.setdefault("ADMIN_WEB_TOKEN", "probe")
os.environ.setdefault("CORS_ORIGINS", "http://localhost")

from v2.orchestration.spec_pipeline import (  # noqa: E402
    _extract_plan_file_paths,
    _strip_discovery_prefix,
)

# The exact discovery-evidence shape from the live failing spec
# spec_a0b90d45d56444f4 (Example national-day report, cross-project): the file
# genuinely EXISTS in v1API (proj_27940e9afbc2) per atlas/discovery.
_PREFIXED = "proj_27940e9afbc2/v1API/MAS.APII/Controllers/NationalDayOfferController.cs"
_REPO_REL = "MAS.APII/Controllers/NationalDayOfferController.cs"


def _plan(**buckets) -> str:
    return json.dumps({
        "machine_plan": buckets,
        "executor_brief": "",
        "customer_summary": "",
    })


def test_prefixed_modify_path_is_repo_relative():
    """A proj_<hex>/<label>/ prefixed modify-target normalizes to repo-relative
    so it can intersect git's repo-relative files_changed."""
    plan = _plan(files_to_modify=[{"path": _PREFIXED}])
    assert _extract_plan_file_paths(plan) == [_REPO_REL]


def test_coverage_intersection_now_matches():
    """The regression the fix targets: the RAW set intersection used by the
    per-milestone coverage gate. Pre-fix the extracted (prefixed) path never
    intersects the repo-relative diff → false 'not covered'."""
    files_changed_set = {_REPO_REL}          # what git reports in the clone
    ms_files = set(_extract_plan_file_paths(_plan(
        files_to_modify=[{"path": _PREFIXED}])))
    assert bool(ms_files & files_changed_set) is True


def test_create_and_delete_buckets_normalized():
    plan = _plan(
        files_to_create=[{"path": "proj_ab12cd34ef56/frontend/src/app/x.ts"}],
        files_to_delete=["proj_ab12cd34ef56/frontend/src/app/y.ts"],
    )
    assert _extract_plan_file_paths(plan) == [
        "src/app/x.ts", "src/app/y.ts",
    ]


def test_bare_repo_relative_path_unchanged():
    """No proj_ prefix → returned byte-identical (no over-strip / false neg)."""
    plan = _plan(files_to_modify=[{"path": "src/app/views/offers/x.ts"}])
    assert _extract_plan_file_paths(plan) == ["src/app/views/offers/x.ts"]


def test_non_hex_proj_token_not_stripped():
    """A path whose first segment merely LOOKS like proj_ but is not a hex id
    must NOT be stripped — only the guarded discovery id shape is."""
    assert _strip_discovery_prefix("proj_notrealhex/keep/me.ts") == \
        "proj_notrealhex/keep/me.ts"
    # A real hex id IS stripped (both id + label segments).
    assert _strip_discovery_prefix("proj_27940e9afbc2/v1API/a/b.cs") == "a/b.cs"
    # Bare path unchanged.
    assert _strip_discovery_prefix("a/b/c.cs") == "a/b/c.cs"
