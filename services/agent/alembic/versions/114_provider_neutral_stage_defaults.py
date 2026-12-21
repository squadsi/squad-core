"""114_provider_neutral_stage_defaults — no hosted (Bedrock) stage defaults.

The upstream seeds (030 / 037 / 048 / 051 ...) point every pipeline stage at
Bedrock models. squad-core disables the Bedrock providers (113), so those rows
only produced "API key missing for provider bedrock" errors. This migration
removes stage_model_config rows whose provider is a DISABLED Bedrock provider
(rows the operator re-enabled or pointed elsewhere are kept), leaving the
stages unconfigured: the resolver raises ModelNotConfigured ("pick a preset")
until the operator runs

    python -m tools.first_run preset apply <cheapest|best-quality|all-chinese|fully-local>

(model_presets/presets.json) or picks models in Admin -> Models. Setup status
stays incomplete until every required stage has a usable model.

Idempotent. downgrade() cannot restore the removed hosted rows (no-op).
"""
from alembic import op
from sqlalchemy import text

revision = "114"
down_revision = "113"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(text(
        "DELETE FROM stage_model_config s USING llm_providers p "
        "WHERE s.provider_id = p.provider_id AND p.kind IN ('bedrock', 'bedrock_mantle') AND p.enabled = FALSE"))
    bind.execute(text(
        "DELETE FROM stage_model_config WHERE provider_id IS NULL AND provider IN ('bedrock', 'bedrock_mantle')"))


def downgrade() -> None:
    pass
