"""061_stage_model_presets — named model presets for stage_model_config

Operator quality-of-life: testing models means re-pointing every stage in
`stage_model_config` one by one. A preset is a NAMED snapshot of all stages'
(priority → model) rows. Save the current config as e.g. "deep", tune another
way, then `apply_preset("deep")` flips EVERY stage back at once.

Mirrors stage_model_config columns (incl. provider_id, so applying a preset
restores the exact resolver routing — no re-deriving, no 131-rows-of-empty-
provider_id class of bug). Operator-global (no tenant scope), same as
stage_model_config. Additive + idempotent.
"""
from alembic import op

revision = "061"
down_revision = "060"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS stage_model_presets (
            id          SERIAL PRIMARY KEY,
            preset_name TEXT NOT NULL,
            stage       TEXT NOT NULL,
            priority    INTEGER NOT NULL,
            model_id    TEXT NOT NULL,
            provider    TEXT NOT NULL DEFAULT 'bedrock',
            provider_id TEXT,
            enabled     BOOLEAN NOT NULL DEFAULT TRUE,
            notes       TEXT,
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT stage_model_presets_unique
                UNIQUE (preset_name, stage, priority),
            CONSTRAINT stage_model_presets_priority_range
                CHECK (priority BETWEEN 1 AND 10)
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_stage_model_presets_name "
        "ON stage_model_presets (preset_name, stage, priority)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS stage_model_presets")
