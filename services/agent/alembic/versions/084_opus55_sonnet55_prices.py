"""084_opus55_sonnet55_prices — real prices for Opus 5.5 + add Sonnet 5.5

Founder request 2026-09-28 ("استبدل اي opus قديم بالنسخة الاخيرة … sonnet الى
sonnet 5.5 … حدث الاسعار"). The db.py seed is ON CONFLICT DO NOTHING, so it
never corrects an EXISTING live row — this migration does the live UPDATEs and
seeds Sonnet 5.5.

REAL list prices (platform.claude.com/pricing, verified 2026-09-28):

    model        input   output  cache_read           cache_write(5m)
    Opus 5.5     $4.00   $20.00  $0.20 (0.05× input!)  $5.00 (1.25× input)
    Sonnet 5.5   $2.00   $10.00  $0.20 (0.10× input)   $2.50 (1.25× input)

What this does:

1. Opus 5.5 was seeded (#559) at the $15/$75/$1.50 Opus-4.1-era PLACEHOLDER —
   the live row is wrong. UPDATE it to the real $4/$20/$0.20 (+ cache_write $5),
   both id spellings the runtime may emit. INSERT-safety-net for a fresh DB.
2. Sonnet 5.5 is brand new — INSERT both id forms ($2/$10/$0.20, cache_write
   $2.50). ON CONFLICT DO NOTHING so a hand-edited row wins.
3. Opus 4.7 / 4.5 live rows carried the same stale $15/$75 placeholder — correct
   to the real $5/$25/$0.50 list price.

These are COGS/accounting rates (cost dashboards, per-run cost). They do NOT
change stage→model routing (that's stage_model_config, edited separately).
Bedrock-Marketplace bills ~10% over list (see 073/074) — refresh these once a
real Opus 5.5 / Sonnet 5.5 invoice lands.

Revision ID: 084
Revises: 083
"""
from alembic import op

revision = "084"
down_revision = "083"
branch_labels = None
depends_on = None

_ANTHRO = "bedrock_anthropic_classic"


def upgrade() -> None:
    # ── 1. Opus 5.5 — correct the live placeholder row(s) ───────────
    op.execute(
        f"""
        UPDATE model_pricing
           SET input_per_1m_usd       = 4.00,
               output_per_1m_usd      = 20.00,
               cache_read_per_1m_usd  = 0.20,
               cache_write_per_1m_usd = 5.00,
               notes                  = 'Opus 5.5 — real list $4/$20, cache_read 0.05x input (2026-09-28)',
               updated_at             = NOW()
         WHERE provider_id = '{_ANTHRO}'
           AND model_id IN ('global.anthropic.claude-opus-5-5',
                            'anthropic.claude-opus-5-5')
        """
    )
    op.execute(
        f"""
        INSERT INTO model_pricing
            (provider_id, model_id, provider, input_per_1m_usd,
             output_per_1m_usd, cache_read_per_1m_usd,
             cache_write_per_1m_usd, notes)
        VALUES
            ('{_ANTHRO}', 'global.anthropic.claude-opus-5-5', 'bedrock',
             4.00, 20.00, 0.20, 5.00, 'Opus 5.5 — real list ($4/$20)'),
            ('{_ANTHRO}', 'anthropic.claude-opus-5-5', 'bedrock',
             4.00, 20.00, 0.20, 5.00, 'Opus 5.5 — real list ($4/$20)')
        ON CONFLICT (provider_id, model_id) DO NOTHING
        """
    )

    # ── 2. Sonnet 5.5 — new rows ────────────────────────────────────
    op.execute(
        f"""
        INSERT INTO model_pricing
            (provider_id, model_id, provider, input_per_1m_usd,
             output_per_1m_usd, cache_read_per_1m_usd,
             cache_write_per_1m_usd, notes)
        VALUES
            ('{_ANTHRO}', 'global.anthropic.claude-sonnet-5-5', 'bedrock',
             2.00, 10.00, 0.20, 2.50, 'Sonnet 5.5 — real list ($2/$10); cheaper+newer than 4.6/5'),
            ('{_ANTHRO}', 'anthropic.claude-sonnet-5-5', 'bedrock',
             2.00, 10.00, 0.20, 2.50, 'Sonnet 5.5 — real list ($2/$10)')
        ON CONFLICT (provider_id, model_id) DO NOTHING
        """
    )

    # ── 3. Opus 4.7 / 4.5 — correct stale $15/$75 placeholder ───────
    op.execute(
        f"""
        UPDATE model_pricing
           SET input_per_1m_usd      = 5.00,
               output_per_1m_usd     = 25.00,
               cache_read_per_1m_usd = 0.50,
               notes                 = 'Opus 4.x — real list ($5/$25) (2026-09-28)',
               updated_at            = NOW()
         WHERE provider_id = '{_ANTHRO}'
           AND model_id IN ('us.anthropic.claude-opus-4-7',
                            'us.anthropic.claude-opus-4-5-20251101-v1:0')
           AND input_per_1m_usd = 15.00
        """
    )


def downgrade() -> None:
    # Restore the pre-fix placeholder rates (best-effort; Sonnet 5.5 rows are
    # left in place — a DELETE could drop an operator-edited row).
    op.execute(
        f"""
        UPDATE model_pricing
           SET input_per_1m_usd       = 15.00,
               output_per_1m_usd      = 75.00,
               cache_read_per_1m_usd  = 1.50,
               cache_write_per_1m_usd = 0,
               updated_at             = NOW()
         WHERE provider_id = '{_ANTHRO}'
           AND model_id IN ('global.anthropic.claude-opus-5-5',
                            'anthropic.claude-opus-5-5')
        """
    )
    op.execute(
        f"""
        UPDATE model_pricing
           SET input_per_1m_usd      = 15.00,
               output_per_1m_usd     = 75.00,
               cache_read_per_1m_usd = 1.50,
               updated_at            = NOW()
         WHERE provider_id = '{_ANTHRO}'
           AND model_id IN ('us.anthropic.claude-opus-4-7',
                            'us.anthropic.claude-opus-4-5-20251101-v1:0')
        """
    )
