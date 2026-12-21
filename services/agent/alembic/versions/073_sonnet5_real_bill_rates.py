"""073_sonnet5_real_bill_rates — correct Sonnet 5 metering from the REAL bill

The founder's REAL AWS Bedrock Marketplace invoice ("Claude Sonnet 5
(Amazon Bedrock Edition)", us-east-1, verified 2026-07-09) shows SquadCode
was UNDERCOUNTING Sonnet 5 spend by ~9-10% on everything except input:

    component    recorded    real       gap
    input        $2.00       $2.00      matches (leave it)
    output       $10.00      $11.04     ~9.4% undercount
    cache read   ~$0.20      $0.221     ~9.5% undercount   (was 10%×input)
    cache write  $2.50       $2.744     ~8.9% undercount   (was 1.25×input)

Two things this migration does:

1. Adds `model_pricing.cache_write_per_1m_usd` (NUMERIC, DEFAULT 0). There
   was NO per-model cache-write column anywhere — the `× 1.25` surcharge
   was hardcoded in all three cost sites (cost/pricing.py::cost_dollars,
   cost/meter.py, db.py::compute_cost_usd). A model whose real cache write
   ≠ 1.25× input could not be represented. The cost math now reads this
   column when set (>0) and falls back to input × 1.25 when NULL/0 — so
   EVERY OTHER MODEL keeps its exact prior behavior (backward-compatible).

2. Corrects the LIVE Sonnet 5 row(s). Prod already has a sonnet-5 row, so
   an INSERT..ON CONFLICT DO NOTHING would be a no-op — we must UPDATE the
   existing row. Both model_id spellings are covered (the bare
   `anthropic.claude-sonnet-5` and the `us.anthropic.claude-sonnet-5`
   inference-profile form the runtime also emits). An INSERT-if-absent
   safety net follows so a prod/fresh DB with NO sonnet-5 row still ends
   up with one.

── FOLLOW-UP (do NOT do here) ──────────────────────────────────────────
This ~9-10% Bedrock-Marketplace gap (real invoice > public list price)
very likely applies to the OTHER Anthropic-on-Bedrock models too, but we
only correct sonnet-5 because it's the only one with a confirmed invoice.
Do NOT guess the others' rates without their own bills.

Revision ID: 073
Revises: 072
"""
from alembic import op

revision = "073"
down_revision = "072"
branch_labels = None
depends_on = None


_ANTHRO = "bedrock_anthropic_classic"
# Corrected rates (USD per 1M tokens) from the real invoice.
_OUT = 11.04
_CACHE_READ = 0.221
_CACHE_WRITE = 2.744


def upgrade() -> None:
    # ── 1. New per-model cache-write column ─────────────────────────
    # Additive + defaulted → metadata-only ADD COLUMN, no table rewrite.
    # Existing rows get 0 → cost math keeps the input × 1.25 fallback.
    op.execute(
        "ALTER TABLE model_pricing "
        "ADD COLUMN IF NOT EXISTS cache_write_per_1m_usd NUMERIC(10, 6) DEFAULT 0"
    )

    # ── 2. Correct the LIVE Sonnet 5 row(s) ─────────────────────────
    # UPDATE (not INSERT) — prod already has a sonnet-5 row. Matches both
    # id spellings the runtime uses. Leaves input untouched ($2.00 already
    # correct).
    op.execute(
        f"""
        UPDATE model_pricing
           SET output_per_1m_usd      = {_OUT},
               cache_read_per_1m_usd   = {_CACHE_READ},
               cache_write_per_1m_usd  = {_CACHE_WRITE},
               notes                   = 'Sonnet 5 — REAL Bedrock-Marketplace invoice (2026-07-09): out $11.04, cache_read $0.221, cache_write $2.744',
               updated_at              = NOW()
         WHERE provider_id = '{_ANTHRO}'
           AND model_id IN ('anthropic.claude-sonnet-5',
                            'us.anthropic.claude-sonnet-5')
        """
    )

    # ── 3. Safety net: INSERT if no sonnet-5 row exists at all ──────
    # Fresh/lean prod DBs that never seeded a sonnet-5 row still land the
    # correct rates. ON CONFLICT preserves the row just UPDATEd above.
    op.execute(
        f"""
        INSERT INTO model_pricing
            (provider_id, model_id, provider, input_per_1m_usd,
             output_per_1m_usd, cache_read_per_1m_usd,
             cache_write_per_1m_usd, notes)
        VALUES
            ('{_ANTHRO}', 'us.anthropic.claude-sonnet-5', 'bedrock',
             2.00, {_OUT}, {_CACHE_READ}, {_CACHE_WRITE},
             'Sonnet 5 — REAL Bedrock-Marketplace invoice (2026-07-09)'),
            ('{_ANTHRO}', 'anthropic.claude-sonnet-5', 'bedrock',
             2.00, {_OUT}, {_CACHE_READ}, {_CACHE_WRITE},
             'Sonnet 5 — REAL Bedrock-Marketplace invoice (2026-07-09)')
        ON CONFLICT (provider_id, model_id) DO NOTHING
        """
    )


def downgrade() -> None:
    # Revert Sonnet 5 to the pre-fix rates (output $10, cache_read the
    # 10%×input value $0.20, cache_write back to the 1.25× fallback via 0).
    op.execute(
        f"""
        UPDATE model_pricing
           SET output_per_1m_usd     = 10.00,
               cache_read_per_1m_usd  = 0.20,
               cache_write_per_1m_usd = 0,
               updated_at             = NOW()
         WHERE provider_id = '{_ANTHRO}'
           AND model_id IN ('anthropic.claude-sonnet-5',
                            'us.anthropic.claude-sonnet-5')
        """
    )
    # Drop the column last (after clearing values that reference it).
    op.execute(
        "ALTER TABLE model_pricing DROP COLUMN IF EXISTS cache_write_per_1m_usd"
    )
