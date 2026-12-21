"""
vibe_generator.py — Advanced CLAUDE.md and AGENTS.md generator.

Inspired by Anthropic's skill-creator patterns, generates rich context files:
- Frontmatter with identity and triggers
- Architecture diagrams (ASCII)
- Module maps with responsibilities
- Code conventions from actual code
- Reading guides for different tasks
- Common patterns with real examples
- Anti-patterns to avoid
- Agent workflows and approval matrices
"""

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from security.secret_redactor import redacted_output

DATABASE_URL = os.getenv("DATABASE_URL")


@dataclass
class CodeConvention:
    """A code convention detected from the codebase."""
    category: str  # naming, structure, patterns, imports
    description: str
    example: str
    file_path: str


@dataclass
class ModuleInfo:
    """Information about a module/directory."""
    name: str
    path: str
    purpose: str
    file_count: int
    key_files: list = field(default_factory=list)
    exports: list = field(default_factory=list)
    dependencies: list = field(default_factory=list)


@dataclass
class ArchitectureLayer:
    """A layer in the architecture."""
    name: str
    modules: list  # list of ModuleInfo
    description: str


# ── Convention Detection Rules ────────────────────────────────────────────

NAMING_PATTERNS = {
    "python": {
        "snake_case_functions": r"def ([a-z][a-z0-9_]+)\(",
        "PascalCase_classes": r"class ([A-Z][a-zA-Z0-9]+)",
        "UPPER_CONSTANTS": r"^([A-Z][A-Z0-9_]+)\s*=",
    },
    "typescript": {
        "camelCase_functions": r"(?:function|const|let)\s+([a-z][a-zA-Z0-9]+)\s*(?:=|<|\()",
        "PascalCase_components": r"(?:function|const)\s+([A-Z][a-zA-Z0-9]+)\s*(?:=|<|\()",
        "PascalCase_interfaces": r"(?:interface|type)\s+([A-Z][a-zA-Z0-9]+)",
    },
    "csharp": {
        "PascalCase_methods": r"(?:public|private|protected)\s+(?:async\s+)?(?:\w+\s+)?([A-Z][a-zA-Z0-9]+)\s*\(",
        "PascalCase_classes": r"class\s+([A-Z][a-zA-Z0-9]+)",
        "_camelCase_fields": r"private\s+\w+\s+(_[a-z][a-zA-Z0-9]+)",
    },
}

# Module purpose detection based on directory names
MODULE_PURPOSES = {
    "controllers": "API endpoints and request handling",
    "controller": "API endpoints and request handling",
    "api": "API layer and routing",
    "routes": "Route definitions",
    "services": "Business logic and domain services",
    "service": "Business logic and domain services",
    "models": "Data models and schemas",
    "model": "Data models and schemas",
    "entities": "Database entities",
    "data": "Data access layer",
    "repository": "Data repository pattern",
    "repositories": "Data repository pattern",
    "utils": "Utility functions and helpers",
    "helpers": "Helper functions",
    "common": "Shared code and utilities",
    "shared": "Shared modules across features",
    "lib": "Library code and abstractions",
    "config": "Configuration files",
    "middleware": "Request/response middleware",
    "handlers": "Event and message handlers",
    "hooks": "React hooks or lifecycle hooks",
    "components": "UI components",
    "pages": "Page components or views",
    "views": "View templates or components",
    "tests": "Test files",
    "test": "Test files",
    "specs": "Test specifications",
    "__tests__": "Jest test files",
    "migrations": "Database migrations",
    "scripts": "Build and utility scripts",
    "types": "Type definitions",
    "interfaces": "Interface definitions",
    "dto": "Data transfer objects",
    "validators": "Input validation",
    "guards": "Authentication/authorization guards",
    "filters": "Request filters",
    "interceptors": "Request/response interceptors",
}

# Architecture layer detection
LAYER_PATTERNS = {
    "presentation": ["controllers/", "pages/", "views/", "components/"],
    "business": ["services/", "handlers/", "domain/", "interfaces/"],
    "data": ["repositories/", "data/", "models/", "entities/"],
    "infrastructure": ["middleware/", "config/"],
}

# Directories to skip in module listing — noise, not architecture
SKIP_DIRS = {".kiro", ".vscode", ".idea", ".vs", ".angular", ".next",
             "wwwroot", "obj", "bin", "node_modules", "dist",
             "__pycache__", ".git", "coverage", "e2e"}

# Display labels for the primary-language header. Falls through to
# .title() for anything not listed so future entries don't need a code
# change to render OK.
_LANG_LABEL = {
    "csharp": "C#",
    "c++": "C++",
    "c": "C",
    "typescript": "TypeScript",
    "javascript": "JavaScript",
    "python": "Python",
    "java": "Java",
    "kotlin": "Kotlin",
    "scala": "Scala",
    "go": "Go",
    "ruby": "Ruby",
    "php": "PHP",
    "rust": "Rust",
    "swift": "Swift",
    "vue": "Vue",
    "svelte": "Svelte",
    "astro": "Astro",
    "dart": "Dart",
    "elixir": "Elixir",
    "erlang": "Erlang",
    "lua": "Lua",
    "r": "R",
    "sql": "SQL",
    "html": "HTML",
    "css": "CSS",
}


def _get_indexed_files(project_id: str) -> list[dict]:
    """Get all indexed files for a project."""
    if not DATABASE_URL:
        return []

    try:
        import db as _db
        with _db.get_cursor() as cur:
            cur.execute("""
                SELECT file_path, content, repo_name
                FROM code_index
                WHERE project_id = %s
                ORDER BY file_path
            """, (project_id,))
            rows = cur.fetchall()

        return [{"path": r["file_path"], "content": r["content"] or "", "repo": r["repo_name"]} for r in rows]
    except Exception as e:
        print(f"[vibe_generator] DB error: {e}")
        return []


def _detect_language(file_path: str) -> str:
    """Detect language from file extension.

    Maps both pure code files AND framework-specific config siblings
    that should be attributed to the same language (.csproj/.sln → C#,
    Cargo.toml → Rust, etc.). Returns 'unknown' for genuine non-code
    indexed files (.md, .json, .yaml, raw config). The caller is expected
    to drop 'unknown' from the language popularity contest — otherwise
    a small C# repo with a Dockerfile + appsettings.json gets labeled
    'Unknown' in CLAUDE.md (founder bug 2026-05-11).
    """
    # Strip chunk suffix (#L123) before detecting
    clean_path = file_path.split("#")[0] if "#" in file_path else file_path
    p = Path(clean_path)
    ext = p.suffix.lower()
    mapping = {
        ".py": "python",
        ".ts": "typescript", ".tsx": "typescript", ".mts": "typescript", ".cts": "typescript",
        ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
        ".cs": "csharp", ".csproj": "csharp", ".razor": "csharp", ".cshtml": "csharp",
        ".java": "java", ".kt": "kotlin", ".scala": "scala",
        ".go": "go", ".rb": "ruby", ".php": "php",
        ".rs": "rust", ".swift": "swift",
        ".cpp": "c++", ".cc": "c++", ".hpp": "c++", ".h": "c", ".c": "c",
        ".vue": "vue", ".svelte": "svelte", ".astro": "astro",
        ".dart": "dart",
        ".ex": "elixir", ".exs": "elixir", ".erl": "erlang",
        ".lua": "lua",
        ".r": "r",
        ".sql": "sql",
        ".html": "html", ".css": "css", ".scss": "css",
    }
    return mapping.get(ext, "unknown")


