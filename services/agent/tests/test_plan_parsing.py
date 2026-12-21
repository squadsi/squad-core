"""Tests for spec_pipeline plan-parsing helpers.

Covers `_parse_plan_json` / `_extract_plan_file_paths` /
`_balanced_json_object` / `_PLAN_FILE_RE`.

Regression anchor: spec ms_3de7f5f784834016 (2026-05-20) failed with
PLAN_PARSE_FAILED. The planner had emitted a HYBRID plan — markdown
prose (`## Changes`, `━━━ FILE: … ━━━`, code blocks) followed by the
real `machine_plan` JSON inside a ```json fence. `_parse_plan_json`
only accepted text that STARTED with `{`, so the authoritative
machine_plan was ignored and the file-path parser returned nothing.
"""
from __future__ import annotations

import json

from v2.orchestration.spec_pipeline import (
    _PLAN_FILE_RE,
    _balanced_json_object,
    _extract_plan_file_paths,
    _find_embedded_machine_plan,
    _parse_plan_json,
)

# A minimal machine_plan JSON object used across the cases.
_MP = {
    "machine_plan": {
        "files_to_modify": [
            {"path": "MAS.Services/Services/APIService.cs",
             "reason": "enable pairs handling"},
        ],
        "files_to_create": [],
        "files_to_delete": [],
    },
    "executor_brief": "Uncomment the pairs handling block.",
    "customer_summary": "Pairs questions will now be scored.",
}
_MP_JSON = json.dumps(_MP, indent=2)


# ── _balanced_json_object ────────────────────────────────────────────────

def test_balanced_simple_object():
    text = 'xx{"a":1}yy'
    assert _balanced_json_object(text, 2) == '{"a":1}'


def test_balanced_nested_object():
    text = '{"a":{"b":{"c":1}}}'
    assert _balanced_json_object(text, 0) == text


def test_balanced_ignores_braces_inside_strings():
    # The `}` inside the string must not close the object early.
    text = '{"a":"a string with } and { inside"}'
    assert _balanced_json_object(text, 0) == text


def test_balanced_unbalanced_returns_none():
    assert _balanced_json_object('{"a":1', 0) is None


# ── _parse_plan_json: the three accepted shapes ──────────────────────────

def test_pure_json_plan_parsed():
    obj = _parse_plan_json(_MP_JSON)
    assert obj is not None
    assert "machine_plan" in obj


def test_fenced_json_plan_parsed():
    plan = f"```json\n{_MP_JSON}\n```"
    obj = _parse_plan_json(plan)
    assert obj is not None
    assert obj["machine_plan"]["files_to_modify"][0]["path"].endswith("APIService.cs")


def test_hybrid_plan_markdown_then_fenced_json_parsed():
    """THE REGRESSION: markdown prose, then the machine_plan JSON in a
    fenced block at the end."""
    plan = (
        "## Changes\n\n"
        "━━━ FILE: MAS.Services/Services/APIService.cs ━━━\n\n"
        "--- CURRENT ---\n```\n// old code with { braces }\n```\n"
        "+++ NEW ---\n```\nif (x) { doThing(); }\n```\n\n"
        "WHY: enable pairs handling.\n\n"
        "---\n\n"
        f"```json\n{_MP_JSON}\n```"
    )
    obj = _parse_plan_json(plan)
    assert obj is not None, "hybrid plan's embedded machine_plan must be found"
    assert obj["machine_plan"]["files_to_modify"][0]["path"].endswith("APIService.cs")


def test_hybrid_plan_unfenced_json_parsed():
    # Same hybrid shape but the JSON is not code-fenced.
    plan = f"## Changes\n\nsome prose\n\n{_MP_JSON}\n"
    obj = _parse_plan_json(plan)
    assert obj is not None


def test_markdown_only_plan_returns_none():
    plan = (
        "## Changes\n\n"
        "━━━ FILE: src/foo.cs ━━━\n"
        "--- CURRENT ---\n```\nold\n```\n"
        "WHY: because.\n"
    )
    assert _parse_plan_json(plan) is None


def test_json_without_machine_plan_returns_none():
    assert _parse_plan_json('{"something_else": 1}') is None


def test_empty_plan_returns_none():
    assert _parse_plan_json("") is None
    assert _parse_plan_json(None) is None  # type: ignore[arg-type]


def test_embedded_scan_skips_code_braces():
    # C#-style brace blocks before the JSON must not confuse the scan.
    plan = (
        "## Changes\n"
        "```\npublic void M() { if (a) { b(); } }\n```\n"
        f"{_MP_JSON}\n"
    )
    obj = _find_embedded_machine_plan(plan)
    assert obj is not None
    assert "machine_plan" in obj


# ── _extract_plan_file_paths ─────────────────────────────────────────────

