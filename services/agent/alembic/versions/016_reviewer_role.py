"""016_reviewer_role

Add project-scoped "reviewer" role support.
- Index on memberships(project_id, role) for fast reviewer lookups
- Migrate any legacy "reviewer" values to "senior_reviewer" before introducing the new meaning

Revision ID: 016
Revises: 015
"""
from alembic import op
from sqlalchemy import text

revision = '016'
down_revision = '015'
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()

    # Migrate legacy "reviewer" to "senior_reviewer" BEFORE we redefine "reviewer"
    # Old system had reviewer → senior_reviewer migration in code; now make it permanent in DB
    conn.execute(text(
        "UPDATE users SET role = 'senior_reviewer' WHERE role = 'reviewer'"
    ))
    conn.execute(text(
        "UPDATE memberships SET role = 'senior_reviewer' WHERE role = 'reviewer'"
    ))

    # Index for fast project-reviewer lookups
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS idx_memberships_project_role ON memberships(project_id, role)"
    ))


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_memberships_project_role")
