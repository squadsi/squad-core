"""049_fix_atlas_nova_model_id — re-seed Atlas Nova with us. prefix

Migration 048 seeded `amazon.nova-lite-v1:0` for the three Atlas stages
(atlas_summary, atlas_clustering, atlas_glossary). Bedrock rejects that
ID for on-demand throughput; Nova in us-east-1 is invoked via the
cross-region inference profile `us.amazon.nova-lite-v1:0`. Result:
every Atlas priority-1 call hit Bedrock with the wrong ID, fell
through to priority-2 Haiku 4.5 immediately, and the "13x cheaper than
Haiku" win 048 was written for never materialized.

Other fleet seeds already use the `us.` prefix for cross-region models
(`us.anthropic.claude-sonnet-4-6`, etc.). This migration aligns Atlas
priority-1 with that convention by UPDATEing the existing rows in
place. The fallback chain (priority 2 = Haiku, priority 3 = Sonnet)
stays unchanged — only priority 1 model_id is corrected.

Idempotent: `ON CONFLICT` not needed because we're UPDATEing existing
rows by (stage, priority). Operator-edited rows on these stages are
preserved if their model_id is anything OTHER than the broken
`amazon.nova-lite-v1:0` (the UPDATE's WHERE clause guards that).

Revision ID: 049
Revises: 048
"""
from alembic import op

revision = "049"
down_revision = "048"
branch_labels = None
depends_on = None

_BROKEN = "amazon.nova-lite-v1:0"
_FIXED = "us.amazon.nova-lite-v1:0"
_STAGES = ("atlas_summary", "atlas_clustering", "atlas_glossary")


def upgrade() -> None:
    stage_list = ", ".join(f"'{s}'" for s in _STAGES)
    op.execute(f"""
        UPDATE stage_model_config
           SET model_id = '{_FIXED}',
               notes = 'primary — Nova Lite (us. cross-region inference profile)',
               updated_at = NOW()
         WHERE stage IN ({stage_list})
           AND priority = 1
           AND model_id = '{_BROKEN}'
    """)


def downgrade() -> None:
    stage_list = ", ".join(f"'{s}'" for s in _STAGES)
    op.execute(f"""
        UPDATE stage_model_config
           SET model_id = '{_BROKEN}',
               notes = 'primary — Nova Lite (13x cheaper than Haiku)',
               updated_at = NOW()
         WHERE stage IN ({stage_list})
           AND priority = 1
           AND model_id = '{_FIXED}'
    """)
