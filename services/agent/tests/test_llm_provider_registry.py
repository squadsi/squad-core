"""test_llm_provider_registry.py — provider registry + adapter contract.

Pins the four invariants the registry is built around:

1. `endpoint_for_model` legacy substring rule still works unchanged
   for rows that don't carry a provider_id (backward compat).
2. The four adapter kinds expose the expected behavioural defaults
   (cache_strategy, tool_format, supports_json_mode, litellm_prefix).
3. `OpenAICompatibleAdapter` injects api_base + api_key into kwargs
   when the row has them — the seam direct DeepSeek depends on.
4. Bedrock adapters return empty kwargs (creds via env/boto, not via
   kwargs) so the existing bedrock call path stays byte-identical.

Tests run without a DB — the adapter classes are pure-Python and the
ProviderRow dataclass is constructed in-process.
"""
from __future__ import annotations

import os

import pytest

# ── 1. Legacy substring rule preserved ──────────────────────────────


def test_legacy_endpoint_for_model_anthropic_to_bedrock():
    from v2.stage_models import endpoint_for_model
    for mid in (
        "us.anthropic.claude-sonnet-4-6",
        "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "us.amazon.nova-lite-v1:0",
        "amazon.titan-embed-text-v2:0",
    ):
        assert endpoint_for_model(mid) == "bedrock", mid


def test_legacy_endpoint_for_model_openweight_to_mantle():
    from v2.stage_models import endpoint_for_model
    for mid in (
        "deepseek.v3.2",
        "zai.glm-5",
        "moonshot.kimi-k2-thinking",
        "qwen.qwen3-32b-v1:0",
        "google.gemma-3-27b-it",
    ):
        assert endpoint_for_model(mid) == "bedrock_mantle", mid


# ── 2. Adapter kinds expose the right defaults ──────────────────────


def test_adapter_kinds_registered():
    from v2.provider_adapter import get_adapter
    assert get_adapter("bedrock").kind == "bedrock"
    assert get_adapter("bedrock_mantle").kind == "bedrock_mantle"
    assert get_adapter("openai_compatible").kind == "openai_compatible"
    assert get_adapter("anthropic_direct").kind == "anthropic_direct"


def test_adapter_unknown_kind_is_a_clear_error():
    """squad-core: an unknown provider kind is a configuration error, never a
    silent fallback to OpenAI-compatible."""

    from v2.provider_adapter import get_adapter
    with pytest.raises(ValueError, match="unknown provider kind"):
        get_adapter("totally-made-up-kind")


def test_bedrock_adapter_uses_anthropic_cache_and_no_json_mode():
    from v2.provider_adapter import get_adapter
    a = get_adapter("bedrock")
    assert a.cache_strategy == "anthropic_ephemeral"
    assert a.tool_format == "anthropic_tools"
    assert a.supports_json_mode is False
    assert a.litellm_prefix == "bedrock"
    # JSON mode kwargs are empty for Anthropic — prompt-engineered there.
    assert a.json_mode_kwargs() == {}


def test_bedrock_mantle_adapter_openai_tools_and_no_cache():
    from v2.provider_adapter import get_adapter
    a = get_adapter("bedrock_mantle")
    assert a.cache_strategy == "none"
    assert a.tool_format == "openai_tools"
    assert a.supports_json_mode is True
    assert a.litellm_prefix == "bedrock_mantle"


def test_openai_compatible_adapter_implicit_caching():
    """DeepSeek-direct kind — cache_strategy is 'implicit_server_side'
    because the vendor handles caching transparently (no breakpoints to
    inject). JSON mode + tool calls work the OpenAI way."""
    from v2.provider_adapter import get_adapter
    a = get_adapter("openai_compatible")
    assert a.cache_strategy == "implicit_server_side"
    assert a.tool_format == "openai_tools"
    assert a.supports_json_mode is True
    assert a.litellm_prefix == "openai"
    # Sanity: json_mode_kwargs() opts the OpenAI/DeepSeek path on.
    kw = a.json_mode_kwargs()
    assert kw == {"response_format": {"type": "json_object"}}


