"""030_stage_model_config — per-stage model ordering for the production pipeline

Replaces the multi-plan concept (_MODEL_PLANS dict in claude_runner.py)
with a DB-backed table. Operators set the model order for each pipeline
stage from the admin panel without a code deploy.

Schema:
  stage       — pipeline stage name (spec_generation, analysis, planning, ...)
  priority    — 1=primary, 2=secondary, 3=tertiary, 4=quaternary
  model_id    — Bedrock model ID (or litellm-style "bedrock/<model>")
  provider    — always "bedrock" for now
  enabled     — false = skip this model in the chain
  notes       — optional operator note

All models are on Bedrock. There is no "plan" concept — one source of
truth. The existing _MODEL_PLANS dict stays as the fallback for stages
not yet configured here.

Revision ID: 030
Revises: 029
"""
from alembic import op

revision = "030"
down_revision = "029"
branch_labels = None
depends_on = None

_SONNET_46 = "us.anthropic.claude-sonnet-4-6"
_GLM_5 = "zai.glm-5"
_DEEPSEEK = "deepseek.v3.2"
_QWEN_VL_235B = "qwen.qwen3-vl-235b-a22b"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS stage_model_config (
            id SERIAL PRIMARY KEY,
            stage TEXT NOT NULL,
            priority INTEGER NOT NULL,
            model_id TEXT NOT NULL,
            provider TEXT NOT NULL DEFAULT 'bedrock',
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            notes TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT stage_model_config_unique UNIQUE (stage, priority),
            CONSTRAINT stage_model_config_stage_valid CHECK (
                stage IN (
                    'spec_generation', 'analysis', 'planning', 'execution',
                    'exploration', 'classification', 'metadata', 'routing',
                    'validation', 'escalation'
                )
            ),
            CONSTRAINT stage_model_config_priority_range CHECK (priority BETWEEN 1 AND 10)
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_stage_model_config_stage "
        "ON stage_model_config (stage, priority) WHERE enabled = TRUE"
    )

    # Seed spec_generation with the operator-approved model order.
    op.execute(
        f"""
        INSERT INTO stage_model_config (stage, priority, model_id, provider, notes)
        VALUES
            ('spec_generation', 1, '{_SONNET_46}',    'bedrock', 'primary — Sonnet 4.6 [1M]'),
            ('spec_generation', 2, '{_GLM_5}',        'bedrock', 'secondary — GLM 5'),
            ('spec_generation', 3, '{_DEEPSEEK}',     'bedrock', 'tertiary — DeepSeek V3.2'),
            ('spec_generation', 4, '{_QWEN_VL_235B}', 'bedrock', 'quaternary — Qwen3 VL 235B')
        ON CONFLICT (stage, priority) DO UPDATE SET
            model_id = EXCLUDED.model_id,
            provider = EXCLUDED.provider,
            notes = EXCLUDED.notes,
            updated_at = NOW()
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS stage_model_config")
