"""
memory/lifecycle_graph.py — Lifecycle Knowledge Graph

Multi-layer evidence-fused intelligence:
  Layer A: Static extraction (regex/AST) → structural edges
  Layer B: LLM enrichment → semantic edges
  Layer C: Task-validated → confirmed edges (highest confidence)

Nodes: Project, File, Class, Method, Route, HTTPCall, Service, Provider, Component
Edges: SERVES_ROUTE, CALLS_HTTP, INJECTS, CALLS_METHOD, USES_PROVIDER, etc.

Every edge has: source (ast/regex/llm/task_validated), confidence (0-1), evidence
"""

import re
from typing import Optional

import db as _db

# ═══════════════════════════════════════════════════════════════════════════
# Node/Edge CRUD
# ═══════════════════════════════════════════════════════════════════════════

def upsert_node(tenant_id: str, workspace_id: str, project_id: str,
                node_type: str, name: str, file_path: str = "", metadata: dict = None) -> int:
    """Insert or get a node. Returns node ID."""
    with _db.get_cursor() as cur:
        cur.execute("""
            INSERT INTO lifecycle_nodes (tenant_id, workspace_id, project_id, node_type, name, file_path, metadata)
            VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (tenant_id, project_id, node_type, name) DO UPDATE SET
                file_path = COALESCE(NULLIF(EXCLUDED.file_path, ''), lifecycle_nodes.file_path),
                metadata = lifecycle_nodes.metadata || EXCLUDED.metadata
            RETURNING id
        """, (tenant_id, workspace_id, project_id, node_type, name, file_path or "",
              __import__('json').dumps(metadata or {})))
        return cur.fetchone()["id"]


def add_edge(tenant_id: str, workspace_id: str, from_id: int, to_id: int,
             edge_type: str, source: str, confidence: float, evidence: str = "") -> int:
    """Add an edge. If same edge exists, update confidence if higher."""
    with _db.get_cursor() as cur:
        # Check existing
        cur.execute("""
            SELECT id, confidence, source FROM lifecycle_edges
            WHERE source_node_id = %s AND target_node_id = %s AND edge_type = %s AND tenant_id = %s
        """, (from_id, to_id, edge_type, tenant_id))
        existing = cur.fetchone()

        if existing:
            # Update if new evidence is stronger
            if confidence > existing["confidence"] or source == "task_validated":
                cur.execute("""
                    UPDATE lifecycle_edges SET confidence = %s, source = %s, evidence = %s, updated_at = NOW()
                    WHERE id = %s RETURNING id
                """, (max(confidence, existing["confidence"]), source, evidence, existing["id"]))
            return existing["id"]
        else:
            cur.execute("""
                INSERT INTO lifecycle_edges (tenant_id, workspace_id, source_node_id, target_node_id, edge_type, source, confidence, evidence)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
            """, (tenant_id, workspace_id, from_id, to_id, edge_type, source, confidence, evidence))
            return cur.fetchone()["id"]


def add_validated_task_to_edge(edge_id: int, task_id: str):
    """Mark an edge as validated by a completed task."""
    with _db.get_cursor() as cur:
        cur.execute("""
            UPDATE lifecycle_edges
            SET validated_by_tasks = array_append(validated_by_tasks, %s::int),
                confidence = LEAST(0.99, confidence + 0.1),
                source = 'task_validated',
                updated_at = NOW()
            WHERE id = %s
        """, (task_id, edge_id))


# ═══════════════════════════════════════════════════════════════════════════
# Layer A: Static Extraction (regex-based, framework-aware)
# ═══════════════════════════════════════════════════════════════════════════

# Route patterns per framework
_ROUTE_PATTERNS = {
    "aspnet": re.compile(r'\[(Http(?:Post|Get|Put|Delete))\("([^"]+)"\)\]'),
    "fastapi": re.compile(r'@app\.(post|get|put|delete)\("([^"]+)"\)'),
    "express": re.compile(r'router\.(post|get|put|delete)\("([^"]+)"'),
    "django": re.compile(r'path\("([^"]+)"'),
    "spring": re.compile(r'@(Post|Get|Put|Delete)Mapping\("([^"]+)"\)'),
    "laravel": re.compile(r"Route::(post|get|put|delete)\('([^']+)'"),
    "go": re.compile(r'r\.(POST|GET|PUT|DELETE)\("([^"]+)"'),
}

