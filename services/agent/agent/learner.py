"""
learner.py — Reads the repo and auto-generates CLAUDE.md

squadcode learn <project-name>
Uses GitHub API to read project structure and key files
"""

import base64
import json
import os
from pathlib import Path

from github import Github, GithubException

from identity.github_token import get_github_token
from security.secret_redactor import redacted_output

DATA = Path(__file__).parent.parent / "data"
PROJECTS_DIR = Path.home() / ".squadcode" / "projects"

GITHUB_TOKEN = get_github_token()

# ── Core files for stack detection ─────────────────────────────────
STACK_FILES = [
    "package.json", "requirements.txt", "Gemfile", "pom.xml",
    "go.mod", "Cargo.toml", "composer.json", "build.gradle",
    "pyproject.toml", "setup.py",
]

# ── Important files for architecture ─────────────────────────────────
IMPORTANT_PATTERNS = [
    "main.py", "app.py", "index.js", "server.js", "app.js",
    "Program.cs", "startup.cs", "Startup.cs", "appsettings.json",
    "docker-compose.yml", "Dockerfile",
]

def _get_file_content(repo, path: str) -> str | None:
    try:
        f = repo.get_contents(path)
        return base64.b64decode(f.content).decode("utf-8", errors="replace")[:3000]
    except Exception:
        return None

def _detect_stack(repo) -> dict:
    """Detects tech stack from dependency files"""
    stack = {}

    # package.json → Node.js
    content = _get_file_content(repo, "package.json")
    if content:
        try:
            pkg = json.loads(content)
            deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
            frameworks = []
            if "react" in deps:       frameworks.append("React")
            if "next" in deps:        frameworks.append("Next.js")
            if "vue" in deps:         frameworks.append("Vue")
            if "express" in deps:     frameworks.append("Express")
            if "fastify" in deps:     frameworks.append("Fastify")
            if "nestjs" in deps or "@nestjs/core" in deps: frameworks.append("NestJS")
            stack["language"] = "JavaScript/TypeScript"
            stack["frameworks"] = frameworks
            stack["package_manager"] = "npm/yarn/pnpm"
            stack["name"] = pkg.get("name", "")
            stack["version"] = pkg.get("version", "")
            return stack
        except Exception:
            pass

    # requirements.txt → Python
    content = _get_file_content(repo, "requirements.txt")
    if content:
        lines = [l.strip().lower() for l in content.split("\n") if l.strip()]
        frameworks = []
        if any("fastapi" in l for l in lines):   frameworks.append("FastAPI")
        if any("django" in l for l in lines):    frameworks.append("Django")
        if any("flask" in l for l in lines):     frameworks.append("Flask")
        if any("langchain" in l for l in lines): frameworks.append("LangChain")
        stack["language"] = "Python"
        stack["frameworks"] = frameworks
        stack["package_manager"] = "pip"
        return stack

    # go.mod → Go
    if _get_file_content(repo, "go.mod"):
        stack["language"] = "Go"
        stack["package_manager"] = "go mod"
        return stack

    # pom.xml → Java
    if _get_file_content(repo, "pom.xml"):
        stack["language"] = "Java"
        stack["package_manager"] = "Maven"
        return stack

    # Gemfile → Ruby
    if _get_file_content(repo, "Gemfile"):
        stack["language"] = "Ruby"
        stack["package_manager"] = "Bundler"
        return stack

    # *.csproj → C#
    try:
        contents = repo.get_contents("")
        for f in contents:
            if f.name.endswith(".csproj"):
                stack["language"] = "C# / .NET"
                stack["package_manager"] = "NuGet"
                return stack
    except Exception:
        pass

    return {"language": "Unknown", "frameworks": []}

def _get_folder_structure(repo, max_depth: int = 2) -> str:
    """Builds folder structure"""
    lines = []
    try:
        def _walk(path: str, depth: int):
            if depth > max_depth:
                return
            try:
                contents = repo.get_contents(path)
                if not isinstance(contents, list):
                    contents = [contents]
                dirs  = [f for f in contents if f.type == "dir"]
                files = [f for f in contents if f.type == "file"]
                skip = {"node_modules", ".git", "__pycache__", ".venv", "venv", "dist", "build", ".next", "bin", "obj"}
                for d in sorted(dirs, key=lambda x: x.name):
                    if d.name in skip or d.name.startswith("."):
                        continue
                    lines.append("  " * depth + f"📁 {d.name}/")
                    _walk(d.path, depth + 1)
                for f in sorted(files, key=lambda x: x.name)[:8]:
                    lines.append("  " * depth + f"📄 {f.name}")
            except Exception:
                pass
        _walk("", 0)
    except Exception as e:
        lines.append(f"(could not read structure: {e})")
    return "\n".join(lines[:60])

