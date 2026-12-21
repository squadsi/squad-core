"""
routers/best_practices.py — read-only API for the curated framework
best-practices markdown files that the analyzer + planner load into
the vibe context.

Endpoints:
  GET /api/best-practices              — list all framework files + sizes
  GET /api/best-practices/{framework}  — read one framework's full content
  GET /api/best-practices/preview/{project_id}
                                       — show what would be loaded for
                                         a specific project (helps
                                         operators verify framework
                                         detection is picking the
                                         right file).

The files themselves are repo-versioned in
`services/agent/best_practices/<framework>.md` and edited via PR — NOT
through this API. This router is read-only by design (the editorial
workflow goes through git, the same way memory entries do).

For per-project overrides, operators use the existing CLAUDE.md vibe-
file editor (see `routers/vibe_files.py`) — the project's CLAUDE.md is
loaded AFTER the framework practices and overrides them.
"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request

from routers.auth import verify_admin_token

router = APIRouter()


# Resolve the best_practices directory relative to this file's location:
# services/agent/routers/best_practices.py
#   → services/agent/best_practices/
_BEST_PRACTICES_DIR = Path(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
) / "best_practices"


def _list_framework_files() -> list[dict]:
    """List every `.md` file in the best_practices directory."""
    if not _BEST_PRACTICES_DIR.is_dir():
        return []
    out: list[dict] = []
    for p in sorted(_BEST_PRACTICES_DIR.glob("*.md")):
        try:
            stat = p.stat()
            out.append({
                "framework": p.stem,
                "filename":  p.name,
                "size":      stat.st_size,
                "mtime":     int(stat.st_mtime),
            })
        except OSError:
            continue
    return out


@router.get("/api/best-practices", dependencies=[Depends(verify_admin_token)])
def api_list_best_practices() -> dict:
    """List every curated framework best-practices file.

    These files live in the repo at `services/agent/best_practices/`
    and are edited via PR. The analyzer + planner load the matching
    file based on the project's detected framework, prepended to the
    project's CLAUDE.md in the vibe context.
    """
    return {"files": _list_framework_files()}


@router.get(
    "/api/best-practices/{framework}",
    dependencies=[Depends(verify_admin_token)],
)
def api_get_best_practices(framework: str) -> dict:
    """Return the full content of one framework's best-practices file.

    `framework` is the file's basename without the `.md` extension —
    e.g. `angular`, `dotnet`, `react`, `nextjs`, `python-fastapi`.
    """
    # Defensive: reject path traversal. The basename must match a
    # bare filename (no slashes, no `..`).
    if "/" in framework or ".." in framework or framework.startswith("."):
        raise HTTPException(400, "invalid framework name")
    path = _BEST_PRACTICES_DIR / f"{framework}.md"
    if not path.is_file():
        raise HTTPException(404, f"no best-practices file for framework {framework!r}")
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as e:
        raise HTTPException(500, f"failed to read {path.name}: {e}")
    return {
        "framework": framework,
        "filename":  path.name,
        "size":      len(content.encode("utf-8")),
        "content":   content,
    }


@router.get(
    "/api/best-practices/preview/{project_id}",
    dependencies=[Depends(verify_admin_token)],
)
def api_preview_for_project(project_id: str, request: Request) -> dict:
    """Show which framework's best-practices file would be loaded for a
    specific project. Useful when an operator wants to verify the
    framework auto-detection is picking the right file before they
    chase a customer-visible mis-routing.

    Returns:
      - `detected_framework`: the framework key (or "" if no match)
      - `best_practices_loaded`: True iff a matching markdown exists
      - `vibe_context_chars`: total chars that would be prepended to
        the analyzer prompt (best practices + project's CLAUDE.md +
        AGENTS.md combined)
    """
    # Defer the imports — these touch DB / fs and we don't want to
    # pay that cost on the bare list endpoint.
    from api.admin import require_project_in_tenant  # noqa: PLC0415
    from best_practices.loaders import (  # noqa: PLC0415
        _detect_framework_for_best_practices,
        _load_framework_best_practices,
        _load_project_vibe_context,
    )
    from db import get_by_id  # noqa: PLC0415
    require_project_in_tenant(request, project_id)  # Day-0 hotfix: tenant guard
    project = get_by_id("projects", project_id)
    if not project:
        raise HTTPException(404, f"project {project_id!r} not found")
    tenant_id = project.get("tenant_id") or ""

    framework = _detect_framework_for_best_practices(project)
    bp_content = _load_framework_best_practices(framework) if framework else ""
    full_vibe = _load_project_vibe_context(project, tenant_id) if tenant_id else ""

    return {
        "project_id":            project_id,
        "project_name":          project.get("name", ""),
        "detected_framework":    framework,
        "best_practices_loaded": bool(bp_content),
        "best_practices_chars":  len(bp_content),
        "vibe_context_chars":    len(full_vibe),
        "tech_stack_signals":    {
            "tech_stack":  project.get("tech_stack"),
            "languages":   project.get("languages"),
            "framework":   project.get("framework"),
        },
    }
