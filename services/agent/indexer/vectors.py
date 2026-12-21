"""
vectors.py — Semantic search using pgvector + Bedrock Titan embeddings.

Architecture:
  - Embeddings stored in PostgreSQL via pgvector extension (1024-dim
    vectors — Bedrock Titan v2 native dimension)
  - Cosine similarity search via SQL (hardware-accelerated on RDS)
  - Generates embeddings during indexing (background, non-blocking)
  - Query embeddings cached in search_cache table (1h TTL)

Hybrid search: combined_score = 0.4 * BM25_rank + 0.6 * cosine_similarity

2026-05-17 migration: was on Google Gemini (768-dim via MRL) since the
initial commit, hit Google's monthly billing cap, broke fleet-wide.
Founder rule (feedback_bedrock_only.md) requires every LLM/embedding
call to go through AWS Bedrock. Now delegates to
`atlas.embeddings.embed_text()` which is already on
amazon.titan-embed-text-v2:0 with full cost metering. Schema column
migrated to vector(1024) in alembic 045.
"""
import hashlib
import json
from datetime import datetime, timezone

# Single source of truth for the embedding dimension lives in
# atlas.embeddings (Titan v2 = 1024). Import lazily inside functions
# to keep this module importable without boto3 at startup.
EMBED_DIM = __import__("atlas.vector_schema", fromlist=["_"]).configured_dim()   # SQ_EMBEDDINGS_DIM
MAX_CHUNK = 2000  # chars per chunk for embedding
CHUNK_OVERLAP = 300


# ── Embedding via Bedrock Titan (delegates to atlas.embeddings) ──────

def _get_embedding(text: str, task_type: str = "retrieval_document") -> list[float] | None:
    """Get embedding vector for indexed code.

    `task_type` is accepted for API compatibility with the previous
    Gemini implementation but Bedrock Titan uses the SAME model for
    both document and query embeddings, so it's ignored.

    Returns None on any failure (no Bedrock client, throttle, etc.).
    Callers already handle None by skipping the row — that's the
    correct behavior; partial indexing is better than failed writes.
    """
    if not text or not text.strip():
        return None
    try:
        from atlas.embeddings import embed_text as _titan_embed
        return _titan_embed(text[:8000])
    except Exception as e:
        print(f"[vectors] embed error: {e}", flush=True)
        return None


def _get_query_embedding(query: str) -> list[float] | None:
    """Get embedding for a search query (with cache)."""
    cache_key = f"qemb:{hashlib.md5(query.encode()).hexdigest()}"

    # Check cache
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT result FROM search_cache WHERE cache_key = %s AND expires_at > NOW()",
                (cache_key,)
            )
            row = cur.fetchone()
            if row:
                return json.loads(row["result"])
    except Exception:
        pass

    # Generate
    vec = _get_embedding(query, task_type="retrieval_query")
    if vec is None:
        return None

    # Cache for 1 hour
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("""
                INSERT INTO search_cache (cache_key, result, expires_at)
                VALUES (%s, %s, NOW() + INTERVAL '1 hour')
                ON CONFLICT (cache_key) DO UPDATE SET result = EXCLUDED.result, expires_at = EXCLUDED.expires_at
            """, (cache_key, json.dumps(vec)))
    except Exception:
        pass

    return vec


# ── Indexing ─────────────────────────────────────────────────────────