def _find_key_files(repo) -> list[tuple[str, str]]:
    """Finds and reads the most important files"""
    key_files = []

    # Search for important files in root first
    try:
        root_contents = repo.get_contents("")
        if not isinstance(root_contents, list):
            root_contents = [root_contents]

        for pattern in IMPORTANT_PATTERNS:
            for f in root_contents:
                if f.name.lower() == pattern.lower() and f.type == "file":
                    content = _get_file_content(repo, f.path)
                    if content:
                        key_files.append((f.path, content[:1500]))
                    if len(key_files) >= 3:
                        break

        # Search in subdirs
        for f in root_contents:
            if f.type == "dir" and f.name not in ["node_modules", ".git", "__pycache__"]:
                try:
                    sub = repo.get_contents(f.path)
                    if not isinstance(sub, list):
                        sub = [sub]
                    for sf in sub:
                        if sf.name.lower() in [p.lower() for p in IMPORTANT_PATTERNS]:
                            content = _get_file_content(repo, sf.path)
                            if content:
                                key_files.append((sf.path, content[:1000]))
                            if len(key_files) >= 5:
                                break
                except Exception:
                    pass
            if len(key_files) >= 5:
                break

    except Exception:
        pass

    return key_files[:5]

@redacted_output
def generate_claude_md(project_id: str, repo_full: str) -> str:
    """
    Reads the repo and generates CLAUDE.md
    Returns content as string
    """
    gh = Github(GITHUB_TOKEN)
    try:
        repo = gh.get_repo(repo_full)
    except GithubException as e:
        return f"# CLAUDE.md\n\n❌ Could not access repo: {e}"

    # ── Stack Detection ──────────────────────────────────────────────
    stack = _detect_stack(repo)

    # ── Folder Structure ─────────────────────────────────────────────
    structure = _get_folder_structure(repo)

    # ── Key Files ────────────────────────────────────────────────────
    key_files = _find_key_files(repo)

    # ── README for context ───────────────────────────────────────────
    readme = _get_file_content(repo, "README.md") or ""
    readme_summary = readme[:800] if readme else "(no README found)"

    # ── Build CLAUDE.md ──────────────────────────────────────────────
    lines = [
        f"# CLAUDE.md — {repo.name}",
        f"*Auto-generated by Squad · {repo_full}*",
        "",
        "## Tech Stack",
    ]

    lang = stack.get("language", "Unknown")
    frameworks = stack.get("frameworks", [])
    pkg_mgr = stack.get("package_manager", "")

    lines.append(f"- **Language:** {lang}")
    if frameworks:
        lines.append(f"- **Frameworks:** {', '.join(frameworks)}")
    if pkg_mgr:
        lines.append(f"- **Package Manager:** {pkg_mgr}")
    if stack.get("name"):
        lines.append(f"- **Project Name:** {stack['name']} v{stack.get('version','')}")

    lines += [
        "",
        "## Repository Structure",
        "```",
        structure,
        "```",
        "",
        "## Project Summary",
        readme_summary[:500],
    ]

    if key_files:
        lines += ["", "## Key Files"]
        for path, content in key_files:
            lines += [
                "",
                f"### `{path}`",
                "```",
                content[:800],
                "```",
            ]

    lines += [
        "",
        "## Coding Guidelines",
        f"- Language: {lang}",
        "- Always read the relevant file before editing",
        "- Use search (grep) to find usages before changing APIs",
        "- Write clean, minimal changes — don't rewrite entire files",
        "- Test your changes after editing when possible",
        "",
        "## Important Notes",
        "- This file is auto-generated — update by running: `squadcode learn`",
        "- Do NOT commit this file to the repository",
    ]

    return "\n".join(lines)


def learn_project(project_id: str) -> str:
    """
    Entry point: reads project info and generates CLAUDE.md
    Returns path to generated file
    """
    from identity.resolver import load_json

    # Load projects from PostgreSQL
    projects = load_json("projects")

    # Find the project
    project = None
    pid = None
    for p_id, p_data in projects.items():
        if p_id == project_id or p_data.get("name", "").lower() == project_id.lower():
            project = p_data
            pid = p_id
            break

    if not project:
        raise ValueError(f"Project '{project_id}' not found. Run: squadcode projects list")

    repos = project.get("repos", {})
    if not repos:
        raise ValueError(f"Project '{project_id}' has no repos configured.")

    repo_full = list(repos.values())[0]

    print(f"🔍 Scanning {repo_full} ...")

    content = generate_claude_md(pid, repo_full)

    # Save file
    out_dir = Path(os.getenv("DATA_PATH", Path.home() / ".squadcode" / "data")).parent / "projects" / pid
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "CLAUDE.md"

    with open(out_path, "w", encoding="utf-8") as f:
        f.write(content)

    print(f"✅ CLAUDE.md saved to {out_path}")
    print(f"📊 Size: {len(content)} chars")
    return str(out_path)


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("Usage: python learner.py <project-id-or-name>")
        sys.exit(1)
    learn_project(sys.argv[1])
