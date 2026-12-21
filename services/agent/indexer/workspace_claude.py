"""
workspace_claude.py — Generates workspace-level CLAUDE.md

This is the TOP-LEVEL routing guide. It tells the agent:
- What each project does
- How projects connect to each other
- Where to start for any type of task
- Which project owns which responsibility
"""

import os
import re
from pathlib import Path

DATA_PATH = Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data"))


def _read_project_skills(pid: str, tenant_id: str) -> dict:
    """Read framework/language/endpoints from a project's SKILLS.md."""
    result = {"framework": "", "language": "", "endpoints": 0, "models": 0}
    try:
        from workspace.store import read_file as store_read
        sc = store_read(tenant_id, "project", pid, "SKILLS.md")
        if not sc:
            return result
        sc = sc[:2000]
        fw = re.search(r'\*\*Frameworks\*\*\s*\|\s*([^\n|]+)', sc)
        lang = re.search(r'\*\*Languages\*\*\s*\|\s*([^\n|]+)', sc)
        ep = re.search(r'\*\*API Endpoints\*\*\s*\|\s*(\d+)', sc)
        mod = re.search(r'\*\*Data Models\*\*\s*\|\s*(\d+)', sc)
        if fw: result["framework"] = fw.group(1).strip()
        if lang: result["language"] = lang.group(1).strip()
        if ep: result["endpoints"] = int(ep.group(1))
        if mod: result["models"] = int(mod.group(1))
    except Exception:
        pass
    return result


def _read_project_claude(pid: str, tenant_id: str) -> dict:
    """Read key info from project's CLAUDE.md."""
    result = {"modules": [], "entry_points": [], "build_cmd": "", "restore_cmd": ""}
    try:
        from workspace.store import read_file as store_read
        content = store_read(tenant_id, "project", pid, "CLAUDE.md")
        if not content:
            return result
        content = content[:4000]

        # Extract build commands
        restore = re.search(r'\*\*Restore dependencies\*\*\s*\|\s*`([^`]+)`', content)
        build = re.search(r'\*\*Build\*\*\s*\|\s*`([^`]+)`', content)
        if restore: result["restore_cmd"] = restore.group(1)
        if build: result["build_cmd"] = build.group(1)

        # Extract top modules (from ## Modules table)
        for m in re.finditer(r'\|\s*`([^`]+)`\s*\|\s*(\d+)\s*\|\s*([^|]+)\|', content):
            result["modules"].append({
                "path": m.group(1).strip(),
                "files": int(m.group(2)),
                "purpose": m.group(3).strip(),
            })

        # Extract entry points
        for ep in re.finditer(r'- \[([^\]]+)\]\(([^)]+)\)\s*—\s*(.+)', content):
            result["entry_points"].append({
                "name": ep.group(1),
                "path": ep.group(2),
                "desc": ep.group(3).strip(),
            })
    except Exception:
        pass
    return result


def _find_api_connections(projects: dict) -> list:
    """Find how projects call each other's APIs by searching code."""
    connections = []
    try:
        import db
        for pid, proj in projects.items():
            name = proj.get("name", pid)
            with db.get_cursor() as cur:
                # Search for API base URLs, fetch calls, HttpClient calls
                cur.execute("""
                    SELECT file_path, content FROM code_index
                    WHERE project_id = %s
                    AND (content ILIKE '%%api/v1%%' OR content ILIKE '%%/api/%%'
                         OR content ILIKE '%%HttpClient%%' OR content ILIKE '%%apiService%%'
                         OR content ILIKE '%%environment.apiUrl%%' OR content ILIKE '%%baseUrl%%')
                    LIMIT 10
                """, (pid,))
                for r in cur.fetchall():
                    fp = r["file_path"]
                    content = (r["content"] or "")[:500]
                    # Extract API URLs
                    for url_match in re.finditer(r'["\'](?:https?://[^"\']+/api/|/api/v?\d*/?)([^"\']*)["\']', content):
                        connections.append({
                            "from_project": name,
                            "file": fp,
                            "api_path": f"/api/{url_match.group(1)}",
                        })
    except Exception:
        pass
    return connections[:15]


def _determine_role(stack: str) -> tuple:
    """Determine project role and keywords from stack."""
    sl = stack.lower()
    if any(x in sl for x in ["angular", "react", "vue", "next", "svelte"]):
        return "Frontend", ["URL", "route", "page", "component", "UI", "template", "CSS", "style"]
    elif any(x in sl for x in ["asp.net", "fastapi", "django", "flask", "spring"]):
        return "Backend", ["API", "endpoint", "controller", "service", "database", "model", "error 500"]
    elif any(x in sl for x in ["express", "nestjs", "koa"]):
        return "Backend", ["API", "endpoint", "route handler", "middleware"]
    return "Full Stack", []


