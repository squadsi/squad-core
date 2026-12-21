"""020_v2_sprints — Sprint table for /feature command

A sprint breaks one feature into multiple user stories.
Each story becomes a /task with its own session + spec.

Revision ID: 020
Revises: 019
"""
from alembic import op

revision = "020"
down_revision = "019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE IF NOT EXISTS v2_sprints (
        id               TEXT PRIMARY KEY,
        session_id       TEXT NOT NULL,
        workspace_id     TEXT DEFAULT '',
        tenant_id        TEXT DEFAULT '',
        feature_text     TEXT DEFAULT '',
        stories          JSONB DEFAULT '[]'::jsonb,
        state            TEXT DEFAULT 'breaking_down',
        current_story_idx INTEGER DEFAULT 0,
        cost_summary     JSONB DEFAULT '{}'::jsonb,
        created_at       TIMESTAMPTZ DEFAULT NOW(),
        updated_at       TIMESTAMPTZ DEFAULT NOW(),
        completed_at     TIMESTAMPTZ
    );
    CREATE INDEX IF NOT EXISTS idx_v2_sprints_session ON v2_sprints(session_id);
    CREATE INDEX IF NOT EXISTS idx_v2_sprints_tenant ON v2_sprints(tenant_id);
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS v2_sprints CASCADE")
