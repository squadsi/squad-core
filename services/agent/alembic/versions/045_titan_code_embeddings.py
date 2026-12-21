"""migrate code_embeddings from Gemini (768-dim) to Bedrock Titan (1024-dim)

Founder rule (feedback_bedrock_only.md): every LLM/embedding call goes
through AWS Bedrock. The legacy `indexer/vectors.py` was still on
Google Gemini embeddings (gemini-embedding-001 → 768-dim via MRL)
since the initial commit; it hit Google's monthly billing cap on
2026-05-17 and crashed every code-embedding write fleet-wide.

This migration drops the vector(768) `embedding` column and recreates
it as vector(1024) to match Bedrock Titan v2 (amazon.titan-embed-
text-v2:0) which is what `services/agent/atlas/embeddings.py` already
uses successfully.

Existing 768-dim Gemini data was already invalid (the cap-hit run
left rows with NULL embeddings), so drop + recreate is the cleanest
path. Re-population happens lazily as files get re-indexed (cron at
03:30 UTC handles >24h stale projects; on-demand /api/index for
operator-driven refresh).
"""
from __future__ import annotations

import os

from alembic import op
from sqlalchemy import text


# revision identifiers, used by Alembic.
revision = "045"
down_revision = "044"
branch_labels = None
depends_on = None


def _has_pgvector() -> bool:
    """Mirror migration 012's pgvector detection — if the extension
    isn't installed (CI test DB), the column was TEXT not vector."""
    bind = op.get_bind()
    try:
        rs = bind.execute(text(
            "SELECT 1 FROM pg_extension WHERE extname='vector'"
        ))
        return rs.first() is not None
    except Exception:
        return False


def upgrade() -> None:
    if not _has_pgvector():
        # Test/dev path with TEXT column — nothing to do, the column
        # already accepts arbitrary length.
        return

    bind = op.get_bind()

    # Drop pgvector indexes that reference the old vector(768) column
    # before altering the column type. ivfflat is sensitive to dim.
    bind.execute(text("DROP INDEX IF EXISTS code_embeddings_embedding_idx"))
    bind.execute(text("DROP INDEX IF EXISTS idx_code_embeddings_vector"))

    # Drop + recreate the column at the new dimension. The existing
    # rows were Gemini 768-dim (or NULL after the billing-cap crash);
    # they can't be re-used at 1024-dim, so cast-then-pad is invalid.
    # Drop the data; the indexer will repopulate.
    bind.execute(text("ALTER TABLE code_embeddings DROP COLUMN IF EXISTS embedding"))
    bind.execute(text("ALTER TABLE code_embeddings ADD COLUMN embedding vector(1024)"))

    # Recreate ivfflat index. Wrapped in DO so an empty-table refusal
    # (ivfflat needs >=1 row to build) doesn't fail the migration; the
    # first batch of inserts will materialize the index lazily, or the
    # atlas maintenance task can REINDEX it later.
    bind.execute(text("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_indexes
                 WHERE indexname = 'code_embeddings_embedding_idx'
            ) THEN
                BEGIN
                    EXECUTE 'CREATE INDEX code_embeddings_embedding_idx
                             ON code_embeddings
                             USING ivfflat (embedding vector_cosine_ops)
                             WITH (lists = 100)';
                EXCEPTION WHEN OTHERS THEN
                    -- ivfflat refuses on empty table — created later.
                    NULL;
                END;
            END IF;
        END $$;
    """))


def downgrade() -> None:
    # ── 2026-05-18 (Phase F: F8) ──
    # Pre-fix this dropped the 1024-dim `embedding` column and
    # recreated it as 768-dim — destroying every Titan embedding the
    # indexer had populated since 045 deployed. The old
    # `idx_code_embeddings_vector` (from migration 012) was also not
    # recreated, so a downgrade-then-upgrade cycle silently left the
    # index missing. One-way migration: keep applied unless the
    # operator manually accepts the data-loss.
    raise NotImplementedError(
        "Migration 045 cannot be auto-downgraded: dropping the 1024-dim "
        "`embedding` column would destroy every Titan v2 embedding "
        "populated since this migration shipped, AND the 012 "
        "`idx_code_embeddings_vector` index would not be restored. "
        "Operator: keep this migration applied. If you really need to "
        "revert, dump embeddings first then run the downgrade SQL "
        "from this file's git blame manually."
    )
