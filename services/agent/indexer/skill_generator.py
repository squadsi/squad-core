"""
skill_generator.py — Advanced SKILLS.md generator inspired by Anthropic's skill-creator.

Generates rich, actionable skills from indexed codebase analysis:
- Frontmatter with trigger conditions
- Decision trees for common tasks
- Real code examples from the codebase
- Language-specific patterns
- Task-based sections
"""

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from security.secret_redactor import redacted_output

DATABASE_URL = os.getenv("DATABASE_URL")


@dataclass
class CodePattern:
    """A detected code pattern from the codebase."""
    name: str
    description: str
    language: str
    example: str
    file_path: str
    confidence: float = 0.8
    category: str = "general"  # api, data, ui, testing, config


@dataclass
class Framework:
    """Detected framework with evidence."""
    name: str
    version: Optional[str] = None
    evidence: list = field(default_factory=list)
    entry_points: list = field(default_factory=list)
    config_files: list = field(default_factory=list)


@dataclass
class ProjectAnalysis:
    """Complete analysis of a project's codebase."""
    project_id: str
    project_name: str
    languages: dict = field(default_factory=dict)  # lang -> file_count
    frameworks: list = field(default_factory=list)
    patterns: list = field(default_factory=list)
    key_files: list = field(default_factory=list)
    api_endpoints: list = field(default_factory=list)
    data_models: list = field(default_factory=list)
    test_patterns: list = field(default_factory=list)
    directory_structure: dict = field(default_factory=dict)


# ── Framework Detection Rules ─────────────────────────────────────────────

FRAMEWORK_RULES = {
    # Python frameworks
    "FastAPI": {
        "files": ["main.py", "app.py", "api.py"],
        "imports": ["fastapi", "from fastapi"],
        "patterns": [r"@app\.(get|post|put|delete|patch)", r"APIRouter", r"Depends\("],
    },
    "Django": {
        "files": ["manage.py", "settings.py", "urls.py", "wsgi.py"],
        "imports": ["django", "from django"],
        "patterns": [r"class.*\(models\.Model\)", r"urlpatterns\s*="],
    },
    "Flask": {
        "files": ["app.py", "wsgi.py"],
        "imports": ["flask", "from flask"],
        "patterns": [r"@app\.route", r"Flask\(__name__\)"],
    },
    # JavaScript/TypeScript frameworks
    # IMPORTANT: Angular MUST come before React (angular.json is definitive)
    "Angular": {
        "files": ["angular.json", "angular-cli.json", ".angular-cli.json"],
        "imports": ["@angular/core", "@angular/common", "from '@angular"],
        "patterns": [r"@Component\s*\(\{", r"@Injectable\s*\(\{", r"@NgModule", r"ngOnInit", r"\*ngFor", r"\*ngIf"],
        "priority": 10,  # Higher priority than React
    },
    "Next.js": {
        "files": ["next.config.js", "next.config.ts", "next.config.mjs"],
        "imports": ["next", "next/"],
        "patterns": [r"getServerSideProps", r"getStaticProps", r"useRouter"],
    },
    "React": {
        "files": [],  # Don't match on package.json alone
        "imports": ["from 'react'", 'from "react"', "import React"],
        "patterns": [r"useState\s*\(", r"useEffect\s*\(", r"React\.createElement"],
        "exclude_if": ["@angular/core"],  # Don't match if Angular is present
    },
    "Vue": {
        "files": ["vue.config.js", "nuxt.config.js"],
        "imports": ["vue", "from 'vue'"],
        "patterns": [r"<template>", r"<script setup>", r"defineComponent"],
    },
    "Express": {
        "files": ["app.js", "server.js", "index.js"],
        "imports": ["express", "require('express')"],
        "patterns": [r"app\.(get|post|put|delete)", r"express\(\)", r"router\.(get|post)"],
    },
    # .NET frameworks
    "ASP.NET Core": {
        "files": ["Program.cs", "Startup.cs", "appsettings.json"],
        "imports": ["Microsoft.AspNetCore", "using Microsoft.AspNetCore"],
        "patterns": [r"\[ApiController\]", r"\[HttpGet\]", r"\[Route\(", r"IActionResult"],
    },
    "Entity Framework": {
        "files": [],
        "imports": ["Microsoft.EntityFrameworkCore", "System.Data.Entity"],
        "patterns": [r"DbContext", r"DbSet<", r"\.Include\(", r"\.ToListAsync\("],
    },
}

# ── Pattern Detection Rules ───────────────────────────────────────────────

PATTERN_RULES = {
    "api_endpoint": {
        "python": [
            (r'@(app|router)\.(get|post|put|delete|patch)\s*\(["\']([^"\']+)', "REST endpoint: {2}"),
            (r'@api_view\s*\(\[([^\]]+)\]\)', "DRF view: {0}"),
        ],
        "typescript": [
            (r'(get|post|put|delete|patch)\s*\(["\']([^"\']+)', "REST endpoint: {1}"),
            (r'@(Get|Post|Put|Delete|Patch)\s*\(["\']?([^"\')\s]*)', "NestJS endpoint: {1}"),
        ],
        "csharp": [
            (r'\[(Http(Get|Post|Put|Delete|Patch))\s*\(["\']?([^"\')\]]*)', "ASP.NET endpoint: {2}"),
            (r'\[Route\s*\(["\']([^"\']+)', "Route: {0}"),
        ],
    },
    "data_model": {
        "python": [
            (r'class\s+(\w+)\s*\(.*(?:BaseModel|Model|Base)\)', "Model: {0}"),
            (r'class\s+(\w+)\s*\(.*Schema\)', "Schema: {0}"),
        ],
        "typescript": [
            (r'(?:interface|type)\s+(\w+)\s*(?:extends|=)', "Type: {0}"),
            (r'@Entity\s*\(\)\s*(?:export\s+)?class\s+(\w+)', "Entity: {0}"),
        ],
        "csharp": [
            (r'public\s+class\s+(\w+)\s*:\s*(?:DbContext|Entity|BaseEntity)', "Entity: {0}"),
            (r'\[Table\s*\(["\'](\w+)', "Table: {0}"),
        ],
    },
    "service_pattern": {
        "python": [
            (r'class\s+(\w+Service)\s*[:\(]', "Service: {0}"),
            (r'class\s+(\w+Repository)\s*[:\(]', "Repository: {0}"),
        ],
        "typescript": [
            (r'@Injectable\s*\(\)\s*(?:export\s+)?class\s+(\w+)', "Injectable: {0}"),
            (r'class\s+(\w+Service)\s*(?:implements|extends|{)', "Service: {0}"),
        ],
        "csharp": [
            (r'public\s+class\s+(\w+Service)\s*:', "Service: {0}"),
            (r'public\s+interface\s+(I\w+Service)', "Service Interface: {0}"),
        ],
    },
    "test_pattern": {
        "python": [
            (r'def\s+(test_\w+)\s*\(', "Test: {0}"),
            (r'@pytest\.fixture', "Pytest fixture"),
            (r'class\s+(Test\w+)\s*[:\(]', "Test class: {0}"),
        ],
        "typescript": [
            (r'(describe|it|test)\s*\(["\']([^"\']+)', "Test: {1}"),
            (r'@Test\s*\(\)', "JUnit-style test"),
        ],
        "csharp": [
            (r'\[(Test|Fact|Theory)\]', "xUnit/NUnit test"),
            (r'public\s+(?:async\s+)?(?:Task|void)\s+(Test\w+)\s*\(', "Test: {0}"),
        ],
    },
}

# ── Language Detection ────────────────────────────────────────────────────

LANGUAGE_EXTENSIONS = {
    ".py": "Python",
    ".ts": "TypeScript",
    ".tsx": "TypeScript/React",
    ".js": "JavaScript",
    ".jsx": "JavaScript/React",
    ".cs": "C#",
    ".java": "Java",
    ".go": "Go",
    ".rb": "Ruby",
    ".php": "PHP",
    ".rs": "Rust",
    ".swift": "Swift",
    ".kt": "Kotlin",
    ".vue": "Vue",
    ".svelte": "Svelte",
}

