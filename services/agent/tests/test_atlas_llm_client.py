"""Tests for atlas.llm_client — stage-driven Bedrock Converse invocation.

The Bedrock client is mocked; tests verify:
  - stage_model_config → model_id resolution
  - Converse API call shape (system + messages + inferenceConfig)
  - text extraction from the standard Converse response
  - cost.meter.charge called with the stage tag
  - fallback to Haiku when the resolver fails
  - bedrock/ prefix stripping
"""
from __future__ import annotations

import sys
import types
from unittest.mock import MagicMock, patch


def _install_fake_atlas_embeddings(client):
    """Stub `atlas.embeddings._get_client` so atlas.llm_client gets our
    mock Bedrock client instead of the real one."""
    fake = types.ModuleType("atlas.embeddings")
    fake._get_client = lambda: client
    sys.modules["atlas.embeddings"] = fake


def _converse_response(text: str, in_tok: int = 100, out_tok: int = 20) -> dict:
    """Shape of a real Bedrock Converse response."""
    return {
        "output": {"message": {"content": [{"text": text}]}},
        "usage": {
            "inputTokens": in_tok,
            "outputTokens": out_tok,
            "totalTokens": in_tok + out_tok,
        },
    }


# ── strip bedrock/ prefix ────────────────────────────────────────────


def test_strip_bedrock_prefix():
    from atlas.llm_client import _strip_bedrock_prefix
    assert _strip_bedrock_prefix("bedrock/amazon.nova-lite-v1:0") == "amazon.nova-lite-v1:0"
    assert _strip_bedrock_prefix("us.anthropic.claude-haiku-4-5") == "us.anthropic.claude-haiku-4-5"
    assert _strip_bedrock_prefix("") == ""


# ── resolver fallback ────────────────────────────────────────────────


def test_resolver_error_is_not_hidden_by_a_fallback_model():
    """squad-core: no hidden emergency model. A resolver error surfaces
    (ModelNotConfigured / the real error) instead of silently running Haiku."""
    import pytest

    from atlas.llm_client import _resolve_atlas_model

    fake_cr = types.ModuleType("claude_runner")
    def _broken(*_a, **_kw):
        raise RuntimeError("DB unreachable")
    fake_cr._get_litellm_model = _broken
    with patch.dict(sys.modules, {"claude_runner": fake_cr}):
        with pytest.raises(RuntimeError):
            _resolve_atlas_model("atlas_summary")


def test_resolver_uses_stage_model_config_when_available():
    """When the resolver returns a model, we should use it (stripped
    of bedrock/ prefix)."""
    from atlas.llm_client import _resolve_atlas_model

    fake_cr = types.ModuleType("claude_runner")
    fake_cr._get_litellm_model = lambda stage: ("bedrock/amazon.nova-lite-v1:0", "bedrock")
    with patch.dict(sys.modules, {"claude_runner": fake_cr}):
        model_id, provider = _resolve_atlas_model("atlas_summary")
    assert model_id == "amazon.nova-lite-v1:0"
    assert provider == "bedrock"


# ── invoke_text shape ────────────────────────────────────────────────


def test_invoke_text_calls_converse_with_correct_shape():
    """Verify the Converse API call shape — system blocks, messages,
    inferenceConfig — matches Bedrock's documented format."""
    client = MagicMock()
    client.converse.return_value = _converse_response("a short summary")
    _install_fake_atlas_embeddings(client)

    fake_cr = types.ModuleType("claude_runner")
    fake_cr._get_litellm_model = lambda stage: ("bedrock/amazon.nova-lite-v1:0", "bedrock")

    with patch.dict(sys.modules, {"claude_runner": fake_cr}):
        from atlas.llm_client import invoke_text
        text, usage = invoke_text(
            stage="atlas_summary",
            system="You are a code summarizer.",
            user="Summarize: def add(a, b): return a + b",
            max_tokens=200,
            temperature=0.2,
        )

    assert text == "a short summary"
    assert usage["input_tokens"] == 100
    assert usage["output_tokens"] == 20
    assert usage["model"] == "amazon.nova-lite-v1:0"

    # Verify Converse was called with the right shape
    call_kwargs = client.converse.call_args.kwargs
    assert call_kwargs["modelId"] == "amazon.nova-lite-v1:0"
    assert call_kwargs["system"] == [{"text": "You are a code summarizer."}]
    assert call_kwargs["messages"] == [
        {"role": "user", "content": [{"text": "Summarize: def add(a, b): return a + b"}]}
    ]
    assert call_kwargs["inferenceConfig"]["maxTokens"] == 200
    assert call_kwargs["inferenceConfig"]["temperature"] == 0.2