# HTTP call patterns
_CALL_PATTERNS = {
    "angular": re.compile(r'this\.http\.(post|get|put|delete)\s*[(<]\s*[`\'"]([^`\'"]+)[`\'"]'),
    "fetch": re.compile(r'fetch\([`\'"]([^`\'"]+)[`\'"]'),
    "axios": re.compile(r'axios\.(post|get|put|delete)\([`\'"]([^`\'"]+)[`\'"]'),
    "httpclient_cs": re.compile(r'(?:client|_http|httpClient)\.(Post|Get|Put|Delete|Send)Async\s*\('),
}

# Dependency injection patterns
_DI_PATTERNS = {
    "csharp": re.compile(r'(?:private|readonly)\s+(?:readonly\s+)?(\w+)\s+_(\w+)'),
    "python": re.compile(r'def\s+\w+\(.*?(\w+):\s*(\w+)\s*=\s*Depends'),
    "spring": re.compile(r'@Autowired\s+private\s+(\w+)\s+(\w+)'),
    "constructor_ts": re.compile(r'(?:private|public)\s+(\w+):\s*(\w+)'),
}


def extract_from_file(content: str, file_path: str) -> dict:
    """Extract nodes and edges from a single file using regex patterns."""
    result = {"routes": [], "calls": [], "dependencies": [], "classes": []}

    # Detect framework from content/path
    ext = file_path.rsplit(".", 1)[-1].lower() if "." in file_path else ""

    # Extract routes served
    for fw, pattern in _ROUTE_PATTERNS.items():
        for m in pattern.finditer(content):
            groups = m.groups()
            method = groups[0] if len(groups) > 1 else "GET"
            route = groups[-1]
            result["routes"].append({"method": method, "route": route, "framework": fw})

    # Extract HTTP calls made
    for fw, pattern in _CALL_PATTERNS.items():
        for m in pattern.finditer(content):
            groups = m.groups()
            url = groups[-1] if groups else ""
            method = groups[0] if len(groups) > 1 else "unknown"
            result["calls"].append({"method": method, "url": url, "framework": fw})

    # Extract dependencies
    for fw, pattern in _DI_PATTERNS.items():
        for m in pattern.finditer(content):
            groups = m.groups()
            type_name = groups[0]
            result["dependencies"].append({"type": type_name, "framework": fw})

    # Extract classes
    class_patterns = [
        re.compile(r'(?:public\s+)?class\s+(\w+)'),  # C#/Java
        re.compile(r'class\s+(\w+)'),  # Python/TS
        re.compile(r'export\s+class\s+(\w+)'),  # TS
    ]
    for p in class_patterns:
        for m in p.finditer(content):
            result["classes"].append(m.group(1))

    return result


def _extract_many(files: dict) -> dict:
    """capped_proc target: {path: extract_from_file(content, path)}."""
    return {fp: extract_from_file(content, fp) for fp, content in (files or {}).items()}


_CAPPED_MIN_CHARS = 200_000
_lg_log = __import__("observability.logging", fromlist=["get_logger"]).get_logger("squadcode.lifecycle_graph")


