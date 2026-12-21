"""
repo_manager.py — Repository management
When adding a new repo:
1. Validate access (GitHub API)
2. Analyze codebase (fetch key files)
3. Generate vibe-coding files (CLAUDE.md / AGENTS.md / summary.md) with AI
4. Index code (BM25 index)
5. Update project files
"""

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from github import Github, GithubException

from identity.github_token import get_github_token
from identity.resolver import load_json
from indexer.scanner import index_repo as run_index
from workspace.project_init import (
    get_repo_path,
    update_project_claude_md,
)

# ── Validation ─────────────────────────────────────────────────────────

def normalize_repo(full_repo: str) -> str:
    """
    Normalize any GitHub repo URL format to 'org/repo'.

    Accepts:
      git@github.com:org/repo.git
      https://github.com/org/repo
      https://github.com/org/repo.git
      org/repo
    """
    s = full_repo.strip()
    # SSH format: git@github.com:org/repo.git
    if s.startswith("git@github.com:"):
        s = s[len("git@github.com:"):]
    # HTTPS format: https://github.com/org/repo
    elif "github.com/" in s:
        s = s.split("github.com/", 1)[1]
    # strip .git suffix
    if s.endswith(".git"):
        s = s[:-4]
    return s.strip("/")


def validate_repo(full_repo: str, token: str = None) -> dict:
    """
    Validate access to a GitHub repo.
    Returns: {ok: bool, message: str, repo_info: dict|None, normalized: str}
    """
    full_repo = normalize_repo(full_repo)
    try:
        gh = Github(token or get_github_token())  # noqa: empty-tenant-token
        repo = gh.get_repo(full_repo)

        # check write permissions
        permissions = repo.permissions
        can_write = permissions.push if permissions else False

        return {
            "ok": True,
            "message": f"✅ Access confirmed — {repo.full_name}",
            "repo_info": {
                "name": repo.name,
                "full_name": repo.full_name,
                "description": repo.description or "",
                "default_branch": repo.default_branch,
                "language": repo.language or "Unknown",
                "stars": repo.stargazers_count,
                "private": repo.private,
                "can_write": can_write,
            }
        }
    except GithubException as e:
        if e.status == 404:
            return {"ok": False, "message": "❌ Repository not found or no access (check the path and your GitHub token)", "repo_info": None}
        elif e.status == 401:
            return {"ok": False, "message": "❌ GitHub token is invalid or expired", "repo_info": None}
        elif e.status == 403:
            return {"ok": False, "message": "❌ Access denied to this repository", "repo_info": None}
        return {"ok": False, "message": f"❌ GitHub error: {e.data.get('message', str(e))}", "repo_info": None}
    except Exception as e:
        return {"ok": False, "message": f"❌ Unexpected error: {str(e)}", "repo_info": None}


# ── Codebase Analysis ──────────────────────────────────────────────────

# files to fetch for analysis (most to least important)
ANALYSIS_FILES = [
    "README.md", "readme.md",
    "package.json", "requirements.txt", "pyproject.toml", "Cargo.toml",
    "setup.py", "go.mod", "pom.xml", "build.gradle",
    ".env.example", "docker-compose.yml", "Dockerfile",
    "ARCHITECTURE.md", "CONTRIBUTING.md", "docs/ARCHITECTURE.md",
]

# directories to scan for structure understanding
STRUCTURE_DIRS = ["src", "app", "lib", "api", "services", "components", "models", "routes"]

MAX_FILES_FOR_ANALYSIS = 15
MAX_CONTENT_CHARS = 8000  # for initial analysis


def _fetch_key_files(repo, default_branch: str) -> dict:
    """Fetch key files from GitHub for analysis."""
    fetched = {}

    # First: fetch known config/readme files
    for fname in ANALYSIS_FILES:
        if len(fetched) >= MAX_FILES_FOR_ANALYSIS:
            break
        try:
            content = repo.get_contents(fname, ref=default_branch)
            decoded = content.decoded_content.decode("utf-8", errors="ignore")
            fetched[fname] = decoded[:3000]  # first 3000 chars only
        except Exception:
            continue

    # Second: fetch main directory structure
    structure_info = []
    try:
        root_contents = repo.get_contents("", ref=default_branch)
        root_items = [f.path for f in root_contents if f.type in ("dir", "file")]
        structure_info.append(f"Root: {', '.join(root_items[:30])}")

        # for each key directory, list files
        for d in STRUCTURE_DIRS:
            try:
                dir_contents = repo.get_contents(d, ref=default_branch)
                items = [f.path for f in dir_contents]
                structure_info.append(f"{d}/: {', '.join(items[:20])}")
            except Exception:
                continue
    except Exception:
        pass

    if structure_info:
        fetched["__structure__"] = "\n".join(structure_info)

    return fetched


