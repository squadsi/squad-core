"""103_haiku55_official_price — Haiku 5.5 official price + prompt-size tier + backfill.

Owner (Alex) supplied the OFFICIAL Claude Haiku 5.5 price on 2026-10-27,
per 1M tokens, tiered by the request's total prompt size
(plain input + cache read + cache write):

    prompt          input   output  cache read  cache write
    <= 100K tokens  $0.10   $0.50   $0.01       $0.125
    >  100K tokens  $0.50   $2.50   $0.05       $0.625

Until now Haiku 5.5 had no static entry in cost/pricing.py, so input/output
fell back to the $3/$15 unknown-model default (cache read came from the DB at
$0.01; cache write fell back to 1.25 x $3) — the ledger booked ~30x the real
cost (CACHE-AUDIT.md C1). The code table (cost/pricing.py _PRICING /
_FULL_RATES / _PRICE_TIERS) is the source of truth; this migration:

1. model_pricing: adds the generic, nullable prompt-size tier columns
   (tier_threshold_tokens + tier_{input,output,cache_read,cache_write}_per_1m_usd)
   and writes the Haiku 5.5 rows (both id spellings) with the SAME numbers as
   the code table (tests/test_haiku55_pricing.py pins the two together).
   Sonnet 5.5 / Opus 5.5 rows are NOT touched (owner decision pending).
2. costs: recomputes amount_micros and amount_cents for every Haiku 5.5 token
   row, deterministically from the stored tokens with the tier rule — the same
   float math as cost.pricing.cost_dollars / cost.meter._cents_from_tokens.
   Touches ONLY those two columns. Idempotent (rows already at the new value
   are skipped). Lock-safe: ids collected once, then autocommit batches of
   1000 with lock_timeout 3s (+ retries) and statement_timeout 60s. Prints
   before/after totals (rows, $) — counts and sums only.

Revision ID: 103
Revises: 102
"""
import time

from alembic import op

revision = "103"
down_revision = "102"
branch_labels = None
depends_on = None

_ANTHRO = "bedrock_anthropic_classic"
_IDS = ("global.anthropic.claude-haiku-5-5", "anthropic.claude-haiku-5-5")
_MODEL_LIKE = "%anthropic.claude-haiku-5-5%"

# USD per 1M tokens — mirror of cost/pricing.py (test-pinned).
BASE_USD = (0.10, 0.50, 0.01, 0.125)       # input, output, cache_read, cache_write
TIER_THRESHOLD = 100_000                   # total prompt tokens, strictly greater
TIER_USD = (0.50, 2.50, 0.05, 0.625)

_LOCK_TIMEOUT = "3s"
_STATEMENT_TIMEOUT = "60s"
_BATCH = 1000


def _cents_float(i, o, cr, cw) -> float:
    """Un-rounded cents for one request — same expression order as
    cost.pricing.token_cents (rates in CENTS per 1M)."""
    i, o, cr, cw = int(i or 0), int(o or 0), int(cr or 0), int(cw or 0)
    plain = max(0, i - cr - cw)
    prompt = plain + cr + cw
    usd = TIER_USD if prompt > TIER_THRESHOLD else BASE_USD
    in_c, out_c, cr_c, cw_c = (x * 100 for x in usd)
    return (plain * in_c / 1_000_000 + cr * cr_c / 1_000_000
            + cw * cw_c / 1_000_000 + o * out_c / 1_000_000)


def amounts(i, o, cr, cw) -> tuple[int, int]:
    """(amount_micros, amount_cents) exactly as the meter writes them."""
    c = _cents_float(i, o, cr, cw)
    micros = int(round((c / 100.0) * 1_000_000))
    cents = max(0, int(round(c)))
    return micros, cents


def _exec(sql: str, params=None):
    b = op.get_bind()
    return b.exec_driver_sql(sql, params) if params is not None else b.exec_driver_sql(sql)