# ── Framework-Specific Failure Patterns ──────────────────────────────────
# Used by workspace skill generator to produce actionable debugging hints.

FRAMEWORK_FAILURE_PATTERNS = {
    "ASP.NET Core": [
        "Missing `Include()` in EF query → null navigation properties",
        "Incorrect DTO ↔ Entity mapping → silent data loss",
        "Wrong ID parameter → empty result set, no error",
        "Service not registered in DI container → runtime crash",
    ],
    "Entity Framework": [
        "Detached entity update → changes silently lost",
        "N+1 query in loop → performance degradation",
        "Migration not applied → schema mismatch at runtime",
    ],
    "Angular": [
        "Wrong API endpoint URL → 404 but no UI error shown",
        "HTTP call not triggered (missing subscribe) → silent no-op",
        "Incorrect parameter binding → API receives wrong data",
        "Change detection not triggered → UI shows stale data",
    ],
    "React": [
        "Stale closure in useEffect → references outdated state",
        "Missing dependency in useEffect array → stale data or infinite loop",
        "Key prop missing on list items → incorrect DOM updates",
    ],
    "Next.js": [
        "Server component importing client hook → build error",
        "Missing 'use client' directive → hydration mismatch",
        "getServerSideProps returns wrong shape → page crashes",
    ],
    "FastAPI": [
        "Missing `await` on async DB call → coroutine object returned",
        "Pydantic validation error → 422 with cryptic message",
        "Dependency injection order wrong → None values in handler",
    ],
    "Django": [
        "Missing migration after model change → schema mismatch",
        "Wrong queryset filter → returns all instead of filtered",
        "N+1 query (missing select_related) → slow page load",
    ],
    "Express": [
        "Missing `next()` in middleware → request hangs",
        "Async error not caught → unhandled promise rejection",
        "Wrong route order → earlier route catches request",
    ],
    "Vue": [
        "Reactive property added after creation → not tracked",
        "Wrong v-model binding → two-way sync broken",
        "Component not registered → silent render failure",
    ],
    "Flask": [
        "Missing `app.app_context()` → outside application context error",
        "Circular import between blueprints → ImportError",
    ],
}

INTEGRATION_FAILURE_PATTERNS = [
    "API returns data but UI doesn't render — response shape mismatch",
    "Property name casing difference between API and frontend (camelCase vs PascalCase)",
    "API pagination not handled by frontend → only first page shown",
    "Error response format differs from what frontend expects",
]

INFRASTRUCTURE_FAILURE_PATTERNS = [
    "JWT token expired or missing → 401 but no redirect to login",
    "CORS misconfiguration → frontend requests blocked",
    "Environment variable missing → service crashes on startup",
    "File upload size limit → silent failure on large files",
]


def _get_indexed_files(project_id: str, repo_name: str = None) -> list[dict]:
    """Get all indexed files for a project from the database."""
    if not DATABASE_URL:
        return []

    try:
        import db as _db
        with _db.get_cursor() as cur:
            if repo_name:
                cur.execute("""
                    SELECT file_path, content
                    FROM code_index
                    WHERE project_id = %s AND repo_name = %s
                    ORDER BY file_path
                """, (project_id, repo_name))
            else:
                cur.execute("""
                    SELECT file_path, content, repo_name
                    FROM code_index
                    WHERE project_id = %s
                    ORDER BY repo_name, file_path
                """, (project_id,))

            rows = cur.fetchall()

        files = []
        for row in rows:
            row = dict(row)
            files.append({
                "path": row["file_path"],
                "content": row.get("content") or "",
                "language": _detect_language(row["file_path"]),
                "repo": row.get("repo_name") or repo_name,
            })
        return files
    except Exception as e:
        print(f"[skill_generator] DB error: {e}")
        import traceback
        traceback.print_exc()
        return []


def _detect_language(file_path: str) -> str:
    """Detect language from file extension."""
    ext = Path(file_path).suffix.lower()
    return LANGUAGE_EXTENSIONS.get(ext, "Unknown")


def _detect_frameworks(files: list[dict]) -> list[Framework]:
    """Detect frameworks used in the codebase. Only detects frameworks matching the primary language."""
    frameworks = []
    detected_names = set()
    file_paths = [f["path"] for f in files]

    # Determine primary language by file extension count
    _ext_counts = {}
    for f in files:
        ext = Path(f["path"]).suffix.lower()
        _ext_counts[ext] = _ext_counts.get(ext, 0) + 1
    _primary_ext = max(_ext_counts, key=_ext_counts.get) if _ext_counts else ""
    _total = sum(_ext_counts.values())

    # Language family mapping
    _cs_exts = {".cs", ".csproj", ".sln"}
    _js_exts = {".js", ".jsx", ".ts", ".tsx", ".mjs"}
    _py_exts = {".py"}

    _cs_count = sum(_ext_counts.get(e, 0) for e in _cs_exts)
    _js_count = sum(_ext_counts.get(e, 0) for e in _js_exts)
    _py_count = sum(_ext_counts.get(e, 0) for e in _py_exts)

    # Determine dominant language (>40% of files)
    _is_dotnet = _cs_count / max(_total, 1) > 0.3
    _is_js = _js_count / max(_total, 1) > 0.3
    _is_python = _py_count / max(_total, 1) > 0.3

    # Only scan content from files matching the primary language
    _relevant_files = files
    if _is_dotnet:
        _relevant_files = [f for f in files if Path(f["path"]).suffix.lower() in _cs_exts or f["path"].endswith(".json")]
    elif _is_js:
        _relevant_files = [f for f in files if Path(f["path"]).suffix.lower() in _js_exts or f["path"].endswith(".json")]
    elif _is_python:
        _relevant_files = [f for f in files if Path(f["path"]).suffix.lower() in _py_exts or f["path"].endswith(".txt") or f["path"].endswith(".toml")]

    all_content = "\n".join(f.get("content", "")[:5000] for f in _relevant_files)
    all_content_lower = all_content.lower()
    # Also filter file paths to only relevant files
    file_paths = [f["path"] for f in _relevant_files]

    print(f"[skill_gen] Language split: C#={_cs_count}, JS={_js_count}, Py={_py_count}, total={_total}", flush=True)
    print(f"[skill_gen] Primary: dotnet={_is_dotnet}, js={_is_js}, py={_is_python}, scanning {len(_relevant_files)} files", flush=True)

    # Sort by priority (higher first) to detect Angular before React
    sorted_rules = sorted(
        FRAMEWORK_RULES.items(),
        key=lambda x: x[1].get("priority", 0),
        reverse=True
    )

    for fw_name, rules in sorted_rules:
        evidence = []

        # Check exclusions - skip if any exclude_if pattern is found
        exclude_patterns = rules.get("exclude_if", [])
        if exclude_patterns:
            should_skip = any(exc.lower() in all_content_lower for exc in exclude_patterns)
            if should_skip:
                continue

        # Check for signature files (strongest evidence)
        for sig_file in rules.get("files", []):
            matches = [p for p in file_paths if p.endswith(sig_file) or f"/{sig_file}" in p]
            if matches:
                evidence.append(f"Found {sig_file}")

        # Check for imports
        for imp in rules.get("imports", []):
            if imp.lower() in all_content_lower:
                evidence.append(f"Import: {imp}")

        # Check for patterns
        for pattern in rules.get("patterns", []):
            if re.search(pattern, all_content):
                evidence.append(f"Pattern: {pattern[:30]}...")

        # Require more evidence for frameworks without signature files
        min_evidence = 2 if rules.get("files") else 3
        if len(evidence) >= min_evidence:
            # Find entry points and config files
            entry_points = []
            config_files = []
            for f in files:
                fname = Path(f["path"]).name
                if fname in rules.get("files", []):
                    if "config" in fname.lower() or "settings" in fname.lower():
                        config_files.append(f["path"])
                    else:
                        entry_points.append(f["path"])

            frameworks.append(Framework(
                name=fw_name,
                evidence=evidence[:5],  # Limit evidence
                entry_points=entry_points[:3],
                config_files=config_files[:3],
            ))
            detected_names.add(fw_name)

    return frameworks


