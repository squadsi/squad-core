"""
repo_map.py - Generates REPO_MAP automatically from the code index
Used by Dispatcher for routing - without reading code.

Pre-2026-05-11: this opened a SQLite file at data/codeindex.db that was
never the real source of truth — the scanner writes to Postgres (see
indexer/scanner.py:PostgresBackend). Result: every indexing run logged
"no such table: code_index" and the dispatcher routed without a repo
map. Now reads directly from the Postgres `code_index` table via the
shared db.get_cursor() pool.
"""
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

MAPS_PATH   = Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data")) / "repo_maps"

MAPS_PATH.mkdir(parents=True, exist_ok=True)


def _fetch_code_rows(project_id: str, repo_name: str) -> list[tuple[str, str]]:
    """Pull (file_path, content) rows for one (project, repo) from
    Postgres. Returns [] if the indexer hasn't populated this repo yet.
    """
    import db as _db
    with _db.get_cursor() as cur:
        cur.execute(
            "SELECT file_path, content FROM code_index "
            "WHERE project_id = %s AND repo_name = %s",
            (project_id, repo_name),
        )
        rows = cur.fetchall() or []
        # db.get_cursor() uses RealDictCursor — each row is a dict.
        out = []
        for r in rows:
            if isinstance(r, dict):
                out.append((r.get("file_path") or "", r.get("content") or ""))
            else:
                out.append((r[0] or "", r[1] or ""))
        return out

# ── Signature extractors (per language) ───────────────────────────────
_SIG_PATTERNS = [
    # C# - public/private methods + classes
    re.compile(r'(?:public|private|protected|internal)\s+(?:static\s+)?(?:async\s+)?[\w<>\[\],\s]+\s+(\w+)\s*\(', re.MULTILINE),
    re.compile(r'(?:public|internal)\s+(?:class|interface|enum|record)\s+(\w+)', re.MULTILINE),
    # Python
    re.compile(r'^(?:async\s+)?def\s+(\w+)\s*\(', re.MULTILINE),
    re.compile(r'^class\s+(\w+)', re.MULTILINE),
    # JS/TS
    re.compile(r'(?:export\s+)?(?:async\s+)?function\s+(\w+)\s*[\(\<]', re.MULTILINE),
    re.compile(r'(?:export\s+)?(?:const|let)\s+(\w+)\s*=\s*(?:async\s+)?\(', re.MULTILINE),
    re.compile(r'(?:export\s+)?class\s+(\w+)', re.MULTILINE),
    # Generic controller/service pattern
    re.compile(r'\[Route\("([^"]+)"\)\]', re.MULTILINE),  # ASP.NET routes
    re.compile(r'@(Get|Post|Put|Delete|Patch)Mapping\("([^"]+)"\)', re.MULTILINE),  # Spring
]

def _extract_signatures(content: str, limit: int = 20) -> list[str]:
    """Extracts function/class/route names from file content."""
    found = set()
    for pattern in _SIG_PATTERNS:
        for match in pattern.finditer(content):
            name = match.group(1) if match.lastindex and match.lastindex >= 1 else match.group(0)
            if name and len(name) > 2 and not name.startswith('_'):
                found.add(name)
    return list(found)[:limit]


def _detect_tech(file_paths: list[str]) -> list[str]:
    """Detects technologies from file extensions."""
    ext_map = {
        '.cs': 'C# / ASP.NET', '.csproj': 'C# / ASP.NET',
        '.py': 'Python', '.go': 'Go',
        '.ts': 'TypeScript', '.tsx': 'React/TypeScript',
        '.js': 'JavaScript', '.jsx': 'React/JavaScript',
        '.vue': 'Vue.js', '.svelte': 'Svelte',
        '.java': 'Java', '.kt': 'Kotlin',
        '.rb': 'Ruby', '.php': 'PHP',
        '.sql': 'SQL', '.graphql': 'GraphQL',
    }
    found = set()
    for path in file_paths:
        ext = Path(path).suffix.lower()
        if ext in ext_map:
            found.add(ext_map[ext])
    return sorted(found)[:5]