def _retry(fn, attempts: int = 5):
    last = None
    for n in range(attempts):
        try:
            return fn()
        except Exception as e:  # lock_timeout → back off and retry
            last = e
            print(f"[103] retry {n + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (n + 1))
    raise last  # type: ignore[misc]


def _totals(label: str) -> None:
    r = _exec(
        "SELECT COUNT(*), COALESCE(SUM(amount_micros), 0), COALESCE(SUM(amount_cents), 0) "
        "FROM costs WHERE model ILIKE %(m)s", {"m": _MODEL_LIKE}).fetchone()
    print(f"[103] haiku55 {label}: rows={r[0]} usd={int(r[1]) / 1e6:.4f} cents={int(r[2])}", flush=True)


def _pricing_rows() -> None:
    for col, typ in (("tier_threshold_tokens", "BIGINT"),
                     ("tier_input_per_1m_usd", "NUMERIC"),
                     ("tier_output_per_1m_usd", "NUMERIC"),
                     ("tier_cache_read_per_1m_usd", "NUMERIC"),
                     ("tier_cache_write_per_1m_usd", "NUMERIC")):
        _retry(lambda col=col, typ=typ: _exec(
            f"ALTER TABLE model_pricing ADD COLUMN IF NOT EXISTS {col} {typ}"))
    i, o, cr, cw = BASE_USD
    ti, to, tcr, tcw = TIER_USD
    note = ("Claude Haiku 5.5 — OFFICIAL (owner 2026-10-27): <=100K prompt $0.10/$0.50/"
            "cache r $0.01/w $0.125; >100K $0.50/$2.50/$0.05/$0.625")
    for mid in _IDS:
        p = {"pid": _ANTHRO, "mid": mid, "i": i, "o": o, "cr": cr, "cw": cw, "th": TIER_THRESHOLD,
             "ti": ti, "to": to, "tcr": tcr, "tcw": tcw, "note": note}
        _retry(lambda p=p: _exec(
            "INSERT INTO model_pricing (provider_id, model_id, provider, input_per_1m_usd, "
            " output_per_1m_usd, cache_read_per_1m_usd, cache_write_per_1m_usd, notes) "
            "VALUES (%(pid)s, %(mid)s, 'bedrock', %(i)s, %(o)s, %(cr)s, %(cw)s, %(note)s) "
            "ON CONFLICT (provider_id, model_id) DO NOTHING", p))
        _retry(lambda p=p: _exec(
            "UPDATE model_pricing SET input_per_1m_usd = %(i)s, output_per_1m_usd = %(o)s, "
            " cache_read_per_1m_usd = %(cr)s, cache_write_per_1m_usd = %(cw)s, "
            " tier_threshold_tokens = %(th)s, tier_input_per_1m_usd = %(ti)s, "
            " tier_output_per_1m_usd = %(to)s, tier_cache_read_per_1m_usd = %(tcr)s, "
            " tier_cache_write_per_1m_usd = %(tcw)s, notes = %(note)s, updated_at = NOW() "
            "WHERE provider_id = %(pid)s AND model_id = %(mid)s", p))


def _backfill() -> None:
    ids = [r[0] for r in _exec(
        "SELECT id FROM costs WHERE model ILIKE %(m)s ORDER BY id", {"m": _MODEL_LIKE}).fetchall()]
    changed = 0
    for n in range(0, len(ids), _BATCH):
        chunk = ids[n:n + _BATCH]
        rows = _exec(
            "SELECT id, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
            " amount_micros, amount_cents FROM costs WHERE id = ANY(%(ids)s) "
            " AND model ILIKE %(m)s AND kind = 'tokens'", {"ids": chunk, "m": _MODEL_LIKE}).fetchall()
        upd = []
        for rid, i, o, cr, cw, old_m, old_c in rows:
            m, c = amounts(i, o, cr, cw)
            if old_m != m or old_c != c:
                upd.append((int(rid), m, c))
        if upd:
            vals = ",".join(f"({rid},{m},{c})" for rid, m, c in upd)  # ints only
            _retry(lambda vals=vals: _exec(
                "UPDATE costs SET amount_micros = v.m, amount_cents = v.c "
                f"FROM (VALUES {vals}) AS v(id, m, c) WHERE costs.id = v.id"))
            changed += len(upd)
        time.sleep(0.1)
    print(f"[103] haiku55 backfill: candidates={len(ids)} updated={changed}", flush=True)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _exec(f"SET statement_timeout = '{_STATEMENT_TIMEOUT}'")
        _pricing_rows()
        _totals("before")
        _backfill()
        _totals("after")
        _exec("RESET statement_timeout")
        _exec("RESET lock_timeout")


def downgrade() -> None:
    # The old amounts were the $3/$15 unknown-model fallback — a known-wrong
    # price; restoring them would re-break the ledger. The tier columns are
    # nullable and harmless. No-op.
    pass
