"""074_sonnet5_july_bill_rates — refine Sonnet 5 rates from the July bill

The founder's cumulative AWS Bedrock Marketplace bill through 2026-07-13
("Claude Sonnet 5 (Amazon Bedrock Edition)", us-east-1, total $56.64) gives
much larger samples than the 2026-07-09 invoice and pins the real rates:

    component     billed                      rate        073 had    delta
    cache read    53.423M tok → $11.75        $0.220/1M   $0.221     ≈0
    cache write    6.732M tok → $18.51        $2.750/1M   $2.744     +0.2%
    input          0.611M tok → $1.34         $2.20/1M    $2.00      +10%
    output         2.277M tok → $25.04        $11.00/1M   $11.04     -0.4%

The input correction is the real finding: $2.20/1M, not $2.00. The internal
consistency is exact — cache read $0.22 = 10% × $2.20 and cache write
$2.75 = 125% × $2.20 (the standard Anthropic multipliers), which the 073
rates never satisfied against ANY input price (2.744/2.00 = an awkward
1.372×). The 07-09 invoice's $2.00 was the public list price, and the
~10% Bedrock-Marketplace markup that 073's header flagged for the other
components applies to input too.

Corrects the LIVE row(s) for both model_id spellings + INSERT safety net,
same shape as 073.

Revision ID: 074
Revises: 073
"""
from alembic import op

revision = "074"
down_revision = "073"
branch_labels = None
depends_on = None

_ANTHRO = "bedrock_anthropic_classic"
_IN = 2.20
_OUT = 11.00
_CACHE_READ = 0.22
_CACHE_WRITE = 2.75
_NOTE = ("Sonnet 5 — cumulative Bedrock-Marketplace bill through 2026-07-13: "
         "in $2.20, out $11.00, cache_read $0.22 (10%), cache_write $2.75 (125%)")


def upgrade() -> None:
    op.execute(
        f"""
        UPDATE model_pricing
           SET input_per_1m_usd       = {_IN},
               output_per_1m_usd      = {_OUT},
               cache_read_per_1m_usd  = {_CACHE_READ},
               cache_write_per_1m_usd = {_CACHE_WRITE},
               notes                  = '{_NOTE}',
               updated_at             = NOW()
         WHERE provider_id = '{_ANTHRO}'
           AND model_id IN ('anthropic.claude-sonnet-5',
                            'us.anthropic.claude-sonnet-5')
        """
    )
    op.execute(
        f"""
        INSERT INTO model_pricing
            (provider_id, model_id, provider, input_per_1m_usd,
             output_per_1m_usd, cache_read_per_1m_usd,
             cache_write_per_1m_usd, notes)
        VALUES
            ('{_ANTHRO}', 'us.anthropic.claude-sonnet-5', 'bedrock',
             {_IN}, {_OUT}, {_CACHE_READ}, {_CACHE_WRITE}, '{_NOTE}'),
            ('{_ANTHRO}', 'anthropic.claude-sonnet-5', 'bedrock',
             {_IN}, {_OUT}, {_CACHE_READ}, {_CACHE_WRITE}, '{_NOTE}')
        ON CONFLICT (provider_id, model_id) DO NOTHING
        """
    )


def downgrade() -> None:
    # Revert to the 073 rates (the 2026-07-09 invoice derivation).
    op.execute(
        f"""
        UPDATE model_pricing
           SET input_per_1m_usd       = 2.00,
               output_per_1m_usd      = 11.04,
               cache_read_per_1m_usd  = 0.221,
               cache_write_per_1m_usd = 2.744,
               notes                  = 'Sonnet 5 — REAL Bedrock-Marketplace invoice (2026-07-09)',
               updated_at             = NOW()
         WHERE provider_id = '{_ANTHRO}'
           AND model_id IN ('anthropic.claude-sonnet-5',
                            'us.anthropic.claude-sonnet-5')
        """
    )