def extract_all(files: dict) -> dict:
    """Pass 1 over every file. Audit 2026-11-22 12:30: two of these regex passes ran as worker threads; a regex
    match holds the GIL, so the worker's event loop, its heartbeat AND the deadman starved for 10 min. Big inputs
    run in a memory / CPU capped child process (the worker only waits); a child that fails = no regex facts this
    time (logged), never a stalled worker. Small inputs / flag off / child cannot start → in-process."""
    total = sum(len(c or "") for c in (files or {}).values())
    try:
        from utils import capped_proc as cp  # noqa: PLC0415
        if total >= _CAPPED_MIN_CHARS and cp.enabled():
            try:
                return cp.run_capped("memory.lifecycle_graph:_extract_many", files,
                                     mem_mb=1024, cpu_s=300,
                                     timeout_s=600, label=f"lifecycle.extract files={len(files)}")
            except cp.ChildImportError as e:
                _lg_log.warning("lifecycle.capped_child_unavailable", error=str(e)[:160])
            except cp.CappedError as e:
                _lg_log.warning("lifecycle.regex_pass_skipped", error=str(e)[:200], files=len(files))
                return {}
    except ImportError as e:
        _lg_log.warning("lifecycle.capped_import_failed", error=type(e).__name__)
    return _extract_many(files)


