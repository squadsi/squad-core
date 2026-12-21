"""
chain_tracer.py — Traces the full execution chain from a starting file.

Given an entry point file, finds:
  - What it imports (dependencies)
  - What imports IT (callers/consumers)
  - API endpoints it defines or calls
  - Database tables it touches
  - Frontend components that consume its API

This builds the full picture: frontend → API → backend → database.
The agent can then read the ENTIRE chain, not just one file.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class ChainNode:
    file_path: str
    layer: str              # frontend, api, backend, database
    role: str               # "entry_point", "dependency", "caller", "consumer"
    connection: str = ""    # how it connects (import, http_call, db_query)


@dataclass
class ExecutionChain:
    entry_point: str
    nodes: list[ChainNode] = field(default_factory=list)
    api_endpoints: list[str] = field(default_factory=list)
    db_tables: list[str] = field(default_factory=list)
    read_order: list[str] = field(default_factory=list)  # optimal file reading order


# ── Import/Export extraction ─────────────────────────────────────────

def _extract_exports(content: str, file_path: str) -> set[str]:
    """Extract exported function/class names from a file."""
    exports = set()
    fp_lower = file_path.lower()

    if fp_lower.endswith((".ts", ".tsx", ".js", ".jsx")):
        # TypeScript/JavaScript exports
        patterns = [
            r'export\s+(?:default\s+)?(?:function|class|const|let|var)\s+(\w+)',
            r'export\s+\{\s*([^}]+)\}',
            r'module\.exports\s*=\s*\{\s*([^}]+)\}',
            r'module\.exports\.(\w+)',
        ]
        for p in patterns:
            for m in re.findall(p, content):
                for name in m.split(","):
                    name = name.strip().split(" as ")[0].strip()
                    if name and len(name) > 1:
                        exports.add(name)

    elif fp_lower.endswith(".py"):
        # Python — top-level functions and classes
        for m in re.findall(r'^(?:def|class)\s+(\w+)', content, re.MULTILINE):
            if not m.startswith("_"):
                exports.add(m)

    elif fp_lower.endswith((".cs", ".java")):
        # C#/Java — public methods and classes
        for m in re.findall(r'public\s+(?:static\s+)?(?:\w+\s+)+(\w+)\s*[({]', content):
            exports.add(m)

    return exports


def _extract_imports(content: str, file_path: str) -> list[str]:
    """Extract import paths from a file."""
    imports = []
    fp_lower = file_path.lower()

    if fp_lower.endswith((".ts", ".tsx", ".js", ".jsx")):
        # import { x } from './path' or import x from './path'
        for m in re.findall(r"""from\s+['"]([^'"]+)['"]""", content):
            imports.append(m)
        # require('./path')
        for m in re.findall(r"""require\s*\(\s*['"]([^'"]+)['"]""", content):
            imports.append(m)

    elif fp_lower.endswith(".py"):
        # from module import x, import module
        for m in re.findall(r'^from\s+([\w.]+)\s+import', content, re.MULTILINE):
            imports.append(m)
        for m in re.findall(r'^import\s+([\w.]+)', content, re.MULTILINE):
            imports.append(m)

    elif fp_lower.endswith((".cs",)):
        # using Namespace.Module
        for m in re.findall(r'^using\s+([\w.]+);', content, re.MULTILINE):
            imports.append(m)

    return imports


def _extract_api_calls(content: str) -> list[str]:
    """Extract HTTP API calls from frontend code."""
    calls = []
    patterns = [
        r"""(?:fetch|axios\.(?:get|post|put|delete|patch))\s*\(\s*[`'"](\/[^`'"]+)[`'"]""",
        r"""(?:http|api)\.\w+\s*\(\s*[`'"](\/[^`'"]+)[`'"]""",
        r"""url\s*[:=]\s*[`'"](\/api\/[^`'"]+)[`'"]""",
    ]
    for p in patterns:
        for m in re.findall(p, content, re.IGNORECASE):
            calls.append(m)
    return calls


def _extract_db_references(content: str) -> list[str]:
    """Extract database table references from backend code."""
    tables = []
    patterns = [
        r"""(?:FROM|INTO|UPDATE|JOIN|TABLE)\s+[`"']?(\w{3,})[`"']?""",
        r"""\.(?:find|findOne|findMany|create|update|delete|aggregate)\s*\(""",  # ORM methods
        r"""@(?:Entity|Table|Collection)\s*\(\s*['"](\w+)['"]""",
        r"""(?:schema|model)\s*\(\s*['"](\w+)['"]""",
    ]
    for p in patterns:
        for m in re.findall(p, content, re.IGNORECASE):
            if m and len(m) > 2 and m.lower() not in ("select", "where", "set", "and", "not", "null"):
                tables.append(m)
    return list(dict.fromkeys(tables))


# ── Chain tracing ────────────────────────────────────────────────────

def trace_chain(
    entry_point: str,
    project_id: str,
    max_depth: int = 3,
) -> ExecutionChain:
    """
    Trace the execution chain from an entry point file.
    Finds dependencies, callers, API endpoints, and DB tables.
    """
    chain = ExecutionChain(entry_point=entry_point)

    # Read entry point
    entry_content = _read_file(project_id, entry_point)
    if not entry_content:
        return chain

    entry_layer = _detect_layer(entry_point)
    chain.nodes.append(ChainNode(
        file_path=entry_point, layer=entry_layer, role="entry_point"
    ))
    chain.read_order.append(entry_point)

    # Extract what this file exports (for finding callers)
    exports = _extract_exports(entry_content, entry_point)

    # Extract its imports (dependencies)
    imports = _extract_imports(entry_content, entry_point)

    # Extract API calls (if frontend)
    if entry_layer == "frontend":
        api_calls = _extract_api_calls(entry_content)
        chain.api_endpoints.extend(api_calls)

    # Extract DB references (if backend)
    if entry_layer in ("backend", "api"):
        db_refs = _extract_db_references(entry_content)
        chain.db_tables.extend(db_refs)

    # Find callers — who imports/uses this file's exports
    if exports:
        callers = _find_callers(project_id, entry_point, exports, max_results=5)
        for caller_path, connection in callers:
            caller_layer = _detect_layer(caller_path)
            chain.nodes.append(ChainNode(
                file_path=caller_path, layer=caller_layer,
                role="caller", connection=connection
            ))
            if caller_path not in chain.read_order:
                chain.read_order.append(caller_path)

            # If caller is frontend, check what API it calls
            if caller_layer == "frontend":
                caller_content = _read_file(project_id, caller_path)
                if caller_content:
                    chain.api_endpoints.extend(_extract_api_calls(caller_content))

    # Find dependencies — what this file imports that's in the same project
    for imp in imports[:5]:
        dep_path = _resolve_import(project_id, imp, entry_point)
        if dep_path:
            dep_layer = _detect_layer(dep_path)
            chain.nodes.append(ChainNode(
                file_path=dep_path, layer=dep_layer,
                role="dependency", connection=f"imported by {entry_point.split('/')[-1]}"
            ))
            if dep_path not in chain.read_order:
                chain.read_order.append(dep_path)

            # Extract DB refs from dependencies
            dep_content = _read_file(project_id, dep_path)
            if dep_content and dep_layer in ("backend", "database"):
                chain.db_tables.extend(_extract_db_references(dep_content))

    # Deduplicate
    chain.api_endpoints = list(dict.fromkeys(chain.api_endpoints))
    chain.db_tables = list(dict.fromkeys(chain.db_tables))

    return chain


# ── Helpers ──────────────────────────────────────────────────────────

def _read_file(project_id: str, file_path: str) -> str | None:
    """Read file content from the code index."""
    try:
        from indexer.search import get_file_from_index
        return get_file_from_index(project_id, file_path)
    except Exception:
        return None


def _detect_layer(file_path: str) -> str:
    """Quick layer detection from file path."""
    from v2.reasoning.architecture_mapper import _classify_file_layer
    return _classify_file_layer(file_path)


def _find_callers(project_id: str, file_path: str, exports: set[str], max_results: int = 5) -> list[tuple[str, str]]:
    """Find files that import/use the given file's exports."""
    callers = []

    # Search for the file name in import statements
    file_name = file_path.split("/")[-1].split(".")[0]

    try:
        from indexer.search import search
        # Search for import references to this file
        results = search(project_id, file_name, limit=max_results * 2)
        for r in results:
            fp = r["file_path"].split("#")[0]
            if fp != file_path:  # Don't include self
                callers.append((fp, f"imports {file_name}"))
                if len(callers) >= max_results:
                    break
    except Exception:
        pass

    # Also search for exported function names
    if len(callers) < max_results:
        for export_name in list(exports)[:3]:
            try:
                from indexer.search import search
                results = search(project_id, export_name, limit=3)
                for r in results:
                    fp = r["file_path"].split("#")[0]
                    if fp != file_path and fp not in [c[0] for c in callers]:
                        callers.append((fp, f"uses {export_name}"))
                        if len(callers) >= max_results:
                            return callers
            except Exception:
                pass

    return callers


def _resolve_import(project_id: str, import_path: str, source_file: str) -> str | None:
    """Try to resolve an import path to an actual file in the index."""
    # Clean the import path
    clean = import_path.replace(".", "/").strip("./")
    name = clean.split("/")[-1]

    if not name or len(name) < 2:
        return None

    try:
        from indexer.search import search
        results = search(project_id, name, limit=3)
        for r in results:
            fp = r["file_path"].split("#")[0]
            if fp != source_file and name.lower() in fp.lower():
                return fp
    except Exception:
        pass

    return None
