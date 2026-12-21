"""test_plan_verify_project_prefix.py — plan-verify must not false-fail on
discovery-prefixed paths.

Regression for the Example "national-day offer report in the New Panel"
cross-project failure (spec_a0b90d45d56444f4, 2026-09-15): plan-verify is ON
in prod, and `_verify_plan_against_repo` joined `repo_root/<raw>` with no handling
of the discovery evidence prefix `proj_<hex>/<repo-label>/<repo-relative>`. The
planner copies that prefixed shape verbatim into `machine_plan.files_to_modify`
(same trap #492 hit for planner_preread.read_file). The executor clones a SINGLE
project into `repo_root`, so a still-prefixed but GENUINELY-EXISTING file did not
resolve → FALSE "plan cites file(s) that do not exist" → bucketed
`plan_hallucinated_files` → the retry ladder burned 3 attempts → spec failed.

The fix (claude_runner `_plan_verify_relpath_candidates`) tries the path as
authored, then — only when the `proj_<hex>/` prefix was present — the id-stripped
and label-stripped remainders. Purely additive: a genuinely invented path
resolves under no candidate form, so real hallucinations still fail.
"""

from pathlib import Path

from claude_runner import (
    _plan_verify_relpath_candidates,
    _verify_plan_against_repo,
)


def _touch(root: Path, rel: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("// real file\n")


# ── the helper: candidate generation ────────────────────────────────────────

def test_candidates_strip_proj_prefix_and_label():
    """A proj_<id>/<label>/<rel> path yields the id-stripped and label-stripped
    remainders (in addition to the raw form)."""
    cands = _plan_verify_relpath_candidates(
        "proj_27940abc/v1API/MAS.APII/Controllers/X.cs")
    assert cands == [
        "proj_27940abc/v1API/MAS.APII/Controllers/X.cs",  # as authored
        "v1API/MAS.APII/Controllers/X.cs",                 # proj_<id>/ dropped
        "MAS.APII/Controllers/X.cs",                       # label ALSO dropped
    ]


def test_candidates_do_not_overstrip_bare_relpath():
    """A bare repo-relative path (no proj_ prefix) is NEVER label-stripped — so
    a same-repo invented path can't be rescued by dropping its first segment."""
    assert _plan_verify_relpath_candidates("src/Missing.cs") == ["src/Missing.cs"]
    # a proj_-look-alike that isn't hex must not be treated as a prefix
    assert _plan_verify_relpath_candidates("project_x/Foo.cs") == ["project_x/Foo.cs"]


# ── the gate: red → green ────────────────────────────────────────────────────

def test_prefixed_real_file_is_not_a_hallucination(tmp_path):
    """RED (pre-fix): a real file cited with its discovery `proj_<id>/<label>/`
    prefix was reported missing. GREEN (post-fix): it verifies clean."""
    _touch(tmp_path, "MAS.APII/Controllers/ReportsController.cs")
    raw = "proj_27940abc/v1API/MAS.APII/Controllers/ReportsController.cs"

    # Pre-fix behavior, reproduced inline: the naive raw join does NOT resolve.
    assert not (tmp_path / raw).exists()

    plan = {"files_to_modify": [{"path": raw}]}
    # Post-fix: the prefix-stripped candidate resolves → NOT flagged.
    assert _verify_plan_against_repo(str(tmp_path), plan) == []


def test_genuinely_invented_prefixed_file_still_fails(tmp_path):
    """A truly hallucinated path resolves under NO candidate form and is still
    flagged — the true-positive path is unchanged."""
    _touch(tmp_path, "MAS.APII/Controllers/ReportsController.cs")
    raw = "proj_27940abc/v1API/MAS.APII/Controllers/DoesNotExist.cs"
    plan = {"files_to_modify": [{"path": raw}]}
    assert _verify_plan_against_repo(str(tmp_path), plan) == [raw]


def test_bare_relpath_missing_still_fails(tmp_path):
    """A bare invented path is NOT over-stripped: `src/Missing.cs` is flagged even
    though a same-named `Missing.cs` exists at the repo root (no false negative)."""
    _touch(tmp_path, "Missing.cs")
    raw = "src/Missing.cs"
    plan = {"files_to_modify": [{"path": raw}]}
    assert _verify_plan_against_repo(str(tmp_path), plan) == [raw]


def test_cross_repo_relpath_collision_is_accepted_limitation(tmp_path):
    """KNOWN, ACCEPTED false negative: the executor sees only ONE clone, so after
    the prefix is stripped the remainder is repo-agnostic. A path mis-tagged under
    the wrong project whose relpath coincidentally exists in THIS clone resolves.
    The real root fix is planner-side prefix normalization (out of scope here);
    this test PINS the documented behavior so a future change is deliberate."""
    _touch(tmp_path, "Shared/Common.cs")
    raw = "proj_deadbeef/SomeOtherRepo/Shared/Common.cs"
    plan = {"files_to_modify": [{"path": raw}]}
    assert _verify_plan_against_repo(str(tmp_path), plan) == []
