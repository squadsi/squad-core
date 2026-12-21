"""037_seed_remaining_stage_models — seed the 9 stages migration 030 left empty

Migration 030 introduced `stage_model_config` as the single source of
truth for per-stage model ordering, but only seeded `spec_generation`.
The other 9 valid stages — analysis, planning, execution, exploration,
classification, metadata, routing, validation, escalation — had no
rows, so the resolver in claude_runner._get_litellm_model() fell
through to the legacy `_MODEL_PLANS` dict + `MODEL_PLAN` env var for
those stages, defeating the point of the unification.

This migration seeds every remaining stage with the same priority
chain operator approved for spec_generation:

    1. us.anthropic.claude-sonnet-4-6   (Sonnet 4.6 [1M])
    2. zai.glm-5                         (GLM 5)
    3. deepseek.v3.2                     (DeepSeek V3.2)
    4. qwen.qwen3-vl-235b-a22b           (Qwen3 VL 235B)

All four run on Bedrock (Marketplace for the non-Anthropic three) so
provider stays "bedrock" everywhere — single credential surface,
single resolver path. Operators can override per stage from the admin
Models panel after deploy; ON CONFLICT DO NOTHING preserves any rows
that already exist (e.g., spec_generation seeded by 030, or operator
edits made between 030 and 037).

Revision ID: 037
Revises: 036
"""
from alembic import op

revision = "037"
down_revision = "036"
branch_labels = None
depends_on = None

_SONNET_46 = "us.anthropic.claude-sonnet-4-6"
_GLM_5 = "zai.glm-5"
_DEEPSEEK = "deepseek.v3.2"
_QWEN_VL_235B = "qwen.qwen3-vl-235b-a22b"

_STAGES = (
    "analysis",
    "planning",
    "execution",
    "exploration",
    "classification",
    "metadata",
    "routing",
    "validation",
    "escalation",
)


def upgrade() -> None:
    values_sql = ",\n            ".join(
        f"('{stage}', {priority}, '{model}', 'bedrock', '{note}')"
        for stage in _STAGES
        for priority, model, note in (
            (1, _SONNET_46, "primary - Sonnet 4.6 [1M]"),
            (2, _GLM_5, "secondary - GLM 5"),
            (3, _DEEPSEEK, "tertiary - DeepSeek V3.2"),
            (4, _QWEN_VL_235B, "quaternary - Qwen3 VL 235B"),
        )
    )
    op.execute(
        f"""
        INSERT INTO stage_model_config (stage, priority, model_id, provider, notes)
        VALUES
            {values_sql}
        ON CONFLICT (stage, priority) DO NOTHING
        """
    )


def downgrade() -> None:
    stage_list = ", ".join(f"'{s}'" for s in _STAGES)
    op.execute(
        f"DELETE FROM stage_model_config WHERE stage IN ({stage_list})"
    )
