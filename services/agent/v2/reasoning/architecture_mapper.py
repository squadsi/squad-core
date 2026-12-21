"""
architecture_mapper.py — Maps a domain/problem to code architecture layers.

Given a ProblemClassification, finds:
  - Which backend files handle this domain
  - Which API endpoints are involved
  - Which frontend components call those APIs
  - Which DB tables are touched

Uses:
  1. CLAUDE.md architecture sections (fast, cached)
  2. Code index search with expanded terms (medium)
  3. Import/usage tracing (deep)

Returns an ArchitectureMap — a structured view of all layers involved.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from v2.reasoning.problem_classifier import ProblemClassification


@dataclass
class CodeLayer:
    file_path: str
    layer: str           # "backend", "frontend", "api", "database", "middleware", "config"
    relevance: float     # 0-1, how relevant to the problem
    snippet: str = ""    # relevant code excerpt


@dataclass
class ArchitectureMap:
    backend: list[CodeLayer] = field(default_factory=list)
    frontend: list[CodeLayer] = field(default_factory=list)
    api_endpoints: list[str] = field(default_factory=list)
    db_tables: list[str] = field(default_factory=list)
    entry_point: str = ""          # the most likely file to start reading
    chain_summary: str = ""        # human-readable chain description
    total_files_found: int = 0


# ── Layer detection patterns ─────────────────────────────────────────

BACKEND_PATTERNS = {
    "service", "controller", "handler", "manager", "provider", "helper",
    "util", "middleware", "guard", "interceptor", "resolver", "processor",
    "worker", "job", "task", "scheduler", "validator", "calculator",
}

FRONTEND_PATTERNS = {
    "component", "page", "view", "screen", "layout", "widget",
    "hook", "context", "store", "reducer", "action", "selector",
    "modal", "dialog", "form", "card", "list", "table",
}

API_PATTERNS = {
    "route", "router", "endpoint", "api", "rest", "graphql",
    "controller", "webhook",
}

DB_PATTERNS = {
    "model", "schema", "entity", "migration", "seed", "repository",
    "dao", "query", "table",
}


def _classify_file_layer(file_path: str) -> str:
    """Determine which architecture layer a file belongs to."""
    fp_lower = file_path.lower()

    # Path-based (most reliable)
    if any(d in fp_lower for d in ["/api/", "/routes/", "/routers/", "/endpoints/"]):
        return "api"
    if any(d in fp_lower for d in ["/models/", "/entities/", "/schemas/", "/migrations/"]):
        return "database"
    if any(d in fp_lower for d in ["/components/", "/pages/", "/views/", "/screens/", "/app/", "/src/app/"]):
        if any(d in fp_lower for d in [".tsx", ".jsx", ".vue", ".svelte"]):
            return "frontend"
    if any(d in fp_lower for d in ["/services/", "/handlers/", "/controllers/", "/core/", "/lib/"]):
        return "backend"
    if any(d in fp_lower for d in ["/middleware/", "/guards/", "/interceptors/"]):
        return "middleware"

    # Filename-based (fallback)
    name = fp_lower.split("/")[-1].split(".")[0]
    if any(p in name for p in FRONTEND_PATTERNS):
        return "frontend"
    if any(p in name for p in API_PATTERNS):
        return "api"
    if any(p in name for p in DB_PATTERNS):
        return "database"
    if any(p in name for p in BACKEND_PATTERNS):
        return "backend"

    return "unknown"


def map_architecture(
    classification: ProblemClassification,
    project_id: str,
    tenant_id: str = None,
) -> ArchitectureMap:
    """
    Map a classified problem to the code architecture.
    Finds relevant files across all layers.
    """
    arch = ArchitectureMap()

    # Collect all search terms
    terms = list(classification.keywords)
    terms.extend(classification.likely_files)
    terms.append(classification.domain.replace("_", " "))
    terms = [t for t in terms if t and len(t) > 2]

    if not terms:
        return arch

    # Search with multiple terms
    all_files = {}
    try:
        from indexer.search import hybrid_search

        for term in terms[:8]:
            results = hybrid_search(project_id, term, limit=5)
            for r in results:
                fp = r["file_path"].split("#")[0]
                if fp not in all_files or r["score"] > all_files[fp]["score"]:
                    all_files[fp] = {"file_path": fp, "snippet": r["snippet"], "score": r["score"]}
    except Exception as e:
        print(f"[arch_mapper] Search error: {e}")
        return arch

    # Classify each file into layers
    for fp, data in all_files.items():
        layer = _classify_file_layer(fp)
        code_layer = CodeLayer(
            file_path=fp,
            layer=layer,
            relevance=data["score"],
            snippet=data["snippet"][:200],
        )

        if layer in ("backend", "middleware"):
            arch.backend.append(code_layer)
        elif layer == "frontend":
            arch.frontend.append(code_layer)
        elif layer == "api":
            arch.backend.append(code_layer)  # API is part of backend
            # Extract endpoint path from snippet
            _extract_endpoints(data["snippet"], arch.api_endpoints)
        elif layer == "database":
            # Extract table names
            _extract_tables(data["snippet"], arch.db_tables)
            arch.backend.append(code_layer)

    # Sort by relevance
    arch.backend.sort(key=lambda x: x.relevance, reverse=True)
    arch.frontend.sort(key=lambda x: x.relevance, reverse=True)
    arch.api_endpoints = list(dict.fromkeys(arch.api_endpoints))
    arch.db_tables = list(dict.fromkeys(arch.db_tables))
    arch.total_files_found = len(all_files)

    # Determine entry point based on sensitivity
    if classification.sensitivity == "backend" and arch.backend:
        arch.entry_point = arch.backend[0].file_path
    elif classification.sensitivity == "frontend" and arch.frontend:
        arch.entry_point = arch.frontend[0].file_path
    elif arch.backend:
        arch.entry_point = arch.backend[0].file_path
    elif arch.frontend:
        arch.entry_point = arch.frontend[0].file_path

    # Build chain summary
    arch.chain_summary = _build_chain_summary(arch, classification)

    return arch


def _extract_endpoints(snippet: str, endpoints: list[str]):
    """Extract API endpoint paths from code snippet."""
    import re
    # Match patterns like @Get('/path'), router.post('/path'), '/api/path'
    patterns = [
        r"""['"]/(api/[a-zA-Z0-9/_-]+)['"]""",
        r"""@(?:Get|Post|Put|Delete|Patch)\s*\(\s*['"]([^'"]+)['"]""",
        r"""\.(?:get|post|put|delete|patch)\s*\(\s*['"]([^'"]+)['"]""",
    ]
    for pattern in patterns:
        for match in re.findall(pattern, snippet, re.IGNORECASE):
            if match and len(match) > 1:
                endpoints.append(match if match.startswith("/") else f"/{match}")


