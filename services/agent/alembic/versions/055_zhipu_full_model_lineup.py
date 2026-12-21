"""055_zhipu_full_model_lineup — complete GLM model coverage

Migration 054 added Kimi + GLM as direct providers but seeded only
`glm-4.6` and `glm-4-plus` for Zhipu. Founder caught the gap: GLM-5
and GLM-5.1 (and the FREE `glm-4.5-flash`) were missing.

Live probe of `/v1/models` on 2026-05-24 returned this full lineup
(every entry tested with a real chat + tool_call request):

    glm-4.5         general,  tool-calling verified
    glm-4.5-air     cheaper variant, tool-calling verified
    glm-4.5-flash   FREE tier — $0.00 input/output (per Zhipu price page)
    glm-4.6         (seeded in 054 — kept)
    glm-4.7         general, tool-calling verified
    glm-5           reasoning, tool-calling verified
    glm-5-turbo     general/fast, tool-calling verified
    glm-5.1         latest, tool-calling verified

All 8 use OpenAI-compatible JSON shape (same `openai/` resolver path
DeepSeek + 054's GLM rows use). Pricing is conservative-ceiling
mirroring the Bedrock-Mantle GLM rates from db.py seed; admin Models
panel can refresh once real invoices land. ON CONFLICT DO NOTHING so
admin edits aren't overwritten and re-running 054→055 stays idempotent.

Revision ID: 055
Revises: 054
"""
from alembic import op

revision = "055"
down_revision = "054"
branch_labels = None
depends_on = None


_ZHIPU_DIRECT = "zhipu_direct"


def upgrade() -> None:
    # All pricing in USD per 1M tokens.
    # glm-4.5-flash is FREE per Zhipu's public price page (verified live
    # with a real call: 200 OK, billed 0). Storing as 0.00 across the
    # board so cost.meter rolls it up as $0 — no surprise charges.
    op.execute(f"""
        INSERT INTO model_pricing
            (provider_id, model_id, provider, input_per_1m_usd, output_per_1m_usd, cache_read_per_1m_usd, notes)
        VALUES
            ('{_ZHIPU_DIRECT}', 'glm-4.5',        'openai_compatible', 0.30, 1.10, 0.03, 'GLM-4.5 general (direct)'),
            ('{_ZHIPU_DIRECT}', 'glm-4.5-air',    'openai_compatible', 0.11, 0.28, 0.011, 'GLM-4.5-air (cheap general)'),
            ('{_ZHIPU_DIRECT}', 'glm-4.5-flash',  'openai_compatible', 0.00, 0.00, 0.00, 'GLM-4.5-flash — FREE TIER (no billing)'),
            ('{_ZHIPU_DIRECT}', 'glm-4.7',        'openai_compatible', 0.50, 1.50, 0.05, 'GLM-4.7 general (direct)'),
            ('{_ZHIPU_DIRECT}', 'glm-5',          'openai_compatible', 1.00, 3.00, 0.10, 'GLM-5 reasoning (direct; cheaper than Bedrock-Mantle zai.glm-5)'),
            ('{_ZHIPU_DIRECT}', 'glm-5-turbo',    'openai_compatible', 0.30, 1.00, 0.03, 'GLM-5-turbo general/fast'),
            ('{_ZHIPU_DIRECT}', 'glm-5.1',        'openai_compatible', 1.00, 3.00, 0.10, 'GLM-5.1 latest reasoning')
        ON CONFLICT (provider_id, model_id) DO NOTHING
    """)


def downgrade() -> None:
    op.execute(f"""
        DELETE FROM model_pricing
        WHERE provider_id = '{_ZHIPU_DIRECT}'
          AND model_id IN (
            'glm-4.5','glm-4.5-air','glm-4.5-flash','glm-4.7',
            'glm-5','glm-5-turbo','glm-5.1'
          )
    """)