def test_anthropic_direct_adapter_anthropic_semantics():
    from v2.provider_adapter import get_adapter
    a = get_adapter("anthropic_direct")
    assert a.cache_strategy == "anthropic_ephemeral"
    assert a.tool_format == "anthropic_tools"
    assert a.litellm_prefix == "anthropic"


# ── 3. OpenAI-compat injects api_base + api_key ─────────────────────


def test_openai_compatible_build_kwargs_injects_api_base_and_key(monkeypatch):
    """The seam direct DeepSeek depends on. With a ProviderRow carrying
    `api_base=https://api.deepseek.com/v1` + `api_key_env=DEEPSEEK_API_KEY`,
    the adapter must merge both into the litellm kwargs so the request
    reaches DeepSeek, not OpenAI."""
    from v2.provider_adapter import ProviderRow, get_adapter
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-fake-12345")
    row = ProviderRow(
        provider_id="deepseek_direct",
        kind="openai_compatible",
        api_base="https://api.deepseek.com/v1",
        api_key_env="DEEPSEEK_API_KEY",
    )
    a = get_adapter("openai_compatible")
    kw = a.build_kwargs(row, "deepseek-v4-flash", {})
    assert kw["api_base"] == "https://api.deepseek.com/v1"
    assert kw["api_key"] == "sk-test-fake-12345"


def test_openai_compatible_build_kwargs_injects_moonshot_creds(monkeypatch):
    """Pin Kimi/Moonshot direct: ProviderRow with
    `api_base=https://api.moonshot.ai/v1` + `api_key_env=MOONSHOT_API_KEY`
    must merge both into the litellm kwargs. International endpoint —
    NOT api.moonshot.cn (the China endpoint rejects this account)."""
    from v2.provider_adapter import ProviderRow, get_adapter
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-fake-moonshot-12345")
    row = ProviderRow(
        provider_id="moonshot_direct",
        kind="openai_compatible",
        api_base="https://api.moonshot.ai/v1",
        api_key_env="MOONSHOT_API_KEY",
    )
    a = get_adapter("openai_compatible")
    kw = a.build_kwargs(row, "kimi-k2.6", {})
    assert kw["api_base"] == "https://api.moonshot.ai/v1"
    assert kw["api_key"] == "sk-fake-moonshot-12345"


def test_openai_compatible_build_kwargs_injects_zhipu_creds(monkeypatch):
    """Pin GLM/Zhipu direct: ProviderRow with
    `api_base=https://open.bigmodel.cn/api/paas/v4` +
    `api_key_env=ZHIPU_API_KEY` must merge both into litellm kwargs.
    Same shape as DeepSeek + Moonshot."""
    from v2.provider_adapter import ProviderRow, get_adapter
    monkeypatch.setenv("ZHIPU_API_KEY", "fake-glm-key.suffix")
    row = ProviderRow(
        provider_id="zhipu_direct",
        kind="openai_compatible",
        api_base="https://open.bigmodel.cn/api/paas/v4",
        api_key_env="ZHIPU_API_KEY",
    )
    a = get_adapter("openai_compatible")
    kw = a.build_kwargs(row, "glm-4.6", {})
    assert kw["api_base"] == "https://open.bigmodel.cn/api/paas/v4"
    assert kw["api_key"] == "fake-glm-key.suffix"


def test_openai_compatible_build_kwargs_injects_xai_creds(monkeypatch):
    """Pin xAI Grok direct: ProviderRow with `api_base=https://api.x.ai/v1`
    + `api_key_env=XAI_API_KEY` must merge both into litellm kwargs so the
    request reaches xAI (api.x.ai), NOT OpenAI. Same openai_compatible
    shape as DeepSeek / Moonshot / Zhipu. Verified live 2026-07-09
    (completion + tool calls + prompt caching)."""
    from v2.provider_adapter import ProviderRow, get_adapter
    fake_key = "sk-fake-xai-test-12345"  # pragma: allowlist secret
    monkeypatch.setenv("XAI_API_KEY", fake_key)
    row = ProviderRow(
        provider_id="xai_direct",
        kind="openai_compatible",
        api_base="https://api.x.ai/v1",
        api_key_env="XAI_API_KEY",  # pragma: allowlist secret
    )
    a = get_adapter("openai_compatible")
    kw = a.build_kwargs(row, "grok-4.5", {})
    assert kw["api_base"] == "https://api.x.ai/v1"
    assert kw["api_key"] == fake_key


