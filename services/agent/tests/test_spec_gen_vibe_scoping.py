"""Regression for the 2026-06-04 vibe-bloat root cause.

Session 407126bc-a66b sent a 1.5K C# stack-trace bug report. The
spec_gen prompt ballooned to 36K because vibe (CLAUDE.md /
AGENTS.md / framework best-practices) was loaded for EVERY project
in the workspace, not just the one the message named. DeepSeek-v4-
pro returned empty on the bloated prompt; the chain walker then
burned through 3 broken fallback entries.

These tests lock the scoping heuristic so vibe is only loaded for
projects the message clearly names — and explicitly REFUSES to
narrow when the signal is ambiguous (so we never starve the model
on a generic request).
"""

from __future__ import annotations

from v2.agents.spec_generator import _scope_vibe_projects


def _p(pid: str, name: str, *repos: str, langs: list | None = None) -> dict:
    p = {"id": pid, "name": name, "repos": {r: {} for r in repos}}
    if langs is not None:
        p["languages"] = langs
    return p


def test_407126bc_csharp_stack_trace_via_language():
    """The actual 407126bc reproducer — C# stack trace mentioning
    `MAS.Services.NewAPIService` and `NewAPIService.cs:line 3227`,
    no repo name in the prose. Pass A finds nothing; Pass B sees
    `.cs` + `System.DivideByZeroException` and narrows to the
    project whose top language is `.cs`."""
    msg = (
        "fail: Program[0]\n   Unhandled exception on GET /v2/current-progress\n"
        "   System.DivideByZeroException: Attempted to divide by zero.\n"
        "     at MAS.Services.NewAPIService.getCurrentProgressForCourse"
        "(Int32 courseId, Int32 userId) in /src/MAS.Services/Services/"
        "NewAPIService.cs:line 3227\n"
    )
    projects = [
        _p("proj_v1", "Backend v1", "v1API", langs=[(".cs", 1200), (".csproj", 4)]),
        _p("proj_web", "Website", "Website", langs=[(".tsx", 800), (".ts", 400)]),
        _p("proj_pan", "Admin Panel", "Panel", langs=[(".tsx", 500), (".ts", 200)]),
        _p("proj_stp", "Student Portal", "Studyportal", langs=[(".vue", 600)]),
        _p("proj_b2b", "B2b Servicee", "b2bService", langs=[(".cs", 900)]),
    ]
    in_scope = _scope_vibe_projects(msg, projects)
    # Both .NET projects qualify by language — that's still a 60%
    # reduction from loading all 5, and the spec_gen model gets to
    # decide which one based on shorter prompts + atlas hints.
    assert in_scope == {"proj_v1", "proj_b2b"}, in_scope


def test_repo_name_match():
    """Message mentions repo name directly."""
    msg = "fix the bug in Studyportal where login fails"
    projects = [
        _p("proj_a", "v1API", "v1API"),
        _p("proj_b", "Example Studyportal", "Studyportal"),
    ]
    in_scope = _scope_vibe_projects(msg, projects)
    assert in_scope == {"proj_b"}, in_scope


def test_ambiguous_message_keeps_all_projects():
    """No project token in message → fall back to all (no narrowing).
    This is the safety property — we never starve the model when the
    signal is unclear."""
    msg = "I need a new feature for tracking user progress"
    projects = [
        _p("proj_a", "v1API", "v1API"),
        _p("proj_b", "Studyportal", "Studyportal"),
    ]
    in_scope = _scope_vibe_projects(msg, projects)
    assert in_scope == {"proj_a", "proj_b"}, in_scope


def test_generic_tokens_ignored():
    """Project named just `API` shouldn't match the word `api` in any
    HTTP-related message. We discard generic tokens (api/app/web/
    backend/frontend) to prevent false matches."""
    msg = "the api is returning 500s for /v1/health"
    projects = [
        _p("proj_a", "API", "api-repo"),
        _p("proj_b", "Example Studyportal", "Studyportal"),
    ]
    in_scope = _scope_vibe_projects(msg, projects)
    # Generic `api` discarded → no match anywhere → keep all.
    assert in_scope == {"proj_a", "proj_b"}, in_scope


def test_all_projects_matched_keeps_all():
    """When every project matches, that's also ambiguous — fall back
    to all so we don't accidentally drop one because tokens overlap."""
    msg = "v1API and Studyportal both need a hotfix"
    projects = [
        _p("proj_a", "v1API", "v1API"),
        _p("proj_b", "Studyportal", "Studyportal"),
    ]
    in_scope = _scope_vibe_projects(msg, projects)
    assert in_scope == {"proj_a", "proj_b"}, in_scope


def test_empty_message_keeps_all():
    """Empty / None message → keep all (caller will surface its own
    error)."""
    projects = [_p("proj_a", "X", "x"), _p("proj_b", "Y", "y")]
    assert _scope_vibe_projects("", projects) == {"proj_a", "proj_b"}
    assert _scope_vibe_projects(None, projects) == {"proj_a", "proj_b"}  # type: ignore[arg-type]


def test_no_projects_returns_empty():
    """Edge case — caller passed no projects."""
    assert _scope_vibe_projects("anything", []) == set()


def test_multi_word_name_individual_words():
    """A project named `Example Academy Backend` should match on
    `example` or `academy` (not just full string)."""
    msg = "fix the example login bug"
    projects = [
        _p("proj_a", "Example Academy Backend", "mas-backend"),
        _p("proj_b", "Studyportal", "Studyportal"),
    ]
    in_scope = _scope_vibe_projects(msg, projects)
    assert in_scope == {"proj_a"}, in_scope
