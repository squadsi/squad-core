"""Regression for the 2026-06-04 DSML-leak normalization fix.

DeepSeek-v4-pro routed through litellm's openai-compatible adapter
emits its native DSML tool-call markup as plain text. The new
`cost.dsml_response_fixer` translates this into OpenAI-style
`tool_calls` at the wire so upstream code dispatches the tool
naturally.

These tests lock the parser + translator behavior. The actual
litellm wrap site is tested implicitly — these test the pure
functions.
"""

from __future__ import annotations

from types import SimpleNamespace

from cost.dsml_response_fixer import (
    has_dsml_leak,
    parse_dsml_invocations,
    translate_response,
)


def _mk_response(content: str) -> SimpleNamespace:
    """Build a minimal litellm-shaped response object."""
    msg = SimpleNamespace(content=content, tool_calls=None)
    choice = SimpleNamespace(message=msg)
    return SimpleNamespace(choices=[choice])


# Real DSML markup as observed in prod logs 2026-05-27 + 2026-06-04.
_DSML_SAMPLE = (
    "<｜｜DSML｜｜tool_calls>"
    "<｜｜DSML｜｜invoke name=\"read_file\">"
    "<｜｜DSML｜｜parameter name=\"file_path\" "
    "string=\"true\">ACA.Services/Services/AcademiesService.cs"
    "</｜｜DSML｜｜parameter>"
    "<｜｜DSML｜｜parameter name=\"start_line\" "
    "string=\"false\">692</｜｜DSML｜｜parameter>"
    "<｜｜DSML｜｜parameter name=\"end_line\" "
    "string=\"false\">720</｜｜DSML｜｜parameter>"
    "<｜｜DSML｜｜parameter name=\"project_id\" "
    "string=\"true\">proj_60bcd6ca3d9f</｜｜DSML｜｜parameter>"
    "</｜｜DSML｜｜invoke>"
    "</｜｜DSML｜｜tool_calls>"
)


# ─────────────────────────────────────────────────────────────────────
# parse_dsml_invocations
# ─────────────────────────────────────────────────────────────────────

def test_parses_single_invocation_with_mixed_types():
    """The 2026-06-04 prod log payload — parses to a single
    read_file call with string + numeric params."""
    invocations = parse_dsml_invocations(_DSML_SAMPLE)
    assert len(invocations) == 1
    inv = invocations[0]
    assert inv["name"] == "read_file"
    args = inv["arguments"]
    # string="true" stays string
    assert args["file_path"] == "ACA.Services/Services/AcademiesService.cs"
    assert args["project_id"] == "proj_60bcd6ca3d9f"
    # string="false" → coerced to int
    assert args["start_line"] == 692
    assert args["end_line"] == 720


def test_parses_multiple_invocations_in_one_wrapper():
    text = (
        "<｜｜DSML｜｜tool_calls>"
        "<｜｜DSML｜｜invoke name=\"read_file\">"
        "<｜｜DSML｜｜parameter name=\"file_path\" "
        "string=\"true\">a.cs</｜｜DSML｜｜parameter>"
        "</｜｜DSML｜｜invoke>"
        "<｜｜DSML｜｜invoke name=\"search_codebase\">"
        "<｜｜DSML｜｜parameter name=\"query\" "
        "string=\"true\">IAcademies</｜｜DSML｜｜parameter>"
        "</｜｜DSML｜｜invoke>"
        "</｜｜DSML｜｜tool_calls>"
    )
    invocations = parse_dsml_invocations(text)
    assert len(invocations) == 2
    assert {inv["name"] for inv in invocations} == {"read_file", "search_codebase"}


def test_no_dsml_returns_empty():
    assert parse_dsml_invocations("") == []
    assert parse_dsml_invocations(None) == []  # type: ignore[arg-type]
    assert parse_dsml_invocations("just normal text") == []
    # JSON without DSML — must not match
    assert parse_dsml_invocations('{"key": "value"}') == []


def test_malformed_dsml_silently_skipped():
    """Bad markup must not raise — caller's fallback path applies."""
    text = (
        "<｜｜DSML｜｜tool_calls>"
        "<｜｜DSML｜｜invoke "  # missing closing >
        "</｜｜DSML｜｜tool_calls>"
    )
    invocations = parse_dsml_invocations(text)
    assert invocations == []