def _extract_patterns(files: list[dict], language: str) -> list[CodePattern]:
    """Extract code patterns from files."""
    patterns = []
    lang_key = language.lower().split("/")[0]  # "TypeScript/React" -> "typescript"

    for category, lang_rules in PATTERN_RULES.items():
        rules = lang_rules.get(lang_key, [])

        for f in files:
            if f.get("language", "").lower().startswith(lang_key):
                content = f.get("content", "")[:10000]  # Limit content

                for rule in rules:
                    pattern, template = rule
                    matches = re.finditer(pattern, content, re.MULTILINE)

                    for match in list(matches)[:3]:  # Limit matches per file
                        # Extract example context
                        start = max(0, match.start() - 50)
                        end = min(len(content), match.end() + 100)
                        example = content[start:end].strip()

                        # Format description
                        groups = match.groups()
                        desc = template
                        for i, g in enumerate(groups):
                            desc = desc.replace(f"{{{i}}}", g or "")

                        patterns.append(CodePattern(
                            name=desc,
                            description=desc,
                            language=f.get("language", "Unknown"),
                            example=example,
                            file_path=f["path"],
                            category=category,
                        ))

    return patterns


def _extract_api_endpoints(files: list[dict]) -> list[dict]:
    """Extract API endpoint definitions. Framework-aware to avoid false positives."""
    endpoints = []

    # Detect project type
    _is_angular = any("angular.json" in f.get("path", "") for f in files) or any("@angular" in (f.get("content", "")[:200]) for f in files[:20])
    _is_react = any("react" in (f.get("content", "")[:200]).lower() for f in files[:20])
    _is_vue = any("vue" in (f.get("content", "")[:200]).lower() for f in files[:10])
    _is_frontend = _is_angular or _is_react or _is_vue

    for f in files:
        content = f.get("content", "")
        lang = f.get("language", "").lower()
        path = f.get("path", "")

        # Python (FastAPI/Flask/Django)
        if "python" in lang:
            for m in re.finditer(r'@(?:app|router)\.(get|post|put|delete|patch)\s*\(["\']([^"\']+)["\']', content):
                endpoints.append({
                    "method": m.group(1).upper(), "path": m.group(2),
                    "file": path, "framework": "FastAPI/Flask",
                })
            # Django URLs
            for m in re.finditer(r'path\s*\(["\']([^"\']+)["\']', content):
                if "/admin" not in m.group(1):
                    endpoints.append({
                        "method": "PAGE", "path": m.group(1),
                        "file": path, "framework": "Django",
                    })

        # TypeScript/JavaScript — only server files, skip frontend components
        elif "typescript" in lang or "javascript" in lang:
            # Skip Angular/React/Vue components — they're not API routes
            if _is_frontend and "/app/" in path:
                continue
            # Only match in server-like files
            _is_server = any(s in path.lower() for s in ["server", "route", "api/", "controller", "middleware", "app.ts", "app.js"])
            if not _is_server and not path.endswith("server.ts") and not path.endswith("server.js"):
                continue

            for m in re.finditer(r'(?:app|router)\.(get|post|put|delete|patch)\s*\(["\']([^"\']+)["\']', content):
                endpoints.append({
                    "method": m.group(1).upper(), "path": m.group(2),
                    "file": path, "framework": "Express/Node",
                })

            # NestJS decorators
            for m in re.finditer(r'@(Get|Post|Put|Delete|Patch)\s*\(["\']([^"\']+)["\']', content):
                endpoints.append({
                    "method": m.group(1).upper(), "path": m.group(2),
                    "file": path, "framework": "NestJS",
                })

        # C# (ASP.NET)
        elif "c#" in lang:
            for m in re.finditer(r'\[Http(Get|Post|Put|Delete|Patch)\s*(?:\(["\']?([^"\')\]]*)["\']?\))?', content):
                endpoints.append({
                    "method": m.group(1).upper(), "path": m.group(2) or "",
                    "file": path, "framework": "ASP.NET Core",
                })

        # Java (Spring Boot)
        elif "java" in lang:
            for m in re.finditer(r'@(Get|Post|Put|Delete|Patch)Mapping\s*\(["\']([^"\']+)["\']', content):
                endpoints.append({
                    "method": m.group(1).upper(), "path": m.group(2),
                    "file": path, "framework": "Spring Boot",
                })

        # Go (Gin/Echo/Chi)
        elif "go" in lang:
            for m in re.finditer(r'\.(GET|POST|PUT|DELETE|PATCH)\s*\(["\']([^"\']+)["\']', content):
                endpoints.append({
                    "method": m.group(1).upper(), "path": m.group(2),
                    "file": path, "framework": "Go",
                })

        # Ruby (Rails)
        elif "ruby" in lang:
            for m in re.finditer(r'(get|post|put|delete|patch)\s+["\']([^"\']+)["\']', content):
                if "route" in path.lower() or "config" in path.lower():
                    endpoints.append({
                        "method": m.group(1).upper(), "path": m.group(2),
                        "file": path, "framework": "Rails",
                    })

        # PHP (Laravel)
        elif "php" in lang:
            for m in re.finditer(r'Route::(get|post|put|delete|patch)\s*\(["\']([^"\']+)["\']', content):
                endpoints.append({
                    "method": m.group(1).upper(), "path": m.group(2),
                    "file": path, "framework": "Laravel",
                })

    # For Angular/React/Vue: extract page routes from routing config
    if _is_frontend and not endpoints:
        for f in files:
            path = f.get("path", "")
            content = f.get("content", "")
            if "routing" in path.lower() and path.endswith(".ts"):
                for m in re.finditer(r"path:\s*['\"]([^'\"]+)['\"]", content):
                    endpoints.append({
                        "method": "PAGE", "path": f"/{m.group(1)}",
                        "file": path, "framework": "Angular",
                    })
            elif "router" in path.lower() and (path.endswith(".tsx") or path.endswith(".jsx") or path.endswith(".ts")):
                for m in re.finditer(r'path[=:]\s*["\']([^"\']+)["\']', content):
                    endpoints.append({
                        "method": "PAGE", "path": f"/{m.group(1)}",
                        "file": path, "framework": "React/Vue",
                    })

    return endpoints[:50]


def _extract_data_models(files: list[dict]) -> list[dict]:
    """Extract data model definitions."""
    models = []

    for f in files:
        content = f.get("content", "")
        lang = f.get("language", "").lower()

        # Python models
        if "python" in lang:
            for m in re.finditer(r'class\s+(\w+)\s*\((?:.*?)?(BaseModel|Model|Base|Schema)\)', content):
                # Try to extract fields
                class_start = m.end()
                class_content = content[class_start:class_start+500]
                fields = re.findall(r'(\w+)\s*[=:]\s*(?:Field|Column|str|int|float|bool|Optional)', class_content)

                models.append({
                    "name": m.group(1),
                    "type": m.group(2),
                    "fields": fields[:10],
                    "file": f["path"],
                })

        # TypeScript interfaces/types
        elif "typescript" in lang:
            for m in re.finditer(r'(?:export\s+)?(?:interface|type)\s+(\w+)\s*(?:extends\s+\w+\s*)?[={]', content):
                interface_start = m.end()
                interface_content = content[interface_start:interface_start+500]
                fields = re.findall(r'(\w+)\s*[?]?\s*:', interface_content)

                models.append({
                    "name": m.group(1),
                    "type": "interface",
                    "fields": fields[:10],
                    "file": f["path"],
                })

        # C# classes — only actual data models, not Controllers/Services/Handlers
        elif "c#" in lang:
            # Only scan files in Models/, Data/, DTO/ directories
            if not any(d in f["path"].lower() for d in ["models/", "data/", "dto/", "entities/"]):
                continue

            for m in re.finditer(r'public\s+class\s+(\w+)(?:\s*:\s*(\w+))?', content):
                _name = m.group(1)
                _base = m.group(2) or "class"

                # Skip controllers, services, handlers
                if any(_name.endswith(s) for s in ["Controller", "Service", "Handler", "Helper", "Factory", "Middleware"]):
                    continue
                if any(_base.endswith(s) for s in ["Controller", "ControllerBase", "Hub"]):
                    continue

                class_start = m.end()
                class_content = content[class_start:class_start+500]
                fields = re.findall(r'public\s+\w+\s+(\w+)\s*{', class_content)

                models.append({
                    "name": _name,
                    "type": _base,
                    "fields": fields[:10],
                    "file": f["path"],
                })

    return models[:30]  # Limit to 30 models


