"""
dispatcher.py — Routes message to correct repo before agent touches any code

Dynamic scenarios:
  * 1 repo   -> skip dispatch, inject context directly (saves LLM call)
  * 2-10    -> TF-IDF similarity on REPO_MAPs (< 50ms, no LLM)
  * 10-100+ -> TF-IDF filter first, then LLM only if low confidence

Output: DispatchResult containing:
  - repos:       candidate repo(s)
  - seed_files:  files most likely related to the issue
  - context:     text ready for system prompt
  - confidence:  0.0-1.0
"""
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .repo_map import load_all_maps

DB_PATH = Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data")) / "codeindex.db"

# ── Data classes ───────────────────────────────────────────────────────
@dataclass
class DispatchResult:
    repos:      list[str]          # Selected repos
    seed_files: list[str]          # Candidate files (for agent to start from)
    context:    str                # Text ready for system prompt
    confidence: float = 1.0        # 0.0-1.0
    strategy:   str   = "direct"   # direct | tfidf | llm


# ── TF-IDF helpers ─────────────────────────────────────────────────────
def _tokenize(text: str) -> list[str]:
    """Simple tokenizer — splits text into words + camelCase."""
    # split camelCase: getCertificateReport -> get Certificate Report
    text = re.sub(r'([a-z])([A-Z])', r'\1 \2', text)
    text = re.sub(r'([A-Z]+)([A-Z][a-z])', r'\1 \2', text)
    tokens = re.findall(r'[a-zA-Z\u0600-\u06FF]{3,}', text.lower())
    return tokens


def _tfidf_score(query_tokens: list[str], doc_text: str, all_docs: list[str]) -> float:
    """Calculates TF-IDF similarity between query and doc."""
    if not doc_text or not query_tokens:
        return 0.0

    doc_tokens  = _tokenize(doc_text)
    doc_freq    = {}
    for t in doc_tokens:
        doc_freq[t] = doc_freq.get(t, 0) + 1

    total_docs = len(all_docs)
    score      = 0.0

    for token in set(query_tokens):
        tf  = doc_freq.get(token, 0) / max(len(doc_tokens), 1)
        # IDF: how many docs contain this token
        df  = sum(1 for d in all_docs if token in d.lower())
        idf = math.log((total_docs + 1) / (df + 1)) + 1
        score += tf * idf

    return score


def _search_index(project_id: str, repo_name: str, query: str, limit: int = 5) -> list[str]:
    """Searches the FTS index and returns most relevant files."""
    try:
        con  = _conn()  # noqa: F821 — TODO _conn helper missing; FTS search dead path
        # BM25 search in specific repo
        rows = con.execute("""
            SELECT file_path, snippet(code_index, 3, '>', '<', '...', 20)
            FROM code_index
            WHERE project_id=? AND repo_name=? AND code_index MATCH ?
            ORDER BY rank
            LIMIT ?
        """, (project_id, repo_name, query, limit)).fetchall()
        con.close()
        # Remove chunk suffixes and duplicates
        files = []
        seen  = set()
        for path, _ in rows:
            clean = path.split('#')[0]
            if clean not in seen:
                seen.add(clean)
                files.append(clean)
        return files
    except Exception as e:
        print(f"[dispatcher] search error: {e}")
        return []


# ── Core dispatcher ─────────────────────────────────────────────────────
def dispatch(project_id: str, repos: dict, user_message: str) -> DispatchResult:
    """
    Routes message to the correct repo.

    repos: {repo_name -> full_repo_path} — from project config
    user_message: user's message

    Returns DispatchResult with context ready for system prompt.
    """

    # ── Scenario 1: single repo -> direct (no dispatch) ──────────────
    if len(repos) == 1:
        repo_name = list(repos.keys())[0]
        seed_files = _search_index(project_id, repo_name, _safe_fts(user_message))
        context = _build_context_single(project_id, repo_name, seed_files, user_message)
        return DispatchResult(
            repos=[repo_name],
            seed_files=seed_files,
            context=context,
            confidence=1.0,
            strategy="direct",
        )

    # ── Scenario 2: multi-repo -> TF-IDF routing ───────────────────
    all_maps  = load_all_maps(project_id)
    query_tok = _tokenize(user_message)
    all_texts = [m.get("summary_text", "") for m in all_maps.values()]

    scores: dict[str, float] = {}
    for repo_name, repo_map in all_maps.items():
        doc_text = repo_map.get("summary_text", "")
        scores[repo_name] = _tfidf_score(query_tok, doc_text, all_texts)

    # Sort by score
    ranked = sorted(scores.items(), key=lambda x: -x[1])

    # Check confidence
    if not ranked or ranked[0][1] == 0:
        # Nothing found — return all repos (worst case)
        best_repos = list(repos.keys())
        confidence = 0.1
    else:
        top_score = ranked[0][1]
        second    = ranked[1][1] if len(ranked) > 1 else 0
        gap       = top_score - second

        # High confidence: large gap between first and second
        confidence = min(1.0, gap / max(top_score, 0.01) + 0.3)

        if confidence >= 0.5:
            # Clear -> take top repo
            best_repos = [ranked[0][0]]
        elif confidence >= 0.25:
            # Somewhat clear -> take top 2
            best_repos = [r for r, _ in ranked[:2]]
        else:
            # No clear difference -> let LLM decide
            best_repos = _llm_route(project_id, repos, all_maps, user_message)
            confidence = 0.8  # After LLM it's trusted

    # Search for seed files in selected repos
    seed_files = []
    for repo_name in best_repos:
        files = _search_index(project_id, repo_name, _safe_fts(user_message))
        seed_files.extend([f"{repo_name}/{f}" for f in files[:3]])

    context = _build_context_multi(project_id, best_repos, all_maps, seed_files, user_message)

    return DispatchResult(
        repos=best_repos,
        seed_files=seed_files,
        context=context,
        confidence=confidence,
        strategy="tfidf" if confidence < 0.8 else "tfidf+confident",
    )