def _group_by_module(file_paths: list[str]) -> dict[str, list[str]]:
    """Groups files by first module/directory."""
    modules: dict[str, list[str]] = {}
    for path in file_paths:
        parts = Path(path).parts
        module = parts[0] if len(parts) > 1 else "root"
        modules.setdefault(module, []).append(path)
    # Sort by largest
    return dict(sorted(modules.items(), key=lambda x: -len(x[1])))


def generate_repo_map(project_id: str, repo_name: str) -> dict:
    """
    Generates REPO_MAP for a specific repo from the code index.
    Returns dict containing:
      - modules: {module_name -> [files]}
      - tech_stack: [technologies]
      - key_signatures: {file -> [function names]}
      - summary_text: searchable text (for dispatcher)
    """
    rows = _fetch_code_rows(project_id, repo_name)

    if not rows:
        return {}

    # Extract unique files (without chunk suffixes)
    file_contents: dict[str, str] = {}
    for path, content in rows:
        clean_path = path.split('#')[0]  # remove #L123
        if clean_path not in file_contents:
            file_contents[clean_path] = content
        else:
            file_contents[clean_path] += "\n" + content

    all_paths = list(file_contents.keys())
    modules   = _group_by_module(all_paths)
    tech      = _detect_tech(all_paths)

    # Extract signatures from important files (largest file in each module)
    key_sigs: dict[str, list[str]] = {}
    for module, files in list(modules.items())[:10]:  # Top 10 modules
        # Take top 2 files in module (by content size)
        top_files = sorted(files, key=lambda f: len(file_contents.get(f, '')), reverse=True)[:2]
        for f in top_files:
            sigs = _extract_signatures(file_contents.get(f, ''))
            if sigs:
                key_sigs[f] = sigs

    # Build summary_text - this is what Dispatcher uses for search
    summary_lines = [f"# Repo: {repo_name}", f"Tech: {', '.join(tech)}", ""]
    for module, files in list(modules.items())[:15]:
        summary_lines.append(f"## {module}/ ({len(files)} files)")
        # Most important signatures in module
        module_sigs = []
        for f in files[:3]:
            module_sigs.extend(key_sigs.get(f, []))
        if module_sigs:
            summary_lines.append(f"  Functions: {', '.join(module_sigs[:12])}")
        summary_lines.append("")

    repo_map = {
        "repo_name":     repo_name,
        "project_id":    project_id,
        "file_count":    len(all_paths),
        "tech_stack":    tech,
        "modules":       {k: v for k, v in list(modules.items())[:20]},
        "key_signatures": key_sigs,
        "summary_text":  "\n".join(summary_lines),
        "generated_at":  datetime.now(timezone.utc).isoformat(),
    }

    # Secret redaction (2026-10-26): key_signatures quote indexed code.
    from security.secret_redactor import redact_obj
    repo_map = redact_obj(repo_map)

    # Save to disk
    map_file = MAPS_PATH / f"{project_id}__{repo_name}.json"
    map_file.write_text(json.dumps(repo_map, ensure_ascii=False, indent=2))

    return repo_map


def load_repo_map(project_id: str, repo_name: str) -> dict | None:
    """Loads REPO_MAP from disk."""
    map_file = MAPS_PATH / f"{project_id}__{repo_name}.json"
    if not map_file.exists():
        return None
    try:
        return json.loads(map_file.read_text())
    except Exception:
        return None


def load_all_maps(project_id: str) -> dict[str, dict]:
    """Loads all REPO_MAPs for a specific project. {repo_name -> map}"""
    maps = {}
    for f in MAPS_PATH.glob(f"{project_id}__*.json"):
        repo_name = f.stem.split("__", 1)[1]
        try:
            maps[repo_name] = json.loads(f.read_text())
        except Exception:
            pass
    return maps