def _count_languages(files: list[dict]) -> dict:
    """Count files per language."""
    counts = {}
    for f in files:
        lang = f.get("language", "Unknown")
        counts[lang] = counts.get(lang, 0) + 1
    return dict(sorted(counts.items(), key=lambda x: -x[1]))


def _analyze_directory_structure(files: list[dict]) -> dict:
    """Analyze directory structure — goes deeper for frontend projects."""
    # Check if this is a frontend project (single src/ dir)
    _top_dirs = set()
    for f in files:
        parts = f["path"].split("/")
        if len(parts) > 1:
            _top_dirs.add(parts[0])

    # If src/ contains most files, go deeper
    _depth = 1
    _src_files = sum(1 for f in files if f["path"].startswith("src/"))
    if _src_files > len(files) * 0.5:
        _depth = 3  # src/app/views, src/app/shared, etc.

    dirs = {}
    _skip = {".idea", ".vscode", ".vs", ".angular", ".next", ".git",
             "node_modules", "dist", "obj", "bin", "coverage", "e2e", ".kiro", "wwwroot"}

    for f in files:
        parts = f["path"].split("/")
        if len(parts) < 2:
            continue
        if any(p.lower() in _skip for p in parts):
            continue

        # Get dir at appropriate depth
        dir_path = "/".join(parts[:min(_depth, len(parts) - 1)])
        dirs[dir_path] = dirs.get(dir_path, 0) + 1

    return dict(sorted(dirs.items(), key=lambda x: -x[1])[:10])


def analyze_project(project_id: str, project: dict) -> ProjectAnalysis:
    """Perform comprehensive analysis of a project."""
    print(f"[skill_generator] Analyzing project: {project_id}")

    repos = project.get("repos", {})
    all_files = []

    for repo_name in repos:
        files = _get_indexed_files(project_id, repo_name)
        all_files.extend(files)

    print(f"[skill_generator] Found {len(all_files)} indexed files")

    # Analyze
    languages = _count_languages(all_files)
    frameworks = _detect_frameworks(all_files)

    # Get primary language for pattern extraction
    primary_lang = list(languages.keys())[0] if languages else "Unknown"
    patterns = _extract_patterns(all_files, primary_lang)

    api_endpoints = _extract_api_endpoints(all_files)
    data_models = _extract_data_models(all_files)
    directory_structure = _analyze_directory_structure(all_files)

    # Find key files
    key_file_names = [
        "main.py", "app.py", "index.ts", "index.js", "server.ts", "server.js",
        "Program.cs", "Startup.cs", "package.json", "requirements.txt",
        "docker-compose.yml", "Dockerfile", ".env.example",
    ]
    key_files = [f["path"] for f in all_files if Path(f["path"]).name in key_file_names]

    return ProjectAnalysis(
        project_id=project_id,
        project_name=project.get("name", project_id),
        languages=languages,
        frameworks=frameworks,
        patterns=patterns[:50],  # Limit patterns
        key_files=key_files[:20],
        api_endpoints=api_endpoints,
        data_models=data_models,
        directory_structure=directory_structure,
    )


def _generate_trigger_description(analysis: ProjectAnalysis) -> str:
    """Generate a 'pushy' trigger description for the skill."""
    parts = []

    # Framework triggers
    fw_names = [fw.name for fw in analysis.frameworks]
    if fw_names:
        parts.append(f"Use this skill when working with {', '.join(fw_names)}")

    # Language triggers
    langs = [k for k in analysis.languages.keys() if k.lower() not in ('unknown', 'other', 'text', '')][:3]
    if langs:
        parts.append(f"working with {', '.join(langs)} code")

    # API triggers
    if analysis.api_endpoints:
        parts.append("modifying API endpoints")

    # Data model triggers
    if analysis.data_models:
        parts.append("working with data models or database schemas")

    trigger = ". ".join(parts) + "." if parts else "Use when working on this project."

    # Add explicit trigger conditions
    trigger += f" TRIGGER when: user mentions {analysis.project_name}, "
    trigger += f"asks about {', '.join(fw_names[:2]) if fw_names else 'this codebase'}, "
    trigger += "or needs to understand the project architecture."

    return trigger


def _generate_decision_tree(analysis: ProjectAnalysis) -> str:
    """Generate a decision tree for common tasks."""
    tree = """## Decision Tree

What do you need to do?

"""
    # API-related tasks
    if analysis.api_endpoints:
        tree += """1. **Add or modify an API endpoint**
   └── Check existing endpoints in the codebase first
"""
        # Show sample endpoints
        sample_eps = analysis.api_endpoints[:3]
        for ep in sample_eps:
            tree += f"       - `{ep['method']} {ep['path']}` → [{ep['file']}]({ep['file']})\n"
        tree += "\n"

    # Data model tasks
    if analysis.data_models:
        tree += """2. **Add or modify a data model**
   └── Follow existing model patterns
"""
        sample_models = analysis.data_models[:3]
        for model in sample_models:
            tree += f"       - `{model['name']}` → [{model['file']}]({model['file']})\n"
        tree += "\n"

    # Framework-specific tasks
    _num = 3
    for fw in analysis.frameworks[:2]:
        tree += f"""{_num}. **{fw.name}-specific task**
   └── Entry points: {', '.join(fw.entry_points[:2]) or 'See key files'}
   └── Config: {', '.join(fw.config_files[:2]) or 'Check project root'}

"""
        _num += 1

    # Testing tasks
    test_patterns = [p for p in analysis.patterns if p.category == "test_pattern"]
    if test_patterns:
        tree += """4. **Add tests**
   └── Follow existing test patterns in the codebase
"""
        for tp in test_patterns[:2]:
            tree += f"       - Example: [{tp.file_path}]({tp.file_path})\n"

    return tree


def _generate_code_examples(analysis: ProjectAnalysis) -> str:
    """Generate code examples section from actual codebase patterns."""
    if not analysis.patterns:
        return ""

    examples = """## Code Patterns & Examples

These patterns are extracted from the actual codebase. Follow them for consistency.

"""

    # Group patterns by category
    by_category = {}
    for p in analysis.patterns:
        cat = p.category
        if cat not in by_category:
            by_category[cat] = []
        by_category[cat].append(p)

    category_titles = {
        "api_endpoint": "API Endpoints",
        "data_model": "Data Models",
        "service_pattern": "Services & Repositories",
        "test_pattern": "Testing Patterns",
    }

    for cat, patterns in by_category.items():
        title = category_titles.get(cat, cat.replace("_", " ").title())
        examples += f"### {title}\n\n"

        for p in patterns[:3]:  # Show max 3 per category
            examples += f"**{p.name}** ([{p.file_path}]({p.file_path}))\n"
            examples += f"```{p.language.lower().split('/')[0]}\n"
            # Clean up the example
            example = p.example.strip()
            if len(example) > 300:
                example = example[:300] + "..."
            examples += f"{example}\n"
            examples += "```\n\n"

    return examples


def _generate_api_reference(analysis: ProjectAnalysis) -> str:
    """Generate API reference section."""
    if not analysis.api_endpoints:
        return ""

    ref = """## API Reference

| Method | Path | File |
|--------|------|------|
"""

    for ep in analysis.api_endpoints[:20]:
        ref += f"| `{ep['method']}` | `{ep['path']}` | [{Path(ep['file']).name}]({ep['file']}) |\n"

    if len(analysis.api_endpoints) > 20:
        ref += f"\n_...and {len(analysis.api_endpoints) - 20} more endpoints_\n"

    return ref + "\n"