def extract_project_graph(tenant_id: str, workspace_id: str, project_id: str) -> dict:
    """
    Extract lifecycle graph from indexed code. Two passes:
    Pass 1 (regex): Fast bulk extraction on ALL matching files — routes, classes, deps
    Pass 2 (LLM): Targeted extraction on key files (controllers/services) — catches what regex misses
    Regex results are always stored. LLM results override with higher confidence.
    """
    stats = {"nodes": 0, "edges": 0, "files_scanned": 0, "llm_enriched": 0}

    with _db.get_cursor() as cur:
        # Phase F: F4 — add tenant_id filter (migration 041 added the
        # column with intent that all reads scope by it). Pre-fix the
        # query was vulnerable to cross-tenant project_id collisions.
        cur.execute("""
            SELECT file_path, content FROM code_index
            WHERE tenant_id = %s
              AND project_id = %s
              AND (file_path LIKE '%%Controller%%' OR file_path LIKE '%%Service%%'
                   OR file_path LIKE '%%Handler%%' OR file_path LIKE '%%service%%'
                   OR file_path LIKE '%%component%%' OR file_path LIKE '%%Provider%%')
        """, (tenant_id, project_id))
        rows = cur.fetchall()

    # Deduplicate by file path (chunks may repeat)
    seen_files = {}
    for row in rows:
        fp = row["file_path"].split("#")[0]
        content = row["content"] or ""
        if not content:
            continue
        if fp not in seen_files or len(content) > len(seen_files[fp]):
            seen_files[fp] = content

    # ── Pass 1: Regex (all files) — in a capped child process ──
    extracted_of = extract_all(seen_files)
    for fp, content in seen_files.items():
        stats["files_scanned"] += 1
        extracted = extracted_of.get(fp)
        if extracted is None:
            continue

        file_node = upsert_node(tenant_id, workspace_id, project_id, "file", fp, fp)

        for route in extracted["routes"]:
            route_name = f"{route['method']} /{route['route']}"
            route_node = upsert_node(tenant_id, workspace_id, project_id, "route", route_name, fp,
                                     {"method": route["method"], "framework": route["framework"]})
            add_edge(tenant_id, workspace_id, file_node, route_node, "SERVES_ROUTE", "regex", 0.85,
                     f"{route['method']} /{route['route']}")
            stats["nodes"] += 1
            stats["edges"] += 1

        for cls in extracted["classes"]:
            cls_node = upsert_node(tenant_id, workspace_id, project_id, "class", cls, fp)
            add_edge(tenant_id, workspace_id, file_node, cls_node, "DEFINES", "regex", 0.95, f"class {cls}")
            stats["nodes"] += 1

        for dep in extracted["dependencies"]:
            dep_node = upsert_node(tenant_id, workspace_id, project_id, "service", dep["type"], "",
                                   {"framework": dep["framework"]})
            add_edge(tenant_id, workspace_id, file_node, dep_node, "INJECTS", "regex", 0.8,
                     f"depends on {dep['type']}")
            stats["edges"] += 1

        for call in extracted["calls"]:
            call_node = upsert_node(tenant_id, workspace_id, project_id, "http_call",
                                    f"{call['method']} {call['url']}", fp)
            add_edge(tenant_id, workspace_id, file_node, call_node, "CALLS_HTTP", "regex", 0.75,
                     f"{call['method']} {call['url']}")
            stats["edges"] += 1

    # ── Pass 2: LLM on key files (controllers + main services only) ──
    # Only files likely to have routes or orchestrate calls — max 15 files
    _key_patterns = ["Controller", "controller", "Router", "router", "Handler", "handler",
                     "App.py", "app.py", "main.py", "server.", "index.ts", "index.js"]
    key_files = [(fp, c) for fp, c in seen_files.items()
                 if any(p in fp for p in _key_patterns)][:15]

    if key_files:
        try:
            from claude_runner import _get_litellm_model, model_out_limit, quick_llm
            _lg1_model, _ = _get_litellm_model("metadata")
            for fp, content in key_files:
                try:
                    result = quick_llm(
                        messages=[{"role": "user", "content": (
                            f"File: {fp}\n"
                            "Extract ONE per line:\n"
                            "ROUTE: METHOD /path\n"
                            "CALLS: ServiceName.MethodName\n"
                            "EXTERNAL: METHOD https://api.example.com/path\n"
                            "INJECTS: ServiceType\n"
                            "Only confirmed items.\n\n"
                            f"```\n{content[:2500]}\n```"
                        )}],
                        task_type="metadata", max_tokens=model_out_limit(_lg1_model),
                    )
                    file_node = upsert_node(tenant_id, workspace_id, project_id, "file", fp, fp)

                    # Validate each extracted line before storing
                    _valid_methods = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}
                    _stored = 0
                    for line in result.split("\n"):
                        line = line.strip()
                        if not line or ":" not in line:
                            continue

                        if line.startswith("ROUTE:"):
                            parts = line[6:].strip().split(" ", 1)
                            if len(parts) < 2:
                                continue  # Invalid: no path
                            method, path = parts[0].upper(), parts[1]
                            if method not in _valid_methods:
                                continue  # Invalid HTTP method
                            if not path.startswith("/"):
                                continue  # Invalid path
                            rn = upsert_node(tenant_id, workspace_id, project_id, "route", f"{method} {path}", fp)
                            add_edge(tenant_id, workspace_id, file_node, rn, "SERVES_ROUTE", "llm", 0.9, line)
                            stats["nodes"] += 1; stats["edges"] += 1; _stored += 1

                        elif line.startswith("CALLS:"):
                            target = line[6:].strip()
                            if not target or len(target) < 3 or target.lower() in ("x", "none", "n/a"):
                                continue  # LLM echoed placeholder
                            tn = upsert_node(tenant_id, workspace_id, project_id, "method", target, "")
                            add_edge(tenant_id, workspace_id, file_node, tn, "CALLS_METHOD", "llm", 0.85, line)
                            stats["edges"] += 1; _stored += 1

                        elif line.startswith("EXTERNAL:"):
                            target = line[9:].strip()
                            if not target or "example.com" in target or len(target) < 5:
                                continue  # LLM echoed the prompt example
                            en = upsert_node(tenant_id, workspace_id, project_id, "external_api", target, "")
                            add_edge(tenant_id, workspace_id, file_node, en, "CALLS_EXTERNAL", "llm", 0.85, line)
                            stats["edges"] += 1; _stored += 1

                        elif line.startswith("INJECTS:"):
                            svc = line[8:].strip()
                            if not svc or len(svc) < 2 or svc.lower() in ("x", "none", "n/a", "servicetype"):
                                continue  # LLM echoed placeholder
                            sn = upsert_node(tenant_id, workspace_id, project_id, "service", svc, "")
                            add_edge(tenant_id, workspace_id, file_node, sn, "INJECTS", "llm", 0.9, line)
                            stats["edges"] += 1; _stored += 1

                    if _stored > 0:
                        stats["llm_enriched"] += 1
                except Exception as _fe:
                    pass  # LLM failed for this file — regex results remain
            print(f"[lifecycle] LLM enriched {stats['llm_enriched']}/{len(key_files)} key files", flush=True)
        except Exception as _le:
            print(f"[lifecycle] LLM enrichment skipped: {_le}", flush=True)

    return stats


