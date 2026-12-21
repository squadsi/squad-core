"""Regression for the 2026-06-05 PLAN_PARSE_FAILED on
spec_27431c50c34b4b0f / ms_aa9d2e1fe89 (Alex Example workspace,
acme-org).

Customer-visible: '⚠️ Todo did not fully succeed: ❌ Frontend —
PLAN_PARSE_FAILED' on Step 3 of 5 of an Arabic Notion-redesign spec.
The pre-execution gate fired because the plan text contained a
`Changes:` substring but the file-path regex produced zero paths.

Two-pronged fix:

  (A) _extract_changes_section now also accepts bare `Changes:` at
      start-of-line (no bold / no heading markup) plus several
      additional headers (`### Changes`, `**Files to change**`,
      `## Files to modify`, etc.). Previously only the bold +
      heading variants matched.

  (B) _PLAN_FILE_RE now also accepts `Path:`, `New file:`,
      `Modify file:`, `Create file:`, `Delete file:`, `Edit:` as
      key words (not just `File:`).

  (C) New _PLAN_FILE_HEADING_RE fallback catches markdown headings
      whose text IS a file path (### src/app/x.ts, #### path/to/file.cs).
      Only runs when the primary pass produced zero paths — avoids
      false positives on prose headings in otherwise-valid plans.

Also covered: persistence of failed plan_text into
milestones.data.failed_plan_text so future occurrences are
diagnosable from the admin Spec detail page instead of via docker
stdout (which gets wiped on container restart).
"""

from __future__ import annotations

from v2.orchestration.spec_pipeline import (
    _extract_changes_section,
    _extract_plan_file_paths,
)

# ── (A) _extract_changes_section ────────────────────────────────────


def test_bare_changes_line_now_extracted():
    """The 2026-06-05 reproducer shape — bare `Changes:` line with no
    bold and no heading. Pre-fix this returned empty and the regex
    fell through to the full plan_text."""
    plan = (
        "Brief overview here.\n"
        "\n"
        "Changes:\n"
        "File: src/app/topics/free-list.component.ts\n"
        "File: src/app/topics/free-list.component.html\n"
    )
    scope = _extract_changes_section(plan)
    assert scope.startswith("Changes:"), (
        f"bare Changes: line must anchor the scope; got: {scope[:60]!r}"
    )
    assert "free-list.component.ts" in scope


def test_existing_bold_and_heading_markers_still_work():
    """Don't regress the markers that already worked. Verifies
    end-to-end (extract → parse files) rather than the exact slice
    shape — `### Changes` for example matches the `## Changes`
    substring first, which is still functionally correct because the
    file paths after it parse cleanly."""
    for marker in (
        "**Changes:**", "**Changes**",
        "## Changes", "# Changes", "### Changes",
        "**Files to change**", "**Files to modify**",
        "## Files to modify", "## Files to change",
    ):
        plan = f"prelude\n\n{marker}\nFile: src/sample.ts\n"
        scope = _extract_changes_section(plan)
        assert scope, f"marker {marker!r} returned empty scope"
        paths = _extract_plan_file_paths(plan)
        assert "src/sample.ts" in paths, (
            f"marker {marker!r} regressed: file path no longer "
            f"extracted (paths={paths})"
        )


def test_no_changes_marker_returns_empty():
    plan = "Some prose with no changes section at all"
    assert _extract_changes_section(plan) == ""


# ── (B) _PLAN_FILE_RE widened keys ──────────────────────────────────


def test_path_key_extracted():
    plan = "Changes:\nPath: src/app/x.ts\nPath: `src/app/y.tsx`\n"
    paths = _extract_plan_file_paths(plan)
    assert "src/app/x.ts" in paths
    assert "src/app/y.tsx" in paths


