"""
workspace_updater.py — Workspace-level file management

Updates workspace CLAUDE.md, SKILLS.md, and other files based on:
- All repos in the workspace
- Learned patterns from tenant learning system
- Cross-project analysis
- Advanced code analysis (Anthropic skill-creator inspired)
"""

import os
from datetime import datetime, timezone
from pathlib import Path

from identity.resolver import load_json
from indexer.skill_generator import generate_workspace_reasoning_md, generate_workspace_skill_md
from security.secret_redactor import redact_text as _redact_text


def get_workspace_path(workspace_id: str, tenant_id: str = None) -> Path:
    """Get the path to a workspace directory."""
    if tenant_id:
        from workspace.project_init import get_tenant_base
        return get_tenant_base(tenant_id) / "workspaces" / workspace_id
    else:
        return Path(os.getenv("DATA_PATH", Path(__file__).parent.parent / "data")) / "workspaces" / workspace_id


def regenerate_workspace_files(workspace_id: str, tenant_id: str = None):
    """
    Fully regenerate all workspace files based on current state.
    Called when:
    - User requests refresh
    - Periodic maintenance
    - After major changes
    """
    print("[workspace_updater] === STARTING regenerate_workspace_files ===")
    print(f"[workspace_updater] workspace_id={workspace_id}, tenant_id={tenant_id}")

    projects = load_json("projects")
    workspaces = load_json("workspaces")
    print(f"[workspace_updater] Loaded {len(projects)} projects, {len(workspaces)} workspaces")

    ws = workspaces.get(workspace_id, {"id": workspace_id, "name": workspace_id})
    ws_name = ws.get("name", workspace_id)
    print(f"[workspace_updater] Workspace name: {ws_name}")

    # Get tenant_id from workspace, or from first project if not set
    if not tenant_id:
        tenant_id = ws.get("tenant_id")
        print(f"[workspace_updater] Got tenant_id from workspace: {tenant_id}")

    # Get all projects in this workspace
    ws_projects = {pid: p for pid, p in projects.items()
                   if p.get("workspace_id") == workspace_id}
    print(f"[workspace_updater] Found {len(ws_projects)} projects in workspace")

    # If still no tenant_id, get from first project
    if not tenant_id and ws_projects:
        first_proj = next(iter(ws_projects.values()))
        tenant_id = first_proj.get("tenant_id")
        print(f"[workspace_updater] Got tenant_id from project: {tenant_id}")

    if not tenant_id:
        print("[workspace_updater] WARNING: No tenant_id found! Using legacy path")

    print(f"[workspace_updater] Final tenant_id: {tenant_id}")

    # Collect all repos and their info
    all_repos = []
    all_tech_stack = set()
    all_frameworks = set()

    for pid, proj in ws_projects.items():
        proj_name = proj.get("name", pid)
        repos = proj.get("repos", {})

        for repo_name, repo_info in repos.items():
            # Handle both string ("org/repo") and dict ({"url": "..."}) formats
            if isinstance(repo_info, dict):
                repo_url = repo_info.get("url", "")
            else:
                repo_url = str(repo_info)
            all_repos.append({
                "project": proj_name,
                "name": repo_name,
                "url": repo_url,
            })

            # Try to read repo's CLAUDE.md for tech stack
            if tenant_id:
                from workspace.project_init import get_repo_path
                repo_path = get_repo_path(pid, repo_name, tenant_id)
            else:
                from workspace.project_init import get_repo_path
                repo_path = get_repo_path(pid, repo_name)

            from workspace.store import read_file as store_read
            content = store_read(tenant_id, "repo", pid, "CLAUDE.md", repo_name=repo_name) if tenant_id else ""
            if not content and repo_path:
                # Fallback for legacy (no tenant_id)
                claude_file = repo_path / "CLAUDE.md"
                if claude_file and claude_file.exists():
                    content = claude_file.read_text()
            if content:
                # Extract tech stack mentions (simple heuristic)
                tech_keywords = ["Python", "JavaScript", "TypeScript", "React", "Vue", "FastAPI",
                                "Django", "Flask", "Node.js", "Express", "PostgreSQL", "MongoDB",
                                "Redis", "Docker", "Kubernetes", "AWS", "GCP", "Azure"]
                for tech in tech_keywords:
                    if tech.lower() in content.lower():
                        all_tech_stack.add(tech)

    # Get learned skills from tenant
    learned_patterns = []
    anti_patterns = []
    if tenant_id:
        try:
            from memory.tenant_learner import get_learner
            learner = get_learner(tenant_id)
            skills = learner.get_skills()
            for skill in skills:
                if skill.confidence >= 0.5:
                    if skill.type == "pattern":
                        learned_patterns.append(f"- [{skill.confidence:.0%}] {skill.summary}")
                    elif skill.type == "anti-pattern":
                        anti_patterns.append(f"- {skill.summary}")
        except Exception:
            pass

    # Write workspace files
    ws_path = get_workspace_path(workspace_id, tenant_id)
    print(f"[workspace_updater] Target path: {ws_path}")
    print(f"[workspace_updater] Path exists before mkdir: {ws_path.exists()}")
    ws_path.mkdir(parents=True, exist_ok=True)
    print(f"[workspace_updater] Path exists after mkdir: {ws_path.exists()}")
    print(f"[workspace_updater] Writing 3 files to: {ws_path}")

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")

    # Build project info for CLAUDE.md
    _proj_info = []
    for pid, proj in ws_projects.items():
        pname = proj.get("name", pid)
        repos = proj.get("repos", {})
        repo_names = list(repos.keys())
        # Try to read project SKILLS.md for framework info
        _fw = ""
        _lang = ""
        if tenant_id:
            from workspace.store import read_file as store_read
            _sc = store_read(tenant_id, "project", pid, "SKILLS.md")[:1000]
            if _sc:
                import re
                _fw_match = re.search(r'\*\*Frameworks\*\*\s*\|\s*([^\n|]+)', _sc)
                _lang_match = re.search(r'\*\*Languages\*\*\s*\|\s*([^\n|]+)', _sc)
                if _fw_match:
                    _fw = _fw_match.group(1).strip()
                if _lang_match:
                    _lang = _lang_match.group(1).strip()

        # Also read build commands + business role from CLAUDE.md
        _build_cmd = ""
        _restore_cmd = ""
        _purpose = ""
        if tenant_id:
            from workspace.store import read_file as store_read
            _cc = store_read(tenant_id, "project", pid, "CLAUDE.md") or ""
            if _cc:
                _bm = re.search(r'\*\*Build\*\*\s*\|\s*`([^`]+)`', _cc[:2000])
                _rm = re.search(r'\*\*Restore dependencies\*\*\s*\|\s*`([^`]+)`', _cc[:2000])
                _pm = re.search(r'\*\*Purpose:\*\*\s*(.+)', _cc)
                if _bm: _build_cmd = _bm.group(1)
                if _rm: _restore_cmd = _rm.group(1)
                if _pm: _purpose = _pm.group(1).strip()

        _proj_info.append({
            "id": pid, "name": pname, "repos": repo_names,
            "framework": _fw, "language": _lang,
            "build_cmd": _build_cmd, "restore_cmd": _restore_cmd,
            "purpose": _purpose,
        })

    # CLAUDE.md — Use the deep generator from workspace_claude.py
    try:
        from indexer.workspace_claude import generate_workspace_claude
        _ws_proj_copy = {}
        for pid, proj in ws_projects.items():
            _p = dict(proj)
            _p["tenant_id"] = tenant_id
            _ws_proj_copy[pid] = _p
        claude_content = generate_workspace_claude(workspace_id, _ws_proj_copy)
    except Exception as _e:
        print(f"[workspace_updater] workspace_claude.py failed: {_e}, using fallback", flush=True)
        claude_content = f"# {ws_name}\n\n> {len(ws_projects)} projects.\n"

    (ws_path / "CLAUDE.md").write_text(claude_content, encoding="utf-8")
    if tenant_id:
        from workspace.store import write_file as store_write
        store_write(tenant_id, "workspace", workspace_id, "CLAUDE.md", claude_content)

    # SKILLS.md — Advanced generation using skill_generator
    try:
        skills_content = generate_workspace_skill_md(
            workspace_id=workspace_id,
            workspace_name=ws_name,
            projects=ws_projects,
            learned_patterns=learned_patterns,
            anti_patterns=anti_patterns,
        )
        print("[workspace_updater] Generated advanced SKILLS.md")
    except Exception as e:
        print(f"[workspace_updater] Skill generation failed, using fallback: {e}")
        # Fallback to basic format
        skills_content = f"""---
name: {ws_name.lower().replace(' ', '-')}
description: "Skills for the {ws_name} workspace. Use when working on any project in this workspace."
---

# {ws_name} — Skills & Patterns

> Auto-generated skill library for this workspace.

## Tech Stack

{chr(10).join(f'- {tech}' for tech in sorted(all_tech_stack)) if all_tech_stack else "_Analyzing repositories..._"}

## High-Confidence Patterns

{chr(10).join(learned_patterns) if learned_patterns else "_Patterns will appear here as fixes succeed._"}

## Anti-Patterns to Avoid

{chr(10).join(anti_patterns) if anti_patterns else "_Anti-patterns will appear here as fixes fail._"}

## Repositories

| Project | Repo | URL |
|---------|------|-----|
"""
        for repo in all_repos:
            skills_content += f"| {repo['project']} | {repo['name']} | {repo['url']} |\n"

    (ws_path / "SKILLS.md").write_text(skills_content, encoding="utf-8")
    if tenant_id:
        from workspace.store import write_file as store_write
        store_write(tenant_id, "workspace", workspace_id, "SKILLS.md", skills_content)

    # REASONING.md — The agent's decision engine
    try:
        reasoning_content = generate_workspace_reasoning_md(
            workspace_id=workspace_id,
            workspace_name=ws_name,
            projects=ws_projects,
        )
        (ws_path / "REASONING.md").write_text(reasoning_content, encoding="utf-8")
        if tenant_id:
            from workspace.store import write_file as store_write
            store_write(tenant_id, "workspace", workspace_id, "REASONING.md", reasoning_content)
        print("[workspace_updater] Generated REASONING.md")
    except Exception as e:
        print(f"[workspace_updater] Reasoning generation failed: {e}")
        import traceback
        traceback.print_exc()
        raise

    # AGENTS.md — Generated from real project data + LLM
    _proj_desc = "\n".join(
        f"- **{p['name']}**: framework={p.get('framework', 'unknown')}, "
        f"purpose={p.get('purpose', 'unknown')}, "
        f"restore={p.get('restore_cmd', 'N/A')}, "
        f"build={p.get('build_cmd', 'N/A')}"
        for p in _proj_info
    )

    try:
        # docshaiku 2026-11-11: Haiku 5.5 + capped output, Sonnet only for a dropped
        # section; billed as stage "workspace_docs".
        from workspace import docs_llm
        _llm_content = docs_llm.generate(
            "AGENTS.md", docs_llm.agents_prompt(ws_name, _proj_desc),
            docs_llm.AGENTS_SECTIONS, workspace_id=workspace_id,
            project_names=[p["name"] for p in _proj_info],
        )

        if _llm_content and len(_llm_content) > 200:
            agents_content = f"# {ws_name} — Agent Operating Manual\n\n{_llm_content}\n"
        else:
            raise ValueError("LLM returned too short")
    except Exception as _agents_err:
        print(f"[workspace_updater] AGENTS.md LLM failed, using fallback: {_agents_err}", flush=True)
        # Fallback: simple table
        _proj_build_table = "\n".join(
            f"| {p['name']} | `{p.get('restore_cmd', 'N/A')}` | `{p.get('build_cmd', 'N/A')}` |"
            for p in _proj_info
        )
        agents_content = f"""# {ws_name} — Agent Operating Manual

## Projects

{_proj_desc}

## Build Commands

| Project | Restore | Build |
|---------|---------|-------|
{_proj_build_table}

## Rules

- Backend projects execute FIRST
- Build after every edit
- Never commit build artifacts (obj/, bin/, node_modules/, dist/)
- If stuck > 3 min, report the issue
"""
    (ws_path / "AGENTS.md").write_text(_redact_text(agents_content), encoding="utf-8")
    if tenant_id:
        from workspace.store import write_file as store_write
        store_write(tenant_id, "workspace", workspace_id, "AGENTS.md", agents_content)

    # Verify files were written
    files_written = []
    for fname in ["CLAUDE.md", "SKILLS.md", "REASONING.md", "AGENTS.md"]:
        fpath = ws_path / fname
        if fpath.exists():
            files_written.append(fname)
            print(f"[workspace_updater] ✅ Created {fpath} ({fpath.stat().st_size} bytes)")
        else:
            print(f"[workspace_updater] ❌ FAILED to create {fpath}")

    # Build lifecycle graph + synthesize chains — background thread
    try:
        import threading

        from memory.lifecycle_graph import extract_project_graph, synthesize_chains_from_graph
        def _bg_lifecycle():
            try:
                for pid in ws_projects:
                    extract_project_graph(workspace_id=workspace_id, tenant_id=tenant_id, project_id=pid)
                print(f"[workspace_updater] Lifecycle graph extracted for {len(ws_projects)} projects")
                # After graph is built, synthesize feature chains (LLM, ~$0.01)
                synthesize_chains_from_graph(tenant_id, workspace_id)
            except Exception as e:
                # ── 2026-06-04 ──
                # Pre-fix this was a bare `print(... e)` that hid every
                # exception INCLUDING the silent column-name drift that
                # broke the lifecycle graph for months
                # (from_node_id / to_node_id vs schema's
                # source_node_id / target_node_id). Always emit the
                # full traceback + the exception type so future schema
                # drift surfaces immediately instead of disappearing
                # inside a daemon thread.
                import traceback as _lg_tb
                print(
                    f"[workspace_updater] Lifecycle build FAILED "
                    f"({type(e).__name__}): {e}\n"
                    f"{_lg_tb.format_exc()}",
                    flush=True,
                )
        threading.Thread(target=_bg_lifecycle, daemon=True).start()
    except Exception as _lg_err:
        import traceback as _lgs_tb
        print(
            f"[workspace_updater] Lifecycle scheduling FAILED "
            f"({type(_lg_err).__name__}): {_lg_err}\n"
            f"{_lgs_tb.format_exc()}",
            flush=True,
        )

    return {
        "ok": True,
        "workspace_id": workspace_id,
        "path": str(ws_path),
        "projects": len(ws_projects),
        "repos": len(all_repos),
        "patterns_learned": len(learned_patterns),
        "files_updated": files_written,
    }


def update_all_workspaces(tenant_id: str = None):
    """
    Update all workspaces (for a tenant or globally).
    Called periodically or manually.
    """
    workspaces = load_json("workspaces")
    results = []

    for wid, ws in workspaces.items():
        ws_tenant = ws.get("tenant_id")
        if tenant_id and ws_tenant != tenant_id:
            continue

        try:
            result = regenerate_workspace_files(wid, ws_tenant)
            results.append(result)
        except Exception as e:
            results.append({"workspace_id": wid, "ok": False, "error": str(e)})

    return results