def _ai_analyze_repo(repo_info: dict, key_files: dict) -> dict:
    """
    Use the active MODEL_PLAN (via claude_runner.quick_llm) to analyze
    the repo and generate:
    - summary: short summary
    - claude_md: CLAUDE.md content
    - agents_md: AGENTS.md content

    The actual LLM call is via quick_llm() below — it consults
    _get_litellm_model() so MODEL_PLAN=kimi routes to Moonshot. The
    pre-existing `anthropic.Anthropic(...)` client construction at
    this point was dead code (constructed then never used); removed
    2026-04-22 as part of closing the Kimi A/B leak audit.
    """
    files_content = ""
    for fname, content in key_files.items():
        if fname == "__structure__":
            files_content += f"\n## Directory Structure\n{content}\n"
        else:
            files_content += f"\n## {fname}\n```\n{content[:2000]}\n```\n"

    prompt = f"""You are analyzing a code repository to generate AI context files.

Repository: {repo_info['full_name']}
Language: {repo_info['language']}
Description: {repo_info['description']}
Default branch: {repo_info['default_branch']}

Key files from the repository:
{files_content[:MAX_CONTENT_CHARS]}

Generate a JSON response with exactly these keys:

{{
  "summary": "2-3 sentence summary of what this repo does and its main purpose",
  "tech_stack": ["list", "of", "main", "technologies"],
  "architecture": "Brief description of the architecture (1-2 paragraphs)",
  "key_files": ["path/to/important.file - what it does", "..."],
  "conventions": ["coding convention 1", "convention 2", "..."],
  "entry_points": ["main entry files"],
  "claude_md": "Full CLAUDE.md content for this repo (markdown, 300-500 words)",
  "agents_md": "Full AGENTS.md content for this repo (markdown, 200-300 words)"
}}

For claude_md: Include repo purpose, architecture, key files, tech stack, important patterns, and what to check before making changes.
For agents_md: Include workflow instructions, what files to check first, how to navigate the codebase, and any gotchas.

Return ONLY valid JSON, no other text."""

    try:
        from claude_runner import _get_litellm_model, model_out_limit, quick_llm
        _rm_model, _ = _get_litellm_model("metadata")
        raw = quick_llm([{"role": "user", "content": prompt}], task_type="metadata", max_tokens=model_out_limit(_rm_model)).strip()
        # strip any ```json wrapper
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        raw = raw.strip()

        return json.loads(raw)
    except Exception as e:
        # Fallback if AI analysis fails
        return {
            "summary": f"{repo_info['full_name']} — {repo_info['description'] or 'No description'}",
            "tech_stack": [repo_info['language']],
            "architecture": "Analysis failed — please update manually.",
            "key_files": [],
            "conventions": [],
            "entry_points": [],
            "claude_md": f"# {repo_info['name']}\n\n{repo_info['description'] or ''}\n\n_AI analysis failed: {e}_",
            "agents_md": f"# {repo_info['name']} — Agent Instructions\n\n_Please update this file manually._",
        }


def _write_repo_files(pid: str, repo_name: str, repo_info: dict, analysis: dict, tenant_id: str = None):
    """
    Write vibe-coding files in the repo folder inside the project.
    """
    repo_path = get_repo_path(pid, repo_name, tenant_id)
    repo_path.mkdir(parents=True, exist_ok=True)
    print(f"[write_repo_files] Writing to: {repo_path}")

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # CLAUDE.md
    (repo_path / "CLAUDE.md").write_text(
        f"# {repo_info['name']} — Claude Context\n\n"
        f"> Auto-generated by Squad on {now}.\n\n"
        + analysis.get("claude_md", ""),
        encoding="utf-8"
    )

    # AGENTS.md
    (repo_path / "AGENTS.md").write_text(
        f"# {repo_info['name']} — Agent Instructions\n\n"
        f"> Auto-generated by Squad on {now}.\n\n"
        + analysis.get("agents_md", ""),
        encoding="utf-8"
    )

    # summary.md
    summary_content = f"""# {repo_info['name']} — Summary

**Full name:** `{repo_info['full_name']}`
**Language:** {repo_info['language']}
**Branch:** {repo_info['default_branch']}
**Private:** {repo_info['private']}
**Analyzed:** {now}

## What It Does

{analysis.get('summary', '')}

## Tech Stack

{chr(10).join(f'- {t}' for t in analysis.get('tech_stack', []))}

## Architecture

{analysis.get('architecture', '')}

## Key Files

{chr(10).join(f'- `{f}`' for f in analysis.get('key_files', []))}

## Conventions

{chr(10).join(f'- {c}' for c in analysis.get('conventions', []))}

## Entry Points

{chr(10).join(f'- `{e}`' for e in analysis.get('entry_points', []))}
"""
    (repo_path / "summary.md").write_text(summary_content, encoding="utf-8")

    return analysis.get("summary", "")


