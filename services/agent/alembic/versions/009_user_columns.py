"""009_user_columns

Adds missing columns to users table for multi-channel identity.

Revision ID: 009
Revises: 008
"""
from alembic import op

revision = '009'
down_revision = '008'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    ALTER TABLE users ADD COLUMN IF NOT EXISTS id_type TEXT DEFAULT 'phone';
    ALTER TABLE users ADD COLUMN IF NOT EXISTS email TEXT;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS phone TEXT;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS google_id TEXT;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS wa_lid TEXT;
    ALTER TABLE users ADD COLUMN IF NOT EXISTS lang TEXT DEFAULT 'en';
    ALTER TABLE users ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'active';
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE users DROP COLUMN IF EXISTS id_type;
    ALTER TABLE users DROP COLUMN IF EXISTS email;
    ALTER TABLE users DROP COLUMN IF EXISTS phone;
    ALTER TABLE users DROP COLUMN IF EXISTS google_id;
    ALTER TABLE users DROP COLUMN IF EXISTS wa_lid;
    ALTER TABLE users DROP COLUMN IF EXISTS lang;
    ALTER TABLE users DROP COLUMN IF EXISTS status;
    """)