def test_glm_full_lineup_in_db_seed():
    """GLM lineup live-probed 2026-05-24 from /v1/models:
       glm-4.5, glm-4.5-air, glm-4.5-flash (FREE), glm-4.6, glm-4.7,
       glm-5, glm-5-turbo, glm-5.1. All must be in db.py seed so a
       fresh deploy registers them without needing migrations 054+055
       to run. Regression catches anyone trimming the seed list."""
    import re
    with open("db.py") as f:
        src = f.read()
    seed_block = re.search(
        r"_ZHIPU_DIRECT = \"zhipu_direct\".*?_seed_cur\.execute",
        src, re.DOTALL,
    )
    assert seed_block, "could not locate _ZHIPU_DIRECT seed block in db.py"
    body = seed_block.group(0)
    for mid in (
        "glm-4.5", "glm-4.5-air", "glm-4.5-flash",
        "glm-4.6", "glm-4.7",
        "glm-5", "glm-5-turbo", "glm-5.1",
    ):
        # Match `, "glm-4.5-flash",` exactly so a substring like
        # "glm-4.5" doesn't false-match against "glm-4.5-flash".
        needle = f'"{mid}"'
        assert needle in body, (
            f"GLM model {mid} missing from db.py seed — must register so "
            f"fresh deploys pick it up without alembic upgrade"
        )


def test_xai_direct_provider_seeded_in_db():
    """xai_direct must be seeded in db.py so a FRESH deploy registers the
    provider (kind=openai_compatible, api_base=https://api.x.ai/v1,
    api_key_env=XAI_API_KEY) without needing migration 072 to run. Mirrors
    the deepseek_direct / moonshot_direct / zhipu_direct seed rows.

    NEVER hard-code the key VALUE — only the env var NAME belongs in code."""
    import re
    with open("db.py") as f:
        src = f.read()
    # The provider seed tuple.
    assert '"xai_direct"' in src, "xai_direct provider not seeded in db.py"
    assert "https://api.x.ai/v1" in src, "xai_direct api_base missing"
    assert "XAI_API_KEY" in src, "xai_direct api_key_env (XAI_API_KEY) missing"
    # It must be openai_compatible like the other direct providers.
    prov = re.search(
        r'"xai_direct",\s*"openai_compatible"', src, re.DOTALL
    )
    assert prov, "xai_direct must be seeded as kind=openai_compatible"


def test_xai_direct_grok_pricing_seeded_in_db():
    """grok-4.5 and grok-4.3 must be in the model_pricing seed under
    provider_id=xai_direct so a fresh deploy prices them right (grok-4.5
    $2/$6, grok-4.3 $1.25/$2.50) instead of the Sonnet $3/$15 default."""
    import re
    with open("db.py") as f:
        src = f.read()
    seed_block = re.search(
        r'_XAI_DIRECT = "xai_direct".*?_seed_cur\.execute',
        src, re.DOTALL,
    )
    assert seed_block, "could not locate _XAI_DIRECT pricing seed block in db.py"
    body = seed_block.group(0)
    # grok-4.5 direct — $2/$6/$0.20
    m45 = re.search(
        r'_XAI_DIRECT,\s*"grok-4\.5".*?openai_compatible.*?'
        r'([\d.]+),\s*([\d.]+),\s*([\d.]+)',
        body,
    )
    assert m45, "grok-4.5 pricing row not found under _XAI_DIRECT"
    assert (float(m45.group(1)), float(m45.group(2))) == (2.00, 6.00), (
        f"grok-4.5 must be $2/$6 — got {m45.group(1)}/{m45.group(2)}"
    )
    assert '"grok-4.3"' in body, "grok-4.3 direct pricing row missing"


def test_no_xai_api_key_value_in_code():
    """Guard: only the env var NAME (XAI_API_KEY) is allowed in the tree,
    never a real key value. xAI keys are prefixed `xai-`; catch any that
    leaked into db.py / pricing / stage_models."""
    import re
    for rel in ("db.py", "cost/pricing.py", "v2/stage_models.py",
                "alembic/versions/072_xai_direct.py"):
        with open(rel) as f:
            src = f.read()
        # A real xAI key looks like `xai-` + a long token. The only
        # legit `xai` occurrences are the provider_id, api_base host, and
        # the model ids — none of which look like `xai-<token>`.
        leaked = re.findall(r'xai-[A-Za-z0-9]{16,}', src)
        assert not leaked, f"possible xAI key leaked in {rel}: {leaked}"