def _generate_model_reference(analysis: ProjectAnalysis) -> str:
    """Generate data model reference section."""
    if not analysis.data_models:
        return ""

    ref = """## Data Models

| Model | Type | Key Fields | File |
|-------|------|------------|------|
"""

    for model in analysis.data_models[:15]:
        fields = ", ".join(model["fields"][:5])
        if len(model["fields"]) > 5:
            fields += "..."
        ref += f"| `{model['name']}` | {model['type']} | {fields} | [{Path(model['file']).name}]({model['file']}) |\n"

    return ref + "\n"


@redacted_output
def generate_skill_md(project_id: str, project: dict, learned_patterns: list = None, anti_patterns: list = None) -> str:
    """Generate a comprehensive SKILLS.md (Anthropic skill-creator patterns), secret-redacted.

    learned_patterns / anti_patterns: from successful / failed fixes. Returns the SKILLS.md text.
    """
    analysis = analyze_project(project_id, project)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # Build frontmatter
    trigger_desc = _generate_trigger_description(analysis)

    content = f"""---
name: {analysis.project_name.lower().replace(' ', '-')}
description: "{trigger_desc}"
generated: {now}
files_analyzed: {sum(analysis.languages.values())}
---

# {analysis.project_name} — Skills & Patterns

> Auto-generated by Squad on {now} from {sum(analysis.languages.values())} indexed files.
> This skill helps you understand and work with the {analysis.project_name} codebase.

## Quick Reference

| Aspect | Details |
|--------|---------|
| **Languages** | {', '.join([k for k, v in sorted(analysis.languages.items(), key=lambda x: -x[1]) if k.lower() not in ('unknown', 'other', 'text', '')][:4]) or 'Detecting...'} |
| **Frameworks** | {', '.join(fw.name for fw in analysis.frameworks[:3]) or '_Detecting..._'} |
| **API Endpoints** | {len(analysis.api_endpoints)} |
| **Data Models** | {len(analysis.data_models)} |

"""

    # Add decision tree
    content += _generate_decision_tree(analysis)
    content += "\n"

    # Add directory structure
    if analysis.directory_structure:
        content += """## Project Structure

| Directory | Files | Purpose |
|-----------|-------|---------|
"""
        # Skip noise directories
        _skip = {".idea", ".vscode", ".vs", ".angular", ".next", ".git",
                 "node_modules", "dist", "obj", "bin", "coverage", "e2e", ".kiro", "wwwroot"}
        for dir_name, count in list(analysis.directory_structure.items())[:15]:
            if dir_name.lower() in _skip or dir_name.startswith("."):
                continue
            # Guess purpose from directory name
            purpose = ""
            _dl = dir_name.lower()
            if "api" in _dl or "controller" in _dl:
                purpose = "API endpoints"
            elif "model" in _dl or "entity" in _dl or "data" in _dl:
                purpose = "Data models"
            elif "service" in _dl:
                purpose = "Business logic"
            elif "test" in _dl or "spec" in _dl:
                purpose = "Tests"
            elif "view" in _dl or "page" in _dl or "component" in _dl:
                purpose = "UI components"
            elif "shared" in _dl or "common" in _dl:
                purpose = "Shared utilities"
            elif "interface" in _dl:
                purpose = "Interfaces"
            elif "dto" in _dl:
                purpose = "Data transfer objects"
            elif "helper" in _dl or "util" in _dl:
                purpose = "Utilities"
            elif "util" in dir_name.lower() or "helper" in dir_name.lower():
                purpose = "Utilities"
            elif "config" in dir_name.lower():
                purpose = "Configuration"
            elif "component" in dir_name.lower():
                purpose = "UI components"
            content += f"| `{dir_name}/` | {count} | {purpose} |\n"
        content += "\n"

    # Add frameworks section
    if analysis.frameworks:
        content += """## Frameworks & Technologies

"""
        for fw in analysis.frameworks:
            content += f"### {fw.name}\n\n"
            if fw.entry_points:
                content += f"**Entry Points:** {', '.join(f'[{Path(p).name}]({p})' for p in fw.entry_points)}\n\n"
            if fw.config_files:
                content += f"**Config:** {', '.join(f'[{Path(p).name}]({p})' for p in fw.config_files)}\n\n"
            # Show detection details without exposing internal methodology
            _clean_evidence = [e.replace("Import: ", "Uses ").replace("Found ", "Has ").replace("Pattern: ", "Uses ") for e in fw.evidence[:3]]
            content += f"**Detected via:** {', '.join(_clean_evidence)}\n\n"

    # Add code examples
    content += _generate_code_examples(analysis)

    # Add API reference
    content += _generate_api_reference(analysis)

    # Add model reference
    content += _generate_model_reference(analysis)

    # Add learned patterns (from tenant learner)
    if learned_patterns:
        content += """## Learned Patterns (High Confidence)

These patterns have been learned from successful fixes and code reviews:

"""
        for pattern in learned_patterns[:10]:
            content += f"- {pattern}\n"
        content += "\n"

    # Add anti-patterns
    if anti_patterns:
        content += """## Anti-Patterns (Avoid)

These patterns have caused issues in the past:

"""
        for pattern in anti_patterns[:10]:
            content += f"- {pattern}\n"
        content += "\n"

    # Add key files section
    if analysis.key_files:
        content += """## Key Files

Start here when exploring the codebase:

"""
        # Skip barrel index.ts files — they're not useful entry points
        _shown = 0
        for kf in analysis.key_files:
            _fname = Path(kf).name
            if _fname in ("index.ts", "index.js") and kf.count("/") > 2:
                continue  # Skip barrel exports in subdirectories
            content += f"- [{_fname}]({kf})\n"
            _shown += 1
            if _shown >= 6:
                break
        content += "\n"

    # Add guidelines
    content += """## Guidelines

1. **Search before reading** — Use `search_codebase` to find relevant code
2. **Follow existing patterns** — Match the style of surrounding code
3. **Check tests** — Look for existing test patterns before writing new tests
4. **Review changes** — All significant changes require approval

## When to Use This Skill

"""

    # Generate trigger conditions
    triggers = []
    if analysis.frameworks:
        triggers.append(f"Working with {', '.join(fw.name for fw in analysis.frameworks[:2])}")
    if analysis.api_endpoints:
        triggers.append("Adding or modifying API endpoints")
    if analysis.data_models:
        triggers.append("Working with data models")
    triggers.append(f"Any task involving the {analysis.project_name} codebase")

    for t in triggers:
        content += f"- {t}\n"

    return content


# ── Workspace Skill Helpers ──────────────────────────────────────────────


def _build_request_lifecycle(backend_fws: list[str], frontend_fws: list[str]) -> str:
    """Build a request lifecycle diagram based on detected frameworks."""
    # Frontend step
    if "Angular" in frontend_fws:
        fe_steps = "User Action (click / load)\n→ Angular Component (.ts)\n→ Angular Service (HTTP call)"
    elif "React" in frontend_fws or "Next.js" in frontend_fws:
        fe_steps = "User Action (click / load)\n→ React Component\n→ API call (fetch / axios)"
    elif "Vue" in frontend_fws:
        fe_steps = "User Action (click / load)\n→ Vue Component\n→ API call (axios)"
    else:
        fe_steps = "User Action\n→ Frontend Component\n→ HTTP Request"

    # Backend step
    if "ASP.NET Core" in backend_fws:
        if "Entity Framework" in backend_fws:
            be_steps = "→ Controller (ASP.NET)\n→ Service Layer\n→ Entity Framework / DbContext\n→ Database"
        else:
            be_steps = "→ Controller (ASP.NET)\n→ Service Layer\n→ Database"
    elif "FastAPI" in backend_fws:
        be_steps = "→ Router (FastAPI)\n→ Service / Depends\n→ SQLAlchemy / ORM\n→ Database"
    elif "Django" in backend_fws:
        be_steps = "→ View (Django)\n→ Model / ORM\n→ Database"
    elif "Express" in backend_fws:
        be_steps = "→ Route Handler (Express)\n→ Service / Middleware\n→ Database"
    elif "Flask" in backend_fws:
        be_steps = "→ Route (Flask)\n→ Service\n→ SQLAlchemy / ORM\n→ Database"
    else:
        be_steps = "→ API Endpoint\n→ Business Logic\n→ Database"

    return f"""## Request Lifecycle

```
{fe_steps}
  → HTTP Request
  {be_steps}
  → Response
  → UI Render
```

When debugging: trace the FULL chain. Never stop at the first suspicious line.
"""


