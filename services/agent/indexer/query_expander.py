"""
query_expander.py — Expands search queries using domain knowledge + LLM.

Given a user's task description (possibly translated from Arabic),
generates multiple search terms that match the actual code.

Example:
  Input:  "attendance percentage calculation incorrect"
  Output: ["attendance", "progress", "watch_time", "completion_rate",
           "duration", "percentage", "calculate", "video progress"]

Uses:
  1. Domain dictionary from project CLAUDE.md
  2. LLM expansion for synonyms and code-level terms
  3. Caching to avoid repeated LLM calls
"""
import hashlib
import json
import re


def expand_query(query: str, project_id: str, tenant_id: str = None) -> list[str]:
    """
    Expand a search query into multiple code-relevant search terms.
    Returns list of search terms ordered by relevance.
    """
    terms = set()

    # 1. Original query words (split into individual terms)
    words = re.findall(r'[a-zA-Z_]{3,}', query.lower())
    terms.update(words)

    # 2. Extract from domain dictionary in CLAUDE.md
    domain_terms = _extract_domain_terms(query, project_id, tenant_id)
    terms.update(domain_terms)

    # 3. LLM expansion — generate code-level synonyms
    llm_terms = _llm_expand(query, project_id)
    terms.update(llm_terms)

    # Remove noise words
    noise = {"the", "and", "for", "this", "that", "with", "from", "are", "was",
             "not", "but", "has", "have", "been", "being", "will", "would",
             "should", "could", "does", "did", "into", "only", "also", "than",
             "very", "just", "about", "more", "some", "any", "all", "each"}
    terms -= noise

    return list(terms)[:20]  # Cap at 20 terms


def _extract_domain_terms(query: str, project_id: str, tenant_id: str = None) -> set[str]:
    """Extract code terms from CLAUDE.md domain dictionary section."""
    terms = set()
    try:
        from workspace.store import read_file
        claude_md = read_file(tenant_id or "", "project", project_id, "CLAUDE.md")
        if not claude_md:
            return terms

        query_lower = query.lower()

        # Look for domain dictionary, key files, architecture sections
        for line in claude_md.split("\n"):
            line_lower = line.lower().strip()
            # Match lines that contain any query word and have code-like terms
            for word in query_lower.split():
                if len(word) < 3:
                    continue
                if word in line_lower:
                    # Extract code-like terms (snake_case, camelCase, file paths)
                    code_terms = re.findall(r'[a-z][a-z_]{2,}(?:_[a-z]+)*', line_lower)
                    terms.update(code_terms)
                    # Extract file names
                    files = re.findall(r'[\w.-]+\.(ts|js|py|tsx|jsx|cs|go|rb|java)', line)
                    terms.update(f.split(".")[0].lower() for f in files)

    except Exception:
        pass
    return terms


def _llm_expand(query: str, project_id: str) -> set[str]:
    """Use LLM to generate code-level search terms from a task description."""
    # Check cache first
    cache_key = f"expand:{hashlib.md5(f'{project_id}:{query}'.encode()).hexdigest()}"
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT result FROM search_cache WHERE cache_key = %s AND expires_at > NOW()",
                (cache_key,)
            )
            row = cur.fetchone()
            if row:
                return set(json.loads(row["result"]))
    except Exception:
        pass

    # Call LLM
    try:
        from claude_runner import _get_litellm_model, model_out_limit, quick_llm
        _qe_model, _ = _get_litellm_model("metadata")
        response = quick_llm(
            messages=[{
                "role": "user",
                "content": f"""Given this task description for a software project, generate search terms that would find the relevant source code.

Task: {query}

Generate 10-15 search terms. Include:
- Function/method names that likely implement this (e.g. calculateProgress, updateWatchTime)
- Variable names (e.g. completion_rate, watch_duration)
- File name patterns (e.g. progress_tracker, attendance_service)
- Database column names (e.g. watched_seconds, total_duration)
- API endpoint patterns (e.g. /api/progress, /api/attendance)

Return ONLY a JSON array of lowercase strings. No explanation.
Example: ["calculate_progress", "watch_time", "completion_rate", "duration", "progress_service"]"""
            }],
            task_type="metadata",
            max_tokens=model_out_limit(_qe_model),
        )

        # Parse JSON array from response
        match = re.search(r'\[.*?\]', response, re.DOTALL)
        if match:
            terms = set(json.loads(match.group()))

            # Cache for 24 hours
            try:
                import db
                with db.get_cursor() as cur:
                    cur.execute("""
                        INSERT INTO search_cache (cache_key, result, expires_at)
                        VALUES (%s, %s, NOW() + INTERVAL '24 hours')
                        ON CONFLICT (cache_key) DO UPDATE SET result = EXCLUDED.result, expires_at = EXCLUDED.expires_at
                    """, (cache_key, json.dumps(list(terms))))
            except Exception:
                pass

            return terms
    except Exception as e:
        print(f"[query_expander] LLM expand error: {e}")

    return set()


def multi_search(project_id: str, query: str, tenant_id: str = None, limit: int = 15) -> list[dict]:
    """
    Run expanded search — searches with multiple terms and merges results.
    This is the main entry point for intelligent search.
    """
    from indexer.search import hybrid_search

    terms = expand_query(query, project_id, tenant_id)
    if not terms:
        terms = [query]

    # Search with original query first (highest priority)
    all_results = {}
    primary = hybrid_search(project_id, query, limit=limit)
    for r in primary:
        key = r["file_path"].split("#")[0]
        all_results[key] = {"file_path": key, "snippet": r["snippet"], "score": r["score"] * 1.2}  # boost primary

    # Search with expanded terms (batched — max 5 extra searches)
    for term in terms[:5]:
        if term.lower() == query.lower():
            continue
        extra = hybrid_search(project_id, term, limit=5)
        for r in extra:
            key = r["file_path"].split("#")[0]
            if key in all_results:
                all_results[key]["score"] += r["score"] * 0.3  # boost files that match multiple terms
            else:
                all_results[key] = {"file_path": key, "snippet": r["snippet"], "score": r["score"] * 0.5}

    # Sort by combined score
    results = sorted(all_results.values(), key=lambda x: x["score"], reverse=True)
    return results[:limit]
