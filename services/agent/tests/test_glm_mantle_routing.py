"""test_glm_mantle_routing.py — open-weight models route to bedrock_mantle.

Analysis / planning / execution are agentic tool loops. GLM, Kimi, and
DeepSeek only emit structured tool calls through Bedrock's
OpenAI-compatible `bedrock-mantle` endpoint — on the classic Converse
endpoint litellm drops their tool calls and they leak as plain text
(litellm #24993), so the agent never reads code and GATE 1 rejects the
empty preamble (analysis_ok=False).

`endpoint_for_model` is the single routing decision. These tests pin it
so an open-weight model can never silently land on the Converse endpoint
again.
"""
from __future__ import annotations


def test_anthropic_and_amazon_route_to_converse():
    from v2.stage_models import endpoint_for_model
    for mid in (
        "us.anthropic.claude-sonnet-4-6",
        "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "us.amazon.nova-lite-v1:0",
        "amazon.titan-embed-text-v2:0",
    ):
        assert endpoint_for_model(mid) == "bedrock", mid


def test_open_weight_models_route_to_mantle():
    from v2.stage_models import endpoint_for_model
    for mid in (
        "zai.glm-5",
        "zai.glm-4.7",
        "deepseek.v3.2",
        "moonshotai.kimi-k2.5",
        "qwen.qwen3-vl-235b-a22b",
        "qwen.qwen3-coder-next",
    ):
        assert endpoint_for_model(mid) == "bedrock_mantle", mid


def test_refresh_cache_builds_mantle_prefixed_strings(monkeypatch):
    """A bare GLM model id resolves to a `bedrock_mantle/...` litellm
    string with provider `bedrock_mantle`; Anthropic stays on `bedrock/`."""
    import v2.stage_models as sm

    fake_rows = [
        {"stage": "analysis", "model_id": "us.anthropic.claude-sonnet-4-6", "provider": "bedrock"},
        {"stage": "analysis", "model_id": "zai.glm-5", "provider": "bedrock"},
        {"stage": "analysis", "model_id": "bedrock_mantle/deepseek.v3.2", "provider": "bedrock"},
    ]

    class _FakeCur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a, **k): pass
        def fetchall(self): return fake_rows

    class _FakeDB:
        def get_cursor(self): return _FakeCur()

    monkeypatch.setitem(__import__("sys").modules, "db", _FakeDB())
    sm.invalidate_cache()
    chain = sm.get_stage_models("analysis")
    sm.invalidate_cache()

    assert chain[0] == ("bedrock/us.anthropic.claude-sonnet-4-6", "bedrock")
    assert chain[1] == ("bedrock_mantle/zai.glm-5", "bedrock_mantle")
    # Already-qualified id passes through verbatim.
    assert chain[2] == ("bedrock_mantle/deepseek.v3.2", "bedrock_mantle")


def test_provider_creds_present_mantle(monkeypatch):
    import claude_runner
    monkeypatch.delenv("BEDROCK_MANTLE_API_KEY", raising=False)
    assert claude_runner._provider_creds_present("bedrock_mantle") is False
    monkeypatch.setenv("BEDROCK_MANTLE_API_KEY", "bedrock-api-key-xxxxx")
    assert claude_runner._provider_creds_present("bedrock_mantle") is True


def test_provider_creds_present_bedrock(monkeypatch):
    import claude_runner
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLE")
    assert claude_runner._provider_creds_present("bedrock") is True


def test_unknown_provider_skipped():
    import claude_runner
    assert claude_runner._provider_creds_present("openai") is False