def _extract_tables(snippet: str, tables: list[str]):
    """Extract database table names from code snippet."""
    import re
    patterns = [
        r"""(?:FROM|INTO|UPDATE|JOIN)\s+[`"']?(\w+)[`"']?""",
        r"""@(?:Entity|Table)\s*\(\s*['"](\w+)['"]""",
        r"""tableName\s*[:=]\s*['"](\w+)['"]""",
    ]
    for pattern in patterns:
        for match in re.findall(pattern, snippet, re.IGNORECASE):
            if match and len(match) > 2 and match.lower() not in ("select", "where", "set"):
                tables.append(match)


def _build_chain_summary(arch: ArchitectureMap, classification: ProblemClassification) -> str:
    """Build a human-readable chain description."""
    parts = []

    if arch.frontend:
        parts.append(f"Frontend: {', '.join(f.file_path.split('/')[-1] for f in arch.frontend[:3])}")
    if arch.api_endpoints:
        parts.append(f"API: {', '.join(arch.api_endpoints[:3])}")
    if arch.backend:
        parts.append(f"Backend: {', '.join(f.file_path.split('/')[-1] for f in arch.backend[:3])}")
    if arch.db_tables:
        parts.append(f"DB: {', '.join(arch.db_tables[:3])}")

    if not parts:
        return "No architecture chain found"

    chain = " → ".join(parts)
    return f"[{classification.domain}] {chain}"
