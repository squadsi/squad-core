"""008_slack_columns

Adds Slack integration columns to tenants table and slack_user_map table.

Revision ID: 008
Revises: 007
"""
from alembic import op

revision = '008'
down_revision = '007'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    ALTER TABLE tenants ADD COLUMN IF NOT EXISTS slack_bot_token TEXT;
    ALTER TABLE tenants ADD COLUMN IF NOT EXISTS slack_team_id TEXT;
    ALTER TABLE tenants ADD COLUMN IF NOT EXISTS slack_connected BOOLEAN DEFAULT FALSE;
    ALTER TABLE tenants ADD COLUMN IF NOT EXISTS slack_config JSONB DEFAULT '{}';

    CREATE TABLE IF NOT EXISTS slack_user_map (
        id TEXT PRIMARY KEY DEFAULT gen_random_uuid()::text,
        slack_user_id TEXT NOT NULL,
        slack_team_id TEXT NOT NULL,
        squadcode_user_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        created_at TIMESTAMPTZ DEFAULT NOW(),
        UNIQUE(slack_user_id, slack_team_id)
    );
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE tenants DROP COLUMN IF EXISTS slack_bot_token;
    ALTER TABLE tenants DROP COLUMN IF EXISTS slack_team_id;
    ALTER TABLE tenants DROP COLUMN IF EXISTS slack_connected;
    ALTER TABLE tenants DROP COLUMN IF EXISTS slack_config;
    DROP TABLE IF EXISTS slack_user_map;
    """)
