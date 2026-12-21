"""012_pgvector_search

Adds code_embeddings table for semantic search and search_cache table.
pgvector is optional — uses TEXT column if extension not available.

Revision ID: 012
Revises: 011
"""
from alembic import op
from sqlalchemy import text

revision = '012'
down_revision = '011'
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    result = conn.execute(text(
        "SELECT EXISTS(SELECT 1 FROM pg_available_extensions WHERE name = 'vector')"
    ))
    has_pgvector = result.scalar()

    if has_pgvector:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(text("""
        CREATE TABLE IF NOT EXISTS code_embeddings (
            id SERIAL PRIMARY KEY,
            project_id TEXT NOT NULL,
            repo_name TEXT NOT NULL DEFAULT '',
            file_path TEXT NOT NULL,
            chunk_index INTEGER NOT NULL DEFAULT 0,
            snippet TEXT,
            embedding vector(768),
            created_at TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(project_id, file_path, chunk_index)
        )
        """))
    else:
        conn.execute(text("""
        CREATE TABLE IF NOT EXISTS code_embeddings (
            id SERIAL PRIMARY KEY,
            project_id TEXT NOT NULL,
            repo_name TEXT NOT NULL DEFAULT '',
            file_path TEXT NOT NULL,
            chunk_index INTEGER NOT NULL DEFAULT 0,
            snippet TEXT,
            embedding TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE(project_id, file_path, chunk_index)
        )
        """))

    conn.execute(text("""
    CREATE INDEX IF NOT EXISTS idx_emb_project
        ON code_embeddings(project_id)
    """))

    conn.execute(text("""
    CREATE TABLE IF NOT EXISTS search_cache (
        cache_key TEXT PRIMARY KEY,
        result JSONB NOT NULL,
        created_at TIMESTAMPTZ DEFAULT NOW(),
        expires_at TIMESTAMPTZ DEFAULT NOW() + INTERVAL '1 hour'
    )
    """))

    conn.execute(text("""
    CREATE INDEX IF NOT EXISTS idx_cache_expires
        ON search_cache(expires_at)
    """))


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS search_cache")
    op.execute("DROP TABLE IF EXISTS code_embeddings")
    op.execute("DROP EXTENSION IF EXISTS vector")
