"""104_sonnet55_opus55_official_price — Sonnet 5.5 + Opus 5.5 official prices + backfill.

Owner (Alex) supplied the OFFICIAL prices on 2026-10-27, per 1M tokens
(no prompt-size tier given for either):

    model        input   output  cache read  cache write
    Sonnet 5.5   $2      $10     $0.10       $2.50
    Opus 5.5     $4      $20     $0.20       $5

Before this, Sonnet 5.5 substring-matched the Sonnet 5 static entry and was
booked at $2.20 / $11 (Sonnet 5's marketplace rate) with the DB cache rates
($0.20 read / $2.50 write); Opus 5.5 had no static entry and fell back to the
$3/$15 default (DB cache $0.20 / $5) — CACHE-AUDIT.md C1/C2. The code table
(cost/pricing.py _PRICING / _FULL_RATES) is the source of truth; this
migration:

1. model_pricing: writes the four rates for both id spellings of each model
   (tests/test_sonnet_opus55_pricing.py pins them to the code table) and
   clears any tier_* columns (no tier for these models).
2. costs: recomputes amount_micros and amount_cents for every Sonnet 5.5 /
   Opus 5.5 token row, deterministically from the stored tokens — the same
   float math as cost.pricing.token_cents / cost.meter. Touches ONLY those two
   columns. Idempotent (rows already at the new value are skipped). Lock-safe:
   ids collected once, then autocommit batches of 1000 with lock_timeout 3s
   (+ retries) and statement_timeout 60s. Prints before/after totals and how
   many re-priced rows did NOT match the old formula (counts and sums only).

Revision ID: 104
Revises: 103
"""
import time

from alembic import op

revision = "104"
down_revision = "103"
branch_labels = None
depends_on = None

_ANTHRO = "bedrock_anthropic_classic"

# CENTS per 1M tokens: (input, output, cache_read, cache_write) — mirror of
# cost/pricing.py _FULL_RATES (test-pinned). "old" = what the ledger used
# before (static in/out + DB cache rates), only for the before-check.
MODELS = {
    "sonnet55": {
        "like": "%anthropic.claude-sonnet-5-5%",
        "ids": ("global.anthropic.claude-sonnet-5-5", "anthropic.claude-sonnet-5-5"),
        "rates": (200.0, 1000.0, 10.0, 250.0),
        "old": (220.0, 1100.0, 20.0, 250.0),
        "note": "Claude Sonnet 5.5 — OFFICIAL (owner 2026-10-27): $2 in / $10 out / cache r $0.10 / w $2.50",
    },
    "opus55": {
        "like": "%anthropic.claude-opus-5-5%",
        "ids": ("global.anthropic.claude-opus-5-5", "anthropic.claude-opus-5-5"),
        "rates": (400.0, 2000.0, 20.0, 500.0),
        "old": (300.0, 1500.0, 20.0, 500.0),
        "note": "Claude Opus 5.5 — OFFICIAL (owner 2026-10-27): $4 in / $20 out / cache r $0.20 / w $5",
    },
}

_LOCK_TIMEOUT = "3s"
_STATEMENT_TIMEOUT = "60s"
_BATCH = 1000


def _cents_float(rates, i, o, cr, cw) -> float:
    """Un-rounded cents for one request — same expression order as
    cost.pricing.token_cents (rates in CENTS per 1M)."""
    i, o, cr, cw = int(i or 0), int(o or 0), int(cr or 0), int(cw or 0)
    in_c, out_c, cr_c, cw_c = rates
    plain = max(0, i - cr - cw)
    return (plain * in_c / 1_000_000 + cr * cr_c / 1_000_000
            + cw * cw_c / 1_000_000 + o * out_c / 1_000_000)


def amounts_with(rates, i, o, cr, cw) -> tuple[int, int]:
    """(amount_micros, amount_cents) exactly as the meter writes them."""
    c = _cents_float(rates, i, o, cr, cw)
    return int(round((c / 100.0) * 1_000_000)), max(0, int(round(c)))


def amounts(group: str, i, o, cr, cw) -> tuple[int, int]:
    return amounts_with(MODELS[group]["rates"], i, o, cr, cw)