def _extract_conventions(files: list[dict]) -> list[CodeConvention]:
    """Extract naming and code conventions from the codebase."""
    conventions = []
    convention_examples = {}  # Track seen conventions to avoid duplicates

    for f in files[:200]:  # Sample first 200 files
        lang = _detect_language(f["path"])
        content = f.get("content", "")[:5000]
        patterns = NAMING_PATTERNS.get(lang, {})

        for conv_name, pattern in patterns.items():
            matches = re.findall(pattern, content, re.MULTILINE)
            if matches and conv_name not in convention_examples:
                example = matches[0] if isinstance(matches[0], str) else matches[0][0]
                conventions.append(CodeConvention(
                    category="naming",
                    description=conv_name.replace("_", " "),
                    example=example,
                    file_path=f["path"],
                ))
                convention_examples[conv_name] = True

    return conventions[:15]


def _analyze_modules(files: list[dict]) -> list[ModuleInfo]:
    """Analyze directory structure to understand modules. Framework-aware depth."""
    # Detect project type
    _is_angular = any("angular.json" in f["path"] for f in files)
    _is_nextjs = any("next.config" in f["path"] for f in files)
    _is_dotnet = any(f["path"].endswith(".csproj") for f in files)

    # For Angular/Next.js: go 2-3 levels deep under src/app/
    # For .NET: use top-level directories (each .csproj is a module)
    if _is_angular or _is_nextjs:
        _depth = 3  # src/app/views, src/app/shared, src/app/services
        _skip = {".idea", ".vscode", ".angular", "node_modules", "dist", "e2e", ".git"}
    elif _is_dotnet:
        _depth = 1  # MAS.APII, MAS.Services, MAS.Data
        _skip = {".vs", ".git", "bin", "obj"}
    else:
        _depth = 2
        _skip = {".git", "node_modules", "__pycache__"}

    dir_files = {}
    for f in files:
        parts = f["path"].split("/")
        if len(parts) < 2:
            continue

        # Skip hidden/build directories
        if any(p in _skip for p in parts):
            continue

        # Get module path at the right depth
        if _is_angular and parts[0] == "src" and len(parts) > 2:
            # Angular: use src/app/views, src/app/shared, etc.
            module_parts = parts[:min(_depth, len(parts) - 1)]
            module_path = "/".join(module_parts)
        elif _is_dotnet:
            module_path = parts[0]
        else:
            module_parts = parts[:min(_depth, len(parts) - 1)]
            module_path = "/".join(module_parts)

        if module_path not in dir_files:
            dir_files[module_path] = []
        dir_files[module_path].append(f)

    modules = []
    for dir_name, dir_file_list in sorted(dir_files.items(), key=lambda x: -len(x[1])):
        # Skip tiny directories and noise
        if len(dir_file_list) < 2:
            continue
        # by path SEGMENT (2026-10-29): the old substring test dropped any module whose
        # path merely contained "bin"/"obj"/"dist"/"e2e" (combined, objects, distribution).
        if any(seg in SKIP_DIRS for seg in dir_name.lower().split("/")):
            continue

        # Detect purpose
        _dir_lower = dir_name.lower()
        purpose = ""

        # Angular-specific purposes
        if "views" in _dir_lower or "pages" in _dir_lower:
            purpose = "Page components"
        elif "shared" in _dir_lower:
            purpose = "Shared modules and utilities"
        elif "services" in _dir_lower:
            purpose = "Business services"
        elif "models" in _dir_lower:
            purpose = "Data models and types"
        elif "components" in _dir_lower:
            purpose = "Reusable UI components"
        elif "guards" in _dir_lower:
            purpose = "Route guards"
        elif "pipes" in _dir_lower:
            purpose = "Angular pipes"
        elif "interceptors" in _dir_lower:
            purpose = "HTTP interceptors"
        # .NET specific
        elif "controllers" in _dir_lower:
            purpose = "API endpoints and request handling"
        elif "interfaces" in _dir_lower:
            purpose = "Service contracts and interfaces"
        elif "dto" in _dir_lower:
            purpose = "Data transfer objects"
        elif "helpers" in _dir_lower:
            purpose = "Utility and helper functions"
        elif "handlers" in _dir_lower:
            purpose = "Request/event handlers"
        elif "migrations" in _dir_lower:
            purpose = "Database migrations"
        elif "tests" in _dir_lower or "test" in _dir_lower:
            purpose = "Tests"
        elif "storage" in _dir_lower:
            purpose = "File/blob storage"
        else:
            purpose = MODULE_PURPOSES.get(dir_name.split("/")[-1].lower(), "")
            if not purpose:
                purpose = MODULE_PURPOSES.get(dir_name.split("/")[0].lower(), "")

        # Find key files
        key_files = []
        _important_names = {"module.ts", "component.ts", "service.ts", "routing.ts",
                           "Program.cs", "Startup.cs", "Controller.cs", "main.ts", "main.py"}
        for f in dir_file_list[:20]:
            fname = Path(f["path"]).name
            if any(fname.endswith(n) for n in _important_names):
                key_files.append(f["path"])

        # Skip modules without a meaningful purpose
        if not purpose:
            continue

        modules.append(ModuleInfo(
            name=dir_name,
            path=f"{dir_name}/",
            purpose=purpose,
            file_count=len(dir_file_list),
            key_files=key_files[:3],
        ))

    return modules[:15]


def _detect_architecture_layers(modules: list[ModuleInfo]) -> list[ArchitectureLayer]:
    """Detect architecture layers from modules."""
    layers = []

    for layer_name, patterns in LAYER_PATTERNS.items():
        layer_modules = []
        for module in modules:
            _mod_lower = module.name.lower() + "/"
            if any(p in _mod_lower for p in patterns):
                # Don't double-count: skip if already in another layer
                layer_modules.append(module)

        if layer_modules:
            desc = {
                "presentation": "Handles HTTP requests and UI rendering",
                "business": "Contains business logic and domain rules",
                "data": "Manages data access and persistence",
                "infrastructure": "Cross-cutting concerns and utilities",
            }.get(layer_name, "")

            layers.append(ArchitectureLayer(
                name=layer_name.title(),
                modules=layer_modules,
                description=desc,
            ))

    return layers


