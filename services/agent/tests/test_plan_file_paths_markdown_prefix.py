"""Source-2 half of the discovery project-prefix false-positive (#516 companion).

#516 taught `_extract_plan_file_paths` to strip discovery's
``proj_<hex>/<repo-label>/`` prefix off the JSON ``machine_plan`` buckets
(Source 1). But the SAME function has a Source-2 fallback — the markdown /
executor_brief regex (`_scan` over ``File:`` rows and the ``━━━ FILE: … ━━━``
box shape, plus a ``### path`` heading fallback) — and that half was left
UNSTRIPPED. Source 1b explicitly routes a plan whose ``machine_plan`` buckets
are EMPTY into this executor_brief regex, and the planner frequently copies
discovery's prefixed shape verbatim into those FILE blocks.

Every consumer of `_extract_plan_file_paths` compares its output against git's
``files_changed`` — ALWAYS repo-relative (the executor clones a single project
into the repo root). The load-bearing one is the RAW per-milestone coverage
intersection ``ms_files & files_changed_set`` (no fuzzy tolerance). A still-
prefixed Source-2 path never intersects the repo-relative diff on a
cross-project spec, so a milestone whose file the executor genuinely edited is
scored "file not touched" — the false empty_completion / bare ❌ #516 closed on
the JSON half, but which stayed LIVE whenever the plan's files arrive via the
executor_brief / markdown shape (the recurring Example national-day
cross-project reports: Backend v1 + New Panel, frontend todos scored failed).

RED before this fix: the box / File-row / heading paths come back with the
``proj_<hex>/<label>/`` prefix intact, so the intersection with the
repo-relative ``files_changed`` is empty. GREEN after: they come back
repo-relative and the intersection is non-empty.

Pure + I/O-free — no DB. The heavy pipeline import is kept alive with dummy env
(config.py sys.exits on missing required env at import). Mirrors the Source-1
pin `test_plan_file_paths_project_prefix.py`; a separate file because the SISA
self-dev scope forbids modifying an existing test.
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
)

# The live cross-project shape: discovery evidence for a file that genuinely
# EXISTS in v1API (proj_27940e9afbc2) — same spec class as #516 but expressed
# through executor_brief / markdown instead of the JSON machine_plan buckets.
_PREFIXED = "proj_27940e9afbc2/v1API/MAS.APII/Controllers/NationalDayOfferController.cs"
_REPO_REL = "MAS.APII/Controllers/NationalDayOfferController.cs"


def _brief_plan(executor_brief: str) -> str:
    """A JSON plan WITH a machine_plan key but EMPTY buckets — Source 1b routes
    this straight into the Source-2 executor_brief regex (the real prod path)."""
    return json.dumps({
        "machine_plan": {"files_to_modify": [], "files_to_create": []},
        "executor_brief": executor_brief,
        "customer_summary": "",
    })


def test_box_file_marker_prefix_stripped():
    """The ``━━━ FILE: proj_<hex>/label/rel ━━━`` box shape (Source 2 via the
    empty-bucket 1b fallthrough) normalizes to repo-relative."""
    plan = _brief_plan(
        f"## Changes\n\n━━━ FILE: {_PREFIXED} ━━━\n\nWHY: fix the report query.\n"
    )
    assert _extract_plan_file_paths(plan) == [_REPO_REL]


def test_markdown_file_row_prefix_stripped():
    """A legacy markdown ``File:`` row carrying the prefix normalizes too."""
    plan = _brief_plan(f"## Changes\n\nFile: {_PREFIXED}\n")
    assert _extract_plan_file_paths(plan) == [_REPO_REL]


def test_coverage_intersection_now_matches_via_source2():
    """The regression the fix targets: the RAW coverage intersection when the
    plan's files come through Source 2. Pre-fix the (prefixed) path never
    intersects the repo-relative diff → false 'not covered'."""
    files_changed_set = {_REPO_REL}          # what git reports in the clone
    ms_files = set(_extract_plan_file_paths(_brief_plan(
        f"## Changes\n\n━━━ FILE: {_PREFIXED} ━━━\n"
    )))
    assert bool(ms_files & files_changed_set) is True


def test_heading_marker_prefix_stripped():
    """The last-resort ``### path`` heading fallback also strips the prefix."""
    prefixed_ts = "proj_ab12cd34ef56/newpanel/src/app/reports/nd.component.ts"
    plan = _brief_plan(f"### {prefixed_ts}\n")
    assert _extract_plan_file_paths(plan) == ["src/app/reports/nd.component.ts"]


def test_prefixed_and_bare_collapse_to_one():
    """A prefixed path and its bare repo-relative twin in the SAME plan dedup to
    a single repo-relative entry (strip happens before the seen-check)."""
    plan = _brief_plan(
        f"## Changes\n\n━━━ FILE: {_PREFIXED} ━━━\n\n━━━ FILE: {_REPO_REL} ━━━\n"
    )
    assert _extract_plan_file_paths(plan) == [_REPO_REL]


def test_bare_source2_path_unchanged():
    """No proj_ prefix in a Source-2 marker → returned byte-identical (no
    over-strip, no same-repo false negative)."""
    plan = _brief_plan("## Changes\n\nFile: src/app/views/offers/x.ts\n")
    assert _extract_plan_file_paths(plan) == ["src/app/views/offers/x.ts"]