def test_invoke_text_skips_system_block_when_empty():
    """clustering uses system='' — don't pass an empty system block
    that some models reject."""
    client = MagicMock()
    client.converse.return_value = _converse_response("label-here")
    _install_fake_atlas_embeddings(client)

    fake_cr = types.ModuleType("claude_runner")
    fake_cr._get_litellm_model = lambda stage: ("bedrock/amazon.nova-lite-v1:0", "bedrock")

    with patch.dict(sys.modules, {"claude_runner": fake_cr}):
        from atlas.llm_client import invoke_text
        text, _ = invoke_text(stage="atlas_clustering", system="", user="cluster these")
    assert text == "label-here"
    assert client.converse.call_args.kwargs["system"] == []


def test_invoke_text_returns_empty_on_converse_error():
    """Bedrock failure → ('', {}) — Atlas indexing continues without
    a summary rather than crashing the extractor loop."""
    client = MagicMock()
    client.converse.side_effect = RuntimeError("bedrock down")
    _install_fake_atlas_embeddings(client)

    fake_cr = types.ModuleType("claude_runner")
    fake_cr._get_litellm_model = lambda stage: ("bedrock/amazon.nova-lite-v1:0", "bedrock")

    with patch.dict(sys.modules, {"claude_runner": fake_cr}):
        from atlas.llm_client import invoke_text
        text, usage = invoke_text(stage="atlas_summary", system="s", user="u")
    assert text == ""
    assert usage == {}


def test_invoke_text_returns_empty_on_no_client():
    """If `atlas.embeddings._get_client` returns None (boto unavailable),
    invoke_text gracefully returns ''."""
    _install_fake_atlas_embeddings(None)

    fake_cr = types.ModuleType("claude_runner")
    fake_cr._get_litellm_model = lambda stage: ("bedrock/amazon.nova-lite-v1:0", "bedrock")

    with patch.dict(sys.modules, {"claude_runner": fake_cr}):
        from atlas.llm_client import invoke_text
        text, usage = invoke_text(stage="atlas_summary", system="s", user="u")
    assert text == ""
    assert usage == {}


def test_invoke_text_meters_cost_with_stage_tag():
    """Atlas costs should land in the cost table with `stage='atlas_summary'`
    so admin views can break them out instead of pooling in `unknown`."""
    client = MagicMock()
    client.converse.return_value = _converse_response("summary", in_tok=500, out_tok=50)
    _install_fake_atlas_embeddings(client)

    fake_cr = types.ModuleType("claude_runner")
    fake_cr._get_litellm_model = lambda stage: ("bedrock/amazon.nova-lite-v1:0", "bedrock")

    fake_meter = types.ModuleType("cost.meter")
    charge_mock = MagicMock()
    fake_meter.charge = charge_mock

    with patch.dict(sys.modules, {"claude_runner": fake_cr, "cost.meter": fake_meter}):
        from atlas.llm_client import invoke_text
        invoke_text(
            stage="atlas_summary", system="s", user="u",
            tenant_id="tenant_x", project_id="proj_y",
        )

    charge_mock.assert_called_once()
    kwargs = charge_mock.call_args.kwargs
    assert kwargs["stage"] == "atlas_summary"
    assert kwargs["tenant_id"] == "tenant_x"
    assert kwargs["project_id"] == "proj_y"
    assert kwargs["input_tokens"] == 500
    assert kwargs["output_tokens"] == 50
    assert kwargs["model"] == "amazon.nova-lite-v1:0"
    # legacy admin views still read metadata->>'stage'
    assert (kwargs.get("metadata") or {}).get("stage") == "atlas_summary"


def test_invoke_text_skips_meter_when_no_tokens():
    """Empty/zero-token response → don't charge anything (avoid
    polluting the cost table with $0 rows)."""
    client = MagicMock()
    client.converse.return_value = {"output": {"message": {"content": []}}, "usage": {}}
    _install_fake_atlas_embeddings(client)

    fake_cr = types.ModuleType("claude_runner")
    fake_cr._get_litellm_model = lambda stage: ("bedrock/amazon.nova-lite-v1:0", "bedrock")

    fake_meter = types.ModuleType("cost.meter")
    charge_mock = MagicMock()
    fake_meter.charge = charge_mock

    with patch.dict(sys.modules, {"claude_runner": fake_cr, "cost.meter": fake_meter}):
        from atlas.llm_client import invoke_text
        text, _ = invoke_text(stage="atlas_summary", system="s", user="u")

    assert text == ""
    charge_mock.assert_not_called()