def test_string_false_bool_coercion():
    text = (
        "<｜｜DSML｜｜tool_calls>"
        "<｜｜DSML｜｜invoke name=\"set_flag\">"
        "<｜｜DSML｜｜parameter name=\"enabled\" "
        "string=\"false\">true</｜｜DSML｜｜parameter>"
        "</｜｜DSML｜｜invoke>"
        "</｜｜DSML｜｜tool_calls>"
    )
    invocations = parse_dsml_invocations(text)
    assert invocations[0]["arguments"]["enabled"] is True


# ─────────────────────────────────────────────────────────────────────
# has_dsml_leak
# ─────────────────────────────────────────────────────────────────────

def test_has_dsml_leak_true_on_real_payload():
    resp = _mk_response(_DSML_SAMPLE)
    assert has_dsml_leak(resp) is True


def test_has_dsml_leak_false_on_normal_content():
    resp = _mk_response("Just regular text without markup.")
    assert has_dsml_leak(resp) is False


def test_has_dsml_leak_handles_missing_attrs():
    """Defensive — partial response objects shouldn't crash."""
    assert has_dsml_leak(None) is False
    assert has_dsml_leak(SimpleNamespace(choices=[])) is False
    assert has_dsml_leak(SimpleNamespace(choices=[SimpleNamespace(message=None)])) is False


def test_has_dsml_leak_false_on_non_string_content():
    """Some providers return content as a list of blocks. Don't crash."""
    resp = _mk_response(content=None)
    resp.choices[0].message.content = [{"type": "text", "text": "hi"}]
    assert has_dsml_leak(resp) is False


# ─────────────────────────────────────────────────────────────────────
# translate_response
# ─────────────────────────────────────────────────────────────────────

def test_translate_response_injects_tool_calls():
    resp = _mk_response(_DSML_SAMPLE)
    translated = translate_response(resp)
    assert translated is True
    msg = resp.choices[0].message
    # Tool calls populated
    assert msg.tool_calls is not None
    assert len(msg.tool_calls) == 1
    tc = msg.tool_calls[0]
    # 2026-06-07 H3 fix changed the element shape: when the openai SDK
    # is importable the translator builds a real
    # ChatCompletionMessageToolCall Pydantic instance (suppresses
    # Pydantic serialization warnings downstream); on import-fail it
    # falls back to the legacy raw dict. Support BOTH shapes so the
    # test survives across SDK versions.
    if isinstance(tc, dict):
        _type = tc["type"]
        _func_name = tc["function"]["name"]
        _func_args = tc["function"]["arguments"]
    else:
        _type = tc.type
        _func_name = tc.function.name
        _func_args = tc.function.arguments
    assert _type == "function"
    assert _func_name == "read_file"
    import json
    args = json.loads(_func_args)
    assert args["file_path"] == "ACA.Services/Services/AcademiesService.cs"
    assert args["start_line"] == 692
    # Content cleaned of markup (now empty)
    assert msg.content in (None, "")


def test_translate_response_idempotent():
    """Calling translate_response twice doesn't double-inject."""
    resp = _mk_response(_DSML_SAMPLE)
    first = translate_response(resp)
    assert first is True
    second = translate_response(resp)
    # Second call sees the cleaned content (no DSML) → no-op.
    assert second is False


def test_translate_response_noop_when_no_dsml():
    resp = _mk_response("normal text response")
    translated = translate_response(resp)
    assert translated is False
    # Untouched
    assert resp.choices[0].message.content == "normal text response"
    assert resp.choices[0].message.tool_calls is None


def test_translate_response_preserves_surrounding_text():
    """If the model emits prose AND DSML in the same response, the
    prose stays in content; only the DSML wrapper is stripped."""
    resp = _mk_response(
        "Let me read that file.\n\n" + _DSML_SAMPLE + "\n\nDone."
    )
    translate_response(resp)
    content = resp.choices[0].message.content or ""
    assert "Let me read that file" in content
    assert "Done" in content
    assert "DSML" not in content
    assert resp.choices[0].message.tool_calls is not None