def _extract_imports(files: list[dict], lang: str) -> dict:
    """Extract common import patterns."""
    import_counts = {}

    for f in files[:100]:
        content = f.get("content", "")[:3000]

        if lang == "python":
            imports = re.findall(r"^(?:from|import)\s+([\w.]+)", content, re.MULTILINE)
        elif lang in ["typescript", "javascript"]:
            imports = re.findall(r"(?:import|from)\s+['\"]([^'\"]+)['\"]", content)
        elif lang == "csharp":
            imports = re.findall(r"^using\s+([\w.]+);", content, re.MULTILINE)
        else:
            imports = []

        for imp in imports:
            # Normalize import
            base = imp.split(".")[0].split("/")[0]
            if base and not base.startswith("."):
                import_counts[base] = import_counts.get(base, 0) + 1

    # Return top imports
    sorted_imports = sorted(import_counts.items(), key=lambda x: -x[1])
    return dict(sorted_imports[:15])


def _generate_ascii_architecture(layers: list[ArchitectureLayer]) -> str:
    """Generate clean architecture diagram."""
    if not layers:
        return ""

    diagram = "```\n"
    for layer in layers:
        # Only show meaningful modules (skip noise)
        _mods = [m for m in layer.modules if m.purpose and m.purpose not in ("Module", "")][:4]
        if not _mods:
            continue
        mod_names = ", ".join(m.name.rstrip("/") for m in _mods)
        diagram += f"  {layer.name:<15} → {mod_names}\n"
    diagram += "```"
    return diagram


def _extract_entry_points(files: list[dict]) -> list[dict]:
    """Extract application entry points. Framework-aware — prioritizes meaningful files."""
    _is_angular = any("angular.json" in f["path"] for f in files)
    _is_dotnet = any(f["path"].endswith(".csproj") for f in files)

    # Priority patterns — higher priority first
    if _is_angular:
        entry_patterns = [
            ("app.module.ts", "Angular root module"),
            ("app-routing.module.ts", "Application routing"),
            ("app.component.ts", "Root component"),
            ("main.ts", "Angular bootstrap"),
            ("server.ts", "SSR server"),
            ("environment.ts", "Environment config"),
            ("angular.json", "Angular configuration"),
        ]
    elif _is_dotnet:
        entry_patterns = [
            ("Program.cs", ".NET entry point"),
            ("Startup.cs", ".NET startup config"),
            ("appsettings.json", "App configuration"),
        ]
    else:
        entry_patterns = [
            ("main.py", "Python main entry"),
            ("app.py", "Application entry"),
            ("main.ts", "TypeScript entry"),
            ("main.js", "JavaScript entry"),
            ("server.ts", "Server entry"),
            ("server.js", "Server entry"),
            ("index.ts", "Package entry"),
            ("index.js", "Package entry"),
            ("main.go", "Go main entry"),
            ("Cargo.toml", "Rust project"),
        ]

    entry_points = []
    _seen = set()

    for pattern, desc in entry_patterns:
        for f in files:
            fname = Path(f["path"]).name
            if fname == pattern and f["path"] not in _seen:
                # Skip barrel exports (index.ts in subdirectories)
                if fname in ("index.ts", "index.js") and f["path"].count("/") > 2:
                    continue
                entry_points.append({
                    "file": f["path"],
                    "description": desc,
                    "type": pattern,
                })
                _seen.add(f["path"])
                if len(entry_points) >= 8:
                    return entry_points

    return entry_points


def _extract_api_routes(files: list[dict]) -> list[dict]:
    """Extract API route definitions. Framework-aware to avoid false positives."""
    routes = []

    # Detect if this is an Angular project (skip false route detection)
    _is_angular = any("angular.json" in f["path"] for f in files)
    _is_nextjs = any("next.config" in f["path"] for f in files)

    for f in files:
        content = f.get("content", "")[:8000]
        lang = _detect_language(f["path"])
        path = f["path"]

        # Python (FastAPI/Flask/Django)
        if lang == "python":
            # FastAPI/Flask: @app.get("/path")
            for m in re.finditer(r'@(?:app|router)\.(get|post|put|delete|patch)\s*\(["\']([^"\']+)["\']', content):
                routes.append({"method": m.group(1).upper(), "path": m.group(2), "file": path})
            # Django: path("route", view_func)
            if "urls.py" in path:
                for m in re.finditer(r'path\s*\(\s*["\']([^"\']*)["\']', content):
                    routes.append({"method": "PAGE", "path": m.group(1) or "/", "file": path})

        # TypeScript/JavaScript — only match Express-style routes in server files
        elif lang in ["typescript", "javascript"]:
            # Skip Angular components, services, resolvers — they're not API routes
            if _is_angular and "/app/" in path:
                continue

            # Only match in server/backend-like files
            _is_server_file = any(s in path.lower() for s in ["server", "route", "api/", "controller", "middleware", "app.ts", "app.js", "index.ts", "index.js"])
            if not _is_server_file and not path.endswith("server.ts") and not path.endswith("server.js"):
                continue

            for m in re.finditer(r'(?:app|router)\.(get|post|put|delete|patch)\s*\(["\']([^"\']+)["\']', content):
                routes.append({"method": m.group(1).upper(), "path": m.group(2), "file": path})

        # C# (ASP.NET)
        elif lang == "csharp":
            for m in re.finditer(r'\[Http(Get|Post|Put|Delete|Patch)(?:\(["\']?([^"\')\]]*)["\']?\))?\]', content):
                routes.append({"method": m.group(1).upper(), "path": m.group(2) or "", "file": path})

    # For Angular projects, extract routes from routing modules instead
    if _is_angular and not routes:
        for f in files:
            if "routing" in f["path"].lower() and f["path"].endswith(".ts"):
                content = f.get("content", "")[:8000]
                for m in re.finditer(r"path:\s*['\"]([^'\"]+)['\"]", content):
                    routes.append({"method": "PAGE", "path": f"/{m.group(1)}", "file": f["path"]})

    return routes[:30]


