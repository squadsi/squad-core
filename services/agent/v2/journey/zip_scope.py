"""v2/journey/zip_scope.py — the CodeBuild zip carries only the repos the local stack really uses when the whole
workspace is over the size cap (sq-pr-quality, owner 2026-11-22).

journey-pr-repos-first clones the PR's own repo (Example Studyportal) into the run; the run dir of all six
Example repos then passed the 500 MiB CodeBuild cap and the re-check said «not run». The stack only needs the repos
its plan names (back / front / services) plus the siblings their build files point at (../Shared/X.csproj,
file:../lib, replace => ../x). PURE except reading the build files. Used only after the full zip was refused.
"""
from __future__ import annotations

import json
import os

from observability.logging import get_logger

log = get_logger("squadcode.journey.zip_scope")

_BUILD_FILES = (".csproj", ".sln", ".fsproj", "package.json", "tsconfig.json", "angular.json", "go.mod",
                "pyproject.toml", "requirements.txt", "Directory.Build.props", "nuget.config")
_SKIP = ("node_modules", ".git", "bin", "obj", "dist", ".angular")


def _build_text(root: str, limit: int = 400) -> str:
    out, n = [], 0
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in _SKIP]
        for f in files:
            if f.endswith(_BUILD_FILES) or f in _BUILD_FILES:
                n += 1
                if n > limit:
                    return "\n".join(out)
                try:
                    with open(os.path.join(d, f), encoding="utf-8", errors="replace") as fh:
                        out.append(fh.read(200_000))
                except OSError as e:
                    log.debug("zip_scope.unreadable", error=type(e).__name__)
                    continue
    return "\n".join(out)


def unused_top_dirs(run_dir: str, plan: dict) -> frozenset:
    """Top-level repo dirs of run_dir neither the plan nor the build files of a used repo mention."""
    try:
        tops = [d for d in os.listdir(run_dir) if os.path.isdir(os.path.join(run_dir, d)) and not d.startswith(".")]
    except OSError as e:
        log.debug("zip_scope.no_run_dir", error=type(e).__name__)
        return frozenset()
    text = json.dumps(plan or {})
    used = {d for d in tops if d in text}
    if not used:
        return frozenset()
    for d in list(used):
        bt = _build_text(os.path.join(run_dir, d))
        used |= {x for x in tops if x not in used and (f"../{x}" in bt or f"..\\{x}" in bt or f"/{x}/" in bt)}
    return frozenset(d for d in tops if d not in used)


__all__ = ["unused_top_dirs"]