# ═══════════════════════════════════════════════════════════════════════════
# Layer B: LLM Enrichment (targeted, not bulk)
# ═══════════════════════════════════════════════════════════════════════════

async def enrich_unresolved_edges(tenant_id: str, workspace_id: str, project_id: str, max_files: int = 10):
    """Use Haiku to resolve ambiguous connections in the graph."""
    import asyncio

    import litellm

    # Find files with routes but no downstream edges (dead ends)
    with _db.get_cursor() as cur:
        cur.execute("""
            SELECT DISTINCT n.name, n.file_path, n.id
            FROM lifecycle_nodes n
            JOIN lifecycle_edges e ON e.source_node_id = n.id
            WHERE n.tenant_id = %s AND n.project_id = %s
              AND n.node_type = 'file'
              AND e.edge_type = 'SERVES_ROUTE'
              AND NOT EXISTS (
                  SELECT 1 FROM lifecycle_edges e2
                  WHERE e2.source_node_id = n.id AND e2.edge_type IN ('CALLS_METHOD', 'USES_PROVIDER')
              )
            LIMIT %s
        """, (tenant_id, project_id, max_files))
        unresolved = cur.fetchall()

    if not unresolved:
        return {"enriched": 0}

    enriched = 0
    for node in unresolved:
        # Read file content from index — tenant-scoped (Phase F: F4).
        with _db.get_cursor() as cur:
            cur.execute(
                "SELECT content FROM code_index "
                "WHERE tenant_id = %s AND project_id = %s AND file_path = %s "
                "LIMIT 1",
                (tenant_id, project_id, node["name"]),
            )
            row = cur.fetchone()
        if not row:
            continue

        content = (row["content"] or "")[:3000]
        try:
            from claude_runner import _get_litellm_model, model_out_limit, quick_llm
            _lg2_model, _ = _get_litellm_model("metadata")
            result = await asyncio.get_event_loop().run_in_executor(
                None,
                lambda c=content, fp=node["name"], mt=model_out_limit(_lg2_model): quick_llm(
                    messages=[{"role": "user", "content": (
                        f"File: {fp}\nExtract: 1) Services/methods this file calls 2) External APIs it calls. "
                        f"Format: CALLS: ServiceName.MethodName\nEXTERNAL: POST https://api.example.com/path\n"
                        f"One per line. Only confirmed calls.\n\n```\n{c}\n```"
                    )}],
                    task_type="metadata", max_tokens=mt,
                )
            )

            for line in result.split("\n"):
                line = line.strip()
                if line.startswith("CALLS:"):
                    target = line[6:].strip()
                    target_node = upsert_node(tenant_id, workspace_id, project_id, "method", target, "")
                    add_edge(tenant_id, workspace_id, node["id"], target_node, "CALLS_METHOD", "llm", 0.7, result[:100])
                    enriched += 1
                elif line.startswith("EXTERNAL:"):
                    target = line[9:].strip()
                    target_node = upsert_node(tenant_id, workspace_id, project_id, "external_api", target, "")
                    add_edge(tenant_id, workspace_id, node["id"], target_node, "CALLS_EXTERNAL", "llm", 0.7, result[:100])
                    enriched += 1
        except Exception as e:
            print(f"[lifecycle] LLM enrichment failed for {node['name']}: {e}")

    return {"enriched": enriched}


# ═══════════════════════════════════════════════════════════════════════════
# Chain Synthesis — Build feature chains from graph (LLM, runs during indexing)
# ═══════════════════════════════════════════════════════════════════════════

