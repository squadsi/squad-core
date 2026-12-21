"""Claude Sonnet 5 pricing — refined from the July cumulative bill (2026-07-14).

Rates now come from the founder's CUMULATIVE Bedrock-Marketplace bill through
2026-07-13 ($56.64, far larger samples than the 07-09 invoice), which pins:

    component    07-09 (073)  July bill (074)  note
    input        $2.00        $2.20            +10% (marketplace markup on input too)
    output       $11.04       $11.00           ~flat
    cache read   $0.221       $0.22            = 10% × $2.20 (exact)
    cache write  $2.744       $2.75            = 125% × $2.20 (exact)

The input correction is the finding: the standard 10%/125% Anthropic
multipliers are only internally consistent against $2.20, not $2.00 — the
07-09 invoice's $2.00 was the public list price. Static `_PRICING` output →
(220, 1100); the DB row (migration 074) supplies cache_read $0.22 +
cache_write $2.75; models without a cache_write rate keep input × 1.25.

This test prices the EXACT token mix from the real bill through BOTH cost
paths (cost/pricing.cost_dollars AND db.compute_cost_usd — the DB ledger
path) and asserts ~$3.49 (was ~$3.17 before the fix). It also asserts a
model WITHOUT a cache_write rate still uses 1.25× (backward-compat).
"""
from __future__ import annotations

import cost.pricing as pricing
from cost.pricing import (
    cache_read_fallback_fraction,
    cache_write_cents_per_1m,
    cost_dollars,
    price_for_model,
)

_S5 = "bedrock/us.anthropic.claude-sonnet-5"

# The EXACT token mix from the real invoice. `_BILL_INPUT` is the
# NON-cached input slice ($0.04 line). Two cost paths use two input
# conventions:
#   - cost_dollars / meter._cents_from_tokens: `input_tokens` is the FULL
#     prompt (Anthropic's prompt_tokens INCLUDES cache), and the math does
#     plain_in = input - cache_read - cache_write. So pass the full prompt.
#   - db.compute_cost_usd: `input_tokens` is already the non-cached slice
#     (callers pass prompt_tokens - cache), charged whole. So pass 20_000.
# Both correctly resolve the plain-input component to 20_000 → same total.
_BILL_INPUT = 20_000
_BILL_OUTPUT = 115_000
_BILL_CACHE_READ = 3_754_000
_BILL_CACHE_WRITE = 492_000
_BILL_FULL_PROMPT = _BILL_INPUT + _BILL_CACHE_READ + _BILL_CACHE_WRITE
_BILL_TOTAL = 3.4879   # $0.044 + $1.265 + $0.826 + $1.353 (July bill rates)
_BILL_BEFORE_FIX = 3.1708  # what the pre-fix rates produced (the undercount)

# The sonnet-5 model_pricing row as the seed/migration now writes it.
_S5_ROW = {
    "input_per_1m_usd": 2.20,
    "output_per_1m_usd": 11.00,
    "cache_read_per_1m_usd": 0.22,
    "cache_write_per_1m_usd": 2.75,
}
_FAKE_PRICES = {
    "us.anthropic.claude-sonnet-5": _S5_ROW,
    "anthropic.claude-sonnet-5": _S5_ROW,
    # A model WITHOUT a cache_write rate → must keep the 1.25× fallback.
    "anthropic.claude-sonnet-4-6": {
        "input_per_1m_usd": 3.00, "output_per_1m_usd": 15.00,
        "cache_read_per_1m_usd": 0, "cache_write_per_1m_usd": 0,
    },
}


def test_sonnet5_output_matches_real_bill_not_the_10_default():
    # $2.20/$11.00 per 1M = (220, 1100) cents. Matches for every id form.
    assert price_for_model(_S5) == (220, 1100)
    assert price_for_model("us.anthropic.claude-sonnet-5") == (220, 1100)
    assert price_for_model("anthropic.claude-sonnet-5") == (220, 1100)


def test_sonnet4_family_price_unchanged():
    # The 4.x sibling keeps standard $3/$15 — sonnet-5 must not shadow it.
    assert price_for_model("bedrock/us.anthropic.claude-sonnet-4-6") == (300, 1500)


def test_sonnet5_cache_write_rate_from_db(monkeypatch):
    monkeypatch.setattr(pricing, "_pricing_rows", lambda: _FAKE_PRICES)
    # $2.75/1M → 275.0 ¢/M (was effectively 250 ¢/M under the 1.25× rule).
    assert abs(cache_write_cents_per_1m(_S5) - 275.0) < 1e-6


def test_model_without_cache_write_keeps_1_25x(monkeypatch):
    monkeypatch.setattr(pricing, "_pricing_rows", lambda: _FAKE_PRICES)
    # sonnet-4-6 has no cache_write rate → helper returns None so the caller
    # keeps input × 1.25.
    assert cache_write_cents_per_1m("anthropic.claude-sonnet-4-6") is None
    # And a totally unknown model likewise → None (1.25× fallback holds).
    assert cache_write_cents_per_1m("totally-unknown") is None
    # End-to-end: 1M cache-write on sonnet-4-6 = 1.25 × $3.00 = $3.75.
    d = cost_dollars("anthropic.claude-sonnet-4-6", 0, 0, 0, 1_000_000)
    assert abs(d - 3.75) < 1e-9