def _detect_dev_environment(files: list) -> dict:
    """
    Detect development environment from indexed files.
    Returns: {framework, language, build_cmd, restore_cmd, test_cmd, verify_cmd, config_files}
    """
    file_paths = [f["path"] for f in files]
    file_names = set(Path(f["path"]).name for f in files)

    env = {
        "framework": "",
        "language": "",
        "restore_cmd": "",
        "build_cmd": "",
        "test_cmd": "",
        "verify_cmd": "",
        "config_files": [],
        "package_manager": "",
    }

    # .NET / C# — only if .cs files are the MAJORITY, not just present
    has_csproj = any(p.endswith(".csproj") for p in file_paths)
    has_sln = any(p.endswith(".sln") for p in file_paths)
    _cs_count = sum(1 for p in file_paths if p.endswith(".cs"))
    _py_count = sum(1 for p in file_paths if p.endswith(".py"))
    _ts_count = sum(1 for p in file_paths if p.endswith(".ts") or p.endswith(".tsx"))
    has_cs = _cs_count > 0 and _cs_count > _py_count and _cs_count > _ts_count
    if has_csproj or has_sln or has_cs:
        sln_files = [p for p in file_paths if p.endswith(".sln")]
        csproj_files = [p for p in file_paths if p.endswith(".csproj")]
        target = sln_files[0] if sln_files else (csproj_files[0] if csproj_files else "")
        env["framework"] = "ASP.NET Core" if any("Microsoft.AspNetCore" in (f.get("content", "")[:500]) for f in files[:20]) else ".NET"
        env["language"] = "C#"
        env["restore_cmd"] = f"dotnet restore {target}" if target else "dotnet restore"
        env["build_cmd"] = f"dotnet build {target} -v q" if target else "dotnet build -v q"
        # NO `--no-build`: the test_cmd is run standalone (red→green verifier /
        # ratchet) with no preceding build, so `--no-build` never compiled a
        # freshly-generated test → red→green impossible → completed_unverified on
        # every dotnet spec (2026-08-16). Let `dotnet test` build first.
        env["test_cmd"] = f"dotnet test {target} -v q" if target else "dotnet test -v q"
        env["verify_cmd"] = env["build_cmd"]
        env["config_files"] = sln_files + csproj_files[:3]
        env["package_manager"] = "NuGet"

    # Angular
    has_angular_json = "angular.json" in file_names
    has_tsconfig = "tsconfig.json" in file_names
    has_ts = any(p.endswith(".ts") for p in file_paths)
    if has_angular_json:
        env["framework"] = "Angular"
        env["language"] = "TypeScript"
        env["restore_cmd"] = "npm install"
        env["build_cmd"] = "ng build"
        env["test_cmd"] = "ng test --watch=false --browsers=ChromeHeadless"
        env["verify_cmd"] = "npx tsc --noEmit"
        env["config_files"] = ["angular.json", "tsconfig.json", "package.json"]
        env["package_manager"] = "npm"
    elif has_tsconfig and has_ts and not env["framework"]:
        env["framework"] = "TypeScript"
        env["language"] = "TypeScript"
        env["restore_cmd"] = "npm install"
        env["build_cmd"] = "npx tsc"
        env["test_cmd"] = "npm test"
        env["verify_cmd"] = "npx tsc --noEmit"
        env["config_files"] = ["tsconfig.json", "package.json"]
        env["package_manager"] = "npm"

    # React / Next.js
    has_next_config = any("next.config" in p for p in file_paths)
    if has_next_config and not env["framework"]:
        env["framework"] = "Next.js"
        env["language"] = "TypeScript" if has_ts else "JavaScript"
        env["restore_cmd"] = "npm install"
        env["build_cmd"] = "next build"
        env["test_cmd"] = "npm test"
        env["verify_cmd"] = "npx tsc --noEmit" if has_ts else "next build"
        env["config_files"] = ["next.config.js", "package.json"]
        env["package_manager"] = "npm"

    # Python / Django
    has_requirements = "requirements.txt" in file_names
    has_pyproject = "pyproject.toml" in file_names
    has_manage_py = "manage.py" in file_names
    has_pipfile = "Pipfile" in file_names
    has_setup_py = "setup.py" in file_names
    has_py = any(p.endswith(".py") for p in file_paths)
    _is_python_project = (has_requirements or has_pyproject or has_manage_py or has_pipfile or has_setup_py) and has_py
    if _is_python_project and not env["framework"]:
        _is_django = has_manage_py or any("django" in (f.get("content", "")[:500]).lower() for f in files[:20])
        _is_fastapi = any("fastapi" in (f.get("content", "")[:500]).lower() for f in files[:20])
        _is_flask = any("flask" in (f.get("content", "")[:500]).lower() for f in files[:20])
        if _is_django:
            env["framework"] = "Django"
            env["restore_cmd"] = "pip install -r requirements.txt" if has_requirements else "pip install -e ."
            env["build_cmd"] = "python manage.py check"
            env["test_cmd"] = "python manage.py test"
            env["verify_cmd"] = "python manage.py check"
        elif _is_fastapi:
            env["framework"] = "FastAPI"
            env["restore_cmd"] = "pip install -r requirements.txt" if has_requirements else "pip install -e ."
            env["build_cmd"] = "python -m py_compile"
            env["test_cmd"] = "pytest"
            env["verify_cmd"] = "python -m py_compile"
        elif _is_flask:
            env["framework"] = "Flask"
            env["restore_cmd"] = "pip install -r requirements.txt" if has_requirements else "pip install -e ."
            env["build_cmd"] = "python -m py_compile"
            env["test_cmd"] = "pytest"
            env["verify_cmd"] = "python -m py_compile"
        else:
            env["framework"] = "Python"
            env["restore_cmd"] = "pip install -r requirements.txt" if has_requirements else "pip install -e ."
            env["build_cmd"] = "python -m py_compile"
            env["test_cmd"] = "pytest" if any("pytest" in (f.get("content", "")[:200]) for f in files[:10]) else "python -m unittest discover"
            env["verify_cmd"] = "python -m py_compile"
        env["language"] = "Python"
        env["config_files"] = []
        if has_requirements: env["config_files"].append("requirements.txt")
        if has_pyproject: env["config_files"].append("pyproject.toml")
        if has_manage_py: env["config_files"].append("manage.py")
        env["package_manager"] = "pip"

    return env


def _format_dev_environment(env: dict) -> str:
    """Format dev environment as markdown section."""
    if not env.get("framework"):
        return ""

    section = """## Development Environment

> **CRITICAL**: Follow these commands exactly. Do NOT skip build verification.

| Aspect | Command |
|--------|---------|
"""
    if env["restore_cmd"]:
        section += f"| **Restore dependencies** | `{env['restore_cmd']}` |\n"
    if env["build_cmd"]:
        section += f"| **Build** | `{env['build_cmd']}` |\n"
    if env["test_cmd"]:
        section += f"| **Run tests** | `{env['test_cmd']}` |\n"
    if env["verify_cmd"]:
        section += f"| **Verify changes** | `{env['verify_cmd']}` |\n"
    if env["package_manager"]:
        section += f"| **Package manager** | {env['package_manager']} |\n"

    section += f"\n**Framework:** {env['framework']}\n"
    section += f"**Language:** {env['language']}\n"

    if env["config_files"]:
        section += f"\n**Config files:** {', '.join(f'`{f}`' for f in env['config_files'][:5])}\n"

    section += """
### Before Committing (MANDATORY)

1. Run restore: `{restore}`
2. Run build: `{build}`
3. If build fails → fix errors → rebuild
4. Repeat until ZERO errors
5. Only then commit

**NEVER commit or push code that doesn't build.**
""".format(restore=env["restore_cmd"], build=env["build_cmd"])

    return section + "\n"


