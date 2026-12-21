"""017_waitlist

Add waitlist table for gating new signups.

Revision ID: 017
Revises: 016
"""
from alembic import op
from sqlalchemy import text

revision = '017'
down_revision = '016'
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    # Drop stale table if it exists without the correct schema
    conn.execute(text("DROP TABLE IF EXISTS waitlist"))
    conn.execute(text("""
    CREATE TABLE waitlist (
        id SERIAL PRIMARY KEY,
        email TEXT UNIQUE NOT NULL,
        name TEXT,
        company TEXT,
        team_size TEXT,
        use_case TEXT,
        google_id TEXT,
        status TEXT DEFAULT 'waiting',
        ref_code TEXT,
        plan TEXT DEFAULT 'free',
        created_at TIMESTAMPTZ DEFAULT NOW(),
        approved_at TIMESTAMPTZ,
        approved_by TEXT
    )
    """))
    conn.execute(text(
        "CREATE INDEX idx_waitlist_email ON waitlist(email)"
    ))
    conn.execute(text(
        "CREATE INDEX idx_waitlist_status ON waitlist(status)"
    ))


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS waitlist")
