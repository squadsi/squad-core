"""018_lifecycle_nodes_unique

Add missing unique constraint on lifecycle_nodes for ON CONFLICT upsert.
Also add missing context_reasoning/context_memory columns to status tables.

Revision ID: 018
Revises: 017
"""
from alembic import op
from sqlalchemy import text

revision = '018'
down_revision = '017'
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()

    # Add missing columns to status tables
    conn.execute(text("ALTER TABLE workspace_status ADD COLUMN IF NOT EXISTS context_reasoning TEXT DEFAULT NULL"))
    conn.execute(text("ALTER TABLE workspace_status ADD COLUMN IF NOT EXISTS context_memory TEXT DEFAULT NULL"))
    conn.execute(text("ALTER TABLE project_status ADD COLUMN IF NOT EXISTS context_reasoning TEXT DEFAULT NULL"))

    # Add missing columns to lifecycle_edges
    conn.execute(text("ALTER TABLE lifecycle_edges ADD COLUMN IF NOT EXISTS confidence FLOAT DEFAULT 0.5"))
    conn.execute(text("ALTER TABLE lifecycle_edges ADD COLUMN IF NOT EXISTS source TEXT DEFAULT 'unknown'"))
    conn.execute(text("ALTER TABLE lifecycle_edges ADD COLUMN IF NOT EXISTS evidence TEXT DEFAULT ''"))

    # Deduplicate existing rows before adding constraint
    conn.execute(text("""
    DELETE FROM lifecycle_nodes a
    USING lifecycle_nodes b
    WHERE a.id < b.id
      AND a.tenant_id = b.tenant_id
      AND a.project_id = b.project_id
      AND a.node_type = b.node_type
      AND a.name = b.name
    """))

    conn.execute(text("""
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint WHERE conname = 'lifecycle_nodes_tenant_project_type_name_key'
        ) THEN
            ALTER TABLE lifecycle_nodes
            ADD CONSTRAINT lifecycle_nodes_tenant_project_type_name_key
            UNIQUE (tenant_id, project_id, node_type, name);
        END IF;
    END $$;
    """))


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("""
    ALTER TABLE lifecycle_nodes
    DROP CONSTRAINT IF EXISTS lifecycle_nodes_tenant_project_type_name_key
    """))