# ── Main: Add Repo ─────────────────────────────────────────────────────

def add_repo_to_project(pid: str, project_name: str, repo_name: str, full_repo: str,
                         token: str = None) -> dict:
    """
    Full pipeline for adding a repo:
    1. Validate → 2. AI analysis → 3. Write files → 4. Index → 5. Update CLAUDE.md

    Returns: {ok, message, steps: [...]}
    """
    steps = []

    # ── 1. Validate access ───────────────────────────────────────
    steps.append("🔍 Validating repo access...")
    validation = validate_repo(full_repo, token)
    if not validation["ok"]:
        return {
            "ok": False,
            "message": validation["message"],
            "steps": steps + [validation["message"]],
        }

    repo_info = validation["repo_info"]
    steps.append(f"✅ Access confirmed — {repo_info['language']} | {repo_info['description'][:60] if repo_info['description'] else 'No description'}")

    # ── 2. Fetch and analyze codebase ────────────────────────────
    steps.append("🧠 Analyzing codebase...")
    try:
        gh = Github(token or get_github_token())  # noqa: empty-tenant-token
        repo = gh.get_repo(full_repo)
        key_files = _fetch_key_files(repo, repo_info["default_branch"])
        steps.append(f"📄 Fetched {len(key_files)} files for analysis")

        analysis = _ai_analyze_repo(repo_info, key_files)
        steps.append("✅ Analysis complete")
    except Exception as e:
        steps.append(f"⚠️ Analysis failed: {e} — continuing without AI analysis")
        analysis = {
            "summary": f"{full_repo} — analysis failed",
            "tech_stack": [], "architecture": "", "key_files": [],
            "conventions": [], "entry_points": [],
            "claude_md": f"# {repo_name}\n\n_Analysis failed. Please update manually._",
            "agents_md": f"# {repo_name}\n\n_Please update this file manually._",
        }

    # ── 3. Write vibe-coding files ───────────────────────────────
    steps.append("📝 Generating vibe-coding files...")
    try:
        summary = _write_repo_files(pid, repo_name, repo_info, analysis)
        steps.append(f"✅ Created CLAUDE.md / AGENTS.md / summary.md in repos/{repo_name}/")
    except Exception as e:
        steps.append(f"⚠️ Failed to write files: {e}")
        summary = analysis.get("summary", "")

    # ── 4. Index codebase ────────────────────────────────────────
    steps.append("🗂️ Indexing codebase...")
    try:
        index_result = run_index(
            project_id=pid,
            repo_name=repo_name,
            full_repo=full_repo,
            token=token or get_github_token(),  # noqa: empty-tenant-token
        )
        if index_result.get("ok"):
            files_count = index_result.get("files_indexed", 0)
            steps.append(f"✅ Indexed {files_count} files")
        else:
            steps.append(f"⚠️ Indexing: {index_result.get('message', 'failed')}")
    except Exception as e:
        steps.append(f"⚠️ Indexing failed: {e}")

    # ── 5. Update project CLAUDE.md ──────────────────────────────
    try:
        update_project_claude_md(pid, repo_name, summary)
        steps.append("✅ Updated project CLAUDE.md")
    except Exception as e:
        steps.append(f"⚠️ Failed to update project CLAUDE.md: {e}")

    # ── 6. CI Setup Check ─────────────────────────────────────────
    ci_status = _check_ci_status(full_repo, token)
    steps.append(ci_status["step"])

    result = {
        "ok": True,
        "message": f"✅ Repo `{repo_name}` ({full_repo}) added successfully",
        "steps": steps,
        "repo_info": repo_info,
        "analysis": {
            "summary": analysis.get("summary"),
            "tech_stack": analysis.get("tech_stack", []),
        }
    }
    if ci_status.get("needs_setup"):
        result["ci_needs_setup"] = True
        result["ci_hint"] = ci_status.get("hint", "")
    return result


