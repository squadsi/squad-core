"""Founder rule (2026-06-10): DeepSeek, GLM (Z.AI), and Kimi (Moonshot)
run ONLY through their native direct providers — NEVER bedrock or
bedrock_mantle. Mantle-hosted variants drift (model-id mismatch like
`deepseek.v3.2` not existing on the direct API, max_tokens cap
mismatch, stale ids) and break prod.

Two layers enforce this:
  1. admin upsert validator (_validate_direct_only_routing) — 400s any
     attempt to route these families off their direct provider.
  2. resolve-time skip (_is_forbidden_family_routing) — defense-in-depth;
     a forbidden row that slipped in via migration/SQL is skipped, the
     chain walks past it.

(21 live stage_model_config rows that had deepseek.v3.2 on
bedrock_mantle were healed to deepseek-v4-flash / deepseek_direct.)
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _hosted_routing_policy(monkeypatch):
    """squad-core ships these policies OFF; this file pins them when an operator turns them on."""
    monkeypatch.setenv("SQ_DIRECT_ONLY_FAMILIES", "on")
    monkeypatch.setenv("SQ_MODEL_FAMILY_ROUTING", "on")

# ── Layer 1: admin upsert validator ──────────────────────────────────

@pytest.mark.parametrize("model_id,bad_provider", [
    ("deepseek-v4-pro", "bedrock_mantle_openweight"),
    ("deepseek.v3.2", "bedrock_mantle_openweight"),
    ("glm-5", "bedrock_anthropic_classic"),
    ("glm-4.5-flash", "bedrock_mantle_openweight"),
    ("kimi-k2.6", "bedrock_mantle_openweight"),
    ("moonshot-v1-8k", "bedrock"),
])
def test_upsert_rejects_family_on_bedrock(model_id, bad_provider):
    from fastapi import HTTPException

    from api.admin_stage_models import _validate_direct_only_routing
    with pytest.raises(HTTPException) as ei:
        _validate_direct_only_routing(model_id, bad_provider)
    assert ei.value.status_code == 400
    assert "forbidden routing" in ei.value.detail.lower()


@pytest.mark.parametrize("model_id,good_provider", [
    ("deepseek-v4-pro", "deepseek_direct"),
    ("deepseek-v4-flash", "deepseek_direct"),
    ("glm-5", "zhipu_direct"),
    ("glm-4.5-flash", "zhipu_direct"),
    ("kimi-k2.6", "moonshot_direct"),
])
def test_upsert_allows_family_on_direct_provider(model_id, good_provider):
    from api.admin_stage_models import _validate_direct_only_routing
    # Must NOT raise
    _validate_direct_only_routing(model_id, good_provider)


def test_upsert_rejects_family_with_no_provider():
    """An unset provider_id is unsafe for these families (no legacy
    substring fallback resolves to a direct endpoint)."""
    from fastapi import HTTPException

    from api.admin_stage_models import _validate_direct_only_routing
    with pytest.raises(HTTPException):
        _validate_direct_only_routing("deepseek-v4-pro", None)


def test_upsert_ignores_non_family_models():
    """Sonnet / Qwen / Nova / Gemma are NOT direct-only families — the
    validator must not touch them."""
    from api.admin_stage_models import _validate_direct_only_routing
    for mid, pid in [
        ("us.anthropic.claude-sonnet-4-6", "bedrock_anthropic_classic"),
        ("qwen.qwen3-coder-next", "bedrock_mantle_openweight"),
        ("amazon.nova-lite-v1:0", "bedrock_anthropic_classic"),
        ("google.gemma-3-27b-it", "bedrock_mantle_openweight"),
    ]:
        _validate_direct_only_routing(mid, pid)  # must not raise


# ── Layer 2: resolve-time skip ───────────────────────────────────────

@pytest.mark.parametrize("model_str,provider", [
    ("bedrock_mantle/deepseek.v3.2", "bedrock_mantle_openweight"),
    ("bedrock_mantle/deepseek.v3.2", "bedrock_mantle"),
    ("bedrock/glm-5", "bedrock"),
    ("bedrock_mantle/kimi-k2.6", "bedrock_mantle_openweight"),
    ("openai/deepseek-v4-pro", "bedrock_anthropic_classic"),  # wrong provider_id
])
def test_resolve_skips_forbidden_routing(model_str, provider):
    from claude_runner import _is_forbidden_family_routing
    assert _is_forbidden_family_routing(model_str, provider) is True


@pytest.mark.parametrize("model_str,provider", [
    ("openai/deepseek-v4-pro", "deepseek_direct"),
    ("openai/deepseek-v4-flash", "deepseek_direct"),
    ("openai/glm-5", "zhipu_direct"),
    ("openai/kimi-k2.6", "moonshot_direct"),
    # Non-family models on bedrock are FINE
    ("bedrock/us.anthropic.claude-sonnet-4-6", "bedrock_anthropic_classic"),
    ("bedrock_mantle/qwen.qwen3-coder-next", "bedrock_mantle_openweight"),
    ("bedrock_mantle/google.gemma-3-27b-it", "bedrock_mantle_openweight"),
])
def test_resolve_allows_valid_routing(model_str, provider):
    from claude_runner import _is_forbidden_family_routing
    assert _is_forbidden_family_routing(model_str, provider) is False


def test_resolve_filter_wired_into_get_litellm_model():
    """Source-level pin: the resolver must apply the forbidden-routing
    filter to the db_chain before selecting."""
    import inspect

    from claude_runner import _get_litellm_model
    src = inspect.getsource(_get_litellm_model)
    assert "_is_forbidden_family_routing" in src, (
        "resolver no longer skips forbidden family↔provider rows — a "
        "deepseek/glm/kimi-on-bedrock row that slips into the DB would "
        "be selected and 400 at call time."
    )