def generate_workspace_claude(workspace_id: str, projects: dict) -> str:
    """Generate a comprehensive workspace CLAUDE.md."""

    # Gather data from each project
    proj_data = []
    for pid, proj in projects.items():
        name = proj.get("name", pid)
        tenant_id = proj.get("tenant_id", "")
        repos = ", ".join(proj.get("repos", {}).keys())

        skills = _read_project_skills(pid, tenant_id)
        claude = _read_project_claude(pid, tenant_id)

        stack = skills["framework"] or skills["language"] or "Unknown"
        role, keywords = _determine_role(stack)

        # Override: Angular + Express = Frontend (SSR)
        if "angular" in stack.lower():
            role = "Frontend"
            keywords = ["URL", "route", "page", "component", "UI", "template", "CSS", "style"]

        proj_data.append({
            "pid": pid, "name": name, "repos": repos, "stack": stack,
            "role": role, "keywords": keywords, "skills": skills, "claude": claude,
        })

    # Find cross-project connections
    connections = _find_api_connections(projects)

    # Determine architecture flow
    _backend = [p for p in proj_data if p["role"] == "Backend"]
    _frontend = [p for p in proj_data if p["role"] == "Frontend"]

    # Build the document
    lines = []
    lines.append(f"# Workspace: {workspace_id}")
    lines.append(f"> {len(projects)} projects. Auto-generated routing guide.\n")

    # Architecture overview
    if _frontend and _backend:
        fe_names = " + ".join(p["name"] for p in _frontend)
        be_names = " + ".join(p["name"] for p in _backend)
        lines.append("## Architecture\n")
        lines.append("```")
        lines.append(f"{fe_names} ({_frontend[0]['stack']})")
        lines.append("    ↓ calls API")
        lines.append(f"{be_names} ({_backend[0]['stack']})")
        lines.append("    ↓ reads/writes")
        lines.append("Database")
        lines.append("```\n")

    # Projects table
    lines.append("## Projects\n")
    for p in proj_data:
        lines.append(f"### {p['name']} — {p['role']}")
        lines.append(f"- **Stack:** {p['stack']}")
        lines.append(f"- **Repos:** {p['repos']}")
        if p["skills"]["endpoints"]:
            lines.append(f"- **API Endpoints:** {p['skills']['endpoints']}")
        if p["skills"]["models"]:
            lines.append(f"- **Data Models:** {p['skills']['models']}")

        # Key modules (deduplicated)
        modules = p["claude"].get("modules", [])
        _seen_paths = set()
        _shown = 0
        if modules:
            lines.append("- **Key Modules:**")
            for m in modules:
                if m["path"] in _seen_paths or m["purpose"] == "Module":
                    continue
                _seen_paths.add(m["path"])
                lines.append(f"  - `{m['path']}` ({m['files']} files) — {m['purpose']}")
                _shown += 1
                if _shown >= 5:
                    break

        # Entry points
        entries = p["claude"].get("entry_points", [])[:3]
        if entries:
            lines.append(f"- **Start here:** {', '.join(e['name'] for e in entries)}")

        # Build
        if p["claude"].get("build_cmd"):
            lines.append(f"- **Build:** `{p['claude']['restore_cmd']}` → `{p['claude']['build_cmd']}`")

        lines.append("")

    # API connections
    if connections:
        lines.append("## How They Connect\n")
        _by_project = {}
        for c in connections:
            _by_project.setdefault(c["from_project"], []).append(c)
        for proj_name, conns in _by_project.items():
            lines.append(f"**{proj_name}** calls:")
            for c in conns[:5]:
                lines.append(f"- `{c['api_path']}` (from `{c['file']}`)")
        lines.append("")

    # Task routing
    lines.append("## Task Routing\n")
    lines.append("| Task Pattern | Project(s) | Start File |")
    lines.append("|---|---|---|")

    if _frontend and _backend:
        fe = _frontend[0]
        be = _backend[0]

        # Get actual entry points
        fe_routing = next((e["path"] for e in fe["claude"].get("entry_points", []) if "routing" in e.get("name", "").lower()), "routing module")
        be_controller = next((m["path"] for m in be["claude"].get("modules", []) if "controller" in m.get("path", "").lower()), "Controllers/")
        be_service = next((m["path"] for m in be["claude"].get("modules", []) if "service" in m.get("path", "").lower() and "interface" not in m.get("path", "").lower() and "dto" not in m.get("path", "").lower()), "Services/")

        lines.append(f"| URL/route change | {fe['name']} + {be['name']} | `{fe_routing}` → component → service → `{be_controller}` |")
        lines.append(f"| API error/500 | {be['name']} | `{be_controller}` → `{be_service}` |")
        lines.append(f"| UI bug/styling | {fe['name']} | `src/app/views/` → find the component |")
        lines.append(f"| New feature | Both | Design API ({be['name']}) first, then UI ({fe['name']}) |")
        lines.append(f"| Database/model change | {be['name']} | Models/ → Services/ → Controllers/ |")
    else:
        for p in proj_data:
            lines.append(f"| Any task | {p['name']} | Entry points |")

    lines.append("")

    # Cross-project rules
    lines.append("## Cross-Project Rules\n")
    lines.append("- Backend changes FIRST, then frontend")
    lines.append("- If both projects affected → execute sequentially, not parallel")
    lines.append("- Build each project independently before pushing")
    if _frontend and _backend:
        lines.append(f"- {_backend[0]['name']} must be deployed before {_frontend[0]['name']} changes go live")

    from security.secret_redactor import redact_text
    content = redact_text("\n".join(lines))

    # Save
    output_path = DATA_PATH / f"workspace_{workspace_id}_claude.md"
    output_path.write_text(content, encoding="utf-8")
    print(f"[workspace_claude] Generated: {len(content)} chars", flush=True)

    return content


def load_workspace_claude(workspace_id: str, tenant_id: str = "") -> str:
    """Loads workspace-level CLAUDE.md if it exists."""
    if tenant_id:
        from workspace.store import read_file as store_read
        content = store_read(tenant_id, "workspace", workspace_id, "CLAUDE.md")
        if content:
            return content
    # Fallback: legacy path for callers without tenant_id
    path = DATA_PATH / f"workspace_{workspace_id}_claude.md"
    if path.exists():
        return path.read_text(encoding="utf-8")
    return ""