def _detect_infrastructure(files: list[dict]) -> dict:
    """
    Detect infrastructure and deployment setup from indexed files.
    Covers: Docker, Kubernetes, Helm, CI/CD, cloud providers, IaC, deployment platforms.
    """
    file_paths = [f["path"] for f in files]
    file_names = {Path(f["path"]).name for f in files}
    # Build a fast content lookup for key infra files
    content_by_path = {f["path"]: f.get("content", "") for f in files}

    infra: dict = {
        "containerization": [],
        "orchestration": [],
        "cloud": [],
        "ci_cd": [],
        "deployment": [],
        "iac": [],
        "key_infra_files": [],
        "env_files": [],
        "services": [],       # docker-compose service names, k8s workloads, etc.
        "ci_jobs": [],        # workflow/job names from CI files
        "deploy_triggers": [], # e.g. [("push", "main"), ("pull_request", "*")]
        "deploy_environments": [],  # named environments from workflow environment: blocks
        "deploy_commands": [],      # notable deploy commands found in workflows
        "verify_urls": [],          # URLs for post-deploy health checks
    }

    # ── Docker ────────────────────────────────────────────────────────────
    docker_files = [p for p in file_paths if Path(p).name == "Dockerfile"
                    or Path(p).name.startswith("Dockerfile.")]
    compose_files = [p for p in file_paths if "docker-compose" in Path(p).name
                     and p.endswith((".yml", ".yaml"))]
    if docker_files:
        infra["containerization"].append("Docker")
        infra["key_infra_files"].extend(docker_files[:3])
    if compose_files:
        if "Docker Compose" not in infra["containerization"]:
            infra["containerization"].append("Docker Compose")
        infra["key_infra_files"].extend(compose_files[:2])
        # Extract service names from docker-compose
        for cp in compose_files[:2]:
            for m in re.finditer(r"^\s{2}([a-zA-Z0-9_-]+):\s*$", content_by_path.get(cp, ""), re.MULTILINE):
                name = m.group(1)
                if name not in ("version", "services", "volumes", "networks", "configs", "secrets"):
                    infra["services"].append(name)

    # ── Kubernetes ────────────────────────────────────────────────────────
    k8s_dir_files = [p for p in file_paths if any(
        seg in p.split("/") for seg in ("kubernetes", "k8s", "manifests", "deploy")
    ) and p.endswith((".yml", ".yaml"))]
    k8s_content_files = [
        f["path"] for f in files
        if "apiVersion:" in f.get("content", "")[:300] and "kind:" in f.get("content", "")[:500]
    ]
    all_k8s = list(dict.fromkeys(k8s_dir_files + k8s_content_files))  # deduplicated, ordered
    if all_k8s:
        infra["orchestration"].append("Kubernetes")
        infra["key_infra_files"].extend(all_k8s[:4])
        # Extract workload names
        for kp in all_k8s[:5]:
            m = re.search(r"name:\s*([a-zA-Z0-9_-]+)", content_by_path.get(kp, ""))
            if m and m.group(1) not in infra["services"]:
                infra["services"].append(m.group(1))

    # Helm
    helm_files = [p for p in file_paths if Path(p).name in ("Chart.yaml", "values.yaml")]
    if helm_files:
        infra["orchestration"].append("Helm")
        infra["key_infra_files"].extend(helm_files[:2])

    # ── CI/CD ────────────────────────────────────────────────────────────
    gha_workflows = [p for p in file_paths if ".github/workflows" in p
                     and p.endswith((".yml", ".yaml"))]
    if gha_workflows:
        infra["ci_cd"].append("GitHub Actions")
        infra["key_infra_files"].extend(gha_workflows[:4])
        for wp in gha_workflows[:6]:
            wc = content_by_path.get(wp, "")

            # Extract job names
            for m in re.finditer(r"^\s{2}([a-zA-Z0-9_-]+):\s*$", wc, re.MULTILINE):
                job = m.group(1)
                if job not in ("on", "jobs", "env", "defaults", "concurrency", "permissions"):
                    infra["ci_jobs"].append(f"{Path(wp).stem}/{job}")

            # ── Deploy triggers: parse the `on:` block ─────────────────
            # push/pull_request with branch filters
            for event in ("push", "pull_request", "pull_request_target"):
                pattern = rf"{event}:\s*\n\s+branches:\s*\n((?:\s+-\s+\S+\n?)+)"
                m = re.search(pattern, wc)
                if m:
                    branches = re.findall(r"-\s+(\S+)", m.group(1))
                    for b in branches[:3]:
                        infra["deploy_triggers"].append((event, b))
                elif re.search(rf"^\s*{event}:\s*$", wc, re.MULTILINE):
                    infra["deploy_triggers"].append((event, "*"))

            # workflow_dispatch = manual trigger
            if re.search(r"workflow_dispatch", wc):
                infra["deploy_triggers"].append(("workflow_dispatch", "manual"))

            # ── Deploy environments ────────────────────────────────────
            for m in re.finditer(r"environment:\s*\n?\s*(?:name:\s*)?([a-zA-Z0-9_\-./]+)", wc):
                env_name = m.group(1).strip()
                if env_name and env_name not in infra["deploy_environments"]:
                    infra["deploy_environments"].append(env_name)

            # environment url: field
            for m in re.finditer(r"url:\s*(https?://\S+)", wc):
                url = m.group(1).strip().rstrip("\"'")
                if url not in infra["verify_urls"]:
                    infra["verify_urls"].append(url)

            # ── Deploy commands ────────────────────────────────────────
            deploy_patterns = [
                (r"eb\s+deploy",                      "eb deploy (Elastic Beanstalk)"),
                (r"aws\s+elasticbeanstalk",            "aws elasticbeanstalk"),
                (r"aws\s+ecs\s+update-service",        "aws ecs update-service"),
                (r"aws\s+lambda\s+update-function",    "aws lambda update-function"),
                (r"helm\s+upgrade",                    "helm upgrade"),
                (r"kubectl\s+apply",                   "kubectl apply"),
                (r"docker\s+push",                     "docker push"),
                (r"heroku\s+container",                "heroku container push"),
                (r"flyctl\s+deploy\|fly\s+deploy",     "fly deploy"),
                (r"vercel\s+--prod",                   "vercel --prod"),
                (r"netlify\s+deploy",                  "netlify deploy"),
                (r"gcloud\s+app\s+deploy",             "gcloud app deploy"),
                (r"az\s+webapp\s+up",                  "az webapp up"),
                (r"npm\s+run\s+deploy",                "npm run deploy"),
                (r"yarn\s+deploy",                     "yarn deploy"),
            ]
            for pattern, label in deploy_patterns:
                if re.search(pattern, wc, re.IGNORECASE) and label not in infra["deploy_commands"]:
                    infra["deploy_commands"].append(label)

    # ── AWS Elastic Beanstalk (directory + content signals) ───────────
    ebs_files = [p for p in file_paths if ".ebextensions" in p]
    eb_in_workflows = any(
        "eb deploy" in content_by_path.get(p, "") or
        "elasticbeanstalk" in content_by_path.get(p, "").lower()
        for p in gha_workflows
    )
    if ebs_files or eb_in_workflows:
        if "AWS Elastic Beanstalk" not in infra["deployment"]:
            infra["deployment"].append("AWS Elastic Beanstalk")
        infra["key_infra_files"].extend(ebs_files[:3])

    if ".gitlab-ci.yml" in file_names:
        infra["ci_cd"].append("GitLab CI")
        infra["key_infra_files"].append(".gitlab-ci.yml")

    circleci_files = [p for p in file_paths if ".circleci/" in p]
    if circleci_files:
        infra["ci_cd"].append("CircleCI")
        infra["key_infra_files"].extend(circleci_files[:1])

    if "Jenkinsfile" in file_names:
        infra["ci_cd"].append("Jenkins")
        infra["key_infra_files"].append("Jenkinsfile")

    if ".travis.yml" in file_names:
        infra["ci_cd"].append("Travis CI")

    # ── IaC ──────────────────────────────────────────────────────────────
    tf_files = [p for p in file_paths if p.endswith(".tf") or p.endswith(".hcl")]
    if tf_files:
        infra["iac"].append("Terraform")
        infra["key_infra_files"].extend(tf_files[:4])

    if "cdk.json" in file_names or any("aws-cdk" in content_by_path.get(p, "")[:500]
                                        for p in file_paths if p.endswith("package.json")):
        infra["iac"].append("AWS CDK")

    if any("Pulumi.yaml" == Path(p).name or "Pulumi.yml" == Path(p).name for p in file_paths):
        infra["iac"].append("Pulumi")

    # ── Deployment platforms ──────────────────────────────────────────────
    if "fly.toml" in file_names:
        infra["deployment"].append("Fly.io")
        infra["key_infra_files"].append(next(p for p in file_paths if Path(p).name == "fly.toml"))

    if "Procfile" in file_names or "heroku.yml" in file_names:
        infra["deployment"].append("Heroku")

    if "vercel.json" in file_names:
        infra["deployment"].append("Vercel")
        infra["key_infra_files"].append(next(p for p in file_paths if Path(p).name == "vercel.json"))

    if "netlify.toml" in file_names:
        infra["deployment"].append("Netlify")

    if "railway.toml" in file_names or "railway.json" in file_names:
        infra["deployment"].append("Railway")

    pm2_files = [p for p in file_paths if Path(p).name == "ecosystem.json"
                 or "pm2.config" in Path(p).name]
    if pm2_files:
        infra["deployment"].append("PM2")
        infra["key_infra_files"].extend(pm2_files[:2])

    nginx_files = [p for p in file_paths if "nginx" in p.lower()
                   and p.endswith((".conf", ".config"))]
    if nginx_files:
        infra["deployment"].append("Nginx")
        infra["key_infra_files"].extend(nginx_files[:2])

    # ── Cloud providers (from file content) ──────────────────────────────
    # Sample the content of files that are likely to contain cloud signals
    signal_content = " ".join(
        content_by_path.get(p, "")[:1500]
        for p in file_paths
        if any(p.endswith(ext) for ext in (".py", ".ts", ".js", ".tf", ".yml", ".yaml", ".json", ".env.example"))
    )[:80000]  # cap to avoid huge strings

    aws_signals = [
        "boto3", "aws-sdk", "@aws-sdk", ".amazonaws.com", "AWS_ACCESS_KEY",
        "AWS_SECRET", "s3.amazonaws", "lambda_handler", "S3Bucket",
        "aws_region", "aws_account", "AmazonS3", "AmazonDynamoDB",
    ]
    if any(s in signal_content for s in aws_signals):
        infra["cloud"].append("AWS")

    gcp_signals = [
        "google-cloud", "@google-cloud", "googleapis.com", "firebase",
        "GCP_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS", "gcloud",
        "storage.googleapis", "bigquery.googleapis",
    ]
    if any(s in signal_content for s in gcp_signals):
        infra["cloud"].append("GCP")

    azure_signals = [
        "@azure/", "azure-", "AZURE_", ".azure.com",
        "AzureWebApp", "AzureKeyVault", "AzureStorage",
        "DefaultAzureCredential", "BlobServiceClient",
    ]
    if any(s in signal_content for s in azure_signals):
        infra["cloud"].append("Azure")

    # ── Environment files ─────────────────────────────────────────────────
    env_files = [p for p in file_paths if Path(p).name.startswith(".env")]
    infra["env_files"] = env_files[:5]
    if env_files:
        infra["key_infra_files"].extend(env_files[:2])

    # Deduplicate key_infra_files while preserving order
    seen: set = set()
    deduped = []
    for p in infra["key_infra_files"]:
        if p not in seen:
            seen.add(p)
            deduped.append(p)
    infra["key_infra_files"] = deduped

    return infra


