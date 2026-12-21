"""040_index_meta_delta — track last_indexed_sha + branch for delta re-index

Founder ask 2026-05-11: "when user clicks on re-index, it goes all the way
from scratch ? why not check for updates"

Full re-index of a 3000-file repo re-embeds every file via Gemini (~$0.55
per pass) even when only 2 files changed. With these two columns the
scanner can compute `git diff --name-only <last_sha>..HEAD` and only
re-process changed paths. ~50x cheaper and faster for normal commits.

Tradeoffs handled in scanner.py:index_repo:
  1. last_sha missing → full rebuild (first run, or pre-migration data)
  2. last_branch != current_branch → full rebuild (branch switch needs
     a clean reset; mixed deltas across branches corrupt the index)
  3. force_full=True parameter → operator override when index is
     suspected corrupt
  + safety: if `git diff` errors (eg last_sha not in shallow clone),
    scanner falls back to full rebuild rather than producing a partial
    state.
"""
from alembic import op


revision = "040"
down_revision = "039"
branch_labels = None
depends_on = None


def upgrade():
    # Both `code_index` and `index_meta` are created lazily by
    # indexer/scanner.py at runtime — alembic never owned their schema.
    # On a fresh DB (CI, new tenant onboarding), alembic runs before any
    # scanner code touches the DB, so any subsequent ALTERs would fail
    # with UndefinedTable. Create both tables here as no-op-if-exists
    # guards, then add the new columns. Schemas mirror
    # indexer/scanner.py:init_schema (kept in sync 2026-05-15).
    #
    # 041 then layers tenant_id NOT NULL + indexes on top.
    op.execute("""
        CREATE TABLE IF NOT EXISTS code_index (
            id SERIAL PRIMARY KEY,
            tenant_id TEXT,
            project_id VARCHAR(255) NOT NULL,
            repo_name VARCHAR(255) NOT NULL,
            file_path TEXT NOT NULL,
            content TEXT,
            search_vector tsvector,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_code_project_repo
        ON code_index(project_id, repo_name)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_code_search
        ON code_index USING GIN(search_vector)
    """)
    op.execute("""
        CREATE TABLE IF NOT EXISTS index_meta (
            tenant_id TEXT,
            project_id VARCHAR(255),
            repo_name VARCHAR(255),
            full_repo TEXT,
            indexed_at TIMESTAMP,
            file_count INTEGER,
            PRIMARY KEY (project_id, repo_name)
        )
    """)
    op.execute("ALTER TABLE index_meta ADD COLUMN IF NOT EXISTS last_indexed_sha TEXT")
    op.execute("ALTER TABLE index_meta ADD COLUMN IF NOT EXISTS last_indexed_branch TEXT")


def downgrade():
    op.execute("ALTER TABLE index_meta DROP COLUMN IF EXISTS last_indexed_sha")
    op.execute("ALTER TABLE index_meta DROP COLUMN IF EXISTS last_indexed_branch")
