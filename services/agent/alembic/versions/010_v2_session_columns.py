"""010_v2_session_columns

Adds missing columns to v2_sessions for multi-channel and shadow sessions.

Revision ID: 010
Revises: 009
"""
from alembic import op

revision = '010'
down_revision = '009'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS owner_phone TEXT;
    ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS contributors TEXT[] DEFAULT '{}';
    ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS parent_session_id TEXT;
    ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS thread_ts TEXT;
    ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS channel TEXT DEFAULT 'whatsapp';
    ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS chat_id TEXT;
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE v2_sessions DROP COLUMN IF EXISTS owner_phone;
    ALTER TABLE v2_sessions DROP COLUMN IF EXISTS contributors;
    ALTER TABLE v2_sessions DROP COLUMN IF EXISTS parent_session_id;
    ALTER TABLE v2_sessions DROP COLUMN IF EXISTS thread_ts;
    ALTER TABLE v2_sessions DROP COLUMN IF EXISTS channel;
    ALTER TABLE v2_sessions DROP COLUMN IF EXISTS chat_id;
    """)
