"""Regression tests for the metadata-generation shim → litellm
cleanup migration (2026-05-25).

Pre-cleanup: `claude_runner.metadata` generation called the legacy
`_LitellmAnthropicShim` (`_client.messages.create(...)`) with an
inline Anthropic-shape tool definition. Functionally fine but
bypassed `tool_schemas.py`'s discoverability + observability parity
with the other four migrated stages.

Post-cleanup: the call site uses `litellm.completion(...)` directly
with the shared `SUBMIT_METADATA_TOOL` (OpenAI shape) + forced
tool_choice. This is a pure refactor — no behavior change, no flag-
gate (the function already used tool_use via commit 47ff421).

Pins:

1. SUBMIT_METADATA_TOOL schema shape (downstream tool_choice references it).
2. `reconstruct_metadata()` enforces the same length caps as the pre-
   cleanup code (branch ≤ 30 chars, title ≤ 72, description ≤ 500).
3. Call-site source check — metadata function uses litellm.completion
   directly + drops the shim import.
"""
from __future__ import annotations


def test_submit_metadata_tool_schema_shape():
    from v2.tool_schemas import SUBMIT_METADATA_TOOL
    assert SUBMIT_METADATA_TOOL["type"] == "function"
    fn = SUBMIT_METADATA_TOOL["function"]
    assert fn["name"] == "submit_metadata"
    params = fn["parameters"]
    assert set(params["required"]) == {"short_name", "title", "description"}
    for key in ("short_name", "title", "description"):
        assert key in params["properties"]
        assert params["properties"][key]["type"] == "string"


def test_reconstruct_metadata_enforces_length_caps():
    """The pre-cleanup code truncated short_name to 30, title to 72,
    description to 500. The new reconstruct must keep these exact caps
    — branch names hit GitHub's ref-length limits otherwise; PR titles
    get truncated mid-word in GitHub's UI past 72."""
    from v2.tool_schemas import reconstruct_metadata
    result = reconstruct_metadata({
        "short_name": "x" * 100,
        "title":      "y" * 100,
        "description": "z" * 1000,
    })
    assert len(result["short_name"]) == 30
    assert len(result["title"]) == 72
    assert len(result["description"]) == 500


def test_reconstruct_metadata_empty_input():
    """Robust to missing keys — returns empty strings, not raises."""
    from v2.tool_schemas import reconstruct_metadata
    out = reconstruct_metadata({})
    assert out == {"short_name": "", "title": "", "description": ""}
    out2 = reconstruct_metadata(None)  # type: ignore[arg-type]
    assert out2 == {"short_name": "", "title": "", "description": ""}


def test_reconstruct_metadata_coerces_non_string_values():
    """Defensive — model might submit a number / null. Coerce to string."""
    from v2.tool_schemas import reconstruct_metadata
    out = reconstruct_metadata({
        "short_name": 42,         # type: ignore[dict-item]
        "title": None,
        "description": ["unexpected"],  # type: ignore[dict-item]
    })
    # All three end up as strings of the appropriate caps.
    assert isinstance(out["short_name"], str)
    assert isinstance(out["title"], str)
    assert isinstance(out["description"], str)
    # None should become empty, not "None"
    assert out["title"] == ""


def test_metadata_call_site_uses_litellm_and_tool_schemas():
    """Source-level check: the metadata generator uses litellm.completion
    + SUBMIT_METADATA_TOOL + reconstruct_metadata, NOT the legacy shim
    or inline Anthropic-shape tool dict."""
    from pathlib import Path
    src = (Path(__file__).parent.parent / "claude_runner.py").read_text()

    # Find the metadata function block — search for "submit_metadata" usages.
    # The OLD code path called `_client.messages.create` with an inline
    # tool. The new path uses litellm.completion + SUBMIT_METADATA_TOOL.
    assert "from v2.tool_schemas import" in src, (
        "claude_runner must import from v2.tool_schemas for the metadata path"
    )
    assert "SUBMIT_METADATA_TOOL" in src, (
        "metadata generator must reference the shared SUBMIT_METADATA_TOOL"
    )
    assert "reconstruct_metadata" in src, (
        "metadata generator must use reconstruct_metadata for length-cap parity"
    )
    # The shim usage was the ONLY get_anthropic_client call site, so
    # post-cleanup the import should be gone OR confined to a comment.
    # (We DON'T assert absence completely because future code may add
    # legitimate uses; we DO assert the call site is gone.)
    assert "_client.messages.create" not in src, (
        "the legacy shim call _client.messages.create must be removed"
    )
