"""Haiku 5.5 official price (owner, 2026-10-27) + generic prompt-size tiers.

    prompt          input   output  cache read  cache write   (USD per 1M)
    <= 100K tokens  $0.10   $0.50   $0.01       $0.125
    >  100K tokens  $0.50   $2.50   $0.05       $0.625

Tier = the request's total prompt (plain input + cache read + cache write)
STRICTLY above 100,000. Synthetic token counts only.
"""
from __future__ import annotations

import importlib.util
import pathlib
import random

import pytest

import cost.meter as meter
import cost.pricing as pricing

_H = "bedrock/global.anthropic.claude-haiku-5-5"
_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _mig():
    p = _ROOT / "alembic" / "versions" / "103_haiku55_official_price.py"
    spec = importlib.util.spec_from_file_location("mig103", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)  # type: ignore[union-attr]
    return m


@pytest.fixture(autouse=True)
def _no_db(monkeypatch):
    # No DB in unit tests: the static table must carry Haiku 5.5 on its own.
    monkeypatch.setattr(pricing, "_pricing_rows", dict)


@pytest.mark.parametrize("model", [_H, "global.anthropic.claude-haiku-5-5",
                                   "anthropic.claude-haiku-5-5", "bedrock/anthropic.claude-haiku-5-5"])
def test_every_alias_is_priced(model):
    assert pricing.has_explicit_price(model)
    assert pricing.price_for_model(model) == (10, 50)
    assert pricing.rates_for(model, 1_000) == (10.0, 50.0, 1.0, 12.5)


def test_base_tier_all_four_components():
    # plain input 50K → $0.005; output 10K → $0.005; read 20K → $0.0002; write 30K → $0.00375
    d = pricing.cost_dollars(_H, 100_000, 10_000, 20_000, 30_000)
    assert d == pytest.approx(50_000 * 0.10e-6 + 10_000 * 0.50e-6 + 20_000 * 0.01e-6 + 30_000 * 0.125e-6)


def test_boundary_is_strictly_greater_than_100k():
    at = pricing.cost_dollars(_H, 100_000, 1_000)
    above = pricing.cost_dollars(_H, 100_001, 1_000)
    assert at == pytest.approx(100_000 * 0.10e-6 + 1_000 * 0.50e-6)
    assert above == pytest.approx(100_001 * 0.50e-6 + 1_000 * 2.50e-6)


def test_tier_counts_cache_tokens_in_the_prompt():
    # 30K plain + 60K read + 20K write = 110K prompt → whole request at the tier.
    d = pricing.cost_dollars(_H, 110_000, 2_000, 60_000, 20_000)
    assert d == pytest.approx(30_000 * 0.50e-6 + 60_000 * 0.05e-6 + 20_000 * 0.625e-6 + 2_000 * 2.50e-6)
    # A row that stored only the plain slice (input < read + write) still tiers on the cache.
    assert pricing.prompt_tokens_total(5_000, 80_000, 30_000) == 110_000


def test_meter_and_micros_use_the_same_rates():
    args = dict(model=_H, input_tokens=120_000, output_tokens=3_000,
                cache_read_tokens=100_000, cache_write_tokens=10_000)
    dollars = pricing.cost_dollars(_H, 120_000, 3_000, 100_000, 10_000)
    assert meter._cents_from_tokens(**args) == round(dollars * 100)
    assert meter.micros_from_tokens(**args) == round(dollars * 10_000)
    assert meter._micros_for_charge("tokens", _H, 0, 120_000, 3_000, 100_000, 10_000, False) \
        == round(dollars * 1_000_000)


def test_no_longer_the_3_15_fallback():
    # 10K in / 1K out was $0.045 at the fallback; now $0.0015.
    assert pricing.cost_dollars(_H, 10_000, 1_000) == pytest.approx(0.0015)


