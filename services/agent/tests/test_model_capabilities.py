"""Models phase 3: the resolver reads per-model capabilities (models.json), not the model name."""
from __future__ import annotations

import json

import pytest

import model_capabilities as mc
from model_policy import ModelNotConfigured


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv("SQ_MODELS_FILE", raising=False)
    monkeypatch.delenv("SQ_MODEL_CAPS_UNKNOWN", raising=False)
    mc.reload()
    yield
    mc.reload()


def _extra(tmp_path, monkeypatch, models: dict):
    f = tmp_path / "models.json"
    f.write_text(json.dumps({"models": models}))
    monkeypatch.setenv("SQ_MODELS_FILE", str(f))
    mc.reload()


def test_lookup_by_provider_and_litellm_prefixed_id():
    c = mc.lookup("openai/deepseek-v4-pro", "deepseek_direct")
    assert c.known and c.ref == "deepseek_direct/deepseek-v4-pro"
    assert c.tools is True and c.vision is False and c.max_output_tokens == 384000


def test_lookup_bare_id_without_provider_when_unique():
    assert mc.lookup("deepseek-v4-flash").ref == "deepseek_direct/deepseek-v4-flash"


def test_unknown_model_is_not_guessed_from_its_name():
    # a "deepseek"-looking name that is not in the list gets NO capabilities from its name
    c = mc.lookup("openai/deepseek-legacy-chat", "some_proxy")
    assert not c.known and c.tools is None and c.max_output_tokens is None
    assert mc.max_output_tokens("openai/deepseek-legacy-chat", "some_proxy", default=8192) == 8192


def test_stage_needs_come_from_presets_tiers():
    assert mc.stage_needs("execution")["caps"] == ["tools"]
    assert mc.stage_needs("visual_review")["caps"] == ["vision"]
    assert mc.stage_needs("classification")["caps"] == []
    assert mc.stage_needs("no_such_stage")["tier"] is None


def test_vision_stage_refuses_a_text_only_model_with_a_clear_error():
    with pytest.raises(mc.ModelCapabilityMissing) as e:
        mc.require("visual_review", "openai/deepseek-v4-flash", "deepseek_direct")
    msg = str(e.value)
    assert "visual_review" in msg and "vision" in msg and "deepseek_direct/deepseek-v4-flash" in msg
    assert "Admin -> Models" in msg
    assert isinstance(e.value, ModelNotConfigured)   # callers that catch ModelNotConfigured still do


def test_tools_stage_refuses_a_model_listed_without_tools(tmp_path, monkeypatch):
    _extra(tmp_path, monkeypatch, {"ollama_local/tiny-1b": {"provider_id": "ollama_local", "model": "tiny-1b",
                                                            "tools": False, "json_mode": True, "vision": False}})
    with pytest.raises(mc.ModelCapabilityMissing, match="needs tools"):
        mc.require("execution", "openai/tiny-1b", "ollama_local")
    # the light tier needs nothing → the same model is fine there
    assert mc.require("classification", "openai/tiny-1b", "ollama_local").known


def test_extra_needs_json_mode(tmp_path, monkeypatch):
    with pytest.raises(mc.ModelCapabilityMissing, match="json_mode"):
        mc.require("classification", "anthropic/claude-opus-5-5", "anthropic_api", extra_needs=("json_mode",))


def test_null_capability_is_not_counted_as_missing(tmp_path, monkeypatch):
    _extra(tmp_path, monkeypatch, {"p/m": {"provider_id": "p", "model": "m", "tools": None}})
    assert mc.require("execution", "m", "p").tools is None


def test_min_context_tokens(tmp_path, monkeypatch):
    _extra(tmp_path, monkeypatch, {"p/small": {"provider_id": "p", "model": "small", "tools": True,
                                               "context_tokens": 8000}})
    monkeypatch.setattr(mc, "_tiers", lambda: {"coding": {"needs": ["tools"], "min_context_tokens": 32000,
                                                          "stages": ["execution"]}})
    with pytest.raises(mc.ModelCapabilityMissing, match="context_tokens>=32000"):
        mc.require("execution", "small", "p")


