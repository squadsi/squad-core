"""
search.py — High-performance hybrid search in the indexed codebase.

4-layer search architecture:
  Layer 1: Result cache (0ms) — same query in last hour? Return cached.
  Layer 2: pgvector semantic search (5ms) — finds by meaning.
  Layer 3: PostgreSQL FTS (10ms) — keyword match with ranking.
  Layer 4: Fallback ILIKE search — last resort.

Hybrid scoring: 0.4 * BM25 + 0.6 * semantic cosine similarity.
"""
import hashlib
import json
import os

import db as _db

SNIPPET_SIZE = 40


# ── Result Cache ─────────────────────────────────────────────────────

def _cache_key(project_id: str, query: str, repo_name: str = None) -> str:
    raw = f"{project_id}:{repo_name or ''}:{query.lower().strip()}"
    return f"search:{hashlib.md5(raw.encode()).hexdigest()}"


def _get_cached(key: str) -> list[dict] | None:
    try:
        with _db.get_cursor() as cur:
            cur.execute(
                "SELECT result FROM search_cache WHERE cache_key = %s AND expires_at > NOW()",
                (key,)
            )
            row = cur.fetchone()
            if row:
                return json.loads(row["result"])
    except Exception:
        pass
    return None


def _set_cache(key: str, results: list[dict], ttl_minutes: int = 60):
    try:
        with _db.get_cursor() as cur:
            cur.execute("""
                INSERT INTO search_cache (cache_key, result, expires_at)
                VALUES (%s, %s, NOW() + INTERVAL '%s minutes')
                ON CONFLICT (cache_key) DO UPDATE
                SET result = EXCLUDED.result, expires_at = EXCLUDED.expires_at
            """, (key, json.dumps(results), ttl_minutes))
    except Exception:
        pass


# ── FTS Search (Layer 3) ─────────────────────────────────────────────

def search(
    project_id: str,
    query: str,
    repo_name: str = None,
    limit: int = 10,
) -> list[dict]:
    """
    PostgreSQL full-text search with ts_rank.
    Returns: [{"file_path", "snippet", "score"}, ...]
    """
    try:
        with _db.get_cursor() as cur:
            if repo_name:
                cur.execute("""
                    SELECT file_path,
                           ts_headline('english', content, plainto_tsquery('english', %s),
                                       'StartSel=>>>, StopSel=<<<, MaxWords=50, MinWords=20') as snippet,
                           ts_rank(search_vector, plainto_tsquery('english', %s)) as score
                    FROM code_index
                    WHERE project_id = %s AND repo_name = %s
                      AND search_vector @@ plainto_tsquery('english', %s)
                    ORDER BY score DESC
                    LIMIT %s
                """, (query, query, project_id, repo_name, query, limit))
            else:
                cur.execute("""
                    SELECT file_path,
                           ts_headline('english', content, plainto_tsquery('english', %s),
                                       'StartSel=>>>, StopSel=<<<, MaxWords=50, MinWords=20') as snippet,
                           ts_rank(search_vector, plainto_tsquery('english', %s)) as score
                    FROM code_index
                    WHERE project_id = %s
                      AND search_vector @@ plainto_tsquery('english', %s)
                    ORDER BY score DESC
                    LIMIT %s
                """, (query, query, project_id, query, limit))

            return [
                {"file_path": r["file_path"], "snippet": r["snippet"] or "", "score": round(float(r["score"]), 3)}
                for r in cur.fetchall()
            ]
    except Exception as e:
        print(f"[search] FTS error: {e}")
        return []


# ── Hybrid Search (Layer 2 + 3 combined) ─────────────────────────────