def _build_failure_patterns(detected_fws: list[str], has_frontend: bool, has_backend: bool) -> str:
    """Build failure patterns section based on detected frameworks."""
    sections = []

    # Backend failures
    be_fws = ("ASP.NET Core", "Entity Framework", "FastAPI", "Django", "Flask", "Express")
    be_patterns = []
    for fw in detected_fws:
        if fw in be_fws:
            be_patterns.extend(FRAMEWORK_FAILURE_PATTERNS.get(fw, []))
    if be_patterns:
        be_patterns = list(dict.fromkeys(be_patterns))
        lines = "\n".join(f"- {p}" for p in be_patterns)
        sections.append(f"### Backend\n\n{lines}")

    # Frontend failures
    fe_fws = ("Angular", "React", "Next.js", "Vue")
    fe_patterns = []
    for fw in detected_fws:
        if fw in fe_fws:
            fe_patterns.extend(FRAMEWORK_FAILURE_PATTERNS.get(fw, []))
    if fe_patterns:
        fe_patterns = list(dict.fromkeys(fe_patterns))
        lines = "\n".join(f"- {p}" for p in fe_patterns)
        sections.append(f"### Frontend\n\n{lines}")

    # Integration failures (when both FE and BE exist)
    if has_frontend and has_backend:
        lines = "\n".join(f"- {p}" for p in INTEGRATION_FAILURE_PATTERNS)
        sections.append(f"### Integration\n\n{lines}")

    # Infrastructure failures
    lines = "\n".join(f"- {p}" for p in INFRASTRUCTURE_FAILURE_PATTERNS)
    sections.append(f"### Infrastructure\n\n{lines}")

    if not sections:
        return ""

    return "## Common Failure Patterns\n\n" + "\n\n".join(sections) + "\n"


@redacted_output
def generate_workspace_skill_md(workspace_id: str, workspace_name: str, projects: dict,
                                 learned_patterns: list = None, anti_patterns: list = None) -> str:
    """Generate workspace SKILLS.md — cross-project intelligence document.
    Reads from per-project SKILLS.md files for accuracy."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # ── Gather data from each project's SKILLS.md ────────────────────────
    proj_skills = []
    all_frameworks = []
    all_languages = []
    total_endpoints = 0
    total_models = 0
    total_files = 0

    for pid, proj in projects.items():
        pname = proj.get("name", pid)
        tenant_id = proj.get("tenant_id", "")
        _fw = ""
        _lang = ""
        _endpoints = 0
        _models = 0
        _files = 0
        _api_list = []
        _model_list = []
        _entry_points = []
        _key_patterns = []

        try:
            from workspace.store import read_file as store_read
            sc = store_read(tenant_id, "project", pid, "SKILLS.md")
            if sc:
                # Parse Quick Reference
                fw_m = re.search(r'\*\*Frameworks\*\*\s*\|\s*([^\n|]+)', sc)
                lang_m = re.search(r'\*\*Languages\*\*\s*\|\s*([^\n|]+)', sc)
                ep_m = re.search(r'\*\*API Endpoints\*\*\s*\|\s*(\d+)', sc)
                mod_m = re.search(r'\*\*Data Models\*\*\s*\|\s*(\d+)', sc)
                files_m = re.search(r'from\s+(\d+)\s+indexed files', sc)

                if fw_m: _fw = fw_m.group(1).strip()
                if lang_m: _lang = lang_m.group(1).strip()
                if ep_m: _endpoints = int(ep_m.group(1))
                if mod_m: _models = int(mod_m.group(1))
                if files_m: _files = int(files_m.group(1))

                # Parse API endpoints
                for api_m in re.finditer(r'\|\s*`(\w+)`\s*\|\s*`([^`]+)`\s*\|\s*\[([^\]]+)\]', sc):
                    _api_list.append({"method": api_m.group(1), "path": api_m.group(2), "file": api_m.group(3)})

                # Parse data models (from Data Models table)
                models_section = re.search(r'## Data Models\s*\n(.*?)(?=\n## |\Z)', sc, re.DOTALL)
                if models_section:
                    for dm in re.finditer(r'\|\s*`(\w+)`\s*\|\s*(\w+)\s*\|\s*([^|]+)\s*\|\s*\[([^\]]+)\]', models_section.group(1)):
                        _model_list.append({
                            "name": dm.group(1), "type": dm.group(2),
                            "fields": dm.group(3).strip(), "file": dm.group(4),
                        })

                # Parse entry points
                for ep in re.finditer(r'\*\*Entry Points?:\*\*\s*(.+)', sc):
                    _entry_points.append(ep.group(1).strip())

                # Parse framework evidence
                for ev_m in re.finditer(r'### (\w[\w. ]+)\n\n\*\*(?:Entry Points|Evidence):\*\*\s*(.+)', sc):
                    _key_patterns.append({"name": ev_m.group(1).strip(), "evidence": ev_m.group(2).strip()[:80]})
        except Exception:
            pass

        if _fw:
            all_frameworks.extend([f.strip() for f in _fw.split(",")])
        if _lang:
            all_languages.extend([l.strip() for l in _lang.split(",") if l.strip().lower() not in ("unknown", "other")])
        total_endpoints += _endpoints
        total_models += _models
        total_files += _files

        proj_skills.append({
            "pid": pid, "name": pname, "framework": _fw, "language": _lang,
            "endpoints": _endpoints, "models": _models, "files": _files,
            "api_list": _api_list[:15], "model_list": _model_list[:15],
            "entry_points": _entry_points, "patterns": _key_patterns,
        })

    # Deduplicate
    all_frameworks = list(dict.fromkeys(all_frameworks))
    all_languages = list(dict.fromkeys(all_languages))

    # ── Classify projects by role ────────────────────────────────────────
    _be_keywords = ("asp.net", "fastapi", "django", "flask", "spring", "laravel", "rails")
    _fe_keywords = ("angular", "react", "vue", "next", "svelte")
    _backend = []
    _frontend = []

    for p in proj_skills:
        fw_lower = (p["framework"] or "").lower()
        fw_parts = [f.strip() for f in fw_lower.split(",")]
        is_fe = any(any(k in part for k in _fe_keywords) for part in fw_parts)
        is_be = any(any(k in part for k in _be_keywords) for part in fw_parts)

        # Frontend framework takes precedence (Angular overrides Express)
        if is_fe:
            _frontend.append(p)
        elif is_be:
            _backend.append(p)

    # ── Build output ─────────────────────────────────────────────────────

    content = f"""---
name: {workspace_name.lower().replace(' ', '-')}-workspace
generated: {now}
projects: {len(projects)}
---

# {workspace_name} — Cross-Project Intelligence

> {len(projects)} projects | {total_files} files | {', '.join(all_frameworks)} | {total_endpoints} endpoints

---

"""

    # ── System Overview ──────────────────────────────────────────────────
    content += "## System Overview\n\n"
    content += f"This workspace consists of {len(proj_skills)} tightly coupled systems:\n\n"

    for p in proj_skills:
        role = "Backend" if p in _backend else "Frontend" if p in _frontend else "Service"
        stack = p["framework"] or p["language"] or "—"
        content += f"- **{p['name']}** → {role} ({stack})\n"

    if _backend and _frontend:
        content += "\n### Core Rule\n\nFrontend NEVER talks to database directly.\n"

    content += "\n---\n\n"

    # ── Request Lifecycle ────────────────────────────────────────────────
    if _backend and _frontend:
        be_fws = []
        fe_fws = []
        for p in _backend:
            be_fws.extend([f.strip() for f in (p["framework"] or "").split(",")])
        for p in _frontend:
            fe_fws.extend([f.strip() for f in (p["framework"] or "").split(",")])

        content += _build_request_lifecycle(be_fws, fe_fws)
        content += "\n---\n\n"

    # ── Domain Model ─────────────────────────────────────────────────────
    all_models = []
    for p in proj_skills:
        for m in p.get("model_list", []):
            all_models.append({**m, "project": p["name"]})

    if all_models:
        content += """## Domain Model

