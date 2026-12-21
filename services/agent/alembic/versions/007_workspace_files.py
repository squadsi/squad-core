"""007_workspace_files

Stores workspace context files (CLAUDE.md, SKILLS.md, etc.) in PostgreSQL
instead of the filesystem. Enables stateless Docker deployments.

Revision ID: 007
Revises: 006
"""
from alembic import op

revision = '007'
down_revision = '006'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE IF NOT EXISTS workspace_files (
        id TEXT PRIMARY KEY DEFAULT gen_random_uuid()::text,
        tenant_id TEXT NOT NULL,
        scope TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        repo_name TEXT DEFAULT '',
        file_name TEXT NOT NULL,
        content TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMPTZ DEFAULT NOW(),
        updated_at TIMESTAMPTZ DEFAULT NOW(),
        UNIQUE(tenant_id, scope, scope_id, repo_name, file_name)
    );

    CREATE INDEX IF NOT EXISTS idx_wf_lookup
        ON workspace_files(tenant_id, scope, scope_id, file_name);

    CREATE INDEX IF NOT EXISTS idx_wf_scope
        ON workspace_files(scope, scope_id);
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS workspace_files")