def _check_ci_status(full_repo: str, token: str = None) -> dict:
    """Checks CI and returns step for the steps list."""
    try:
        gh   = Github(token or get_github_token())  # noqa: empty-tenant-token
        repo = gh.get_repo(full_repo)
        try:
            contents = repo.get_contents(".github/workflows")
            files = contents if isinstance(contents, list) else [contents]
            yml_files = [f.name for f in files if f.name.endswith((".yml", ".yaml"))]
            if yml_files:
                return {
                    "step": f"✅ CI already configured: {', '.join(yml_files)}",
                    "needs_setup": False,
                }
        except Exception:
            pass

        # No CI found — detect type and report
        try:
            all_files = []
            def _walk(path=""):
                try:
                    items = repo.get_contents(path)
                    if not isinstance(items, list):
                        items = [items]
                    for item in items:
                        if item.type == "dir" and not item.path.startswith("."):
                            _walk(item.path)
                        else:
                            all_files.append(item.path)
                except Exception:
                    pass
            _walk()
            from agent.ci.workflow_generator import detect_project_type
            ptype = detect_project_type(all_files)
            return {
                "step": f"⚠️ No CI workflow found — detected project type: `{ptype.name}`. Use `setup_ci_workflow` to add automated testing.",
                "needs_setup": True,
                "hint": f"Ask Squad to run `setup_ci_workflow({full_repo.split('/')[-1]})` to enable automated test runs.",
                "detected_type": ptype.name,
            }
        except Exception:
            return {
                "step": "⚠️ No CI workflow found. Use `setup_ci_workflow` to add automated testing.",
                "needs_setup": True,
                "hint": "Run setup_ci_workflow to enable CI.",
            }
    except Exception as e:
        return {"step": f"⚠️ CI check skipped: {e}", "needs_setup": False}


# ── Workspace-Level Updates ─────────────────────────────────────────────

def _update_workspace_from_repo(pid: str, repo_name: str, repo_info: dict, analysis: dict):
    """
    Update workspace-level files when a new repo is added.
    - Updates workspace CLAUDE.md with aggregated knowledge
    - Updates workspace SKILLS.md with tech stack
    - Triggers tenant learning system
    """

    # Get project and workspace info
    projects = load_json("projects")
    project = projects.get(pid, {})
    workspace_id = project.get("workspace_id", "default")
    tenant_id = project.get("tenant_id")

    # Get all projects in this workspace
    ws_projects = {p_id: p for p_id, p in projects.items()
                   if p.get("workspace_id") == workspace_id}

    # Build aggregated workspace knowledge
    all_repos = []
    all_tech_stack = set()
    all_conventions = []

    for p_id, proj in ws_projects.items():
        repos = proj.get("repos", {})
        for r_name, r_val in repos.items():
            # repos can be {"name": "org/repo"} or {"name": {"url": "..."}}
            if isinstance(r_val, dict):
                repo_url = r_val.get("url", "")
            else:
                repo_url = str(r_val)
            all_repos.append(f"- **{proj.get('name', p_id)}/{r_name}**: {repo_url}")

    # Add current repo's analysis
    if analysis:
        all_tech_stack.update(analysis.get("tech_stack", []))
        all_conventions.extend(analysis.get("conventions", []))

    # Get workspace base path
    if tenant_id:
        from workspace.project_init import get_tenant_base
        ws_path = get_tenant_base(tenant_id) / "workspaces" / workspace_id
    else:
        ws_path = Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data")) / "workspaces" / workspace_id

    ws_path.mkdir(parents=True, exist_ok=True)

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")

    # Update workspace CLAUDE.md
    ws_claude = ws_path / "CLAUDE.md"
    claude_content = f"""# Workspace: {workspace_id}

> Auto-updated by Squad on {now}

## Overview

This workspace contains {len(ws_projects)} project(s) with the following repositories:

{chr(10).join(all_repos) if all_repos else "_No repositories yet_"}

## Tech Stack

{', '.join(sorted(all_tech_stack)) if all_tech_stack else "_Not analyzed yet_"}

## Conventions

{chr(10).join(f'- {c}' for c in all_conventions[:10]) if all_conventions else "_Conventions will be learned from code analysis_"}

## Latest Repo Added

- **{repo_name}** ({repo_info.get('full_name', '') if isinstance(repo_info, dict) else str(repo_info)})
- Language: {repo_info.get('language', 'Unknown') if isinstance(repo_info, dict) else 'Unknown'}
- {analysis.get('summary', '') if analysis else ''}

## Cross-Project Patterns

_Patterns that work across projects in this workspace will appear here as they are learned._
"""
    ws_claude.write_text(claude_content, encoding="utf-8")

    # Update workspace SKILLS.md
    ws_skills = ws_path / "SKILLS.md"
    skills_content = f"""# Workspace Skills — {workspace_id}

> Technologies and patterns known in this workspace

## Tech Stack

{chr(10).join(f'- {tech}' for tech in sorted(all_tech_stack)) if all_tech_stack else "_Analyzing..._"}

## Learned Patterns

_Patterns will be added here as fixes succeed._

## Anti-Patterns

_Anti-patterns will be added here as fixes fail or are rejected._
"""
    ws_skills.write_text(skills_content, encoding="utf-8")

    # Trigger tenant learning
    if tenant_id:
        try:
            from memory.tenant_learner import get_learner
            learner = get_learner(tenant_id)
            learner.update_workspace_claude_md(workspace_id)
        except Exception as e:
            print(f"[workspace_update] Tenant learning failed: {e}")

    print(f"[workspace_update] ✅ Updated workspace {workspace_id} with repo {repo_name}")


