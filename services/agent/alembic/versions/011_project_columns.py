"""011_project_columns

Adds missing columns to projects table.

Revision ID: 011
Revises: 010
"""
from alembic import op

revision = '011'
down_revision = '010'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    ALTER TABLE projects ADD COLUMN IF NOT EXISTS domain_urls TEXT[] DEFAULT '{}';
    ALTER TABLE projects ADD COLUMN IF NOT EXISTS allowed_tools TEXT[] DEFAULT '{}';
    ALTER TABLE projects ADD COLUMN IF NOT EXISTS requires_approval TEXT[] DEFAULT '{}';
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE projects DROP COLUMN IF EXISTS domain_urls;
    ALTER TABLE projects DROP COLUMN IF EXISTS allowed_tools;
    ALTER TABLE projects DROP COLUMN IF EXISTS requires_approval;
    """)