def test_db_ledger_path_tiers_too(monkeypatch):
    import db
    row = {"input_per_1m_usd": 0.10, "output_per_1m_usd": 0.50,
           "cache_read_per_1m_usd": 0.01, "cache_write_per_1m_usd": 0.125}
    monkeypatch.setattr(db, "_load_pricing", lambda: {"global.anthropic.claude-haiku-5-5": row})
    # compute_cost_usd takes the NON-cached slice: prompt = 50K + 40K + 20K = 110K → tier.
    got = db.compute_cost_usd(_H, 50_000, 1_000, cache_read_tokens=40_000, cache_creation_tokens=20_000)
    assert got == pytest.approx(50_000 * 0.50e-6 + 1_000 * 2.50e-6 + 40_000 * 0.05e-6 + 20_000 * 0.625e-6)
    small = db.compute_cost_usd(_H, 5_000, 1_000, cache_read_tokens=4_000, cache_creation_tokens=2_000)
    assert small == pytest.approx(5_000 * 0.10e-6 + 1_000 * 0.50e-6 + 4_000 * 0.01e-6 + 2_000 * 0.125e-6)


def test_generic_db_tier_for_models_without_a_static_tier(monkeypatch):
    rows = {"x-model": {"input_per_1m_usd": 1, "output_per_1m_usd": 2, "tier_threshold_tokens": 1000,
                        "tier_input_per_1m_usd": 3, "tier_output_per_1m_usd": 4,
                        "tier_cache_read_per_1m_usd": 0.3, "tier_cache_write_per_1m_usd": 3.75}}
    monkeypatch.setattr(pricing, "_pricing_rows", lambda: rows)
    assert pricing.rates_for("openai/x-model", 1001) == (300.0, 400.0, 30.0, 375.0)
    assert pricing.rates_for("openai/x-model", 1000)[:2] == (300, 1500)  # base = static/fallback path


def test_sonnet55_and_opus55_have_no_tier():
    # Official Sonnet/Opus 5.5 prices (alembic 104, tests/test_sonnet_opus55_pricing.py) are flat.
    assert pricing.tier_for("bedrock/global.anthropic.claude-sonnet-5-5") is None
    assert pricing.tier_for("bedrock/global.anthropic.claude-opus-5-5") is None


def test_migration_constants_match_the_code_table():
    m = _mig()
    assert tuple(x * 100 for x in m.BASE_USD) == pytest.approx(pricing._FULL_RATES["anthropic.claude-haiku-5-5"])
    th, tier = pricing._PRICE_TIERS["anthropic.claude-haiku-5-5"]
    assert m.TIER_THRESHOLD == th
    assert tuple(x * 100 for x in m.TIER_USD) == pytest.approx(tier)


def test_migration_backfill_math_equals_the_meter_exactly():
    m = _mig()
    rnd = random.Random(103)
    cases = [(0, 0, 0, 0), (100_000, 10, 0, 0), (100_001, 10, 0, 0), (5_000, 7, 80_000, 30_000),
             (None, None, None, None)]
    cases += [(rnd.randint(0, 250_000), rnd.randint(0, 20_000), rnd.randint(0, 150_000),
               rnd.randint(0, 50_000)) for _ in range(500)]
    for i, o, cr, cw in cases:
        micros, cents = m.amounts(i, o, cr, cw)
        a = dict(model=_H, input_tokens=i or 0, output_tokens=o or 0,
                 cache_read_tokens=cr or 0, cache_write_tokens=cw or 0)
        assert cents == meter._cents_from_tokens(**a)
        assert micros == meter._micros_for_charge("tokens", _H, cents, i or 0, o or 0, cr or 0, cw or 0, False)



def test_catchup_job_plans_only_changed_rows():
    import importlib.util as iu
    p = _ROOT / "scripts" / "backfill_haiku55_prices.py"
    spec = iu.spec_from_file_location("bf55", p)
    job = iu.module_from_spec(spec)
    spec.loader.exec_module(job)  # type: ignore[union-attr]
    m = _mig()
    good = m.amounts(10_000, 1_000, 0, 0)
    rows = [(1, 10_000, 1_000, 0, 0, 45_000, 4),            # old $3/$15 value → re-priced
            (2, 10_000, 1_000, 0, 0, good[0], good[1]),      # already right → skipped
            (3, None, None, None, None, 0, 0)]               # no tokens → stays 0
    assert job.plan(rows, m.amounts) == [(1, good[0], good[1])]
    assert good == (1_500, 0)

