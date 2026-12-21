"""atlas/vector_schema.py — embedding dimension = configuration, not schema.

Every pgvector column is sized from SQ_EMBEDDINGS_DIM (default 1024) so any
embedding model works: OpenAI text-embedding-3-* (any size via `dimensions`),
Ollama nomic-embed-text (768), mxbai-embed-large / bge-m3 (1024), etc.

* `resize(cur, dim)` — set every vector column to vector(dim). A column whose
  size changes is RETYPED with its values cleared (vectors of another size are
  meaningless) and its ANN indexes rebuilt; unchanged columns are untouched.
  Used by alembic 115 (at init / upgrade) and by `python -m tools.embeddings
  reindex` (after you switch the embedding model).
* `current_dims(cur)` — what the database has now (None = no column / no pgvector).

pgvector limit: ivfflat / hnsw indexes support at most 2000 dims; above that
the column is sized but its index is skipped (exact search still works).
"""
from __future__ import annotations

import logging
import os
import re

_log = logging.getLogger(__name__)

DEFAULT_DIM = 1024
MAX_DIM = 16000          # pgvector column limit
MAX_INDEXED_DIM = 2000   # ivfflat / hnsw limit

#: (table, column) of every embedding column squad-core owns
VECTOR_COLUMNS: tuple[tuple[str, str], ...] = (
    ("project_atlas", "embedding"),
    ("project_atlas", "description_embedding"),
    ("atlas_topics", "centroid"),
    ("code_embeddings", "embedding"),
)


def configured_dim() -> int:
    """SQ_EMBEDDINGS_DIM (default 1024). Raises ValueError on a nonsense value."""
    raw = (os.getenv("SQ_EMBEDDINGS_DIM", "") or "").strip()
    if not raw:
        return DEFAULT_DIM
    try:
        dim = int(raw)
    except ValueError:
        raise ValueError(f"SQ_EMBEDDINGS_DIM must be an integer, got {raw!r}") from None
    if not 1 <= dim <= MAX_DIM:
        raise ValueError(f"SQ_EMBEDDINGS_DIM must be between 1 and {MAX_DIM}, got {dim}")
    return dim


def _ident(name: str) -> str:
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", name):
        raise ValueError(f"bad identifier {name!r}")
    return name


def has_pgvector(cur) -> bool:
    cur.execute("SELECT 1 FROM pg_type WHERE typname = 'vector' LIMIT 1")
    return cur.fetchone() is not None


def current_dims(cur) -> dict[tuple[str, str], int | None]:
    """{(table, column): dim or None (no such column / not a vector)}."""
    out: dict[tuple[str, str], int | None] = {}
    for table, col in VECTOR_COLUMNS:
        cur.execute(
            "SELECT format_type(a.atttypid, a.atttypmod) AS t FROM pg_attribute a "
            "JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = current_schema() AND c.relname = %s AND a.attname = %s AND NOT a.attisdropped",
            (table, col))
        row = cur.fetchone()
        t = (row[0] if isinstance(row, (tuple, list)) else (row or {}).get("t")) if row else None
        m = re.fullmatch(r"vector\((\d+)\)", t or "")
        out[(table, col)] = int(m.group(1)) if m else None
    return out


def _indexes_on(cur, table: str, col: str) -> list[tuple[str, str]]:
    """(name, CREATE INDEX statement) of indexes that use table.col."""
    cur.execute("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = current_schema() "
                "AND tablename = %s", (table,))
    rows = cur.fetchall() or []
    out = []
    for r in rows:
        name, ddl = (r[0], r[1]) if isinstance(r, (tuple, list)) else (r["indexname"], r["indexdef"])
        if re.search(r"\(\s*" + re.escape(col) + r"\b", ddl):
            out.append((name, ddl))
    return out


def plan(cur, dim: int) -> list[dict]:
    """The columns whose size differs from `dim` (nothing is changed)."""
    return [{"table": t, "column": c, "from": d, "to": dim}
            for (t, c), d in current_dims(cur).items() if d is not None and d != dim]


def resize(cur, dim: int | None = None, *, apply: bool = True) -> list[dict]:
    """Size every existing vector column to vector(dim). Returns the changes
    ({table, column, from, to, indexes}). Values of a resized column are
    cleared; its ANN indexes are dropped and re-created (when dim <= 2000)."""
    dim = configured_dim() if dim is None else int(dim)
    if not 1 <= dim <= MAX_DIM:
        raise ValueError(f"dimension must be between 1 and {MAX_DIM}")
    if not has_pgvector(cur):
        return []
    changes = plan(cur, dim)
    for ch in changes:
        table, col = _ident(ch["table"]), _ident(ch["column"])
        idx = _indexes_on(cur, table, col)
        ch["indexes"] = [n for n, _ in idx]
        if not apply:
            continue
        for name, _ in idx:
            cur.execute(f'DROP INDEX IF EXISTS "{_ident(name)}"')
        cur.execute(f"ALTER TABLE {table} ALTER COLUMN {col} TYPE vector({dim}) USING NULL")
        for name, ddl in idx:
            if dim > MAX_INDEXED_DIM and re.search(r"USING (ivfflat|hnsw)", ddl, re.I):
                _log.warning("vector index %s skipped: %s dims > %s (pgvector ANN limit)", name, dim,
                             MAX_INDEXED_DIM)
                continue
            cur.execute(ddl)
    return changes
