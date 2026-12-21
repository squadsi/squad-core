"""test_cache_read_pricing.py — cache-READ pricing uses the model's REAL
rate from `model_pricing`, not a hardcoded 10% of input.

2026-06-29: cost math priced cache reads at `in_price × 0.10` everywhere.
That 10% is correct for the Anthropic family (its DB cache rate is 0/absent
→ fallback holds) but WRONG for Moonshot/DeepSeek/GLM. Kimi K2.7-code's real
cache-read rate is $0.19/M = 19¢/M — NOT the 9.5¢ that 10%×$0.95 implies.
Cache is ~90% of agentic-stage input, so this was a ~1.35× total undercount.

These tests patch `cost.pricing._pricing_rows` (the single DB-access point)
so they need no live DB and never touch the real `db._load_pricing`.
"""
from __future__ import annotations

import cost.pricing as pricing
from cost.pricing import cache_read_cents_per_1m, cost_dollars

_KIMI = "openai/kimi-k2.7-code-highspeed"

_FAKE_PRICES = {
    "kimi-k2.7-code-highspeed": {
        "input_per_1m_usd": 0.95, "output_per_1m_usd": 4.00,
        "cache_read_per_1m_usd": 0.19,
    },
    # Anthropic-family row WITHOUT a cache rate → fallback to 10%×input.
    "anthropic.claude-sonnet-4-6": {
        "input_per_1m_usd": 3.00, "output_per_1m_usd": 15.00,
        "cache_read_per_1m_usd": 0,
    },
}


def test_kimi_cache_rate_from_db(monkeypatch):
    monkeypatch.setattr(pricing, "_pricing_rows", lambda: _FAKE_PRICES)
    # 0.19 USD/M → 19 ¢/M (was effectively 9.5 ¢/M under the 10% rule).
    assert abs(cache_read_cents_per_1m(_KIMI) - 19.0) < 1e-6


def test_unknown_and_zero_rate_fall_back(monkeypatch):
    monkeypatch.setattr(pricing, "_pricing_rows", lambda: _FAKE_PRICES)
    assert cache_read_cents_per_1m("totally-unknown") is None
    # DB cache rate of 0 (Anthropic) → None so the caller keeps 10%.
    assert cache_read_cents_per_1m("anthropic.claude-sonnet-4-6") is None


def test_kimi_cost_uses_real_cache_rate(monkeypatch):
    monkeypatch.setattr(pricing, "_pricing_rows", lambda: _FAKE_PRICES)
    # spec_29742a1's real token counts: 2.235M in / 49.5K out / 2.054M cached.
    d = cost_dollars(_KIMI, 2_235_582, 49_547, 2_054_144, 0)
    assert 0.75 <= d <= 0.77            # ~$0.76 (was $0.566 under 10%)


def test_anthropic_unchanged(monkeypatch):
    monkeypatch.setattr(pricing, "_pricing_rows", lambda: _FAKE_PRICES)
    # 300¢ in, cache@10% = 30¢: 100k*300 + 900k*30 + 100k*1500 (/1e6) = 207¢.
    d = cost_dollars("anthropic.claude-sonnet-4-6", 1_000_000, 100_000, 900_000, 0)
    assert abs(d - 2.07) < 0.01


def test_db_down_is_safe(monkeypatch):
    # _pricing_rows already swallows DB errors → {}. Simulate that.
    monkeypatch.setattr(pricing, "_pricing_rows", dict)
    assert cache_read_cents_per_1m(_KIMI) is None
    # harvest W3.3: the fallback is now family-aware — Kimi is non-Anthropic,
    # so cache reads fall back to 20%×input (0.20 × 95¢ = 19¢, which happens
    # to equal Kimi's real DB rate) → ~$0.76 even with the DB down, instead
    # of the old ~1.35x undercount at 10% (~$0.566).
    d = cost_dollars(_KIMI, 2_235_582, 49_547, 2_054_144, 0)
    assert 0.75 <= d <= 0.77


def test_fallback_is_family_aware(monkeypatch):
    """harvest W3.3: no DB rate → 10% for Anthropic (its true rate),
    20% for everyone else (the Moonshot/DeepSeek/GLM majority)."""
    monkeypatch.setattr(pricing, "_pricing_rows", dict)  # no DB rates at all
    assert pricing.cache_read_fallback_fraction("anthropic.claude-sonnet-4-6") == 0.10
    assert pricing.cache_read_fallback_fraction("us.anthropic.claude-opus-4-8") == 0.10
    assert pricing.cache_read_fallback_fraction(_KIMI) == 0.20
    assert pricing.cache_read_fallback_fraction("openai/deepseek-v4-pro") == 0.20
    # Anthropic cache reads stay at their true 10% — NOT regressed to 20%.
    d = cost_dollars("anthropic.claude-sonnet-4-6", 1_000_000, 100_000, 900_000, 0)
    assert abs(d - 2.07) < 0.01