def synthesize_chains_from_graph(tenant_id: str, workspace_id: str):
    """
    After Layer A extraction, ask Haiku to synthesize feature chains from the graph.
    This gives new workspaces lifecycle intelligence BEFORE any task completes.
    Runs once during indexing. Cost: ~$0.01 per workspace.
    """
    import json

    import litellm

    # Collect all routes and their files across all projects
    with _db.get_cursor() as cur:
        cur.execute("""
            SELECT n.name as route, n.file_path, n.project_id,
                   n2.name as service_name, n2.node_type as service_type
            FROM lifecycle_nodes n
            LEFT JOIN lifecycle_edges e ON e.source_node_id = (
                SELECT id FROM lifecycle_nodes WHERE file_path = n.file_path
                AND tenant_id = n.tenant_id AND node_type = 'file' LIMIT 1
            ) AND e.edge_type = 'INJECTS'
            LEFT JOIN lifecycle_nodes n2 ON n2.id = e.target_node_id
            WHERE n.tenant_id = %s AND n.workspace_id = %s AND n.node_type = 'route'
            ORDER BY n.project_id, n.name
            LIMIT 60
        """, (tenant_id, workspace_id))
        routes = cur.fetchall()

    if not routes:
        print("[lifecycle] No routes found — skipping chain synthesis", flush=True)
        return

    # Format routes for LLM
    route_text = []
    for r in routes:
        deps = f" (uses: {r['service_name']})" if r.get("service_name") else ""
        route_text.append(f"  {r['route']} → {r['file_path']}{deps}")

    routes_block = "\n".join(route_text[:50])

    # Get project names
    from identity.resolver import load_json
    projects = load_json("projects")
    ws_projects = {pid: p.get("name", pid) for pid, p in projects.items()
                   if p.get("workspace_id") == workspace_id}
    proj_names = ", ".join(f"{name} ({pid})" for pid, name in ws_projects.items())

    try:
        from claude_runner import _get_litellm_model, model_out_limit, quick_llm
        _lg3_model, _ = _get_litellm_model("metadata")
        result = quick_llm(
            messages=[{"role": "user", "content": (
                f"Projects: {proj_names}\n\n"
                f"API Routes:\n{routes_block}\n\n"
                "Identify the main FEATURES and their request chains.\n"
                "Output JSON array:\n"
                '[{"feature": "short name", "chain": ["step1", "step2", ...], "files": ["file1.cs", ...]}]\n'
                "Max 8 features. Only include features you're confident about."
            )}],
            task_type="metadata", max_tokens=model_out_limit(_lg3_model),
        )

        # Parse JSON from response
        # Handle markdown code blocks
        result = result.strip()
        if result.startswith("```"):
            result = result.split("\n", 1)[1] if "\n" in result else result[3:]
        if result.endswith("```"):
            result = result[:-3]
        result = result.strip()

        chains = json.loads(result)
        if not isinstance(chains, list):
            print(f"[lifecycle] Chain synthesis returned non-list: {type(chains)}", flush=True)
            return
        saved = 0
        for chain_data in chains:
            if not isinstance(chain_data, dict):
                continue
            feature = chain_data.get("feature", "")
            chain = chain_data.get("chain", [])
            files = chain_data.get("files", [])
            # Validation: feature must be meaningful, chain must have 2+ steps
            if not feature or len(feature) < 3:
                continue
            if not isinstance(chain, list) or len(chain) < 2:
                continue
            if not all(isinstance(s, str) for s in chain):
                continue
                save_validated_chain(
                    tenant_id, workspace_id, feature,
                    chain, files, "indexing", confidence=0.6  # Lower than task-validated
                )
                saved += 1

        print(f"[lifecycle] Synthesized {saved} feature chains from graph", flush=True)

    except Exception as e:
        print(f"[lifecycle] Chain synthesis failed: {e}", flush=True)


# ═══════════════════════════════════════════════════════════════════════════
# Layer C: Task-Validated Chains (from solved tasks)
# ═══════════════════════════════════════════════════════════════════════════