def _format_infrastructure(infra: dict) -> str:
    """Format infrastructure/deployment details as a CLAUDE.md section."""
    categories = [
        infra["containerization"], infra["orchestration"], infra["cloud"],
        infra["ci_cd"], infra["deployment"], infra["iac"],
    ]
    if not any(categories):
        return ""

    lines = ["## Infrastructure & Deployment\n"]

    if infra["containerization"]:
        lines.append(f"**Containerization:** {', '.join(infra['containerization'])}")
    if infra["orchestration"]:
        lines.append(f"**Orchestration:** {', '.join(infra['orchestration'])}")
    if infra["cloud"]:
        lines.append(f"**Cloud:** {', '.join(infra['cloud'])}")
    if infra["ci_cd"]:
        lines.append(f"**CI/CD:** {', '.join(infra['ci_cd'])}")
    if infra["deployment"]:
        lines.append(f"**Deployment:** {', '.join(infra['deployment'])}")
    if infra["iac"]:
        lines.append(f"**IaC:** {', '.join(infra['iac'])}")

    lines.append("")

    if infra["services"]:
        lines.append(f"**Services/Workloads:** {', '.join(list(dict.fromkeys(infra['services']))[:8])}")
        lines.append("")

    if infra["ci_jobs"]:
        unique_jobs = list(dict.fromkeys(infra["ci_jobs"]))[:6]
        lines.append(f"**CI Jobs:** {', '.join(f'`{j}`' for j in unique_jobs)}")
        lines.append("")

    # ── Deployment Flow — actionable section for the agent ────────────
    has_flow = (
        infra["deploy_triggers"] or
        infra["deploy_environments"] or
        infra["deploy_commands"] or
        infra["verify_urls"]
    )
    if has_flow:
        lines.append("### Deployment Flow\n")

        if infra["deploy_triggers"]:
            unique_triggers = list(dict.fromkeys(infra["deploy_triggers"]))[:5]
            trigger_strs = []
            for event, branch in unique_triggers:
                if event == "workflow_dispatch":
                    trigger_strs.append("manual trigger")
                elif branch == "*":
                    trigger_strs.append(f"`{event}` on any branch")
                else:
                    trigger_strs.append(f"`{event}` → `{branch}`")
            lines.append(f"**Triggers:** {' | '.join(trigger_strs)}")

        if infra["deploy_environments"]:
            lines.append(f"**Environments:** {', '.join(f'`{e}`' for e in infra['deploy_environments'][:5])}")

        if infra["deploy_commands"]:
            lines.append(f"**Deploy commands:** {', '.join(f'`{c}`' for c in infra['deploy_commands'][:4])}")

        if infra["verify_urls"]:
            lines.append("**Verify after deploy:**")
            for url in infra["verify_urls"][:3]:
                lines.append(f"- {url}")

        lines.append("")
        lines.append("> **Agent rule:** After merging a fix, check the verify URL above to confirm"
                     " the change is live before notifying the reporter.")
        lines.append("")

    if infra["key_infra_files"]:
        lines.append("**Key infra files:**")
        for fp in infra["key_infra_files"][:10]:
            lines.append(f"- `{fp}`")
        lines.append("")

    if infra["env_files"]:
        lines.append("> **Agent rule:** Never read, log, or expose `.env` files."
                     " Use `.env.example` for variable names only.")
        lines.append("")

    return "\n".join(lines) + "\n"


