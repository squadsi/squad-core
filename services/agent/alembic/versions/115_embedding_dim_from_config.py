"""115_embedding_dim_from_config — size every vector column from configuration.

The embedding dimension used to be hard-coded (vector(768) in 012/036,
vector(1024) since 045 / db.init_schema). squad-core lets the operator pick
any embedding model, so the size is configuration: SQ_EMBEDDINGS_DIM
(default 1024). This migration sizes project_atlas.embedding,
project_atlas.description_embedding, atlas_topics.centroid and
code_embeddings.embedding to that value at init / upgrade.

A column whose size changes is retyped with its vectors cleared (vectors of
another size cannot be compared) and its ANN indexes rebuilt; re-embed with

    python -m tools.embeddings reindex

Columns already at the configured size are untouched (idempotent). Without
pgvector this is a no-op. downgrade() is a no-op (sizes stay as configured).
"""
import os
import sys

from alembic import op

revision = "115"
down_revision = "114"
branch_labels = None
depends_on = None


def upgrade() -> None:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    from atlas import vector_schema

    bind = op.get_bind()
    cur = bind.connection.cursor()
    try:
        changes = vector_schema.resize(cur, vector_schema.configured_dim())
    finally:
        cur.close()
    for ch in changes:
        print(f"[115] {ch['table']}.{ch['column']}: vector({ch['from']}) -> vector({ch['to']}) "
              f"(cleared; re-embed with: python -m tools.embeddings reindex)", flush=True)


def downgrade() -> None:
    pass