# ── LLM fallback routing (only if TF-IDF didn't answer) ──────────────────────
def _llm_route(project_id: str, repos: dict, all_maps: dict, message: str) -> list[str]:
    """
    Uses lightweight LLM (Gemini Flash) to determine correct repo.
    Only called if TF-IDF confidence < 0.25.
    """
    try:
        import os

        from langchain_google_genai import ChatGoogleGenerativeAI

        maps_summary = []
        for repo_name, rmap in all_maps.items():
            tech  = ', '.join(rmap.get('tech_stack', []))
            mods  = ', '.join(list(rmap.get('modules', {}).keys())[:8])
            maps_summary.append(f"- {repo_name}: [{tech}] modules: {mods}")

        prompt = f"""You are a code routing assistant. Given a user request and a list of repositories, identify which repository (1-2 max) is most likely to contain the relevant code.

User request: "{message}"

Available repositories:
{chr(10).join(maps_summary)}

Reply with ONLY the repository name(s), comma-separated. Example: "v1API" or "frontend,v1API"
"""
        from claude_runner import _get_litellm_model, model_out_limit, quick_llm
        _disp_model, _ = _get_litellm_model("metadata")
        content = quick_llm([{"role": "user", "content": prompt}], task_type="metadata", max_tokens=model_out_limit(_disp_model))
        chosen   = [r.strip() for r in content.strip().split(',') if r.strip() in repos]
        return chosen if chosen else list(repos.keys())[:2]

    except Exception as e:
        print(f"[dispatcher] LLM route fallback error: {e}")
        return list(repos.keys())[:2]


# ── Context builders ────────────────────────────────────────────────────
def _safe_fts(query: str) -> str:
    """
    Converts query to FTS5 safe format.
    For non-English queries: extracts technical English words only
    (code is always in English).
    """
    # Extract English words first (for code)
    english_words = re.findall(r'[a-zA-Z][a-zA-Z0-9]{2,}', query)
    # split camelCase
    expanded = []
    for word in english_words:
        parts = re.sub(r'([a-z])([A-Z])', r'\1 \2', word).split()
        expanded.extend(parts)
    if expanded:
        return ' '.join(expanded[:10])

    # All Arabic phrase — take Arabic words as tokens
    arabic_words = re.findall(r'[\u0600-\u06FF]{3,}', query)
    if arabic_words:
        # For FTS5: Arabic may work if files contain Arabic comments
        return ' '.join(arabic_words[:6])

    return re.sub(r'[^\w\s]', ' ', query)[:50]


def _build_context_single(project_id: str, repo_name: str,
                           seed_files: list[str], message: str) -> str:
    """Context for single repo."""
    if not seed_files:
        return ""
    lines = [
        "## 🎯 Dispatch Context",
        f"Repository: `{repo_name}`",
        "Most relevant files for your request:",
    ]
    for f in seed_files[:5]:
        lines.append(f"  • `{f}`")
    lines.append("\n> Start with these files. Use read_file_chunk for targeted reading.")
    return "\n".join(lines)


def _build_context_multi(project_id: str, best_repos: list[str],
                          all_maps: dict, seed_files: list[str],
                          message: str) -> str:
    """Context for multiple repos."""
    lines = [
        "## Dispatch Context",
        f"Routed to: {', '.join(f'`{r}`' for r in best_repos)}",
    ]

    for repo_name in best_repos:
        rmap = all_maps.get(repo_name, {})
        if rmap:
            tech = ', '.join(rmap.get('tech_stack', []))
            lines.append(f"\n**{repo_name}** [{tech}]")
            # Most important modules
            mods = list(rmap.get('modules', {}).items())[:5]
            for mod, files in mods:
                lines.append(f"  * {mod}/ ({len(files)} files)")

    if seed_files:
        lines.append("\n**Most relevant files:**")
        for f in seed_files[:6]:
            lines.append(f"  • `{f}`")

    lines.append("\n> Start with seed files. Use read_file_chunk, not read_file.")
    return "\n".join(lines)
