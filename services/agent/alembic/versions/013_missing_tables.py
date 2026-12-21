"""013_missing_tables

Adds missing tables and columns that were created at runtime but not in migrations.

Revision ID: 013
Revises: 012
"""
from alembic import op
from sqlalchemy import text

revision = '013'
down_revision = '012'
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()

    conn.execute(text("""
    CREATE TABLE IF NOT EXISTS classification_corrections (
        id SERIAL PRIMARY KEY,
        tenant_id TEXT,
        workspace_id TEXT,
        query_text TEXT NOT NULL,
        corrected_project_id TEXT NOT NULL,
        confidence FLOAT DEFAULT 1.0,
        created_at TIMESTAMPTZ DEFAULT NOW()
    )
    """))

    conn.execute(text("""
    CREATE TABLE IF NOT EXISTS lifecycle_nodes (
        id SERIAL PRIMARY KEY,
        tenant_id TEXT,
        workspace_id TEXT,
        project_id TEXT,
        node_type TEXT,
        name TEXT,
        file_path TEXT,
        metadata JSONB DEFAULT '{}',
        created_at TIMESTAMPTZ DEFAULT NOW()
    )
    """))

    conn.execute(text("""
    CREATE TABLE IF NOT EXISTS lifecycle_edges (
        id SERIAL PRIMARY KEY,
        tenant_id TEXT,
        workspace_id TEXT,
        source_node_id INTEGER,
        target_node_id INTEGER,
        edge_type TEXT,
        metadata JSONB DEFAULT '{}',
        created_at TIMESTAMPTZ DEFAULT NOW()
    )
    """))

    conn.execute(text("""
    CREATE TABLE IF NOT EXISTS lifecycle_chains (
        id SERIAL PRIMARY KEY,
        tenant_id TEXT,
        workspace_id TEXT,
        feature_name TEXT,
        chain JSONB DEFAULT '[]',
        confidence FLOAT DEFAULT 0.5,
        validated_by_tasks TEXT[] DEFAULT '{}',
        created_at TIMESTAMPTZ DEFAULT NOW()
    )
    """))

    # Add missing columns to v2_sessions
    conn.execute(text("ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS linked_tasks TEXT[] DEFAULT '{}'"))
    conn.execute(text("ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS files_changed TEXT[] DEFAULT '{}'"))
    conn.execute(text("ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS roi_data JSONB DEFAULT '{}'"))
    conn.execute(text("ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS pinned_sha TEXT"))
    conn.execute(text("ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS reviewer_phone TEXT"))
    conn.execute(text("ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS context_summary TEXT"))
    conn.execute(text("ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS project_detection JSONB"))
    conn.execute(text("ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS project_id TEXT"))
    conn.execute(text("ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS task_id TEXT"))
    conn.execute(text("ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS messages JSONB DEFAULT '[]'"))
    conn.execute(text("ALTER TABLE v2_sessions ADD COLUMN IF NOT EXISTS data JSONB DEFAULT '{}'"))


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS lifecycle_chains")
    op.execute("DROP TABLE IF EXISTS lifecycle_edges")
    op.execute("DROP TABLE IF EXISTS lifecycle_nodes")
    op.execute("DROP TABLE IF EXISTS classification_corrections")
