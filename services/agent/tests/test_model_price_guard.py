"""Pricing guard: every model seen in prod costs / the LLM routing config has a
price entry — no silent $3/$15 unknown-model fallback (Haiku 5.5 sat on it for
two weeks at ~30x its price). A model whose price is not decided yet must be
listed in cost.pricing.PENDING_OWNER_PRICE with a reason (it then shows in
Ops Attention as "pending", never silently).

The prod list is a snapshot (2026-10-27, model ids only): distinct costs.model
(all time) + stage_model_config.model_id. New models are caught at runtime by
the Ops Attention "unpriced_model" item (api/ops_v2/model_prices.py); add them
here when you price them.
"""
from __future__ import annotations

import pathlib
import re

import pytest

import cost.pricing as pricing

PROD_COSTS_MODELS = (
    "amazon.titan-embed-text-v2:0", "us.amazon.nova-lite-v1:0",
    "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0", "openai/deepseek-v4-pro",
    "bedrock/us.anthropic.claude-sonnet-5", "bedrock/global.anthropic.claude-haiku-5-5",
    "bedrock/global.anthropic.claude-sonnet-5-5", "openai/kimi-k2.7-code",
    "openai/kimi-k2.7-code-highspeed", "openai/kimi-k3", "openai/grok-4.5",
    "bedrock/us.anthropic.claude-sonnet-4-6", "openai/deepseek-v4-flash", "openai/glm-5.2",
    "us.anthropic.claude-haiku-4-5-20251001-v1:0", "bedrock_mantle/qwen.qwen3-coder-next",
    "glm-5.2", "openai/glm-5", "kimi-k3", "deepseek-v4-pro", "kimi-k2.7-code-highspeed",
    "openai/kimi-k2.6", "us.anthropic.claude-sonnet-5", "us.anthropic.claude-sonnet-4-6",
    "global.anthropic.claude-haiku-5-5", "glm-5", "grok-4.5", "deepseek-v4-flash",
    "bedrock/amazon.nova-pro-v1:0", "kimi-k2.7-code", "kimi-k2.6",
    "global.anthropic.claude-sonnet-5-5", "openai/glm-4.5-flash", " deepseek-v4-pro",
    "xai.grok-4.3", "amazon.nova-pro-v1:0", "deepseek.v3.2", "qwen.qwen3-vl-235b-a22b",
    "qwen.qwen3-coder-next", "glm-5.1", "bedrock_mantle/deepseek.v3.2", "grok-4.3",
)
PROD_ROUTING_MODELS = (
    "amazon.nova-pro-v1:0", "amazon.titan-embed-text-v1", "amazon.titan-embed-text-v2:0",
    "deepseek-v4-flash", "deepseek-v4-pro", "glm-4.5-flash", "glm-4.7", "glm-5", "glm-5.2",
    "global.anthropic.claude-haiku-5-5", "global.anthropic.claude-sonnet-5-5",
    "google.gemma-3-27b-it", "grok-4.5", "kimi-k2.7-code", "kimi-k2.7-code-highspeed", "kimi-k3",
    "qwen.qwen3-coder-30b-a3b-v1:0", "qwen.qwen3-coder-next", "us.amazon.nova-lite-v1:0",
    "us.anthropic.claude-sonnet-4-5-20250929-v1:0", "us.anthropic.claude-sonnet-4-6",
    "us.anthropic.claude-sonnet-5",
)

_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _seeded_routing_models() -> set[str]:
    """model ids seeded into stage_model_config by migrations (code config)."""
    out: set[str] = set()
    for p in sorted((_ROOT / "alembic" / "versions").glob("*.py")):
        src = p.read_text(encoding="utf-8")
        if "stage_model_config" not in src:
            continue
        consts = dict(re.findall(r'^(_[A-Z0-9_]+)\s*=\s*"([^"]+)"', src, re.M))
        for name in re.findall(r"'\{(_[A-Z0-9_]+)\}'", src):
            if name in consts and ("." in consts[name] or "-" in consts[name]):
                out.add(consts[name])
    return out


@pytest.fixture(autouse=True)
def _no_db(monkeypatch):
    monkeypatch.setattr(pricing, "_pricing_rows", dict)


def _unpriced(models) -> list[str]:
    return sorted({m for m in models
                   if not pricing.has_explicit_price(m) and not pricing.pending_price_reason(m)})


def test_every_prod_cost_model_has_a_price():
    assert _unpriced(PROD_COSTS_MODELS) == []


def test_every_routing_config_model_has_a_price():
    assert _unpriced(PROD_ROUTING_MODELS) == []


def test_every_migration_seeded_routing_model_has_a_price():
    seeded = _seeded_routing_models()
    assert seeded, "parser found no seeded models — update the guard"
    assert _unpriced(seeded) == []


def test_pending_models_are_not_silently_priced():
    # A pending model must really be unpriced (else drop it from the list), and say why.
    for key, why in pricing.PENDING_OWNER_PRICE.items():
        assert why.strip()
        assert not pricing.has_explicit_price(key), f"{key} is priced — remove it from PENDING_OWNER_PRICE"


def test_guard_catches_an_unknown_model():
    assert _unpriced(["bedrock/acme.brand-new-model-v9"]) == ["bedrock/acme.brand-new-model-v9"]


def test_ops_attention_flags_unpriced_models():
    from api.ops_v2 import attention, model_prices
    rows = [{"model": "bedrock/acme.brand-new-model-v9", "calls": 12, "micros": 4_500_000},
            {"model": "openai/kimi-k3", "calls": 3, "micros": 10_000},
            {"model": "bedrock/global.anthropic.claude-haiku-5-5", "calls": 900, "micros": 2_000_000}]
    shaped = model_prices.shape(rows)
    assert [r["model"] for r in shaped] == ["bedrock/acme.brand-new-model-v9", "openai/kimi-k3"]
    assert shaped[0]["pending"] is None and shaped[1]["pending"]
    items = attention.build_items({"unpriced_models": shaped})
    assert [i["kind"] for i in items] == ["unpriced_model", "unpriced_model"]
    assert items[0]["key"] == "unpriced_model:bedrock/acme.brand-new-model-v9"
    assert "$4.5" in items[0]["detail"] and "pending" in items[1]["detail"]
    assert "unpriced_models" in attention.SOURCES