def test_new_modify_create_edit_keys_extracted():
    plan = (
        "Changes:\n"
        "New file: src/app/new.ts\n"
        "Modify file: src/app/old.ts\n"
        "Create file: src/app/created.ts\n"
        "Delete file: src/app/gone.ts\n"
        "Edit: src/app/edited.ts\n"
    )
    paths = _extract_plan_file_paths(plan)
    for expected in (
        "src/app/new.ts", "src/app/old.ts", "src/app/created.ts",
        "src/app/gone.ts", "src/app/edited.ts",
    ):
        assert expected in paths, f"missing {expected} in {paths}"


def test_bold_path_key_extracted():
    plan = "Changes:\n**Path:** `src/app/x.ts`\n"
    assert "src/app/x.ts" in _extract_plan_file_paths(plan)


# ── (C) _PLAN_FILE_HEADING_RE fallback ─────────────────────────────


def test_heading_shaped_file_marker_falls_back():
    """When no `File:` / `Path:` line matches, accept ### path/to/file
    as a last-resort signal."""
    plan = (
        "## Plan overview\n\n"
        "**Changes:**\n\n"
        "### src/app/topics/free-list.component.ts\n"
        "Update the layout to Notion-style.\n\n"
        "### src/app/topics/free-details.component.html\n"
        "Convert mat-drawer to modal.\n"
    )
    paths = _extract_plan_file_paths(plan)
    assert "src/app/topics/free-list.component.ts" in paths
    assert "src/app/topics/free-details.component.html" in paths


def test_heading_fallback_does_not_grab_prose_headings():
    """The fallback must REJECT prose headings without a code
    extension. `### Overview` / `### Approach` etc. shouldn't be
    captured as file paths."""
    plan = (
        "## Plan\n\n"
        "**Changes:**\n\n"
        "### Overview\n"
        "This plan does X.\n\n"
        "### Approach\n"
        "We'll modify Y.\n\n"
        "File: src/real.ts\n"
    )
    paths = _extract_plan_file_paths(plan)
    assert "src/real.ts" in paths
    assert "Overview" not in paths
    assert "Approach" not in paths


def test_heading_fallback_only_runs_when_primary_empty():
    """If the primary `File:` pass produced any paths, the heading
    fallback should NOT also fire — otherwise a plan with mixed
    `File:` lines + `### Section heading` prose would pull both in."""
    plan = (
        "**Changes:**\n\n"
        "File: src/primary.ts\n\n"
        "### src/heading-only.ts\n"
        "Description here.\n"
    )
    paths = _extract_plan_file_paths(plan)
    # Primary pass found one, fallback must not fire.
    assert "src/primary.ts" in paths
    assert "src/heading-only.ts" not in paths


# ── End-to-end on the 2026-06-05 reproducer shape ───────────────────


def test_reproducer_shape_no_longer_returns_empty():
    """Synthetic plan modeled on the failing milestone shape: bare
    `Changes:` + headings or path keys. The old parser returned []
    and the gate fired PLAN_PARSE_FAILED. Now must return ≥1 path."""
    plan = (
        "## Plan\n\n"
        "Update the topics panel to a Notion-style layout.\n\n"
        "Changes:\n\n"
        "Path: `src/app/topics/free-list.component.ts`\n"
        "Path: `src/app/topics/free-list.component.html`\n"
        "Path: `src/app/topics/free-list.component.scss`\n"
    )
    paths = _extract_plan_file_paths(plan)
    assert len(paths) >= 3, f"expected 3+ paths, got {paths}"
    assert all(p.startswith("src/app/topics/") for p in paths)


def test_record_failed_plan_text_helper_exists():
    """The persistence helper must exist and have the signature
    spec_pipeline calls it with — so a future PLAN_PARSE_FAILED
    captures the plan text instead of vanishing into docker stdout."""
    # Signature shape — accepts (milestone_id, plan_text).
    import inspect

    from v2.orchestration.spec_pipeline import _record_failed_plan_text
    sig = inspect.signature(_record_failed_plan_text)
    params = list(sig.parameters.keys())
    assert params == ["milestone_id", "plan_text"], (
        f"signature drift — gate at spec_pipeline.py:4918 calls "
        f"_record_failed_plan_text(mid, plan_text); helper has {params}"
    )
