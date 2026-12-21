"""workspace/snapshot.py — pre-fetch repo summary for the analysis system prompt.

Goal: cut cross-todo token waste. When 7 sibling analyses run in parallel
against the same repo, each LLM session independently issues round-1
discovery tools (`list_directory`, `read_file('package.json')`,
`read_file('README.md')`) and ingests the SAME bytes into 7 separate
conversation contexts. That's 6 wasted ingestions per file × ~5 common
files = ~150 KB of duplicate input tokens per spec.

Solution: build the snapshot ONCE per (repo, head_sha) and inject it into
the analysis system prompt. Anthropic's prompt cache (already wired in
unified.py) treats identical system prompts as a shared cache key →
sibling todos read the snapshot at cache-read rate (10% cost) instead
of paying full ingestion 7×.

What goes in the snapshot (compact, deterministic, repeatable):
  * Top-level directory listing (one line)
  * Stack tag (e.g. "angular", "react") — comes from stack_detector
  * `package.json` deps + scripts (or pyproject / Cargo / go.mod / csproj)
  * `README.md` first 80 lines
  * Top 3 paths mentioned in the spec's user_message (when provided)

What does NOT go in:
  * Anything that changes between sibling analyses (kills cache)
  * Files >20 KB (defeats the purpose — model will re-read piecewise)
  * Generated / minified files (irrelevant)

Cached process-wide by (repo_path, head_sha). Stale invalidates on
the next git pull.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Optional

from workspace.child_env import scrubbed_run as _scrubbed_run

# Process cache: key=(repo_path, head_sha) → snapshot text
_SNAPSHOT_CACHE: dict[tuple, str] = {}

# Hard caps so a runaway snapshot can't blow the prompt budget. Targets
# ~3-5K tokens total which is well under the per-round budget.
_MAX_README_LINES   = 80
_MAX_PKG_JSON_BYTES = 8000
_MAX_TOPLEVEL_LINES = 30
_MAX_SNAPSHOT_BYTES = 12000


def _git_head_sha(repo_path: Path) -> str:
    """Best-effort HEAD SHA. Empty string on any failure (cache key
    falls back to mtime-style behavior)."""
    try:
        result = _scrubbed_run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_path), capture_output=True, text=True, timeout=2,
        )
        return result.stdout.strip()[:12]
    except Exception:
        return ""


def _read_truncated(path: Path, max_bytes: int) -> str:
    try:
        b = path.read_bytes()[:max_bytes]
        return b.decode("utf-8", errors="replace")
    except Exception:
        return ""


def _list_toplevel(repo_path: Path) -> str:
    try:
        items = []
        for entry in sorted(repo_path.iterdir()):
            name = entry.name
            if name.startswith(".") and name not in {".github", ".dockerignore"}:
                continue
            if name in {"node_modules", "dist", "build", "__pycache__", ".next", ".angular"}:
                continue
            if entry.is_dir():
                items.append(f"{name}/")
            else:
                items.append(name)
            if len(items) >= _MAX_TOPLEVEL_LINES:
                break
        return ", ".join(items)
    except Exception:
        return ""


def _summarize_package_json(repo_path: Path) -> str:
    pkg = repo_path / "package.json"
    if not pkg.exists():
        return ""
    raw = _read_truncated(pkg, _MAX_PKG_JSON_BYTES)
    if not raw:
        return ""
    try:
        data = json.loads(raw)
    except Exception:
        # Malformed/truncated — return raw with a header so the model
        # still has something useful.
        return f"package.json (raw, truncated):\n{raw[:2000]}"
    parts = []
    name = data.get("name") or "(unnamed)"
    version = data.get("version") or "?"
    parts.append(f"name: {name}@{version}")
    deps = data.get("dependencies") or {}
    devs = data.get("devDependencies") or {}
    if deps:
        parts.append(f"dependencies ({len(deps)}): {', '.join(sorted(deps.keys())[:25])}")
    if devs:
        parts.append(f"devDependencies ({len(devs)}): {', '.join(sorted(devs.keys())[:15])}")
    scripts = data.get("scripts") or {}
    if scripts:
        keys = list(scripts.keys())[:10]
        parts.append("scripts: " + ", ".join(keys))
    return "\n".join(parts)


def _read_manifest_other(repo_path: Path) -> str:
    """Cover non-JS stacks. Same role as _summarize_package_json."""
    candidates = [
        ("pyproject.toml", 4000),
        ("requirements.txt", 4000),
        ("go.mod", 2000),
        ("Cargo.toml", 4000),
        ("pom.xml", 4000),
        ("build.gradle", 4000),
    ]
    out: list[str] = []
    for name, cap in candidates:
        p = repo_path / name
        if p.exists():
            content = _read_truncated(p, cap)
            if content:
                out.append(f"--- {name} ---\n{content}")
    return "\n\n".join(out)


def _read_readme(repo_path: Path) -> str:
    for name in ("README.md", "README.MD", "README.rst", "readme.md"):
        p = repo_path / name
        if p.exists():
            try:
                lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
                kept = lines[:_MAX_README_LINES]
                return "\n".join(kept)
            except Exception:
                continue
    return ""


def build(repo_path: Path | str, *, stack: str = "unknown") -> str:
    """Return a stable text block summarizing the repo. Cached per
    (path, HEAD sha)."""
    repo_path = Path(repo_path)
    if not repo_path.exists() or not repo_path.is_dir():
        return ""

    sha = _git_head_sha(repo_path)
    cache_key = (str(repo_path), sha)
    if cache_key in _SNAPSHOT_CACHE:
        return _SNAPSHOT_CACHE[cache_key]

    parts: list[str] = []
    parts.append(f"### Repo snapshot ({repo_path.name}, stack={stack}, sha={sha or '?'})")

    toplevel = _list_toplevel(repo_path)
    if toplevel:
        parts.append(f"\nTop-level: {toplevel}")

    pkg = _summarize_package_json(repo_path)
    if pkg:
        parts.append(f"\nPackage manifest:\n{pkg}")
    else:
        other = _read_manifest_other(repo_path)
        if other:
            parts.append(f"\nManifest:\n{other[:4000]}")

    readme = _read_readme(repo_path)
    if readme:
        parts.append(f"\nREADME (first {_MAX_README_LINES} lines):\n{readme}")

    snap = "\n".join(parts)
    if len(snap) > _MAX_SNAPSHOT_BYTES:
        snap = snap[:_MAX_SNAPSHOT_BYTES] + "\n... (snapshot truncated)"

    _SNAPSHOT_CACHE[cache_key] = snap
    return snap


def build_for_project(
    project_id: str,
    repos: dict,
    *,
    stacks: Optional[dict] = None,
) -> str:
    """Build snapshots for every repo in a project, concatenated.

    `repos` is the project's repo dict (alias → owner/repo). `stacks` is
    the per-repo stack mapping from workspace.stack_detector — passed
    through so the snapshot header knows the stack tag.

    Cached per (repo_path, head_sha) inside `build()`, so calling this
    7× from sibling todos reuses the same string in each.
    """
    from workspace.local_repo import WORKSPACES_ROOT

    stacks = stacks or {}
    parts: list[str] = []
    for alias in repos.keys():
        repo_path = WORKSPACES_ROOT / project_id / alias
        if not repo_path.exists():
            continue
        snap = build(repo_path, stack=stacks.get(alias, "unknown"))
        if snap:
            parts.append(snap)

    if not parts:
        return ""
    return "\n\n".join(parts)


def reset_cache() -> None:
    """Drop process-wide snapshot cache. Useful in tests."""
    _SNAPSHOT_CACHE.clear()