# ── Background Enrichment (AI analysis + indexing, non-blocking) ────────

def enrich_repo(pid: str, repo_name: str, full_repo: str, token: str = None, repo_info: dict = None, tenant_id: str = None, skip_index: bool = False):
    """
    Run AI analysis + indexing in the background for an already-saved repo.
    Does not modify projects.json — the repo is already saved.

    Args:
        skip_index: If True, skip indexing (use when index already exists)
    """
    print(f"[enrich_repo] Starting: {pid}/{repo_name} ({full_repo})")
    print(f"[enrich_repo] Token provided: {bool(token)}, tenant_id: {tenant_id}, skip_index: {skip_index}")

    try:
        # Prefer the tenant's GitHub App installation token (resolved
        # via identity.github_token) over the global PAT — App tokens
        # have correct per-tenant repo access. The global PAT fallback
        # is for operator/admin flows that have no tenant in scope.
        effective_token = (
            token
            or (get_github_token(tenant_id) if tenant_id else "")
            or get_github_token()  # noqa: empty-tenant-token
        )
        if not effective_token:
            raise ValueError("No GitHub token available - check GitHub App connection or GITHUB_TOKEN env var")

        gh = Github(effective_token)
        repo = gh.get_repo(full_repo)
        print(f"[enrich_repo] Successfully accessed repo: {repo.full_name}")

        if repo_info is None:
            repo_info = {
                "name": repo.name,
                "full_name": repo.full_name,
                "description": repo.description or "",
                "default_branch": repo.default_branch,
                "language": repo.language or "Unknown",
                "stars": repo.stargazers_count,
                "private": repo.private,
                "can_write": True,
            }

        # AI Analysis
        try:
            key_files = _fetch_key_files(repo, repo_info["default_branch"])
            analysis  = _ai_analyze_repo(repo_info, key_files)
        except Exception as e:
            import traceback
            print(f"[enrich_repo] AI analysis failed: {e}\n{traceback.format_exc()}")
            analysis = {
                "summary": f"{full_repo} — analysis failed",
                "tech_stack": [], "architecture": "", "key_files": [],
                "conventions": [], "entry_points": [],
                "claude_md": f"# {repo_name}\n\n_Analysis failed. Please update manually._",
                "agents_md": f"# {repo_name}\n\n_Please update this file manually._",
            }

        # Write vibe-coding files
        try:
            summary = _write_repo_files(pid, repo_name, repo_info, analysis, tenant_id)
        except Exception as e:
            print(f"[enrich_repo] Write files failed: {e}")
            import traceback
            print(f"[enrich_repo] Write trace: {traceback.format_exc()}")
            summary = analysis.get("summary", "")

        # Index (skip if already indexed)
        files_indexed = 0
        index_ok = False
        if skip_index:
            print("[enrich_repo] Skipping index (already done)")
            index_ok = True
        else:
            try:
                index_result = run_index(
                    project_id=pid,
                    repo_name=repo_name,
                    full_repo=full_repo,
                    token=(
                        token
                        or (get_github_token(tenant_id) if tenant_id else "")
                        or get_github_token()  # noqa: empty-tenant-token
                    ),
                )
                index_ok     = index_result.get("ok", False)
                files_indexed = index_result.get("files_indexed", 0)
                print(f"[enrich_repo] Index result: {index_result}")
            except Exception as e:
                print(f"[enrich_repo] Indexing failed: {e}")

        # Update project CLAUDE.md
        try:
            update_project_claude_md(pid, repo_name, summary)
        except Exception as e:
            print(f"[enrich_repo] CLAUDE.md update failed: {e}")

        # Update workspace-level files
        try:
            _update_workspace_from_repo(pid, repo_name, repo_info, analysis)
        except Exception as e:
            print(f"[enrich_repo] Workspace update failed: {e}")

        # Auto-provision Coolify preview config. Fires only when
        # SQ_PREVIEW_AUTO_PROVISION is enabled and the repo doesn't
        # already have a config row. Uses the detected tech stack +
        # key files to pick sensible defaults (build_pack, ports,
        # healthcheck). Ops can override in the admin panel.
        try:
            _auto_provision_preview_config(
                pid=pid,
                repo_name=repo_name,
                full_repo=full_repo,
                tech_stack=analysis.get("tech_stack", []) or [],
                repo_language=repo_info.get("language", ""),
                key_files=key_files if isinstance(key_files, dict) else {},
            )
        except Exception as e:
            print(f"[enrich_repo] preview auto-provision failed: {e}")

        print(f"[enrich_repo] ✅ Done: {pid}/{repo_name} — {files_indexed} files indexed")
        return {
            "ok": True,
            "files_indexed": files_indexed,
            "index_ok": index_ok,
            "tech_stack": analysis.get("tech_stack", []),
            "summary": analysis.get("summary", ""),
        }

    except Exception as e:
        import traceback
        print(f"[enrich_repo] ❌ Fatal error for {pid}/{repo_name}: {e}")
        print(f"[enrich_repo] Stack trace:\n{traceback.format_exc()}")
        return {"ok": False, "files_indexed": 0, "error": str(e)}


