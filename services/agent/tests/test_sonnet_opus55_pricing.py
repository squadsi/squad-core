"""Sonnet 5.5 / Opus 5.5 official prices (owner, 2026-10-27), per 1M tokens:

    model        input   output  cache read  cache write
    Sonnet 5.5   $2      $10     $0.10       $2.50
    Opus 5.5     $4      $20     $0.20       $5

No prompt-size tier for either. Synthetic token counts only.
"""
from __future__ import annotations

import importlib.util
import pathlib
import random

import pytest

import cost.meter as meter
import cost.pricing as pricing

_S = "bedrock/global.anthropic.claude-sonnet-5-5"
_O = "bedrock/global.anthropic.claude-opus-5-5"
_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, _ROOT / rel)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)  # type: ignore[union-attr]
    return m


def _mig():
    return _load("alembic/versions/104_sonnet55_opus55_official_price.py", "mig104")


@pytest.fixture(autouse=True)
def _no_db(monkeypatch):
    # No DB in unit tests: the static table must carry both models on its own.
    monkeypatch.setattr(pricing, "_pricing_rows", dict)


@pytest.mark.parametrize("model", [_S, "global.anthropic.claude-sonnet-5-5", "anthropic.claude-sonnet-5-5",
                                   "bedrock/anthropic.claude-sonnet-5-5", "us.anthropic.claude-sonnet-5-5",
                                   "bedrock/us.anthropic.claude-sonnet-5-5"])
def test_sonnet55_every_alias(model):
    assert pricing.has_explicit_price(model)
    assert pricing.price_for_model(model) == (200, 1000)
    assert pricing.rates_for(model, 1_000) == (200.0, 1000.0, 10.0, 250.0)
    assert pricing.rates_for(model, 500_000) == (200.0, 1000.0, 10.0, 250.0)  # no tier
    assert pricing.tier_for(model) is None


@pytest.mark.parametrize("model", [_O, "global.anthropic.claude-opus-5-5", "anthropic.claude-opus-5-5",
                                   "us.anthropic.claude-opus-5-5", "bedrock/us.anthropic.claude-opus-5-5"])
def test_opus55_every_alias(model):
    assert pricing.has_explicit_price(model)
    assert pricing.price_for_model(model) == (400, 2000)
    assert pricing.rates_for(model, 1_000) == (400.0, 2000.0, 20.0, 500.0)
    assert pricing.pending_price_reason(model) is None
    assert pricing.tier_for(model) is None


def test_sonnet5_untouched_by_the_55_entry():
    # "anthropic.claude-sonnet-5" is a substring of "-5-5": the 5.5 key must win
    # for 5.5 and must NOT capture plain Sonnet 5.
    assert pricing.price_for_model("bedrock/us.anthropic.claude-sonnet-5") == (220, 1100)
    assert pricing.price_for_model(_S) == (200, 1000)


def test_all_four_components():
    d = pricing.cost_dollars(_S, 100_000, 10_000, 20_000, 30_000)
    assert d == pytest.approx(50_000 * 2e-6 + 10_000 * 10e-6 + 20_000 * 0.10e-6 + 30_000 * 2.50e-6)
    d = pricing.cost_dollars(_O, 100_000, 10_000, 20_000, 30_000)
    assert d == pytest.approx(50_000 * 4e-6 + 10_000 * 20e-6 + 20_000 * 0.20e-6 + 30_000 * 5e-6)


def test_static_rates_win_over_a_stale_db_row(monkeypatch):
    # The pre-104 DB row had cache read $0.20 for Sonnet 5.5 — the official $0.10 must win.
    rows = {"global.anthropic.claude-sonnet-5-5": {"input_per_1m_usd": 2.2, "output_per_1m_usd": 11,
                                                   "cache_read_per_1m_usd": 0.20, "cache_write_per_1m_usd": 2.5}}
    monkeypatch.setattr(pricing, "_pricing_rows", lambda: rows)
    assert pricing.rates_for(_S, 1_000) == (200.0, 1000.0, 10.0, 250.0)


def test_meter_and_micros_use_the_same_rates():
    for model in (_S, _O):
        args = dict(model=model, input_tokens=120_000, output_tokens=3_000,
                    cache_read_tokens=100_000, cache_write_tokens=10_000)
        dollars = pricing.cost_dollars(model, 120_000, 3_000, 100_000, 10_000)
        assert meter._cents_from_tokens(**args) == round(dollars * 100)
        assert meter.micros_from_tokens(**args) == round(dollars * 10_000)