def test_glm_45_flash_priced_at_zero():
    """glm-4.5-flash is Zhipu's FREE tier. Pricing MUST be 0/0/0 across
    input/output/cache so the cost meter rolls it up as $0 — surprise
    charges on a 'free' model would be a billing trust break.
    Verified live 2026-05-24 via real API call (200 OK, billing 0)."""
    import re
    with open("db.py") as f:
        src = f.read()
    # Locate the glm-4.5-flash row and parse its 3 price fields.
    m = re.search(
        r'"glm-4\.5-flash".*?openai_compatible.*?'
        r'([\d.]+),\s*([\d.]+),\s*([\d.]+)',
        src,
    )
    assert m, "glm-4.5-flash pricing row not found in db.py seed"
    inp, out_, cache = float(m.group(1)), float(m.group(2)), float(m.group(3))
    assert (inp, out_, cache) == (0.0, 0.0, 0.0), (
        f"glm-4.5-flash MUST be $0 across the board — got "
        f"input={inp} output={out_} cache={cache}"
    )


def test_kimi_k2_temperature_clamped_to_one():
    """HARD RULE: Kimi K2 series (Bedrock-Mantle AND direct) rejects
    any temperature != 1 with HTTP 400. `_safe_temperature` substring
    rule must catch both forms — the openai/-prefixed direct id stays
    in the same shape that the existing rule already matches.

    Live test 2026-05-24: api.moonshot.ai returned 400 for kimi-k2.5
    and kimi-k2.6 at temperature=0; succeeded at temperature=1."""
    from claude_runner import _safe_temperature
    for m in (
        "kimi-k2.5", "kimi-k2.6",
        "openai/kimi-k2.5", "openai/kimi-k2.6",
        "bedrock_mantle/moonshotai.kimi-k2.5",
    ):
        assert _safe_temperature(m, 0.0) == 1.0, m
        assert _safe_temperature(m, 0.5) == 1.0, m


def test_openai_compatible_build_kwargs_skips_missing_key(monkeypatch):
    """Missing env var → no api_key in kwargs. Resolver chain skips
    rows with absent creds (the cred-presence check), but if a call
    still reaches build_kwargs, we must not inject an empty key."""
    from v2.provider_adapter import ProviderRow, get_adapter
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    row = ProviderRow(
        provider_id="deepseek_direct",
        kind="openai_compatible",
        api_base="https://api.deepseek.com/v1",
        api_key_env="DEEPSEEK_API_KEY",
    )
    a = get_adapter("openai_compatible")
    kw = a.build_kwargs(row, "deepseek-v4-flash", {})
    assert kw.get("api_base") == "https://api.deepseek.com/v1"
    assert "api_key" not in kw


# ── 4. Bedrock kinds return empty kwargs ────────────────────────────


def test_bedrock_build_kwargs_returns_empty():
    """Bedrock auth goes through boto3 / litellm reads env vars
    directly. build_kwargs must NOT shovel api_base/api_key into the
    litellm call — that would override boto3's credential chain."""
    from v2.provider_adapter import ProviderRow, get_adapter
    for kind in ("bedrock", "bedrock_mantle"):
        row = ProviderRow(
            provider_id=f"x_{kind}",
            kind=kind,
            api_base=None,
            api_key_env="AWS_ACCESS_KEY_ID" if kind == "bedrock" else "BEDROCK_MANTLE_API_KEY",
        )
        kw = get_adapter(kind).build_kwargs(row, "anything", {})
        assert kw == {}, f"{kind} adapter must not inject kwargs"


# ── 5. DeepSeek output cap is the docs-stated 384K ───────────────────