def _unchanged_since_last_index(project_id: str, file_path: str,
                                content_md5: str) -> bool:
    """True when this exact content was already chunk-embedded (stored md5
    matches). Best-effort — any failure returns False and the caller
    re-embeds as before. Same waste-kill pattern as the atlas identity-
    embed skip (2026-07-20): the expensive call is a Titan round-trip per
    chunk; this check is one indexed SELECT."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT content_md5 FROM code_embedding_files "
                "WHERE project_id = %s AND file_path = %s",
                (project_id, file_path),
            )
            row = cur.fetchone()
        if not row:
            return False
        stored = row.get("content_md5") if isinstance(row, dict) else row[0]
        return (stored or "") == content_md5
    except Exception as e:
        from observability.logging import get_logger
        get_logger("vectors").warning(
            "reindex-skip lookup failed (re-embedding): %s", str(e)[:120],
        )
        return False


def index_file(project_id: str, file_path: str, content: str, repo_name: str = ""):
    """Split file into chunks and store embeddings in pgvector.

    Embedding provider is Bedrock Titan (via atlas.embeddings); no
    early-exit env-var check needed — `_get_embedding` returns None
    on any failure (no Bedrock client / throttle / parse error) and
    the per-chunk loop below already skips None.

    Re-index skip (founder-reported live 2026-07-20 ~19:40Z): this used
    to DELETE + re-embed every chunk of every file on EVERY re-index —
    120 files took 119s where clone was 2.7s and code-index 0.4s, all of
    it re-embedding unchanged content. Now a per-file content md5
    (code_embedding_files, migration 077) short-circuits the whole
    cycle when the content is byte-identical; only genuinely changed
    files pay the Titan calls.
    """
    # Secret redaction (2026-10-26): chunks are embedded AND stored as
    # snippets — redact first so no credential is ever embedded. Idempotent,
    # so content the scanner already redacted is unchanged (same md5).
    from security.secret_redactor import redact_text
    content = redact_text(content, path=file_path)
    content_md5 = hashlib.md5(content.encode("utf-8", "replace")).hexdigest()
    if _unchanged_since_last_index(project_id, file_path, content_md5):
        return  # quiet — thousands of skips per re-index must not spam logs

    chunks = _split_chunks(content, MAX_CHUNK)

    try:
        import db
        with db.get_cursor() as cur:
            # Delete existing embeddings for this file
            cur.execute(
                "DELETE FROM code_embeddings WHERE project_id = %s AND file_path = %s",
                (project_id, file_path)
            )

            for idx, chunk in enumerate(chunks):
                vec = _get_embedding(chunk)
                if vec is not None:
                    cur.execute("""
                        INSERT INTO code_embeddings (project_id, repo_name, file_path, chunk_index, snippet, embedding)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        ON CONFLICT (project_id, file_path, chunk_index)
                        DO UPDATE SET snippet = EXCLUDED.snippet, embedding = EXCLUDED.embedding
                    """, (project_id, repo_name, file_path, idx, chunk[:300], str(vec)))

            # Record the hash only after a full successful pass so a
            # crashed run re-embeds next time instead of half-skipping.
            cur.execute("""
                INSERT INTO code_embedding_files (project_id, file_path, content_md5, updated_at)
                VALUES (%s, %s, %s, now())
                ON CONFLICT (project_id, file_path)
                DO UPDATE SET content_md5 = EXCLUDED.content_md5, updated_at = now()
            """, (project_id, file_path, content_md5))

        print(f"[vectors] Indexed {len(chunks)} chunks for {file_path}")
    except Exception as e:
        print(f"[vectors] Index error for {file_path}: {e}")


def _split_chunks(text: str, size: int) -> list[str]:
    """Split text into overlapping chunks at line boundaries."""
    lines = text.split("\n")
    chunks = []
    current = []
    current_len = 0

    for line in lines:
        line_len = len(line) + 1
        if current_len + line_len > size and current:
            chunks.append("\n".join(current))
            # Keep overlap
            overlap_lines = []
            overlap_len = 0
            for l in reversed(current):
                if overlap_len + len(l) > CHUNK_OVERLAP:
                    break
                overlap_lines.insert(0, l)
                overlap_len += len(l) + 1
            current = overlap_lines
            current_len = overlap_len
        current.append(line)
        current_len += line_len

    if current:
        chunks.append("\n".join(current))

    return chunks or [text[:size]]


# ── Search ───────────────────────────────────────────────────────────

def semantic_search(
    project_id: str,
    query: str,
    limit: int = 10,
) -> list[dict]:
    """
    Semantic search using pgvector cosine similarity.
    Returns: [{"file_path", "snippet", "score"}, ...]
    """
    q_vec = _get_query_embedding(query)
    if q_vec is None:
        return []

    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("""
                SELECT file_path, snippet,
                       1 - (embedding <=> %s::vector) as score
                FROM code_embeddings
                WHERE project_id = %s
                ORDER BY embedding <=> %s::vector
                LIMIT %s
            """, (str(q_vec), project_id, str(q_vec), limit))

            return [
                {"file_path": r["file_path"], "snippet": r["snippet"] or "", "score": round(float(r["score"]), 3)}
                for r in cur.fetchall()
            ]
    except Exception as e:
        print(f"[vectors] search error: {e}")
        return []


def has_vectors(project_id: str) -> bool:
    """Check if this project has embeddings."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) as cnt FROM code_embeddings WHERE project_id = %s",
                (project_id,)
            )
            return cur.fetchone()["cnt"] > 0
    except Exception:
        return False


# ── Cache Management ─────────────────────────────────────────────────

def cleanup_expired_cache():
    """Remove expired cache entries. Call periodically."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("DELETE FROM search_cache WHERE expires_at < NOW()")
    except Exception:
        pass