def old_amounts(group: str, i, o, cr, cw) -> tuple[int, int]:
    return amounts_with(MODELS[group]["old"], i, o, cr, cw)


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
            print(f"[104] retry {n + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (n + 1))
    raise last  # type: ignore[misc]


def _totals(group: str, label: str) -> None:
    r = _exec(
        "SELECT COUNT(*), COALESCE(SUM(amount_micros), 0), COALESCE(SUM(amount_cents), 0) "
        "FROM costs WHERE model ILIKE %(m)s AND kind = 'tokens'", {"m": MODELS[group]["like"]}).fetchone()
    print(f"[104] {group} {label}: rows={r[0]} usd={int(r[1]) / 1e6:.4f} cents={int(r[2])}", flush=True)


def _pricing_rows() -> None:
    for g in MODELS.values():
        i, o, cr, cw = (x / 100.0 for x in g["rates"])
        for mid in g["ids"]:
            p = {"pid": _ANTHRO, "mid": mid, "i": i, "o": o, "cr": cr, "cw": cw, "note": g["note"]}
            _retry(lambda p=p: _exec(
                "INSERT INTO model_pricing (provider_id, model_id, provider, input_per_1m_usd, "
                " output_per_1m_usd, cache_read_per_1m_usd, cache_write_per_1m_usd, notes) "
                "VALUES (%(pid)s, %(mid)s, 'bedrock', %(i)s, %(o)s, %(cr)s, %(cw)s, %(note)s) "
                "ON CONFLICT (provider_id, model_id) DO NOTHING", p))
            _retry(lambda p=p: _exec(
                "UPDATE model_pricing SET input_per_1m_usd = %(i)s, output_per_1m_usd = %(o)s, "
                " cache_read_per_1m_usd = %(cr)s, cache_write_per_1m_usd = %(cw)s, "
                " tier_threshold_tokens = NULL, tier_input_per_1m_usd = NULL, "
                " tier_output_per_1m_usd = NULL, tier_cache_read_per_1m_usd = NULL, "
                " tier_cache_write_per_1m_usd = NULL, notes = %(note)s, updated_at = NOW() "
                "WHERE provider_id = %(pid)s AND model_id = %(mid)s", p))


def plan(group: str, rows) -> tuple[list[tuple[int, int, int]], int]:
    """Pure: rows [(id, in, out, cr, cw, micros, cents)] → ([(id, new_micros,
    new_cents)] for rows that differ, count of those that did NOT match the
    old formula either)."""
    upd, off = [], 0
    for rid, i, o, cr, cw, old_m, old_c in rows:
        m, c = amounts(group, i, o, cr, cw)
        if old_m != m or old_c != c:
            upd.append((int(rid), m, c))
            om, oc = old_amounts(group, i, o, cr, cw)
            if old_m is None or abs(int(old_m) - om) > 1 or old_c != oc:
                off += 1
    return upd, off


def _backfill(group: str) -> None:
    like = MODELS[group]["like"]
    ids = [r[0] for r in _exec(
        "SELECT id FROM costs WHERE model ILIKE %(m)s AND kind = 'tokens' ORDER BY id",
        {"m": like}).fetchall()]
    changed = off_total = 0
    for n in range(0, len(ids), _BATCH):
        chunk = ids[n:n + _BATCH]
        rows = _exec(
            "SELECT id, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
            " amount_micros, amount_cents FROM costs WHERE id = ANY(%(ids)s) "
            " AND model ILIKE %(m)s AND kind = 'tokens'", {"ids": chunk, "m": like}).fetchall()
        upd, off = plan(group, rows)
        off_total += off
        if upd:
            vals = ",".join(f"({rid},{m},{c})" for rid, m, c in upd)  # ints only
            _retry(lambda vals=vals: _exec(
                "UPDATE costs SET amount_micros = v.m, amount_cents = v.c "
                f"FROM (VALUES {vals}) AS v(id, m, c) WHERE costs.id = v.id"))
            changed += len(upd)
        time.sleep(0.1)
    print(f"[104] {group} backfill: candidates={len(ids)} updated={changed} "
          f"not_matching_old_formula={off_total}", flush=True)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _exec(f"SET statement_timeout = '{_STATEMENT_TIMEOUT}'")
        _pricing_rows()
        for group in MODELS:
            _totals(group, "before")
            _backfill(group)
            _totals(group, "after")
        _exec("RESET statement_timeout")
        _exec("RESET lock_timeout")


def downgrade() -> None:
    # The old amounts were a known-wrong price (Sonnet 5's marketplace rate /
    # the $3/$15 unknown-model default); restoring them would re-break the
    # ledger. No-op.
    pass