def test_sonnet5_cost_dollars_matches_real_bill(monkeypatch):
    monkeypatch.setattr(pricing, "_pricing_rows", lambda: _FAKE_PRICES)
    # cost_dollars: input_tokens = FULL prompt (it subtracts cache).
    d = cost_dollars(
        _S5, _BILL_FULL_PROMPT, _BILL_OUTPUT, _BILL_CACHE_READ, _BILL_CACHE_WRITE
    )
    # Within ~1-2% of the real $3.49 bill (exact math lands on $3.4893).
    assert abs(d - _BILL_TOTAL) < 0.02, f"cost_dollars={d}, want≈{_BILL_TOTAL}"
    # And it's the FIX: strictly above the pre-fix undercount of ~$3.17.
    assert d > _BILL_BEFORE_FIX + 0.25


def test_sonnet5_meter_cents_from_tokens_matches_real_bill(monkeypatch):
    # The DB-ledger cents path the meter uses at charge() time. Same input
    # convention as cost_dollars (full prompt, subtracts cache).
    from cost import meter
    monkeypatch.setattr(pricing, "_pricing_rows", lambda: _FAKE_PRICES)
    cents = meter._cents_from_tokens(
        model=_S5,
        input_tokens=_BILL_FULL_PROMPT,
        output_tokens=_BILL_OUTPUT,
        cache_read_tokens=_BILL_CACHE_READ,
        cache_write_tokens=_BILL_CACHE_WRITE,
    )
    # Rounds to whole cents → $3.49 = 349¢ (was 317¢ before the fix).
    assert abs(cents - 349) <= 2, f"_cents_from_tokens={cents}¢, want≈349¢"
    assert cents > 317


def test_sonnet5_db_ledger_path_matches_real_bill(monkeypatch):
    # db.compute_cost_usd is the DB LEDGER path (_cents_from_tokens family).
    # It reads db._load_pricing(); patch that with the seeded sonnet-5 row.
    import db

    def _fake_load_pricing():
        return {
            "us.anthropic.claude-sonnet-5": _S5_ROW,
            "anthropic.claude-sonnet-5": _S5_ROW,
        }

    monkeypatch.setattr(db, "_load_pricing", _fake_load_pricing)
    # compute_cost_usd takes (model, input, output, cache_read, cache_creation).
    d = db.compute_cost_usd(
        "us.anthropic.claude-sonnet-5",
        _BILL_INPUT, _BILL_OUTPUT,
        cache_read_tokens=_BILL_CACHE_READ,
        cache_creation_tokens=_BILL_CACHE_WRITE,
    )
    # NOTE: compute_cost_usd charges input on the FULL prompt (callers pass the
    # non-cached portion); here _BILL_INPUT is already the non-cached slice, so
    # the components line up with the bill: $0.04 + $1.27 + $0.83 + $1.35.
    assert abs(d - _BILL_TOTAL) < 0.02, f"compute_cost_usd={d}, want≈{_BILL_TOTAL}"
    assert d > _BILL_BEFORE_FIX + 0.25


def test_sonnet5_db_ledger_without_cache_write_col_keeps_1_25x(monkeypatch):
    # A row that omits cache_write_per_1m_usd (pre-migration shape) must keep
    # the 1.25× input fallback — backward-compat for every non-sonnet-5 model.
    import db

    def _fake_load_pricing():
        return {
            "us.anthropic.claude-sonnet-4-6": {
                "input_per_1m_usd": 3.00, "output_per_1m_usd": 15.00,
                "cache_read_per_1m_usd": 0.30,
                # no cache_write_per_1m_usd key at all
            },
        }

    monkeypatch.setattr(db, "_load_pricing", _fake_load_pricing)
    # 1M cache-creation tokens = 1.25 × $3.00 = $3.75.
    d = db.compute_cost_usd(
        "us.anthropic.claude-sonnet-4-6", 0, 0, cache_creation_tokens=1_000_000
    )
    assert abs(d - 3.75) < 1e-9


def test_sonnet5_before_fix_undercounted():
    # Sanity: with the OLD rates the same mix lands at ~$3.17, proving the
    # undercount the fix closes. Uses the pre-fix numbers directly.
    old = (
        _BILL_INPUT * 2.00 / 1e6
        + _BILL_OUTPUT * 10.00 / 1e6
        + _BILL_CACHE_READ * 0.20 / 1e6      # 10% × $2 input
        + _BILL_CACHE_WRITE * 2.50 / 1e6     # 1.25× × $2 input
    )
    assert abs(old - _BILL_BEFORE_FIX) < 0.01
    assert _BILL_TOTAL - old > 0.30          # the ~$0.32 gap being recovered


def test_sonnet5_cache_read_fallback_still_anthropic_10pct():
    # If the DB row is ever absent, the family fallback for cache READ stays
    # 10% for Anthropic (unchanged — we did NOT touch the global fraction).
    assert cache_read_fallback_fraction(_S5) == 0.10