def _feature_folders(files: list[dict], module_depth: int = 3, limit: int = 30) -> list[tuple[str, int]]:
    """Feature-level folders (2 levels below the module map) with their file counts.

    The module map stops at e.g. `src/app/views` (2973 files), so CLAUDE.md never
    named a feature like `src/app/views/admin/funnel-builder` — Squad then built a
    second funnel builder next to it. Pure."""
    paths = {str(f.get("path") or "").split("#", 1)[0] for f in files}
    for target in (module_depth + 2, module_depth + 1, 2):
        counts: dict[str, int] = {}
        for p in paths:
            parts = p.split("/")
            if len(parts) > target and not any(seg.lower() in SKIP_DIRS for seg in parts[:target]):
                d = "/".join(parts[:target])
                counts[d] = counts.get(d, 0) + 1
        good = [(d, n) for d, n in counts.items() if n >= 4]
        if len(good) >= 5 or target == 2:
            return sorted(good, key=lambda x: (-x[1], x[0]))[:limit]
    return []


@redacted_output
def generate_claude_md(project_id: str, project: dict, analysis: dict = None) -> str:
    """
    Generate a comprehensive CLAUDE.md following Anthropic's patterns.

    This is the PRIMARY context file for AI agents working on the codebase.
    """
    files = _get_indexed_files(project_id)
    if not files:
        return ""

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    name = project.get("name", project_id)

    # Analyze codebase
    modules = _analyze_modules(files)
    layers = _detect_architecture_layers(modules)
    conventions = _extract_conventions(files)
    entry_points = _extract_entry_points(files)
    routes = _extract_api_routes(files)
    infra = _detect_infrastructure(files)

    # Detect primary language. Drop 'unknown' from the contest so config
    # / docs / Dockerfile rows can't outweigh actual source — small repos
    # with a few Dockerfile + appsettings.json files were getting labeled
    # 'Unknown' in CLAUDE.md when they were obviously C# / TS / Python.
    lang_counts: dict[str, int] = {}
    for f in files:
        lang = _detect_language(f["path"])
        lang_counts[lang] = lang_counts.get(lang, 0) + 1
    recognized = {k: v for k, v in lang_counts.items() if k and k != "unknown"}
    primary_lang = max(recognized, key=recognized.get) if recognized else "unknown"
    imports = _extract_imports(files, primary_lang)

    # Count files by type
    file_types = {}
    for f in files:
        ext = Path(f["path"]).suffix or "other"
        file_types[ext] = file_types.get(ext, 0) + 1
    top_types = sorted(file_types.items(), key=lambda x: -x[1])[:5]

    # Load domain URLs from DB
    _domain_section = ""
    try:
        import db as _vg_db
        _proj_row = _vg_db.get_by_id("projects", project_id)
        _domains = (_proj_row.get("domain_urls") or []) if _proj_row else []
        if _domains:
            _domain_section = f"\n## Domain URLs\n\nThis project serves: {', '.join(_domains)}\n\n"
    except Exception:
        pass

    content = f"""---
name: {name}
type: claude-context
description: "Primary AI context for {name}. Read this file FIRST before any task."
generated: {now}
files: {len(files)}
---

# {name}

**{_LANG_LABEL.get(primary_lang, primary_lang.title())}** | {len(files)} files | {len(modules)} modules | {len(routes)} API routes
{_domain_section}"""

    _is_ng = any(("angular.json" in f["path"]) or ("next.config" in f["path"]) for f in files)
    _is_net = any(f["path"].endswith(".csproj") for f in files)
    _ff = _feature_folders(files, module_depth=3 if _is_ng else (1 if _is_net else 2))
    if _ff:
        content += ("\n## Feature folders (what already exists — reuse before building new)\n\n"
                    + ", ".join(f"`{d}` ({n})" for d, n in _ff) + "\n\n")

    # Development Environment section (CRITICAL for execution)
    dev_env = _detect_dev_environment(files)
    dev_env_section = _format_dev_environment(dev_env)
    if dev_env_section:
        content += dev_env_section

    # Infrastructure & Deployment section (legacy — kept for backward compat)
    infra_section = _format_infrastructure(infra)
    if infra_section:
        content += infra_section

    # Deep analysis — 7 layers of intelligence
    try:
        from indexer.deep_analysis import format_deep_analysis, run_deep_analysis
        deep = run_deep_analysis(files)
        deep_section = format_deep_analysis(deep)
        if deep_section.strip():
            content += deep_section + "\n"
    except Exception as e:
        print(f"[vibe_generator] deep analysis failed (non-fatal): {e}")

    # Architecture section
    if layers:
        content += """## Architecture

"""
        content += _generate_ascii_architecture(layers)
        content += "\n\n"

        for layer in layers:
            content += f"### {layer.name} Layer\n\n"
            content += f"{layer.description}\n\n"
            content += "| Module | Files | Purpose |\n"
            content += "|--------|-------|--------|\n"
            for m in layer.modules:
                content += f"| `{m.name}/` | {m.file_count} | {m.purpose} |\n"
            content += "\n"

    # Modules section
    content += """## Modules

"""
    content += "| Module | Files | Purpose | Key Files |\n"
    content += "|--------|-------|---------|----------|\n"
    for m in modules[:10]:
        key = ", ".join(Path(k).name for k in m.key_files) or "-"
        content += f"| `{m.name}/` | {m.file_count} | {m.purpose or '-'} | {key} |\n"
    content += "\n"

    # Entry points
    if entry_points:
        content += """## Entry Points

Start here when exploring the codebase:

"""
        for ep in entry_points:
            content += f"- [{ep['file']}]({ep['file']}) — {ep['description']}\n"
        content += "\n"

    # API Routes
    if routes:
        content += """## API Routes

| Method | Path | File |
|--------|------|------|
"""
        for r in routes[:20]:
            content += f"| `{r['method']}` | `{r['path']}` | [{Path(r['file']).name}]({r['file']}) |\n"
        if len(routes) > 20:
            content += f"\n_...and {len(routes) - 20} more routes_\n"
        content += "\n"

    # Code conventions
    if conventions:
        content += """## Code Conventions

These conventions are extracted from the actual codebase. **Follow them for consistency.**

"""
        # Group by category
        by_cat = {}
        for c in conventions:
            if c.category not in by_cat:
                by_cat[c.category] = []
            by_cat[c.category].append(c)

        for cat, convs in by_cat.items():
            content += f"### {cat.title()}\n\n"
            for c in convs[:5]:
                content += f"- **{c.description}**: `{c.example}` (see [{Path(c.file_path).name}]({c.file_path}))\n"
            content += "\n"

    # Common imports
    if imports:
        content += """## Key Dependencies

Most commonly imported packages/modules:

"""
        for imp, count in list(imports.items())[:10]:
            content += f"- `{imp}` ({count} files)\n"
        content += "\n"

    # Patterns detected
    patterns = set()
    for f in files[:50]:
        cs = f.get("content", "")[:2000]
        if "inject" in cs.lower() or "@Injectable" in cs:
            patterns.add("DI")
        if "Repository" in cs:
            patterns.add("Repository")
        if "Service" in cs and "class" in cs:
            patterns.add("Service Layer")
        if "async" in cs and "await" in cs:
            patterns.add("Async/Await")

    if patterns:
        content += f"\n## Patterns\n\n{', '.join(sorted(patterns))}\n"

    return content


