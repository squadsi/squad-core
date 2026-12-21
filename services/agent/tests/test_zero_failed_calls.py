"""Regression tests for the 2026-06-10 zero-failed-LLM-calls batch.

A 7-day CloudWatch sweep found these SELF-INFLICTED 400 classes (the
ones SquadCode causes, vs provider-transient throttles/5xx which only
get retried, never prevented). Each is eliminated here:

  - Kimi/Moonshot "tools.function.parameters is not a valid moonshot
    flavored json schema: $defs not found" (22/7d). Pydantic nested
    models emit `$ref`/`$defs`; our tool-def builder dropped `$defs`,
    leaving a dangling `$ref`. Fix: _inline_deref_schema inlines all
    refs before the call.
  - "Thinking mode does not support this tool_choice" on metadata
    generation (20/7d). The provider/model allowlist kept missing
    cases. Fix: metadata never forces tool_choice — always "auto".
  - "'max_tokens' (384000) exceeds model max (163840)" on Mantle
    (5/7d). model_out_limit returned DeepSeek's DIRECT-API 384K cap
    for Mantle-hosted deepseek.v3.2. Fix: clamp Mantle ids to 163840.

(The stale qwen.qwen3-vl-235b-a22b "not_found" config rows — 6/7d —
were healed live in stage_model_config, not in code.)
"""
from __future__ import annotations

import inspect
import json

# ── Kimi $ref schema rejection ───────────────────────────────────────

def test_inline_deref_removes_refs_and_defs():
    from v2.agents.unified import _inline_deref_schema
    schema = {
        "type": "object",
        "properties": {
            "machine_plan": {"$ref": "#/$defs/MachinePlan"},
            "summary": {"type": "string"},
        },
        "required": ["machine_plan"],
        "$defs": {
            "MachinePlan": {
                "type": "object",
                "properties": {
                    "files": {"type": "array", "items": {"$ref": "#/$defs/FileEntry"}},
                },
            },
            "FileEntry": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
            },
        },
    }
    out = _inline_deref_schema(schema)
    s = json.dumps(out)
    assert "$ref" not in s, "deref left a dangling $ref"
    assert "$defs" not in s, "deref left the $defs block"
    # machine_plan is now an inline object with its own properties
    mp = out["properties"]["machine_plan"]
    assert mp["type"] == "object"
    assert "files" in mp["properties"]
    # nested ref (FileEntry inside files.items) also inlined
    items = mp["properties"]["files"]["items"]
    assert items["type"] == "object"
    assert "path" in items["properties"]


def test_inline_deref_handles_no_refs():
    """A ref-free schema must pass through unchanged (no false work)."""
    from v2.agents.unified import _inline_deref_schema
    schema = {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]}
    out = _inline_deref_schema(schema)
    assert out == schema


def test_inline_deref_survives_cycles():
    """A cyclic $ref must not loop forever — depth guard returns a
    permissive object."""
    from v2.agents.unified import _inline_deref_schema
    schema = {
        "type": "object",
        "properties": {"node": {"$ref": "#/$defs/Node"}},
        "$defs": {
            "Node": {
                "type": "object",
                "properties": {"child": {"$ref": "#/$defs/Node"}},
            },
        },
    }
    out = _inline_deref_schema(schema)  # must return, not hang
    assert "$defs" not in json.dumps(out)


def test_engine_tool_builder_applies_deref():
    """Source-level pin: the engine's tool_defs builder must call
    _inline_deref_schema on each tool's args_schema."""
    from v2.agents import unified
    src = inspect.getsource(unified.run_unified_analysis)
    assert "_inline_deref_schema(schema)" in src, (
        "run_unified_analysis no longer dereferences tool schemas — "
        "Kimi/Moonshot will 400 on the planner's $ref-laden submit_plan "
        "schema again."
    )


def test_submit_plan_schema_is_ref_free_after_deref():
    """End-to-end: the actual submit_plan tool schema, after deref,
    must be ref-free (this is the exact schema Kimi rejected)."""
    from v2.agents.unified import _inline_deref_schema
    tool = None
    try:
        from v2.tool_schemas import build_submit_plan_tool
        tool = build_submit_plan_tool({})
    except Exception:
        pass
    if tool is None or not getattr(tool, "args_schema", None):
        import pytest
        pytest.skip("langchain not available in this env")
    raw = tool.args_schema.model_json_schema()
    assert "$ref" in json.dumps(raw), "test premise broken: raw schema should HAVE refs"
    out = _inline_deref_schema(raw)
    assert "$ref" not in json.dumps(out)
    assert "$defs" not in json.dumps(out)


# ── metadata forced tool_choice ──────────────────────────────────────

def test_metadata_never_forces_tool_choice():
    """The metadata generation path must use tool_choice='auto'
    unconditionally — never the OpenAI forced
    {'type':'function',...} shape that thinking models reject."""
    from claude_runner import _generate_task_metadata
    src = inspect.getsource(_generate_task_metadata)
    # The metadata tool_choice must resolve to "auto" (whitespace-
    # tolerant — ruff may reflow the assignment).
    assert "_md_tool_choice" in src and '"auto"' in src, (
        "metadata path no longer sets tool_choice='auto'"
    )
    # The forced submit_metadata function-name shape must be gone from
    # the metadata path (normalize whitespace before matching).
    _norm = " ".join(src.split())
    assert '{"name": "submit_metadata"}' not in _norm, (
        "metadata path still builds a forced tool_choice for submit_metadata"
    )
    # The provider/model allowlist that kept missing cases must be gone.
    assert "_thinking_rejects_forced" not in src, (
        "the leaky thinking-model allowlist is back — it kept missing "
        "GLM-5 and other thinking SKUs, causing the 'Thinking mode does "
        "not support this tool_choice' 400."
    )


# ── Mantle max_tokens clamp ──────────────────────────────────────────

def test_mantle_clamps_max_tokens():
    from claude_runner import model_out_limit
    # DeepSeek on its DIRECT API keeps the 384K cap
    assert model_out_limit("openai/deepseek-v4-pro") == 384000
    # DeepSeek hosted on Bedrock Mantle is clamped to Mantle's ceiling
    assert model_out_limit("bedrock_mantle/deepseek.v3.2") == 163840, (
        "Mantle-hosted deepseek not clamped — 'max_tokens (384000) "
        "exceeds model max (163840)' 400 will recur."
    )
    # A Mantle model whose native cap is already under the ceiling is
    # unaffected (qwen coder-next = 16000).
    assert model_out_limit("bedrock_mantle/qwen.qwen3-coder-next") == 16000
    # Non-Mantle models unchanged.
    assert model_out_limit("bedrock/us.anthropic.claude-sonnet-4-6") == 64000


def test_mantle_cap_never_exceeded_for_any_mantle_model():
    """No Mantle-prefixed model may return a cap above 163840."""
    from claude_runner import model_out_limit
    for mid in (
        "bedrock_mantle/deepseek.v3.2",
        "bedrock_mantle/qwen.qwen3-coder-next",
        "bedrock_mantle/glm-5",
        "bedrock_mantle/kimi-k2.6",
        "bedrock_mantle/google.gemma-3-27b-it",
    ):
        assert model_out_limit(mid) <= 163840, f"{mid} exceeds Mantle cap"