def test_unknown_model_allowed_by_default_refused_on_request(monkeypatch):
    assert mc.require("execution", "mock-model", "mock_local").known is False
    monkeypatch.setenv("SQ_MODEL_CAPS_UNKNOWN", "refuse")
    with pytest.raises(mc.ModelCapabilityMissing, match="not in the capability list"):
        mc.require("execution", "mock-model", "mock_local")
    # a stage that needs nothing still accepts an unknown model
    assert mc.require("classification", "mock-model", "mock_local").known is False


def test_operator_file_overrides_shipped_entry(tmp_path, monkeypatch):
    _extra(tmp_path, monkeypatch, {"deepseek_direct/deepseek-v4-flash": {
        "provider_id": "deepseek_direct", "model": "deepseek-v4-flash", "tools": True, "vision": True}})
    assert mc.require("visual_review", "deepseek-v4-flash", "deepseek_direct").vision is True


def test_unreadable_operator_file_keeps_shipped_list(tmp_path, monkeypatch):
    monkeypatch.setenv("SQ_MODELS_FILE", str(tmp_path / "missing.json"))
    mc.reload()
    assert mc.lookup("deepseek-v4-flash", "deepseek_direct").known


def test_openai_compatible_adapter_output_cap_from_the_list():
    from v2.provider_adapter import OpenAICompatibleAdapter
    a = OpenAICompatibleAdapter()
    assert a.max_output_tokens("openai/deepseek-v4-flash") == 384000
    assert a.max_output_tokens("openai/deepseek-made-up") == 8192     # not from the name any more


# ── resolver wiring (claude_runner._get_litellm_model) ──────────────────────
def _resolver(monkeypatch, chain):
    import claude_runner as cr
    import v2.stage_models as sm
    monkeypatch.setattr(sm, "get_stage_models", lambda stage: list(chain))
    monkeypatch.setattr(cr, "_provider_creds_present", lambda p: True)
    monkeypatch.setattr(cr, "_is_forbidden_family_routing", lambda m, p: False)
    monkeypatch.delenv("SQ_MODEL_FALLBACK", raising=False)
    monkeypatch.delenv("SQ_CROSS_MODEL_RETRY", raising=False)
    return cr


def test_resolver_raises_capability_error_for_the_stage(monkeypatch):
    cr = _resolver(monkeypatch, [("openai/deepseek-v4-flash", "deepseek_direct")])
    assert cr._get_litellm_model("execution") == ("openai/deepseek-v4-flash", "deepseek_direct")
    with pytest.raises(mc.ModelCapabilityMissing, match="vision"):
        cr._get_litellm_model("visual_review")


def test_resolver_with_fallback_walks_to_a_capable_model(monkeypatch):
    cr = _resolver(monkeypatch, [("openai/deepseek-v4-flash", "deepseek_direct"),
                                 ("anthropic/claude-sonnet-5-5", "anthropic_api")])
    monkeypatch.setenv("SQ_MODEL_FALLBACK", "on")
    assert cr._get_litellm_model("visual_review") == ("anthropic/claude-sonnet-5-5", "anthropic_api")


def test_resolver_unknown_model_still_resolves(monkeypatch):
    cr = _resolver(monkeypatch, [("openai/mock-model", "mock_local")])
    assert cr._get_litellm_model("execution") == ("openai/mock-model", "mock_local")


# ── no hidden hard-coded model (found in the M4 e2e logs: a Bedrock Haiku default) ──────────
def test_planner_and_docs_haiku_have_no_hidden_default(monkeypatch):
    import v2.stage_models as sm
    from v2.agents.planning import planner_tier as pt
    from workspace import docs_llm as dl
    monkeypatch.setattr(sm, "get_stage_models", lambda stage: [("openai/mock-model", "mock_local")])
    monkeypatch.delenv("SQ_PLAN_HAIKU_MODEL", raising=False)
    monkeypatch.delenv(dl.MODEL_ENV, raising=False)
    assert pt.haiku_model() == ("", "") and pt.haiku_first_enabled() is False
    assert dl.haiku_model() == ("", "") and dl.haiku_on() is False
    monkeypatch.setenv("SQ_PLAN_HAIKU_MODEL", "anthropic/claude-haiku-5-5|anthropic_api")
    assert pt.haiku_model() == ("anthropic/claude-haiku-5-5", "anthropic_api")