@redacted_output
def generate_agents_md(project_id: str, project: dict, analysis: dict = None) -> str:
    """Generate project AGENTS.md — the operating manual for THIS project."""
    files = _get_indexed_files(project_id)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    name = project.get("name", project_id)
    repos = project.get("repos", {})

    # Detect project characteristics from files AND content
    _is_angular = any("angular.json" in f["path"] for f in files) or any("@angular" in (f.get("content", "")[:200]) for f in files[:20])
    _is_dotnet = any(f["path"].endswith(".csproj") for f in files) or any(f["path"].endswith(".cs") for f in files[:50]) or any("Microsoft.AspNetCore" in (f.get("content", "")[:500]) for f in files[:20])
    _is_python = any(f["path"].endswith("requirements.txt") or f["path"].endswith("pyproject.toml") for f in files) or any(f["path"].endswith(".py") for f in files[:20])
    has_tests = any("test" in f["path"].lower() for f in files[:500])
    infra = _detect_infrastructure(files)

    # Detect dev environment from existing CLAUDE.md
    tenant_id = project.get("tenant_id", "")
    _build = ""
    _restore = ""
    _test = ""
    try:
        from workspace.store import read_file as store_read
        _cc = store_read(tenant_id, "project", project_id, "CLAUDE.md")[:2000]
        if _cc:
            _bm = re.search(r'\*\*Build\*\*\s*\|\s*`([^`]+)`', _cc)
            _rm = re.search(r'\*\*Restore dependencies\*\*\s*\|\s*`([^`]+)`', _cc)
            _tm = re.search(r'\*\*Run tests\*\*\s*\|\s*`([^`]+)`', _cc)
            if _bm: _build = _bm.group(1)
            if _rm: _restore = _rm.group(1)
            if _tm: _test = _tm.group(1)
    except Exception:
        pass

    # Build framework-specific workflow
    if _is_angular:
        _workflow = """### How to Fix a Bug
1. Reproduce: check the URL/route in `app-routing.module.ts`
2. Find the component that handles it in `src/app/views/`
3. Find the service in `src/app/shared/services/`
4. Fix the issue in the component or service
5. Build and verify

### How to Add a Feature
1. Create component in `src/app/views/`
2. Add route in `app-routing.module.ts`
3. Create/update service in `src/app/shared/services/`
4. Build and verify"""
    elif _is_dotnet:
        _workflow = """### How to Fix a Bug
1. Find the controller in `Controllers/`
2. Trace to the service in `Services/`
3. Check the model in `Models/` or `Data/`
4. Fix: if adding interface method → implement in ALL classes
5. Build and verify

### How to Add a Feature
1. Add model in `Data/Models/`
2. Add interface method in `Interfaces/`
3. Implement in `Services/`
4. Add controller endpoint in `Controllers/`
5. Build and verify"""
    elif _is_python:
        _workflow = """### How to Fix a Bug
1. Find the route/endpoint
2. Trace to the service layer
3. Fix the issue
4. Run tests

### How to Add a Feature
1. Add model
2. Add service logic
3. Add API endpoint
4. Add tests"""
    else:
        _workflow = """### How to Fix a Bug
1. Search for the error/feature keyword
2. Read the relevant files
3. Fix the issue
4. Build and verify"""

    content = f"""---
name: {name}-agents
type: agent-instructions
generated: {now}
---

# {name} — Agent Operating Manual

## Execution Workflow

```
Read vibe files → Search code → Plan changes → Edit → Build → Verify → Commit
```

1. **Read** CLAUDE.md + SKILLS.md for this project FIRST
2. **Search** codebase for the affected area — never guess
3. **Plan** exact files to change — list them before editing
4. **Edit** one file at a time — build after EACH edit
5. **Verify** full build passes with zero errors
6. **Commit** only clean, building code

## Build Commands

| Step | Command |
|------|---------|
| Restore | `{_restore or 'N/A'}` |
| Build | `{_build or 'N/A'}` |
| Test | `{_test or 'N/A'}` |

**NEVER commit code that doesn't build.**

## Task Guides

{_workflow}

## Safety Rules

- **Only edit files from the approved plan** — no scope creep
- **Build after every edit** — catch errors immediately
- **If adding an interface method** → find and update ALL implementations
- **Duplicate before modify** — add new function, keep original untouched
- **Backend before frontend** when both change
- **Never commit** obj/, bin/, node_modules/, dist/

## What Tests Exist

{"Tests found in the codebase. Run `" + _test + "` before committing." if has_tests and _test else "No test commands detected. Verify manually."}

## Infrastructure & Deployment

{_format_infrastructure(infra).strip() if any([infra['containerization'], infra['orchestration'], infra['cloud'], infra['ci_cd'], infra['deployment'], infra['iac']]) else "No infrastructure config detected. Verify deployment manually."}

## Output Rules

- Never expose internal methodology or agent details
- Only show: files changed, what changed, the diff
- Keep it concise — the customer is a developer
"""

    return content