def _auto_provision_preview_config(
    *,
    pid: str,
    repo_name: str,
    full_repo: str,
    tech_stack: list,
    repo_language: str,
    key_files: dict,
) -> None:
    """Insert a project_preview_config row on first repo enrichment.

    Idempotent — a second call for the same repo is a no-op (uses ON CONFLICT
    DO NOTHING in the DB layer). Disabled when SQ_PREVIEW_AUTO_PROVISION is
    off; ops must still add the row manually in that case.

    Defaults are derived from the tech stack (Angular → nixpacks:4200, .NET →
    dockerfile:8080, etc.). All fields are editable in the admin panel after
    provisioning.
    """
    if os.getenv("SQ_PREVIEW_AUTO_PROVISION", "true").lower() not in {"1", "true", "yes"}:
        print("[enrich_repo] preview auto-provision disabled (SQ_PREVIEW_AUTO_PROVISION)")
        return

    from integrations import preview_config, preview_defaults

    existing = preview_config.get_preview_config(full_repo)
    if existing:
        print(f"[enrich_repo] preview config already exists for {full_repo} — skipping auto-provision")
        return

    defaults = preview_defaults.detect(
        tech_stack=tech_stack,
        repo_language=repo_language,
        key_files=key_files,
    )
    # Coolify project name: slugify the GitHub repo slug so it's unique
    # across tenants without leaking project_id internals.
    coolify_name = full_repo.replace("/", "-").replace("_", "-").lower()[:56]

    try:
        preview_config.upsert_preview_config(
            repo=full_repo,
            coolify_project_name=coolify_name,
            build_pack=defaults.build_pack,
            build_context_path=".",
            ports_exposes=defaults.ports_exposes,
            env_template={},
            service_name=defaults.service_name,
            internal_port=defaults.internal_port,
            healthcheck_path=defaults.healthcheck_path,
            notes=(
                f"{defaults.notes}\n"
                f"tech_stack={', '.join(tech_stack[:5])}\n"
                f"language={repo_language}\n"
                f"provisioned_by=enrich_repo(pid={pid}, repo={repo_name})"
            ),
        )
        print(
            f"[enrich_repo] ✅ auto-provisioned preview config for {full_repo} "
            f"(build_pack={defaults.build_pack}, port={defaults.internal_port}, "
            f"healthcheck={defaults.healthcheck_path})"
        )
    except Exception as e:
        print(f"[enrich_repo] preview auto-provision upsert failed: {e}")
