"""014_fix_lifecycle_chains

Fix lifecycle_chains table: rename feature_name → feature, add missing supporting_files column.

Revision ID: 014
Revises: 013
"""
from alembic import op
from sqlalchemy import text

revision = '014'
down_revision = '013'
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()

    # Rename feature_name → feature (code expects "feature" everywhere)
    conn.execute(text("""
    DO $$
    BEGIN
        IF EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'lifecycle_chains' AND column_name = 'feature_name'
        ) AND NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'lifecycle_chains' AND column_name = 'feature'
        ) THEN
            ALTER TABLE lifecycle_chains RENAME COLUMN feature_name TO feature;
        END IF;
    END $$;
    """))

    # Add missing supporting_files column
    conn.execute(text(
        "ALTER TABLE lifecycle_chains ADD COLUMN IF NOT EXISTS supporting_files TEXT[] DEFAULT '{}'"
    ))


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("""
    DO $$
    BEGIN
        IF EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'lifecycle_chains' AND column_name = 'feature'
        ) THEN
            ALTER TABLE lifecycle_chains RENAME COLUMN feature TO feature_name;
        END IF;
    END $$;
    """))
    conn.execute(text(
        "ALTER TABLE lifecycle_chains DROP COLUMN IF EXISTS supporting_files"
    ))