def test_openai_compatible_max_output_deepseek_is_384k():
    """DeepSeek docs explicitly raise the max output to 384K. Other
    OpenAI-compatible vendors fall back to the conservative 8192
    default; only models matching deepseek get the bigger ceiling."""
    from v2.provider_adapter import get_adapter
    a = get_adapter("openai_compatible")
    assert a.max_output_tokens("deepseek-v4-flash") == 384_000
    assert a.max_output_tokens("deepseek-v4-pro") == 384_000
    # Unknown OpenAI-compatible model → safe default
    assert a.max_output_tokens("some-other-vendor-model") == 8192


# ── 6. extract_text handles reasoning_content fallback ──────────────


def test_extract_text_from_content():
    """Happy path — content is non-empty."""
    from v2.provider_adapter import get_adapter

    class _Msg:
        content = "hello world"
    class _Choice:
        message = _Msg()
    class _Resp:
        choices = [_Choice()]
        def to_dict(self):
            return {"choices": [{"message": {"content": "hello world"}}]}

    assert get_adapter("openai_compatible").extract_text(_Resp()) == "hello world"


def test_extract_text_falls_back_to_reasoning_content():
    """GLM + DeepSeek-reasoner put the answer in reasoning_content
    when content is empty. Adapter must surface it transparently."""
    from v2.provider_adapter import get_adapter

    class _Msg:
        content = ""  # GLM reasoning model — empty content
    class _Choice:
        message = _Msg()
    class _Resp:
        choices = [_Choice()]
        def to_dict(self):
            return {
                "choices": [
                    {"message": {"content": "", "reasoning_content": "the answer"}}
                ]
            }

    assert get_adapter("openai_compatible").extract_text(_Resp()) == "the answer"


# ── 7. Transient-error classifier catches direct-provider rate limits ─


def test_deepseek_governor_classified_as_transient():
    """DeepSeek's rate-limiter wraps 429 as AuthenticationError with
    body 'Authentication Fails (governor)'. Without this classification
    the chain walk would skip past, treating it as a permanent auth
    failure — but it's a rate limit and the next chain rung should be
    tried."""
    from claude_runner import _is_transient_llm_error

    # Simulate the exact litellm exception shape
    class _Fake(Exception):
        pass
    _Fake.__name__ = "AuthenticationError"
    exc = _Fake(
        "litellm.AuthenticationError: AuthenticationError: "
        "OpenAIException - Authentication Fails (governor)"
    )
    assert _is_transient_llm_error(exc), (
        "DeepSeek governor / 'Authentication Fails (governor)' must be "
        "transient — it's a rate limit, not a credential failure."
    )


def test_direct_provider_429_classified_as_transient():
    """OpenAI / Together / Groq / DeepSeek soft rate-limits surface as
    429. Treat as transient so the chain walks."""
    from claude_runner import _is_transient_llm_error

    class _Fake(Exception):
        pass
    for body in (
        "HTTPError: 429 rate limit exceeded",
        "openai.RateLimitError: rate_limit_exceeded",
    ):
        assert _is_transient_llm_error(_Fake(body)), body


def test_genuine_auth_failure_stays_permanent():
    """Sanity — a real auth failure (rotated/deleted key) must NOT
    chain-walk, otherwise we'd silently fall back to the next rung
    instead of failing loudly."""
    from claude_runner import _is_transient_llm_error

    class _Fake(Exception):
        pass
    _Fake.__name__ = "AuthenticationError"
    # No (governor) marker — this is a real auth failure
    exc = _Fake("Invalid API key provided")
    assert not _is_transient_llm_error(exc), (
        "A real auth failure (no 'governor' marker) must stay permanent."
    )


# ── 8. Resolver kind→prefix consistency ─────────────────────────────


def test_resolver_litellm_prefix_map_covers_all_kinds():
    """Sanity — the resolver's internal kind→prefix map must agree with
    the adapter classes. A mismatch would route a stage to the wrong
    litellm endpoint."""
    from v2.provider_adapter import _ADAPTERS
    from v2.stage_models import _LITELLM_PREFIX_BY_KIND
    for kind, adapter in _ADAPTERS.items():
        assert _LITELLM_PREFIX_BY_KIND.get(kind) == adapter.litellm_prefix, (
            f"kind {kind!r}: resolver says {_LITELLM_PREFIX_BY_KIND.get(kind)!r}, "
            f"adapter says {adapter.litellm_prefix!r}"
        )
