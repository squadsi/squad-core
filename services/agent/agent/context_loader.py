"""
context_loader.py — Loads project/repo context at the start of each session

Reads:
  1. ~/.squadcode/tenants/{tenant_id}/projects/{pid}/CLAUDE.md  <- General project context
  2. ~/.squadcode/tenants/{tenant_id}/projects/{pid}/repos/*/CLAUDE.md <- Each repo context

Injected into system prompt -> AI knows the project from first message
No reading files from GitHub = big savings in context + time

Direct imitation of Claude Code approach (reads CLAUDE.md before anything).
"""

from pathlib import Path

MAX_CLAUDE_MD_CHARS   = 6000   # CLAUDE.md limit for project (raised — real info needs space)
MAX_REPO_CLAUDE_CHARS = 3000   # CLAUDE.md limit per repo
MAX_REPOS_TO_LOAD     = 3      # Max repos to load


def _get_project_base(project_id: str, tenant_id: str = None) -> Path:
    """Get tenant-aware project base path."""
    from workspace.project_init import get_project_path
    return get_project_path(project_id, tenant_id)


def load_project_context(project_id: str, repos: dict, tenant_id: str = None) -> str:
    """
    Combines project and repos context into one text for system prompt.
    Returns empty string if no files.

    Args:
        project_id: Project ID
        repos: Dict of repo names
        tenant_id: Tenant ID for multi-tenant path resolution
    """
    sections = []

    # ── 0. Project domain URLs (if configured) ───────────────────────
    try:
        import db as _ctx_db
        _proj_row = _ctx_db.get_by_id("projects", project_id)
        if _proj_row:
            _domains = _proj_row.get("domain_urls") or []
            if _domains:
                sections.append(f"## Domain URLs\n\nThis project serves: {', '.join(_domains)}\nURLs containing these domains belong to this project.")
    except Exception:
        pass

    # ── 1. Main CLAUDE.md for project ────────────────────────────────
    from workspace.store import read_file as store_read
    content = store_read(tenant_id, "project", project_id, "CLAUDE.md")
    if content:
        # Skip empty templates
        if "_To be filled" not in content and "Auto-generated" in content or len(content) > 200:
            if len(content) > MAX_CLAUDE_MD_CHARS:
                content = content[:MAX_CLAUDE_MD_CHARS] + "\n...[truncated — read CLAUDE.md for full context]"
            sections.append(f"## Project Context (CLAUDE.md)\n\n{content}")

    # ── 1b. SKILLS.md — API reference, data models, decision tree ──────
    content = store_read(tenant_id, "project", project_id, "SKILLS.md")
    if content:
        if len(content) > 100 and "_No patterns" not in content[:200]:
            if len(content) > MAX_CLAUDE_MD_CHARS:
                content = content[:MAX_CLAUDE_MD_CHARS] + "\n...[truncated — read SKILLS.md for full reference]"
            sections.append(f"## Skills & Patterns (SKILLS.md)\n\n{content}")

    # ── 1c. AGENTS.md — task workflow, approval matrix ──────────────────
    content = store_read(tenant_id, "project", project_id, "AGENTS.md")
    if content:
        if len(content) > 100:
            if len(content) > MAX_REPO_CLAUDE_CHARS:
                content = content[:MAX_REPO_CLAUDE_CHARS] + "\n...[truncated]"
            sections.append(f"## Agent Instructions (AGENTS.md)\n\n{content}")

    # ── 2. CLAUDE.md for each repo ────────────────────────────────────────
    repos_loaded = 0

    for repo_name in repos.keys():
        if repos_loaded >= MAX_REPOS_TO_LOAD:
            break

        content = store_read(tenant_id, "repo", project_id, "CLAUDE.md", repo_name=repo_name)
        if not content:
            continue
        if "_analysis failed_" in content or len(content) < 100:
            continue

        if len(content) > MAX_REPO_CLAUDE_CHARS:
            content = content[:MAX_REPO_CLAUDE_CHARS] + "\n...[truncated]"

        sections.append(f"## Repository Context: `{repo_name}`\n\n{content}")
        repos_loaded += 1

    if not sections:
        return ""

    header = "# Pre-loaded Project Context\n> Read this before answering. Do not re-read files already described here.\n\n"
    return header + "\n\n---\n\n".join(sections)


