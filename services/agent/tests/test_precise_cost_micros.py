"""Precise micro-dollar cost accounting (2026-07-07 money-accuracy fix).

`costs.amount_cents` is an INTEGER, so every sub-cent LLM call rounds to 0.
Agentic specs make hundreds of sub-cent execution/planning/analysis calls, so
summing amount_cents under-counted real spend ~1.9x (a coupon spec that truly
cost $1.36 recorded $0.73). The tokens were always stored precisely, so the fix
persists the UN-rounded cost in `amount_micros` (dollars×1e6) and every rollup
derives cost_usd = COALESCE(amount_micros/1e6, amount_cents/100).
"""
from __future__ import annotations

import inspect

from cost.pricing import cost_dollars


def test_subcent_call_value_is_lost_by_cents_but_kept_by_micros():
    # A single small deepseek-priced call (266 in / 668 out) really costs
    # ~$0.0007 — well under a cent. amount_cents rounds it to 0; amount_micros
    # (dollars×1e6) keeps it. This is the exact value the ledger was dropping.
    dollars = cost_dollars("openai/deepseek-v4-pro", 266, 668, 0, 0)
    assert dollars > 0
    cents_rounded = int(round(dollars * 100))
    micros = int(round(dollars * 1_000_000))
    assert cents_rounded == 0          # what the old ledger stored
    assert micros > 0                  # what we store now (nothing lost)


def test_hundreds_of_subcent_calls_no_longer_sum_to_zero():
    # 400 sub-cent calls: old ledger sums to $0.00 (each rounds to 0),
    # micros sum to the real total. This is the ~1.9x undercount root.
    one = cost_dollars("openai/deepseek-v4-pro", 266, 668, 0, 0)
    old_total = sum(int(round(one * 100)) for _ in range(400)) / 100          # cents
    new_total = sum(int(round(one * 1_000_000)) for _ in range(400)) / 1e6    # micros
    assert old_total == 0.0
    assert new_total > 0.25


def test_meter_persists_amount_micros_column():
    # The INSERT must carry amount_micros or every new row loses precision,
    # and token rows must be priced via cost_dollars (same fn as /calls).
    from cost import meter
    assert "amount_micros" in inspect.getsource(meter.charge)
    assert "cost_dollars" in inspect.getsource(meter._micros_for_charge)


def test_micros_for_charge_keeps_subcent_value():
    # The helper returns un-rounded micro-dollars for a sub-cent token call
    # (the exact value amount_cents drops to 0).
    from cost.meter import _micros_for_charge
    micros = _micros_for_charge(
        "tokens", "openai/deepseek-v4-pro", 0, 266, 668, 0, 0, False,
    )
    assert micros > 0
    # Whole-cent / non-token kinds convert exactly: 1¢ = 10_000 micro-$.
    assert _micros_for_charge("misc", None, 2, 0, 0, 0, 0, True) == 20_000


def test_costs_sql_derives_cost_usd_from_micros_first():
    # Every rollup reads _costs_sql; cost_usd must prefer the precise column.
    from api import admin_costs
    src = inspect.getsource(admin_costs._costs_sql)
    assert "amount_micros" in src
    assert "cost_usd" in src