def hybrid_search(
    project_id: str,
    query: str,
    repo_name: str = None,
    limit: int = 10,
) -> list[dict]:
    """
    Hybrid BM25 + semantic vector search with result caching.
    Returns best of both worlds — keyword matches AND meaning matches.
    """
    # Layer 1: Check cache
    ck = _cache_key(project_id, query, repo_name)
    cached = _get_cached(ck)
    if cached is not None:
        return cached

    # Layer 3: BM25 full-text search
    bm25_results = search(project_id, query, repo_name, limit)

    # Layer 2: Semantic vector search
    from .vectors import has_vectors, semantic_search
    sem_results = []
    if has_vectors(project_id):
        sem_results = semantic_search(project_id, query, limit)

    # If no semantic results, return BM25 only
    if not sem_results:
        _set_cache(ck, bm25_results)
        return bm25_results

    # Combine scores
    bm25_map = {}
    if bm25_results:
        max_s = max(r["score"] for r in bm25_results) or 1
        for r in bm25_results:
            key = r["file_path"].split("#")[0]
            bm25_map[key] = {"score": r["score"] / max_s, "snippet": r["snippet"]}

    sem_map = {}
    for r in sem_results:
        key = r["file_path"].split("#")[0]
        if key not in sem_map or r["score"] > sem_map[key]["score"]:
            sem_map[key] = {"score": r["score"], "snippet": r["snippet"]}

    # Merge all unique files
    all_files = set(bm25_map.keys()) | set(sem_map.keys())
    combined = []
    for fp in all_files:
        bm25_score = bm25_map.get(fp, {}).get("score", 0)
        sem_score = sem_map.get(fp, {}).get("score", 0)
        score = 0.4 * bm25_score + 0.6 * sem_score

        snippet = bm25_map.get(fp, {}).get("snippet") or sem_map.get(fp, {}).get("snippet", "")
        combined.append({"file_path": fp, "snippet": snippet, "score": round(score, 3)})

    combined.sort(key=lambda x: x["score"], reverse=True)
    result = combined[:limit]

    # Cache result
    _set_cache(ck, result)
    return result


# ── Formatted search (for agent tools) ───────────────────────────────

def search_formatted(project_id: str, query: str, repo_name: str = None, limit: int = 8, tenant_id: str = None) -> str:
    """Returns text ready for agent — intelligent multi-term search with query expansion."""
    # Use expanded multi-search for better accuracy
    try:
        from indexer.query_expander import multi_search
        results = multi_search(project_id, query, tenant_id=tenant_id, limit=limit)
    except Exception:
        # Fallback to basic hybrid search
        results = hybrid_search(project_id, query, repo_name, limit)

    if not results:
        indexed = _is_indexed(project_id)
        if not indexed:
            return "Code not indexed yet. Ask admin to run /index"
        return f"No results found for: {query}"

    lines = [f"Search results for '{query}':\n"]
    for i, r in enumerate(results, 1):
        path = r["file_path"].split("#")[0]
        lines.append(f"**{i}. {path}**")
        snippet = r["snippet"].replace(">>>", "**").replace("<<<", "**")
        lines.append(f"```\n{snippet}\n```")
        lines.append("")

    return "\n".join(lines)


# ── Fallback search ──────────────────────────────────────────────────

def search_indexed_code(project_id: str, repo_name: str, query: str, limit: int = 15) -> list[dict]:
    """
    Fallback ILIKE search — slower but matches partial strings.
    Returns: [{"file": path, "line": num, "content": text}]
    """
    try:
        with _db.get_cursor() as cur:
            cur.execute("""
                SELECT file_path, content
                FROM code_index
                WHERE project_id = %s AND repo_name = %s
                  AND content ILIKE %s
                LIMIT %s
            """, (project_id, repo_name, f"%{query}%", limit * 3))
            rows = cur.fetchall()

        results = []
        for row in rows:
            file_path, content = row["file_path"], row["content"]
            if not content:
                continue
            for i, line in enumerate(content.split("\n"), 1):
                if query.lower() in line.lower():
                    results.append({"file": file_path, "line": i, "content": line.strip()})
                    if len(results) >= limit:
                        return results
        return results
    except Exception as e:
        print(f"[search] fallback error: {e}")
        return []


# ── File content retrieval (with cache) ──────────────────────────────

def get_file_from_index(project_id: str, file_path: str) -> str | None:
    """Get full file content from the index with caching."""
    ck = f"file:{project_id}:{file_path}"
    cached = _get_cached(ck)
    if cached is not None:
        return cached[0] if cached else None

    try:
        with _db.get_cursor() as cur:
            cur.execute("""
                SELECT content FROM code_index
                WHERE project_id = %s AND file_path LIKE %s
                ORDER BY file_path
            """, (project_id, f"{file_path}%"))
            rows = cur.fetchall()

        if not rows:
            return None

        content = "\n".join(r["content"] for r in rows)
        _set_cache(ck, [content], ttl_minutes=120)
        return content
    except Exception:
        return None


# ── Utilities ────────────────────────────────────────────────────────

def _is_indexed(project_id: str) -> bool:
    try:
        with _db.get_cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) as cnt FROM index_meta WHERE project_id = %s", (project_id,)
            )
            return cur.fetchone()["cnt"] > 0
    except Exception:
        return False