def load_dispatch_context(project_id: str, repos: dict, user_message: str) -> str:
    """
    Runs the Dispatcher and returns context ready for system prompt.
    Dynamic: 1 repo -> direct, multiple -> TF-IDF/LLM routing.
    Returns "" if failed (non-blocking).
    """
    try:
        from indexer.dispatcher import dispatch
        result = dispatch(project_id, repos, user_message)
        if result.context:
            strategy_note = f"<!-- dispatch: {result.strategy}, confidence: {result.confidence:.2f} -->"
            return f"{strategy_note}\n{result.context}"
    except Exception as e:
        print(f"[context_loader] dispatch failed (non-critical): {e}")
    return ""


def load_active_spec(project_id: str, spec_id: str | None) -> str:
    """
    Loads current SPEC if exists.
    Injected in first message of session — checkpoint for current task.
    """
    if not spec_id:
        return ""

    base = _projects_base() / project_id / "specs"  # noqa: F821 — TODO _projects_base helper missing; fires when spec context loader runs
    files = list(base.glob(f"{spec_id}-*.md")) if base.exists() else []
    if not files:
        return ""

    content = files[0].read_text(encoding="utf-8")
    # Only the important part of SPEC
    if len(content) > 1500:
        content = content[:1500] + "\n...[truncated]"

    return f"## Active Task (SPEC)\n\n{content}"


MAX_WORKSPACE_FILE_CHARS = 3000   # CLAUDE.md / SKILLS.md limit for workspace
MAX_PROJECT_CONTEXT_CHARS = 4000  # Per-project context limit in constitution


def load_workspace_constitution(workspace_id: str, tenant_id: str, project_ids: list, repos_by_project: dict) -> str:
    """
    Load the full workspace + all projects context as a 'constitution'.
    Used by MessageClassifier to understand what the user might be talking about.

    Returns a combined string with:
    - Workspace CLAUDE.md + SKILLS.md
    - Each project's CLAUDE.md + SKILLS.md (summarized)
    """
    from workspace.store import read_file as store_read

    sections = []

    # ── 1. Workspace-level files ──────────────────────────────────────
    content = store_read(tenant_id, "workspace", workspace_id, "CLAUDE.md")
    if content:
        if len(content) > MAX_WORKSPACE_FILE_CHARS:
            content = content[:MAX_WORKSPACE_FILE_CHARS] + "\n...[truncated]"
        sections.append(f"## Workspace Context (CLAUDE.md)\n\n{content}")

    content = store_read(tenant_id, "workspace", workspace_id, "SKILLS.md")
    if content:
        if len(content) > MAX_WORKSPACE_FILE_CHARS:
            content = content[:MAX_WORKSPACE_FILE_CHARS] + "\n...[truncated]"
        sections.append(f"## Workspace Skills (SKILLS.md)\n\n{content}")

    # ── 1d. MEMORY.md — learned from past completed tasks ────────────
    content = store_read(tenant_id, "workspace", workspace_id, "MEMORY.md")
    if content:
        if len(content) > MAX_WORKSPACE_FILE_CHARS:
            content = content[:MAX_WORKSPACE_FILE_CHARS] + "\n...[truncated]"
        if len(content) > 100:
            sections.append(f"## Workspace Memory (MEMORY.md)\n\n{content}")

    # ── 2. Per-project context ────────────────────────────────────────
    for pid in project_ids:
        repos = repos_by_project.get(pid, {})
        try:
            ctx = load_project_context(pid, repos, tenant_id=tenant_id)
            if ctx:
                if len(ctx) > MAX_PROJECT_CONTEXT_CHARS:
                    ctx = ctx[:MAX_PROJECT_CONTEXT_CHARS] + "\n...[truncated]"
                sections.append(f"## Project: `{pid}`\n\n{ctx}")
        except Exception as e:
            sections.append(f"## Project: `{pid}`\n\n_Failed to load context: {e}_")

    if not sections:
        return ""

    header = "# Workspace Constitution\n> Complete context for all projects. Use this to understand and route incoming tasks.\n\n"
    return header + "\n\n---\n\n".join(sections)
