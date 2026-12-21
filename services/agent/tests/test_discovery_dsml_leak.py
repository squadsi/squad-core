"""test_discovery_dsml_leak — 2026-05-27.

Pins the defensive DSML-detection in the discovery report parser.

Real failure mode (spec_3ff67b00 / S-PPQ3N6, 08:45-08:47 UTC):
DeepSeek-v4-pro, routed through litellm's openai-compatible adapter,
emitted its NATIVE tool-call markup (DSML — DeepSeek Markup Language,
full-width-pipe delimited) as plain TEXT in the response body when
asked to emit the final DiscoveryReport JSON. The adapter does NOT
translate DSML to OpenAI-style structured `tool_calls`. The report
parser saw garbage text, returned an empty DiscoveryReport, and the
empty report flowed through to spec_gen — producing scope='unknown'
and a wasteful force-work retry.

Before this fix: parser returned generic "no JSON object found"
error. After: parser returns a specific dsml_tool_call_leaked error
naming the invoked tool, so ops can see WHY discovery was empty and
the validator can distinguish this from genuine model failure.

The fix is detection-only — the parser doesn't try to recover the
report (there isn't one to recover; the model called a tool instead).
The caller (discovery agent loop, or ops monitoring) decides what
to do.
"""
from __future__ import annotations

from v2.agents.discovery.report_parser import (
    _detect_dsml_leak,
    parse_discovery_report,
)

# ── Detection helper ─────────────────────────────────────────────────

def test_detect_dsml_leak_returns_tool_name():
    """The exact pattern observed in the S-PPQ3N6 incident — a
    read_file tool call leaked as text. Detection returns the invoked
    tool name."""
    raw = (
        '<｜｜DSML｜｜tool_calls>\n'
        '<｜｜DSML｜｜invoke name="read_file">\n'
        '<｜｜DSML｜｜parameter name="file_path" string="true">'
        'ACA.API/Features/FunnelsFeatures/Queries/GetFunnelLeadsQuery.cs'
        '</｜｜DSML｜｜parameter>\n'
        '<｜｜DSML｜｜parameter name="project_id" string="true">'
        'proj_60bcd6ca3d9f'
        '</｜｜DSML｜｜parameter>\n'
        '</｜｜DSML｜｜invoke>\n'
        '</｜｜DSML｜｜tool_calls>'
    )
    assert _detect_dsml_leak(raw) == "read_file"


def test_detect_dsml_leak_returns_none_on_clean_json():
    """Pure JSON response → no DSML detection."""
    raw = '{"summary": "ok", "confidence": 0.9, "findings": []}'
    assert _detect_dsml_leak(raw) is None


def test_detect_dsml_leak_returns_none_on_empty():
    assert _detect_dsml_leak("") is None
    assert _detect_dsml_leak(None) is None  # type: ignore[arg-type]


def test_detect_dsml_leak_handles_prose_around_markup():
    """Real outputs have prose before/after the DSML block — the regex
    needs to find the block anywhere in the text."""
    raw = (
        "Let me investigate the funnel CRM feature.\n\n"
        '<｜｜DSML｜｜tool_calls>\n'
        '<｜｜DSML｜｜invoke name="search_codebase">\n'
        '<｜｜DSML｜｜parameter name="query" string="true">Lead</｜｜DSML｜｜parameter>\n'
        '</｜｜DSML｜｜invoke>\n'
        '</｜｜DSML｜｜tool_calls>\n\n'
        "I'll look at how Lead is wired up."
    )
    assert _detect_dsml_leak(raw) == "search_codebase"


def test_detect_dsml_returns_none_if_no_invoke_tag():
    """Malformed DSML (opening tag but no invoke) → None. The function
    is conservative: only fires when we can name the invoked tool."""
    raw = "<｜｜DSML｜｜tool_calls>incomplete"
    assert _detect_dsml_leak(raw) is None


# ── End-to-end through parse_discovery_report ────────────────────────

def test_parse_discovery_report_flags_dsml_leak_explicitly():
    """The KEY behavior: when the parser receives DSML-only text (no
    JSON), it returns a DiscoveryReport with a SPECIFIC error message
    naming the leaked tool — not the generic 'no JSON object found'.
    This is what ops sees when triaging an empty discovery."""
    raw = (
        '<｜｜DSML｜｜tool_calls>\n'
        '<｜｜DSML｜｜invoke name="read_file">\n'
        '<｜｜DSML｜｜parameter name="file_path" string="true">x.py</｜｜DSML｜｜parameter>\n'
        '</｜｜DSML｜｜invoke>\n'
        '</｜｜DSML｜｜tool_calls>'
    )
    report = parse_discovery_report(raw)
    assert report.error.startswith("dsml_tool_call_leaked"), (
        f"expected dsml_tool_call_leaked error, got: {report.error[:200]}"
    )
    assert "read_file" in report.error
    assert "openai-compatible" in report.error  # explains the why
    # The raw text is preserved so ops can see exactly what the model
    # emitted.
    assert report.raw_text == raw


def test_parse_discovery_report_clean_json_still_works():
    """Sanity: defensive DSML branch doesn't break the happy path."""
    raw = (
        '{"summary": "Lead Engine ~80% complete", '
        '"confidence": 0.9, '
        '"per_project_analysis": {"proj_60bcd6ca3d9f": '
        '{"affects": true, "why": "owns Lead model", "summary": "ok"}}, '
        '"findings": [], "plan": [], "questions": [], '
        '"component_inventory": [], "risks": [], "unknowns": []}'
    )
    report = parse_discovery_report(raw)
    assert report.error == "" or "truncated" in report.error
    assert report.summary == "Lead Engine ~80% complete"


def test_parse_discovery_report_generic_garbage_still_generic_error():
    """If the text is garbage but NOT DSML, keep the existing generic
    error message. The DSML branch only triggers on DSML markup."""
    raw = "Sorry, I cannot complete this task right now."
    report = parse_discovery_report(raw)
    # Either "could not parse" or "no JSON object found" — both are
    # generic fallbacks. The point is: NOT the dsml_tool_call_leaked
    # marker, because there's no DSML.
    assert not report.error.startswith("dsml_tool_call_leaked")
    assert report.error != ""  # some error is set
