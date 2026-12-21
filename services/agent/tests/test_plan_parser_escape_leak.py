"""Regression test for the 2026-06-08 PLAN_PARSE_FAILED on
ms_227c1f8a4db845cf (Acme Main App — direct-checkout name fix).

The plan_text reached `_extract_plan_file_paths` with `\\n` as a
2-char ESCAPE SEQUENCE (literal backslash + n) instead of actual
newlines. The `re.MULTILINE` `^` only matches start-of-LINE, and
since the entire text was a single line, the file markers (which
are mid-text) never anchored. The regex returned [], the
pre-execution gate fired PLAN_PARSE_FAILED, milestone 3/4 blocked,
customer got a red X.

Fix in v2/orchestration/spec_pipeline.py:_extract_plan_file_paths
(legacy-regex fallback): when the text has ZERO real newlines AND
contains the `\\n` escape sequence, unescape and retry. Conservative
— only triggers on the very specific shape; a plan with real
newlines plus a code-block string containing literal `\\n` would NOT
get its strings mangled.

Real plan_text comes from milestone.data.failed_plan_text on
spec_9d1a30d3562f4e9b. Trimmed for brevity.
"""
from __future__ import annotations

# Real shape from the prod incident — escape-leaked plan_text with
# `\n` as a 2-char escape sequence (NOT actual newlines).
_ESCAPED_PLAN = (
    "## Changes\\n\\n"
    "━━━ FILE: src/app/views/home/pages/payment/direct-checkout/"
    "direct-checkout.component.ts ━━━\\n\\n"
    "--- CURRENT (line 257-261) ---\\n"
    "      this.loginForm = this.fb.group({\\n"
    "        loginName: ['', [Validators.required, Validators.email]],\\n"
    "        academyId: [null]\\n"
    "      });\\n"
    "+++ NEW ---\\n"
    "      this.loginForm = this.fb.group({\\n"
    "        fullname: ['', Validators.required],\\n"
    "        loginName: ['', [Validators.required, Validators.email]],\\n"
    "        academyId: [null]\\n"
    "      });\\n"
    "WHY: Add required fullname field.\\n"
    "\\n---\\n\\n"
    "━━━ FILE: src/app/views/home/pages/payment/direct-checkout/"
    "direct-checkout.component.html ━━━\\n\\n"
    "--- CURRENT (line 30-47) ---\\n"
    "                <div [formGroup]=\"loginForm\" class=\"row\">\\n"
    "WHY: Add the fullname input above the email field.\\n"
)


def test_escape_leaked_plan_extracts_both_files():
    """The exact prod shape: literal \\n escapes, two ━━━ FILE: ━━━
    markers, zero real newlines. Pre-fix: zero paths extracted.
    Post-fix: both paths recovered."""
    from v2.orchestration.spec_pipeline import _extract_plan_file_paths

    assert "\n" not in _ESCAPED_PLAN, (
        "Test fixture should have ZERO actual newlines — that's the "
        "bug condition. If you reformatted the fixture, restore it."
    )
    assert "\\n" in _ESCAPED_PLAN

    paths = _extract_plan_file_paths(_ESCAPED_PLAN)
    assert len(paths) == 2, (
        f"Expected both files extracted, got {paths!r}. Pre-fix this "
        f"returned [] because the regex's `^` (MULTILINE) couldn't "
        f"anchor on a text with no real newlines, and the PLAN_PARSE_"
        f"FAILED gate fired."
    )
    assert "direct-checkout.component.ts" in paths[0]
    assert "direct-checkout.component.html" in paths[1]


def test_normal_plan_text_still_works():
    """Belt-and-braces: real newlines + ━━━ FILE: ━━━ markers should
    still extract correctly (the fix must not break the happy path)."""
    from v2.orchestration.spec_pipeline import _extract_plan_file_paths

    plan = (
        "## Changes\n\n"
        "━━━ FILE: src/foo.ts ━━━\n\n"
        "--- CURRENT ---\nfoo();\n+++ NEW ---\nbar();\n"
        "\n━━━ FILE: src/bar.ts ━━━\n\n"
        "--- CURRENT ---\nfoo();\n+++ NEW ---\nbaz();\n"
    )
    paths = _extract_plan_file_paths(plan)
    assert paths == ["src/foo.ts", "src/bar.ts"]


def test_plan_with_real_newlines_and_literal_backslash_n_in_strings_unchanged():
    """The fix must not corrupt a plan that ALREADY parses. A plan with
    real newlines (so markers anchor and the first pass finds the path)
    AND a code-block string containing literal `\\n` must NOT be
    unescaped — the retry only fires when the first pass found NOTHING."""
    from v2.orchestration.spec_pipeline import _extract_plan_file_paths

    plan = (
        "## Changes\n\n"
        "━━━ FILE: src/foo.ts ━━━\n\n"
        '--- CURRENT ---\nconst sep = "\\n";\n+++ NEW ---\nconst sep = "\\r\\n";\n'
    )
    # Has real newlines AND a literal `\n` inside the code string.
    assert "\n" in plan and "\\n" in plan
    paths = _extract_plan_file_paths(plan)
    assert paths == ["src/foo.ts"]


def test_mixed_real_and_literal_newlines_extracts_path():
    """2026-06-26 regression. The 2026-06-08 fix only unescaped when
    there were ZERO real newlines. But planners emit MIXED text: the
    FILE markers joined by LITERAL `\\n`, with a real newline elsewhere
    (the trailing `## Build verification` section). The old guard's
    `"\\n" not in plan_text` was False → unescape never ran → zero paths
    → PLAN_PARSE_FAILED.

    Exact shape from spec_dbe7d519eb364395 (Website todo 2/3, "Fix
    production API base URL and SSR configuration"): the markers are
    literal-`\\n`-joined, then a real-newlined build section follows.
    """
    from v2.orchestration.spec_pipeline import _extract_plan_file_paths

    # Markers joined by LITERAL \n; build section by REAL newlines.
    plan = (
        "## Changes\\n\\n"
        "━━━ FILE: server.ts ━━━\\n\\n"
        "WHY: Remove dead commented-out code.\\n\\n"
        "--- CURRENT (lines 17-49) ---\\n```\\nimport x;\\n```\\n\\n"
        "+++ NEW ---\\n```\\nimport y;\\n```\\n"
        "━━━ END FILE ━━━"
        "\n\n## Build verification\nrun `ng build`\n"
    )
    # The bug condition: BOTH real newlines AND literal escapes present.
    assert "\n" in plan and "\\n" in plan
    paths = _extract_plan_file_paths(plan)
    assert paths == ["server.ts"], (
        f"Expected ['server.ts'], got {paths!r}. Pre-fix the unescape "
        f"was skipped because real newlines existed elsewhere, so the "
        f"literal-`\\n`-joined FILE marker never anchored."
    )


def test_empty_plan_returns_empty():
    from v2.orchestration.spec_pipeline import _extract_plan_file_paths
    assert _extract_plan_file_paths("") == []
    assert _extract_plan_file_paths("   ") == []