def save_validated_chain(tenant_id: str, workspace_id: str, feature: str,
                         chain: list, files: list, task_id: str, confidence: float = 0.9):
    """Save a validated feature chain from a completed task."""
    import json
    with _db.get_cursor() as cur:
        # Check if chain for this feature exists
        cur.execute("""
            SELECT id, validated_by_tasks, confidence FROM lifecycle_chains
            WHERE tenant_id = %s AND workspace_id = %s AND feature = %s
        """, (tenant_id, workspace_id, feature))
        existing = cur.fetchone()

        if existing:
            tasks = existing["validated_by_tasks"] or []
            if task_id not in tasks:
                tasks.append(task_id)
            new_conf = min(0.99, existing["confidence"] + 0.05)
            cur.execute("""
                UPDATE lifecycle_chains SET
                    chain = %s::jsonb, supporting_files = %s,
                    validated_by_tasks = %s, confidence = %s, updated_at = NOW()
                WHERE id = %s
            """, (json.dumps(chain), files, tasks, new_conf, existing["id"]))
        else:
            cur.execute("""
                INSERT INTO lifecycle_chains (tenant_id, workspace_id, feature, chain, supporting_files, validated_by_tasks, confidence)
                VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s)
            """, (tenant_id, workspace_id, feature, json.dumps(chain), files, [task_id], confidence))


# ═══════════════════════════════════════════════════════════════════════════
# Query Engine — Agent asks the graph
# ═══════════════════════════════════════════════════════════════════════════

def query_chain_for_feature(tenant_id: str, workspace_id: str, feature_keywords: str) -> str:
    """Query the graph for a feature chain. Returns formatted markdown for agent prompt."""
    import json

    # 1. Check validated chains first (highest confidence)
    # Use OR matching (any keyword matches) not AND (all must match)
    _words = [w.strip() for w in feature_keywords.split() if len(w.strip()) >= 3]
    _or_query = " | ".join(_words[:5]) if _words else feature_keywords
    with _db.get_cursor() as cur:
        cur.execute("""
            SELECT feature, chain, supporting_files, confidence, validated_by_tasks,
                   ts_rank(to_tsvector('english', feature), to_tsquery('english', %s)) as score
            FROM lifecycle_chains
            WHERE tenant_id = %s AND workspace_id = %s
              AND to_tsvector('english', feature) @@ to_tsquery('english', %s)
            ORDER BY score DESC, confidence DESC
            LIMIT 3
        """, (_or_query, tenant_id, workspace_id, _or_query))
        chains = cur.fetchall()

    if chains:
        lines = ["## Known Lifecycle Chains\n"]
        for c in chains:
            chain_list = c["chain"] if isinstance(c["chain"], list) else json.loads(c["chain"])
            files = c["supporting_files"] or []
            lines.append(f"### {c['feature']} (confidence: {c['confidence']:.0%})")
            lines.append(f"Chain: {' → '.join(chain_list)}")
            if files:
                lines.append(f"Files: {', '.join(f'`{f}`' for f in files[:6])}")
            lines.append(f"Validated by {len(c['validated_by_tasks'] or [])} tasks\n")
        return "\n".join(lines)

    # 2. Fall back to graph edges
    with _db.get_cursor() as cur:
        cur.execute("""
            SELECT n.name, n.node_type, n.file_path, e.edge_type, e.confidence, e.source,
                   n2.name as target_name, n2.node_type as target_type
            FROM lifecycle_nodes n
            JOIN lifecycle_edges e ON e.source_node_id = n.id
            JOIN lifecycle_nodes n2 ON e.target_node_id = n2.id
            WHERE n.tenant_id = %s AND n.workspace_id = %s
              AND (n.name ILIKE %s OR n2.name ILIKE %s)
            ORDER BY e.confidence DESC
            LIMIT 10
        """, (tenant_id, workspace_id, f"%{feature_keywords}%", f"%{feature_keywords}%"))
        edges = cur.fetchall()

    if edges:
        lines = ["## Related Graph Edges\n"]
        for e in edges:
            lines.append(f"- {e['name']} —[{e['edge_type']}]→ {e['target_name']} ({e['source']}, {e['confidence']:.0%})")
        return "\n".join(lines)

    return ""
