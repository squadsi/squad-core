"""054_moonshot_zhipu_direct — add Kimi (Moonshot) + GLM (Zhipu) direct providers

Adds two new rows to `llm_providers` (both `kind=openai_compatible`,
mirroring the existing `deepseek_direct` pattern from migration 053):

  moonshot_direct
    api_base    = https://api.moonshot.ai/v1   (international platform)
    api_key_env = MOONSHOT_API_KEY
    Notes:
      - Kimi K2.5 / K2.6 require `temperature == 1` (server rejects
        anything else with HTTP 400). Already handled by
        `_safe_temperature(model)` in claude_runner.py — the existing
        `"kimi-k2" in model` substring rule applies to both the
        Bedrock-Mantle ids AND the direct ids since the resolver
        keeps the model id in the `openai/kimi-k2.X` form.
      - moonshot-v1-* series accepts any temperature.
      - Tool calling: OpenAI-shape `tool_calls` array verified live.
      - JSON-structured output: `response_format: json_object` verified.

  zhipu_direct
    api_base    = https://open.bigmodel.cn/api/paas/v4   (Z.AI / Zhipu)
    api_key_env = ZHIPU_API_KEY
    Notes:
      - glm-4.6 is the current reasoning model (carries reasoning_tokens
        in usage); glm-4-plus is the cheaper general-purpose model.
      - Tool calling: OpenAI-shape verified live.
      - JSON-structured output: verified.

Seeds `model_pricing` with conservative defaults that mirror the
existing Bedrock-Mantle rates for the same model families. Direct API
pricing is typically cheaper than Bedrock-Mantle (no AWS markup); ops
should update via the admin Models panel once a real invoice lands.
`ON CONFLICT DO NOTHING` preserves any admin-edited rates.

Revision ID: 054
Revises: 053
"""
from alembic import op

revision = "054"
down_revision = "053"
branch_labels = None
depends_on = None


_MOONSHOT_DIRECT = "moonshot_direct"
_ZHIPU_DIRECT = "zhipu_direct"


def upgrade() -> None:
    # ── 1. Provider rows ────────────────────────────────────────────
    op.execute(f"""
        INSERT INTO llm_providers
            (provider_id, kind, display_name, api_base, api_key_env, notes)
        VALUES
            ('{_MOONSHOT_DIRECT}',
             'openai_compatible',
             'Moonshot Kimi (direct API)',
             'https://api.moonshot.ai/v1',
             'MOONSHOT_API_KEY',
             'Kimi K2.6 / K2.5 / moonshot-v1-*. K2 series requires temperature=1; handled by _safe_temperature. Tool calls + JSON-structured output verified live.'),
            ('{_ZHIPU_DIRECT}',
             'openai_compatible',
             'Zhipu GLM (direct API)',
             'https://open.bigmodel.cn/api/paas/v4',
             'ZHIPU_API_KEY',
             'GLM-4.6 (reasoning) and GLM-4-plus (general). Tool calls + JSON-structured output verified live.')
        ON CONFLICT (provider_id) DO NOTHING
    """)

    # ── 2. Pricing rows ─────────────────────────────────────────────
    # Conservative ceiling — same rates as Bedrock-Mantle for the same
    # model family. Direct API is typically cheaper; admin Models panel
    # can update once real invoices land. ON CONFLICT preserves admin
    # edits.
    op.execute(f"""
        INSERT INTO model_pricing
            (provider_id, model_id, provider, input_per_1m_usd, output_per_1m_usd, cache_read_per_1m_usd, notes)
        VALUES
            -- Moonshot Kimi (direct)
            ('{_MOONSHOT_DIRECT}', 'kimi-k2.6',       'openai_compatible', 1.50, 6.00, 0.15, 'Kimi K2.6 (latest; temp=1 required)'),
            ('{_MOONSHOT_DIRECT}', 'kimi-k2.5',       'openai_compatible', 1.50, 6.00, 0.15, 'Kimi K2.5 (temp=1 required)'),
            ('{_MOONSHOT_DIRECT}', 'moonshot-v1-8k',  'openai_compatible', 0.20, 0.40, 0.02, 'Moonshot v1 (8k context, any temperature)'),
            ('{_MOONSHOT_DIRECT}', 'moonshot-v1-32k', 'openai_compatible', 0.30, 0.60, 0.03, 'Moonshot v1 (32k context)'),
            ('{_MOONSHOT_DIRECT}', 'moonshot-v1-128k','openai_compatible', 0.60, 1.20, 0.06, 'Moonshot v1 (128k context)'),
            ('{_MOONSHOT_DIRECT}', 'moonshot-v1-auto','openai_compatible', 0.30, 0.60, 0.03, 'Moonshot v1 auto-pick context size'),
            -- Zhipu GLM (direct)
            ('{_ZHIPU_DIRECT}',    'glm-4.6',         'openai_compatible', 1.00, 3.00, 0.10, 'GLM-4.6 reasoning (direct; cheaper than Bedrock-Mantle glm-5)'),
            ('{_ZHIPU_DIRECT}',    'glm-4-plus',      'openai_compatible', 0.50, 1.50, 0.05, 'GLM-4-plus general (direct)')
        ON CONFLICT (provider_id, model_id) DO NOTHING
    """)


def downgrade() -> None:
    op.execute(f"DELETE FROM model_pricing WHERE provider_id IN ('{_MOONSHOT_DIRECT}', '{_ZHIPU_DIRECT}')")
    op.execute(f"DELETE FROM llm_providers WHERE provider_id IN ('{_MOONSHOT_DIRECT}', '{_ZHIPU_DIRECT}')")
