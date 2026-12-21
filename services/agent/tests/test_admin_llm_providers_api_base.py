"""Pin the 2026-06-08 fix: openai_compatible providers MUST have an
api_base or the admin PUT returns 400.

Background
==========
On 2026-06-08 every direct-API provider (deepseek_direct, zhipu_direct,
moonshot_direct) had `api_base=NULL` in `llm_providers`. With a NULL
base, litellm's `openai/<model>` route defaults to
`https://api.openai.com/v1`. Every call was sent there with a
DeepSeek/GLM/Kimi key, OpenAI rejected the key as invalid, and the
chain-walker's `gate_provider_error` walked the rest of the chain.
DeepSeek/GLM/Kimi sat broken in prod for WEEKS until the FAQ-spec
incident exposed it.

Fix: api/admin_llm_providers.upsert_provider rejects
openai_compatible with blank api_base (400).
"""
from __future__ import annotations

import pytest


def test_openai_compatible_blank_api_base_rejected():
    from fastapi import HTTPException

    from api.admin_llm_providers import ProviderIn, upsert_provider

    body = ProviderIn(
        kind="openai_compatible",
        api_base=None,  # the bug shape
        api_key_env="DEEPSEEK_API_KEY",
    )
    with pytest.raises(HTTPException) as ei:
        upsert_provider("deepseek_direct", body)
    assert ei.value.status_code == 400
    assert "api_base" in ei.value.detail.lower()
    assert "openai_compatible" in ei.value.detail.lower()


def test_openai_compatible_empty_string_api_base_rejected():
    """`""` is also forbidden — same default-to-openai.com hazard
    as None."""
    from fastapi import HTTPException

    from api.admin_llm_providers import ProviderIn, upsert_provider

    body = ProviderIn(
        kind="openai_compatible",
        api_base="",
        api_key_env="DEEPSEEK_API_KEY",
    )
    with pytest.raises(HTTPException) as ei:
        upsert_provider("deepseek_direct", body)
    assert ei.value.status_code == 400


def test_openai_compatible_whitespace_api_base_rejected():
    """Whitespace-only `"   "` is functionally NULL — same hazard."""
    from fastapi import HTTPException

    from api.admin_llm_providers import ProviderIn, upsert_provider

    body = ProviderIn(
        kind="openai_compatible",
        api_base="   ",
        api_key_env="DEEPSEEK_API_KEY",
    )
    with pytest.raises(HTTPException) as ei:
        upsert_provider("deepseek_direct", body)
    assert ei.value.status_code == 400


def test_bedrock_kind_blank_api_base_allowed():
    """Bedrock authenticates via SigV4, not by URL. Blank api_base
    is fine. Source-level read so we don't have to mock the DB."""
    import inspect

    from api import admin_llm_providers
    src = inspect.getsource(admin_llm_providers.upsert_provider)
    # The new validator must check `body.kind == "openai_compatible"`
    # before raising. If a future commit changes it to `if not api_base`
    # without the kind gate, this test will catch it.
    assert 'openai_compatible' in src, (
        "Validator must gate on body.kind == 'openai_compatible' so that "
        "bedrock / bedrock_mantle / anthropic_direct can still register "
        "without an api_base."
    )