| Entity | Type | Key Fields | Project |
|--------|------|------------|---------|
"""
        for m in all_models[:20]:
            content += f"| `{m['name']}` | {m['type']} | {m['fields']} | {m['project']} |\n"
        content += "\n---\n\n"

    # ── Project Responsibilities ─────────────────────────────────────────
    content += "## Project Responsibilities\n\n"

    for p in proj_skills:
        role = "Backend" if p in _backend else "Frontend" if p in _frontend else "Service"
        stack = p["framework"] or p["language"] or "—"
        content += f"### {p['name']} ({role})\n\n"

        if p in _backend:
            content += "- Handles business logic and data access\n"
            content += "- Exposes REST endpoints\n"
            stack_lower = stack.lower()
            if "entity framework" in stack_lower:
                content += "- Uses Entity Framework for DB access\n"
                content += "- Flow: Controllers → Services → DbContext\n"
            elif "fastapi" in stack_lower:
                content += "- Uses SQLAlchemy / async ORM\n"
                content += "- Flow: Routers → Dependencies → ORM\n"
            elif "django" in stack_lower:
                content += "- Uses Django ORM\n"
                content += "- Flow: Views → Models → ORM\n"
            elif "flask" in stack_lower:
                content += "- Uses SQLAlchemy\n"
                content += "- Flow: Routes → Services → ORM\n"
            else:
                content += f"- Stack: {stack}\n"
        elif p in _frontend:
            content += f"- {stack.split(',')[0].strip()} application\n"
            if _backend:
                content += f"- Calls {_backend[0]['name']} via HTTP\n"
        else:
            content += f"- Stack: {stack}\n"

        if p.get("entry_points"):
            content += f"- Entry points: {', '.join(p['entry_points'][:3])}\n"
        if p["endpoints"]:
            content += f"- {p['endpoints']} API endpoints\n"
        if p["models"]:
            content += f"- {p['models']} data models\n"

        content += "\n"

    content += "---\n\n"

    # ── API Contract ─────────────────────────────────────────────────────
    if _backend and _frontend:
        be = _backend[0]
        fe_names = [fp["name"] for fp in _frontend]
        fe_label = " / ".join(fe_names)

        if be["api_list"]:
            content += f"## API Contract ({fe_label} → {be['name']})\n\n"
            content += "| Method | Endpoint | Controller |\n"
            content += "|--------|----------|------------|\n"
            for api in be["api_list"][:15]:
                content += f"| `{api['method']}` | `{api['path']}` | {api['file']} |\n"
            if be["endpoints"] > 15:
                content += f"\n_...and {be['endpoints'] - 15} more endpoints_\n"
            content += "\n---\n\n"
    elif any(p["api_list"] for p in proj_skills):
        for p in proj_skills:
            if p["api_list"]:
                content += f"## API Reference ({p['name']})\n\n"
                content += "| Method | Endpoint | File |\n"
                content += "|--------|----------|------|\n"
                for api in p["api_list"][:15]:
                    content += f"| `{api['method']}` | `{api['path']}` | {api['file']} |\n"
                content += "\n"
        content += "---\n\n"

    # ── Common Task Patterns ─────────────────────────────────────────────
    content += "## Common Task Patterns\n\n"

    if _frontend and _backend:
        fe = _frontend[0]
        be = _backend[0]
        be_stack = (be["framework"] or "").lower()
        fe_stack = (fe["framework"] or "").lower()

        tasks = []

        # API bug — framework-aware trace path
        if "asp.net" in be_stack:
            tasks.append(("Fix API error", be["name"], "Controllers/ → Services/ → DbContext"))
        elif "fastapi" in be_stack:
            tasks.append(("Fix API error", be["name"], "routers/ → services/ → models/"))
        elif "django" in be_stack:
            tasks.append(("Fix API error", be["name"], "views/ → models/ → serializers/"))
        else:
            tasks.append(("Fix API error", be["name"], "Controllers/ → Services/"))

        # UI bug — framework-aware trace path
        if "angular" in fe_stack:
            tasks.append(("Fix UI bug", fe["name"], "component.ts → template.html → service.ts"))
        elif "react" in fe_stack or "next" in fe_stack:
            tasks.append(("Fix UI bug", fe["name"], "Component.tsx → hooks/ → api calls"))
        elif "vue" in fe_stack:
            tasks.append(("Fix UI bug", fe["name"], "Component.vue → composables/ → api calls"))
        else:
            tasks.append(("Fix UI bug", fe["name"], "views/ → component.ts + .html"))

        tasks.append(("Add new endpoint", be["name"], "Interface → Service → Controller → Route"))

        # DB change — framework-aware
        if "entity framework" in be_stack:
            tasks.append(("Database change", be["name"], "Models/ → Migration → DbContext"))
        elif "django" in be_stack:
            tasks.append(("Database change", be["name"], "models.py → makemigrations → migrate"))
        elif "fastapi" in be_stack or "sqlalchemy" in be_stack:
            tasks.append(("Database change", be["name"], "models/ → alembic revision → upgrade"))
        else:
            tasks.append(("Database change", be["name"], "Models/ → migration"))

        # URL/routing — framework-aware
        if "angular" in fe_stack:
            tasks.append(("Change URL structure", "Both", "routing.module.ts + Controller routes"))
        elif "react" in fe_stack or "next" in fe_stack:
            tasks.append(("Change URL structure", "Both", "pages/ or router config + Controller routes"))
        else:
            tasks.append(("Change URL structure", "Both", "Frontend routes + Controller routes"))

        tasks.append(("Add new page", fe["name"], "New component + route + service call"))

        content += "| Task | Where to Look | Key Files |\n"
        content += "|------|--------------|----------|\n"
        for task, where, files in tasks:
            content += f"| {task} | {where} | {files} |\n"
    else:
        content += "| Task | Where to Look | Key Files |\n"
        content += "|------|--------------|----------|\n"
        for p in proj_skills:
            content += f"| Any task | {p['name']} | Check SKILLS.md |\n"

    content += "\n---\n\n"

    # ── Common Failure Patterns ──────────────────────────────────────────
    content += _build_failure_patterns(all_frameworks, bool(_frontend), bool(_backend))
    content += "\n---\n\n"

    # ── Debugging Strategy ───────────────────────────────────────────────
    content += """## Debugging Strategy