def test_db_ledger_path_uses_the_db_row(monkeypatch):
    import db
    m = _mig()
    i, o, cr, cw = (x / 100.0 for x in m.MODELS["sonnet55"]["rates"])
    row = {"input_per_1m_usd": i, "output_per_1m_usd": o, "cache_read_per_1m_usd": cr,
           "cache_write_per_1m_usd": cw}
    monkeypatch.setattr(db, "_load_pricing", lambda: {"global.anthropic.claude-sonnet-5-5": row})
    got = db.compute_cost_usd(_S, 50_000, 1_000, cache_read_tokens=40_000, cache_creation_tokens=20_000)
    assert got == pytest.approx(50_000 * 2e-6 + 1_000 * 10e-6 + 40_000 * 0.10e-6 + 20_000 * 2.5e-6)


def test_migration_constants_match_the_code_table():
    m = _mig()
    assert m.MODELS["sonnet55"]["rates"] == pricing._FULL_RATES["anthropic.claude-sonnet-5-5"]
    assert m.MODELS["opus55"]["rates"] == pricing._FULL_RATES["anthropic.claude-opus-5-5"]
    assert m.down_revision == "103" and m.revision == "104"


def test_migration_old_formula_is_the_pre_104_ledger(monkeypatch):
    # "old" must reproduce what the pre-104 code charged (static in/out + the
    # old DB cache rates), or the before-check would be meaningless.
    rows = {"global.anthropic.claude-sonnet-5-5": {"cache_read_per_1m_usd": 0.20, "cache_write_per_1m_usd": 2.5},
            "global.anthropic.claude-opus-5-5": {"cache_read_per_1m_usd": 0.20, "cache_write_per_1m_usd": 5}}
    monkeypatch.setattr(pricing, "_pricing_rows", lambda: rows)
    m = _mig()
    old_table = {"sonnet55": (220, 1100), "opus55": pricing._DEFAULT}
    for g, mid in (("sonnet55", "global.anthropic.claude-sonnet-5-5"), ("opus55", "global.anthropic.claude-opus-5-5")):
        in_c, out_c = old_table[g]
        assert m.MODELS[g]["old"] == (in_c, out_c, pricing.cache_read_cents_per_1m(mid),
                                      pricing.cache_write_cents_per_1m(mid))


def test_migration_backfill_math_equals_the_meter_exactly():
    m = _mig()
    rnd = random.Random(104)
    cases = [(0, 0, 0, 0), (100_000, 10, 0, 0), (5_000, 7, 80_000, 30_000), (None, None, None, None)]
    cases += [(rnd.randint(0, 250_000), rnd.randint(0, 20_000), rnd.randint(0, 150_000),
               rnd.randint(0, 50_000)) for _ in range(500)]
    for group, model in (("sonnet55", _S), ("opus55", _O)):
        for i, o, cr, cw in cases:
            micros, cents = m.amounts(group, i, o, cr, cw)
            a = dict(model=model, input_tokens=i or 0, output_tokens=o or 0,
                     cache_read_tokens=cr or 0, cache_write_tokens=cw or 0)
            assert cents == meter._cents_from_tokens(**a)
            assert micros == meter._micros_for_charge("tokens", model, cents, i or 0, o or 0,
                                                      cr or 0, cw or 0, False)


def test_plan_only_changed_rows_and_counts_off_formula():
    m = _mig()
    good = m.amounts("sonnet55", 10_000, 1_000, 0, 0)
    old = m.old_amounts("sonnet55", 10_000, 1_000, 0, 0)
    assert old == (33_000, 3) and good == (30_000, 3)
    rows = [(1, 10_000, 1_000, 0, 0, old[0], old[1]),          # old price → re-priced, on-formula
            (2, 10_000, 1_000, 0, 0, good[0], good[1]),        # already right → skipped
            (3, 10_000, 1_000, 0, 0, 99_999, 9),               # unexplained value → re-priced, counted
            (4, None, None, None, None, 0, 0)]                 # no tokens → stays 0
    upd, off = m.plan("sonnet55", rows)
    assert upd == [(1, good[0], good[1]), (3, good[0], good[1])] and off == 1


def test_catchup_job_reuses_the_migration():
    job = _load("scripts/backfill_sonnet_opus55_prices.py", "bf5555")
    assert job._mig().MODELS.keys() == {"sonnet55", "opus55"}
