"""stack_detector.py — best-effort tech-stack detection for a workspace.

Used by the analysis system prompt so the model knows what file
extensions/patterns are relevant. Founder-observed waste 2026-04-30:
analyses against an Angular repo (`Studyportal`) repeatedly searched
with `file_pattern: "*.tsx"` and got zero hits — pure burned tokens.

Detection is presence-based, NOT version-aware. We look at top-level
markers and (if present) `package.json` `dependencies` keys. Falls
through to "unknown" cleanly — never raises on a malformed repo.

Result is cached per (repo_path, mtime_of_package_json) so 6 sibling
analyses don't each re-stat the workspace.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

_STACK_CACHE: dict[tuple, str] = {}


def detect_stack(repo_path: Path) -> str:
    """Return a short stack tag like 'angular', 'react', 'vue', 'svelte',
    'nextjs', 'nestjs', 'dotnet', 'python', 'go', 'rust', 'java-maven',
    'java-gradle', or 'unknown'.

    Single string — keep it short so it fits in the system prompt cleanly.
    """
    repo_path = Path(repo_path)
    if not repo_path.exists() or not repo_path.is_dir():
        return "unknown"

    pkg = repo_path / "package.json"
    cache_key: tuple = (str(repo_path),)
    try:
        if pkg.exists():
            cache_key = (str(repo_path), pkg.stat().st_mtime_ns, pkg.stat().st_size)
    except OSError:
        pass

    if cache_key in _STACK_CACHE:
        return _STACK_CACHE[cache_key]

    stack = _detect(repo_path, pkg)
    _STACK_CACHE[cache_key] = stack
    return stack


def _detect(repo_path: Path, pkg: Path) -> str:
    # Non-JS stacks first — they're unambiguous.
    if (repo_path / "go.mod").exists():
        return "go"
    if (repo_path / "Cargo.toml").exists():
        return "rust"
    if any((repo_path / f).exists() for f in ("pyproject.toml", "setup.py", "requirements.txt")):
        return "python"
    if any(repo_path.glob("*.sln")) or any(repo_path.glob("*.csproj")) or list(repo_path.rglob("*.csproj"))[:1]:
        return "dotnet"
    if (repo_path / "pom.xml").exists():
        return "java-maven"
    if (repo_path / "build.gradle").exists() or (repo_path / "build.gradle.kts").exists():
        return "java-gradle"

    # JS / TS family — read package.json deps.
    if not pkg.exists():
        return "unknown"
    try:
        data = json.loads(pkg.read_text(encoding="utf-8"))
    except Exception:
        return "unknown"

    deps = {}
    for k in ("dependencies", "devDependencies", "peerDependencies"):
        v = data.get(k)
        if isinstance(v, dict):
            deps.update(v)

    # Order matters — most specific first.
    if "next" in deps:
        return "nextjs"
    if "@nestjs/core" in deps or "@nestjs/common" in deps:
        return "nestjs"
    if "@angular/core" in deps:
        return "angular"
    if "vue" in deps or "nuxt" in deps:
        return "vue"
    if "svelte" in deps or "@sveltejs/kit" in deps:
        return "svelte"
    if "react" in deps:
        return "react"
    return "unknown"


# Stack-specific pattern hints used in the analysis system prompt.
# Telling the model the *right* extensions stops it wasting calls on
# patterns that can't match.
_STACK_HINTS: dict[str, str] = {
    "angular":    "Angular project. Component files use *.component.ts / *.component.html / *.component.scss. Templates are HTML (NOT JSX). Module files end in *.module.ts. Routing in app-routing.module.ts. NEVER search for *.tsx or *.jsx — they don't exist here.",
    "react":      "React project. Components are *.tsx or *.jsx (and sometimes *.ts/*.js). NEVER search for *.component.ts — that's Angular convention.",
    "nextjs":     "Next.js project. App-router pages live under app/ as page.tsx/layout.tsx; pages-router under pages/. Components are *.tsx/*.jsx. NEVER search for *.component.ts.",
    "vue":        "Vue project. Single-file components are *.vue. Script blocks may be TS or JS. NEVER search for *.tsx/*.component.ts.",
    "svelte":     "Svelte project. Components are *.svelte. NEVER search for *.tsx/*.component.ts.",
    "nestjs":     "NestJS backend. Controllers/services use *.controller.ts / *.service.ts / *.module.ts. NEVER search for *.tsx/*.jsx — backend has no UI.",
    "dotnet":     ".NET project. Source files are *.cs. Razor views are *.cshtml. Project files are *.csproj. NEVER search for JS/TS extensions unless looking at a separate frontend project.",
    "python":     "Python project. Source files are *.py. NEVER search for *.tsx/*.ts/*.cs.",
    "go":         "Go project. Source files are *.go. Tests are *_test.go. NEVER search for *.tsx/*.ts/*.py.",
    "rust":       "Rust project. Source files are *.rs. Tests are inline #[cfg(test)] blocks or in tests/. NEVER search for *.tsx/*.ts/*.py.",
    "java-maven": "Java/Maven project. Source under src/main/java/**/*.java. Tests under src/test/java. NEVER search for *.tsx/*.ts.",
    "java-gradle":"Java/Gradle project. Source under src/main/java or src/main/kotlin. NEVER search for *.tsx/*.ts.",
    "unknown":    "",
}


def stack_hint(stack: str) -> str:
    """Return the system-prompt addendum for a given stack tag, or ''.

    The empty default for 'unknown' is intentional — adding noise to the
    prompt when we don't actually know the stack would be worse than
    saying nothing.
    """
    return _STACK_HINTS.get(stack, "")


def detect_repos_stack(repos_root: Path, repo_aliases: dict) -> dict[str, str]:
    """Detect the stack for every repo in a project.

    repos_root: the workspace base for this project (data/workspaces/proj_xxx)
    repo_aliases: {alias: "owner/repo"} or whatever shape the project uses

    Returns: {alias: stack_tag}
    Robust to missing/unclonable repos — those land as "unknown".
    """
    out: dict[str, str] = {}
    repos_root = Path(repos_root)
    for alias in repo_aliases:
        candidate = repos_root / alias
        if not candidate.exists():
            out[alias] = "unknown"
            continue
        try:
            out[alias] = detect_stack(candidate)
        except Exception:
            out[alias] = "unknown"
    return out


def format_stack_block(repos: dict[str, str]) -> Optional[str]:
    """Render a system-prompt block describing each repo's stack.

    Returns None when every repo is 'unknown' (better to be silent than
    to shovel useless filler into the prompt).
    """
    if not repos:
        return None
    if all(v == "unknown" for v in repos.values()):
        return None

    lines = ["## Stack (per repo) — search/edit using the right file types:"]
    for alias, stack in repos.items():
        hint = stack_hint(stack)
        if hint:
            lines.append(f"- **{alias}** ({stack}): {hint}")
        else:
            lines.append(f"- **{alias}** ({stack})")
    return "\n".join(lines) + "\n"
