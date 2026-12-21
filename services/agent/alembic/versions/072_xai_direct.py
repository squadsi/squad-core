"""072_xai_direct — add xAI Grok direct provider (api.x.ai/v1)

Adds one row to `llm_providers` (`kind=openai_compatible`, mirroring the
existing `deepseek_direct` / `moonshot_direct` / `zhipu_direct` pattern
from migrations 053/054):

  xai_direct
    api_base    = https://api.x.ai/v1
    api_key_env = XAI_API_KEY
    Notes:
      - OpenAI-compatible chat-completions protocol.
      - Completion, tool calls, and prompt caching (cold→warm
        cached_tokens ~99%) verified live 2026-07-09.
      - Distinct from the Bedrock-Mantle Grok path
        (`bedrock_mantle/xai.grok-4.3`) — the direct API is what the
        brain hits when stage_model_config picks provider_id='xai_direct'.

Seeds `model_pricing` with the verified xAI direct rates:
  grok-4.5  $2.00 in / $6.00 out per 1M  (500K ctx; cached input ~$0.20/1M)
  grok-4.3  $1.25 in / $2.50 out per 1M  (cached input ~$0.20/1M)

`ON CONFLICT DO NOTHING` preserves any admin-edited rows. The canonical
model→provider mapping (grok*/xai* → xai_direct) is enforced in code by
`v2/stage_models.provider_id_for_model`, so the admin PUT validator
accepts a stage_model_config row of (model_id=grok-4.5, provider_id=
xai_direct).

Revision ID: 072
Revises: 071
"""
from alembic import op

revision = "072"
down_revision = "071"
branch_labels = None
depends_on = None


_XAI_DIRECT = "xai_direct"


def upgrade() -> None:
    # ── 1. Provider row ─────────────────────────────────────────────
    op.execute(f"""
        INSERT INTO llm_providers
            (provider_id, kind, display_name, api_base, api_key_env, notes)
        VALUES
            ('{_XAI_DIRECT}',
             'openai_compatible',
             'xAI Grok (direct API)',
             'https://api.x.ai/v1',
             'XAI_API_KEY',
             'Grok 4.5 / 4.3 direct. OpenAI-compatible; tool calls + prompt caching verified live 2026-07-09. Distinct from the Bedrock-Mantle xai.grok-4.3 path.')
        ON CONFLICT (provider_id) DO NOTHING
    """)

    # ── 2. Pricing rows ─────────────────────────────────────────────
    # Verified 2026-07-09 from api.x.ai. Cached input ~$0.20/1M. ON
    # CONFLICT preserves admin edits.
    op.execute(f"""
        INSERT INTO model_pricing
            (provider_id, model_id, provider, input_per_1m_usd, output_per_1m_usd, cache_read_per_1m_usd, notes)
        VALUES
            ('{_XAI_DIRECT}', 'grok-4.5', 'openai_compatible', 2.00, 6.00, 0.20, 'Grok 4.5 (direct; 500K ctx; prompt caching ~$0.20/1M in)'),
            ('{_XAI_DIRECT}', 'grok-4.3', 'openai_compatible', 1.25, 2.50, 0.20, 'Grok 4.3 (direct; prompt caching ~$0.20/1M in)')
        ON CONFLICT (provider_id, model_id) DO NOTHING
    """)


def downgrade() -> None:
    op.execute(f"DELETE FROM model_pricing WHERE provider_id = '{_XAI_DIRECT}'")
    op.execute(f"DELETE FROM llm_providers WHERE provider_id = '{_XAI_DIRECT}'")
