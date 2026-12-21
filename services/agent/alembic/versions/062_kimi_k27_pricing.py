"""062_kimi_k27_pricing — real Kimi K2.7-code rates + HighSpeed variant

Adds `model_pricing` rows for the Moonshot direct Kimi K2.7 line, which
was missing from migration 054 (it predates the K2.7 release):

  kimi-k2.7-code            $0.95 in / $4.00 out / $0.19 cache per 1M
  kimi-k2.7-code-highspeed  same (HighSpeed price not published; shares
                            the same API contract — refresh on invoice)

Rate CONFIRMED 2026-06-22 against platform.kimi.ai + tokencost. Until
now K2.7-code calls had no model_pricing row, so the admin cost report
fell back to the Sonnet default ($3/$15) — over-reporting every
spec_gen / design_analysis / execution call on Kimi by ~3-10×. The
runtime cost map (cost/pricing.py) and the db.py seed carry the same
real rate; this migration brings the LIVE table in line.

Temperature, output-limit, provider routing and stage-models validation
already handle K2.7-code (and -highspeed) via substring rules — see
_safe_temperature (temp=1), model_out_limit (128K) and the kimi→
moonshot_direct family map. This migration is pricing-only.

`ON CONFLICT (provider_id, model_id) DO NOTHING` preserves any
admin-edited rate.

Revision ID: 062
Revises: 061
"""
from alembic import op

revision = "062"
down_revision = "061"
branch_labels = None
depends_on = None


_MOONSHOT_DIRECT = "moonshot_direct"


def upgrade() -> None:
    op.execute(f"""
        INSERT INTO model_pricing
            (provider_id, model_id, provider, input_per_1m_usd, output_per_1m_usd, cache_read_per_1m_usd, notes)
        VALUES
            ('{_MOONSHOT_DIRECT}', 'kimi-k2.7-code',           'openai_compatible', 0.95, 4.00, 0.19, 'Kimi K2.7-code (thinking; temp=1; real rate platform.kimi.ai 2026-06-22)'),
            ('{_MOONSHOT_DIRECT}', 'kimi-k2.7-code-highspeed', 'openai_compatible', 0.95, 4.00, 0.19, 'Kimi K2.7-code HighSpeed (faster; same API contract; price unpublished — mirrors standard, refresh on invoice)')
        ON CONFLICT (provider_id, model_id) DO NOTHING
    """)


def downgrade() -> None:
    op.execute(
        f"DELETE FROM model_pricing WHERE provider_id = '{_MOONSHOT_DIRECT}' "
        "AND model_id IN ('kimi-k2.7-code', 'kimi-k2.7-code-highspeed')"
    )