def test_extract_paths_from_hybrid_plan():
    """End-to-end: the exact failure shape must yield the file path."""
    plan = (
        "## Changes\n\n"
        "━━━ FILE: MAS.Services/Services/APIService.cs ━━━\n"
        "--- CURRENT ---\n```\nold\n```\n"
        f"```json\n{_MP_JSON}\n```"
    )
    paths = _extract_plan_file_paths(plan)
    assert paths == ["MAS.Services/Services/APIService.cs"]
    # And the PLAN_PARSE_FAILED gate must NOT fire.
    has_changes = "## Changes" in plan
    assert has_changes and bool(paths), "gate would falsely block this plan"


def test_extract_paths_from_pure_json():
    paths = _extract_plan_file_paths(_MP_JSON)
    assert paths == ["MAS.Services/Services/APIService.cs"]


def test_extract_paths_regex_box_drawing_marker():
    # Markdown-only plan (no JSON) — regex fallback must read the
    # box-drawing-bracketed file marker.
    plan = (
        "## Changes\n\n"
        "━━━ FILE: src/app/foo.service.ts ━━━\n"
        "--- CURRENT ---\nold\n"
    )
    assert _parse_plan_json(plan) is None  # no JSON → regex fallback
    paths = _extract_plan_file_paths(plan)
    assert paths == ["src/app/foo.service.ts"]


def test_extract_paths_regex_plain_marker():
    plan = "## Changes\n\nFile: `services/agent/db.py`\n"
    paths = _extract_plan_file_paths(plan)
    assert paths == ["services/agent/db.py"]


def test_extract_paths_empty_for_no_signal():
    assert _extract_plan_file_paths("just some prose, no plan") == []


# ── _PLAN_FILE_RE direct ─────────────────────────────────────────────────

def test_regex_matches_box_drawing_marker():
    m = _PLAN_FILE_RE.search("━━━ FILE: MAS.Services/Services/APIService.cs ━━━")
    assert m is not None
    assert m.group(1) == "MAS.Services/Services/APIService.cs"


def test_regex_matches_plain_and_bold_markers():
    assert _PLAN_FILE_RE.search("File: foo/bar.py").group(1) == "foo/bar.py"
    assert _PLAN_FILE_RE.search("**File:** `a/b.ts`").group(1) == "a/b.ts"


# ── Regression: JSON plan with ONLY executor_brief (no machine_plan) ──
# Live incident 2026-05-24 spec_0983ce59b31b4771: planner emitted a
# valid JSON object with `executor_brief` containing `━━━ FILE: path ━━━`
# blocks but no `machine_plan` key. `_parse_plan_json` returned None
# (it requires machine_plan); the regex fallback then ran against the
# RAW JSON string with LITERAL `\n` escape sequences, so MULTILINE
# anchors didn't match and zero paths were extracted. Milestone died
# with PLAN_PARSE_FAILED and the spec stuck at partial_success for
# 5+ hours until the founder caught it.


def test_extract_paths_json_brief_only_no_machine_plan():
    """JSON plan with `executor_brief` and NO `machine_plan` — must
    fall through to executor_brief regex-parsing instead of returning
    [] from the raw-JSON regex (which fails because escape sequences
    aren't real newlines)."""
    import json as _json
    plan = _json.dumps({
        "executor_brief": (
            "## Changes\n\n"
            "━━━ FILE: src/app/foo.component.html ━━━\n"
            "--- CURRENT (line 1-2) ---\nold\n+++ NEW ---\nnew\n\n"
            "━━━ FILE: src/app/foo.component.scss ━━━\n"
            "--- CURRENT (line 5-7) ---\nold\n+++ NEW ---\nnew\n"
        ),
        "customer_summary": "Touches two files",
    })
    paths = _extract_plan_file_paths(plan)
    assert paths == [
        "src/app/foo.component.html",
        "src/app/foo.component.scss",
    ], paths


def test_extract_paths_json_brief_only_with_fence():
    """Same brief-only JSON but wrapped in a ```json fence — must
    still extract."""
    import json as _json
    body = _json.dumps({
        "executor_brief": "## Changes\n\nFile: `pkg/mod.py`\n",
        "customer_summary": "tiny",
    })
    plan = "```json\n" + body + "\n```"
    paths = _extract_plan_file_paths(plan)
    assert paths == ["pkg/mod.py"], paths


def test_extract_paths_json_machine_plan_still_wins():
    """Regression — when both machine_plan AND executor_brief are
    present, machine_plan still wins (the existing JSON contract)."""
    import json as _json
    plan = _json.dumps({
        "machine_plan": {
            "files_to_modify": [{"path": "src/a.py"}, {"path": "src/b.py"}],
        },
        "executor_brief": "ignore me — machine_plan wins",
    })
    paths = _extract_plan_file_paths(plan)
    assert paths == ["src/a.py", "src/b.py"], paths