1. Identify entrypoint (UI action or API call)
2. Trace full execution path through each layer
3. Verify data at each boundary: request → service logic → DB query → response
4. Confirm where data breaks
5. Fix ONLY the root cause — not the symptom
"""

    # ── Learned Patterns (from tenant learner) ───────────────────────────
    if learned_patterns:
        content += "\n---\n\n## Learned Patterns\n\n"
        content += "High-confidence patterns from successful fixes:\n\n"
        for pat in learned_patterns[:10]:
            content += f"- {pat}\n"

    if anti_patterns:
        content += "\n---\n\n## Anti-Patterns (Project-Specific)\n\n"
        content += "Patterns that caused issues in this workspace:\n\n"
        for pat in anti_patterns[:10]:
            content += f"- {pat}\n"

    return content


# ── Workspace Reasoning Engine Generator ─────────────────────────────────


def _build_search_paths(backend_fws: list[str], frontend_fws: list[str]) -> str:
    """Build framework-aware search directory guidance."""
    paths = []

    _fw_search = {
        "ASP.NET Core": "ASP.NET: Controllers/, Services/, Models/, Interfaces/",
        "Entity Framework": "Entity Framework: Models/, Data/, Migrations/",
        "FastAPI": "FastAPI: routers/, services/, models/, schemas/",
        "Django": "Django: views.py, models.py, urls.py, serializers.py",
        "Flask": "Flask: routes/, services/, models/",
        "Express": "Express: routes/, controllers/, middleware/",
        "Angular": "Angular: src/app/views/, src/app/shared/, *.component.ts, *.service.ts",
        "React": "React: src/components/, src/pages/, src/hooks/, src/api/",
        "Next.js": "Next.js: app/, pages/, src/components/, api/",
        "Vue": "Vue: src/components/, src/views/, src/composables/",
    }

    seen = set()
    for fw in backend_fws + frontend_fws:
        fw_clean = fw.strip()
        for key, path_desc in _fw_search.items():
            if key in fw_clean and key not in seen:
                paths.append(f"- {path_desc}")
                seen.add(key)

    return "\n".join(paths) if paths else "- Search relevant directories based on the project stack"


def _build_read_priority(backend_fws: list[str], frontend_fws: list[str]) -> str:
    """Build framework-aware file reading priority."""
    lines = []

    if backend_fws:
        fw = backend_fws[0].strip()
        if "ASP.NET" in fw:
            lines.append("- Backend: Controller → Service → DbContext (for the affected feature)")
        elif "FastAPI" in fw:
            lines.append("- Backend: Router → Dependency → ORM model (for the affected feature)")
        elif "Django" in fw:
            lines.append("- Backend: View → Model → Serializer (for the affected feature)")
        elif "Express" in fw:
            lines.append("- Backend: Route handler → Middleware → Service (for the affected feature)")
        else:
            lines.append("- Backend: Endpoint → Service → Data layer (for the affected feature)")

    if frontend_fws:
        fw = frontend_fws[0].strip()
        if "Angular" in fw:
            lines.append("- Frontend: Component (.ts) → Template (.html) → Service (HTTP call)")
        elif "React" in fw or "Next" in fw:
            lines.append("- Frontend: Component (.tsx) → Hook → API call")
        elif "Vue" in fw:
            lines.append("- Frontend: Component (.vue) → Composable → API call")
        else:
            lines.append("- Frontend: Component → Service → API call")

    return "\n".join(lines) if lines else "- Read endpoint → business logic → data layer"


def _build_data_path(backend_fws: list[str], frontend_fws: list[str]) -> str:
    """Build framework-aware data flow path for ANALYZE step."""
    fe = "Frontend"
    be = "Backend"

    if frontend_fws:
        fw = frontend_fws[0].strip()
        if "Angular" in fw:
            fe = "Angular Component → Service"
        elif "React" in fw or "Next" in fw:
            fe = "React Component → API call"
        elif "Vue" in fw:
            fe = "Vue Component → API call"

    if backend_fws:
        fw = backend_fws[0].strip()
        if "ASP.NET" in fw:
            be = "Controller → Service → EF/DbContext"
        elif "FastAPI" in fw:
            be = "Router → Depends → SQLAlchemy"
        elif "Django" in fw:
            be = "View → Model → ORM"
        elif "Express" in fw:
            be = "Route → Service → DB"
        elif "Flask" in fw:
            be = "Route → Service → SQLAlchemy"

    return f"{fe} → HTTP → {be} → DB"


@redacted_output
def generate_workspace_reasoning_md(workspace_id: str, workspace_name: str, projects: dict) -> str:
    """Generate REASONING.md — workspace-specific knowledge for the agent.

    NOT generic process (the agent already knows how to investigate).
    THIS file tells the agent what THIS workspace is, how it's structured,
    what each project does, and common mistakes to avoid.
    """
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # ── Gather real data from each project's CLAUDE.md ────────────────
    project_sections = []
    for pid, proj in projects.items():
        pname = proj.get("name", pid)
        tenant_id = proj.get("tenant_id", "")
        purpose = ""
        users = ""
        not_for = ""
        framework = ""
        detected_role = ""

        try:
            from workspace.store import read_file as store_read
            claude = store_read(tenant_id, "project", pid, "CLAUDE.md") or ""

            _m = re.search(r'\*\*Purpose:\*\*\s*(.+)', claude)
            if _m:
                purpose = _m.group(1).strip()
            _m = re.search(r'\*\*Users:\*\*\s*\n((?:\s+-.*\n)*)', claude)
            if _m:
                users = _m.group(1).strip()
            _m = re.search(r'\*\*NOT for:\*\*\s*(.+)', claude)
            if _m:
                not_for = _m.group(1).strip()
            _m = re.search(r'\*\*Framework:\*\*\s*(.+)', claude)
            if _m:
                framework = _m.group(1).strip()

            skills = store_read(tenant_id, "project", pid, "SKILLS.md") or ""
            fw_m = re.search(r'\*\*Frameworks\*\*\s*\|\s*([^\n|]+)', skills)
            if fw_m:
                framework = fw_m.group(1).strip()
        except Exception:
            pass

        project_sections.append({
            "name": pname,
            "purpose": purpose,
            "users": users,
            "not_for": not_for,
            "framework": framework,
        })

    # ── Use LLM to generate workspace-specific reasoning ─────────────
    _project_desc = "\n".join(
        f"- **{p['name']}**: {p['purpose']} (Framework: {p['framework'] or 'unknown'})"
        + (f"\n  Users: {p['users']}" if p['users'] else "")
        + (f"\n  NOT for: {p['not_for']}" if p['not_for'] else "")
        for p in project_sections
    )

    try:
        # docshaiku 2026-11-11: Haiku 5.5 + capped output, Sonnet only for a dropped
        # section; billed as stage "workspace_docs".
        from workspace import docs_llm
        _llm_content = docs_llm.generate(
            "REASONING.md", docs_llm.reasoning_prompt(workspace_name, _project_desc),
            docs_llm.REASONING_SECTIONS, workspace_id=workspace_id,
            project_names=[p["name"] for p in project_sections],
        )

        if _llm_content and len(_llm_content) > 200:
            content = f"""---
name: {workspace_name.lower().replace(' ', '-')}-reasoning
generated: {now}
projects: {len(projects)}
type: reasoning-engine
---

# {workspace_name} — Reasoning Engine

{_llm_content}
"""
            return content
    except Exception as e:
        print(f"[reasoning] LLM generation failed, using fallback: {e}", flush=True)

    # ── Fallback: structured template with real data ──────────────────
    content = f"""---
name: {workspace_name.lower().replace(' ', '-')}-reasoning
generated: {now}
projects: {len(projects)}
type: reasoning-engine
---

# {workspace_name} — Reasoning Engine

## System Architecture

This workspace has {len(projects)} projects:

"""
    for p in project_sections:
        content += f"### {p['name']}\n"
        content += f"- **Purpose:** {p['purpose'] or 'Unknown'}\n"
        if p['framework']:
            content += f"- **Framework:** {p['framework']}\n"
        if p['users']:
            content += f"- **Users:** {p['users']}\n"
        if p['not_for']:
            content += f"- **NOT for:** {p['not_for']}\n"
        content += "\n"

    # Identify backend/frontend
    _backends = [p['name'] for p in project_sections if any(
        k in (p['framework'] or '').lower() for k in ('asp.net', '.net', 'django', 'flask', 'fastapi', 'express', 'spring')
    )]
    _frontends = [p['name'] for p in project_sections if any(
        k in (p['framework'] or '').lower() for k in ('angular', 'react', 'vue', 'next', 'svelte')
    )]

    if _backends:
        content += "## Investigation Priority\n\n"
        content += f"1. **Check backend first** ({', '.join(_backends)}) — source of truth for business logic and data\n"
        if _frontends:
            content += f"2. **Then check frontend** ({', '.join(_frontends)}) — UI and API integration\n"
        content += "3. **Never assume something doesn't exist** — search by multiple names before concluding\n\n"

    content += """## Common Mistakes to Avoid

- Do NOT create new database tables/models without checking if they already exist
- Do NOT put admin features in participant-facing projects
- Do NOT put participant features in admin projects
- Do NOT say "endpoint doesn't exist" without searching thoroughly
- Do NOT rebuild features from scratch when they need enhancement
"""

    return content
