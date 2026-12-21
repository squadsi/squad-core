"""077_code_embedding_file_hashes — per-file content hash for vector re-index skip

Founder-reported live (2026-07-20 ~19:40Z): every re-index still ran a long
"vectors" phase — indexer/vectors.index_file DELETEs the file's chunks and
re-embeds every chunk via Titan on EVERY pass, with no unchanged check.
Measured: 120 files → 119s where clone=2.7s and code-index=0.4s; the rest
was chunk re-embedding of files that had not changed. Same waste class as
the atlas identity-embed skip shipped earlier today (#224).

This table stores one md5 per (project, file); index_file skips the whole
delete+embed cycle when the stored hash matches the current content.
Additive + idempotent.

Revision ID: 077
Revises: 076
"""
from alembic import op

revision = "077"
down_revision = "076"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS code_embedding_files (
            project_id  TEXT NOT NULL,
            file_path   TEXT NOT NULL,
            content_md5 TEXT NOT NULL,
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (project_id, file_path)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS code_embedding_files")
