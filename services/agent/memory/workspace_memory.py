"""
memory/workspace_memory.py — Workspace Learning Memory

Learns from every completed task. Stores structured summaries in DB
and regenerates MEMORY.md for context injection into future analyses.

Like OpenClaw's memory system — the workspace gets smarter with every task.

Flow:
1. Session completes (user sends ✅)
2. LLM summarizes: task, root cause, solution, patterns, files
3. Stored in workspace_memory DB table (full-text searchable)
4. MEMORY.md regenerated from latest 50 entries
5. Next analysis loads MEMORY.md as context → agent knows project history

Architecture:
- DB table: workspace_memory (PostgreSQL + tsvector FTS)
- File: ~/.squadcode/tenants/{tenant_id}/workspaces/{workspace_id}/MEMORY.md
- Loaded by: context_loader.py (load_workspace_constitution + load_project_context)
"""

import json

from observability.log_privacy import text_tag
from observability.logging import get_logger

_wm_log = get_logger("squadcode.workspace_memory")

# Max entries in MEMORY.md before pruning
MAX_MEMORY_ENTRIES = 50

# Max chars for MEMORY.md file (keep it under context budget)
MAX_MEMORY_FILE_CHARS = 8000


def save_completed_task(
    workspace_id: str,
    tenant_id: str,
    session: dict,
) -> bool:
    """
    Called after a session is completed (✅).
    Summarizes the task via LLM and stores it in workspace memory.

    Returns True if saved successfully, False otherwise.
    """
    try:
        session_id = session.get("id", "")
        project_id = session.get("project_id", "")
        project_name = _resolve_project_name(project_id, tenant_id)
        analysis = session.get("context_summary", "")
        messages = session.get("messages") or []

        # Extract the original task from user messages
        task_text = ""
        for m in (messages if isinstance(messages, list) else []):
            if isinstance(m, dict) and m.get("role") == "user":
                task_text = m.get("text", "") or m.get("content", "")
                break  # First user message = original task

        if not task_text or not analysis:
            print(f"[workspace_memory] Skipping — no task or analysis for session {session_id[:8]}", flush=True)
            return False

        # LLM summarize into structured memory entry
        entry = _generate_memory_entry(task_text, analysis, project_name)
        if not entry:
            print(f"[workspace_memory] LLM summary failed for session {session_id[:8]}", flush=True)
            return False

        # Extract files changed from analysis (look for file paths)
        files_changed = entry.get("files_changed", [])

        # Save to DB
        import db
        db.save_workspace_memory(
            workspace_id=workspace_id,
            tenant_id=tenant_id,
            project_id=project_id,
            project_name=project_name,
            session_id=session_id,
            task_summary=entry["task_summary"],
            root_cause=entry.get("root_cause", ""),
            solution=entry["solution"],
            files_changed=files_changed,
            patterns_learned=entry.get("patterns_learned", []),
            pr_url=session.get("pr_url", ""),
        )

        # Prune old entries
        db.prune_workspace_memory(workspace_id, keep=MAX_MEMORY_ENTRIES)

        # Regenerate MEMORY.md file
        regenerate_memory_file(workspace_id, tenant_id)

        print(f"[workspace_memory] Saved memory for session {session_id[:8]} ({text_tag(entry['task_summary'])})", flush=True)

        # Check if it's time to Reflect (synthesize patterns into SKILLS.md)
        maybe_reflect(workspace_id, tenant_id)

        return True

    except Exception as e:
        print(f"[workspace_memory] save_completed_task error: {e}", flush=True)
        return False


def _generate_memory_entry(task_text: str, analysis: str, project_name: str) -> dict | None:
    """
    Use LLM (Haiku — cheap/fast) to generate a structured memory entry.

    Input: raw task text + analysis output
    Output: {task_summary, root_cause, solution, files_changed, patterns_learned}
    """
    try:
        from claude_runner import model_out_limit
        from v2.api_client import get_anthropic_client

        client, model, _ = get_anthropic_client("metadata")
        if not client:
            return _fallback_summary(task_text, analysis, project_name)

        prompt = f"""Summarize this completed software task into a structured memory entry.
This will be stored as workspace knowledge to help with future tasks.

## Project: {project_name}

## Original Task (from user):
{task_text[:1000]}

## Analysis Result:
{analysis[:3000]}

## Output (JSON only, no markdown):
{{
  "task_summary": "One line — what was the task about (max 100 chars)",
  "root_cause": "What was the actual problem/root cause (1-2 sentences, or empty if feature request)",
  "solution": "What was done to solve it (2-3 sentences, specific files and changes)",
  "files_changed": ["path/file1.ext", "path/file2.ext"],
  "patterns_learned": ["Reusable insight #1 that helps future tasks", "Insight #2"]
}}

Rules:
- task_summary: Brief, searchable. Like a commit message.
- root_cause: Only for bugs. Empty string for features/refactors.
- solution: Specific — mention actual file names, classes, methods.
- files_changed: Extract from the analysis. Only files that were actually modified.
- patterns_learned: Insights that would help a developer working on this codebase in the future.
  Examples: "API upload flow goes through tusdotnet hooks, not FileController",
  "All Angular routes must be duplicated in server.ts for SSR",
  "BunnySyncJob is triggered from FileService.OnUploadComplete event"
"""

        response = client.messages.create(
            model=model,
            max_tokens=model_out_limit(model),
            temperature=0,
            messages=[{"role": "user", "content": prompt}],
        )

        text = response.content[0].text.strip()
        # Parse JSON
        if "```json" in text:
            text = text.split("```json")[1].split("```")[0].strip()
        elif "```" in text:
            text = text.split("```")[1].split("```")[0].strip()

        entry = json.loads(text)

        # Validate required fields
        if not entry.get("task_summary") or not entry.get("solution"):
            return _fallback_summary(task_text, analysis, project_name)

        return entry

    except Exception as e:
        print(f"[workspace_memory] LLM summary error: {e}", flush=True)
        return _fallback_summary(task_text, analysis, project_name)


def _fallback_summary(task_text: str, analysis: str, project_name: str) -> dict:
    """Fallback when LLM is unavailable — extract what we can from raw text."""
    # Take first line of task as summary
    first_line = task_text.split("\n")[0][:100].strip()
    if not first_line:
        first_line = "Task completed"

    # Take first paragraph of analysis as solution
    solution = analysis.split("\n\n")[0][:300].strip() if analysis else "Completed successfully"

    # Extract file paths from analysis using simple regex
    import re
    files = re.findall(r'`([^`]+\.\w{1,5})`', analysis[:3000])
    # Deduplicate and limit
    files = list(dict.fromkeys(files))[:10]

    return {
        "task_summary": first_line,
        "root_cause": "",
        "solution": solution,
        "files_changed": files,
        "patterns_learned": [],
    }


def _resolve_project_name(project_id: str, tenant_id: str) -> str:
    """Resolve project name from identity store."""
    try:
        from identity.resolver import load_json
        projects = load_json("projects")
        proj = projects.get(project_id, {})
        return proj.get("name", project_id)
    except Exception:
        return project_id


# ═══════════════════════════════════════════════════════════════════════════
# MEMORY.md File Generation
# ═══════════════════════════════════════════════════════════════════════════

def regenerate_memory_file(workspace_id: str, tenant_id: str) -> str:
    """
    Regenerate MEMORY.md from the latest DB entries.
    Returns the file path, or empty string on failure.
    """
    try:
        import db
        from workspace.project_init import get_workspace_path

        entries = db.get_workspace_memory_entries(workspace_id, limit=MAX_MEMORY_ENTRIES)
        if not entries:
            return ""

        ws_path = get_workspace_path(workspace_id, tenant_id)
        ws_path.mkdir(parents=True, exist_ok=True)
        memory_path = ws_path / "MEMORY.md"

        from security.secret_redactor import redact_text
        content = redact_text(_format_memory_file(entries))

        # Enforce size limit
        if len(content) > MAX_MEMORY_FILE_CHARS:
            content = content[:MAX_MEMORY_FILE_CHARS] + "\n\n...[older entries truncated]\n"

        memory_path.write_text(content, encoding="utf-8")
        from workspace.store import write_file as store_write
        store_write(tenant_id, "workspace", workspace_id, "MEMORY.md", content)
        print(f"[workspace_memory] MEMORY.md regenerated: {len(entries)} entries, {len(content)} chars", flush=True)
        return str(memory_path)

    except Exception as e:
        print(f"[workspace_memory] regenerate_memory_file error: {e}", flush=True)
        return ""


def _format_memory_file(entries: list[dict]) -> str:
    """Format DB entries into MEMORY.md content."""
    lines = [
        "# Workspace Memory",
        "",
        "> Learned from completed tasks. This context helps the agent understand",
        "> past decisions, common patterns, and known gotchas in this workspace.",
        "> Auto-generated — do not edit manually.",
        "",
        f"**Total tasks learned from:** {len(entries)}",
        "",
        "---",
        "",
    ]

    for entry in entries:
        created = entry.get("created_at")
        if created:
            if isinstance(created, str):
                date_str = created[:10]
            else:
                date_str = created.strftime("%Y-%m-%d")
        else:
            date_str = "unknown"

        project = entry.get("project_name") or entry.get("project_id") or "unknown"
        summary = entry.get("task_summary", "")
        root_cause = entry.get("root_cause", "")
        solution = entry.get("solution", "")
        files = entry.get("files_changed") or []
        patterns = entry.get("patterns_learned") or []
        pr_url = entry.get("pr_url", "")

        lines.append(f"## {summary} ({date_str}) [{project}]")
        lines.append("")

        if root_cause:
            lines.append(f"**Root cause:** {root_cause}")
            lines.append("")

        lines.append(f"**Solution:** {solution}")
        lines.append("")

        if files:
            files_str = ", ".join(f"`{f}`" for f in files[:8])
            lines.append(f"**Files:** {files_str}")
            lines.append("")

        if patterns:
            lines.append("**Patterns learned:**")
            for p in patterns[:3]:
                lines.append(f"- {p}")
            lines.append("")

        if pr_url:
            lines.append(f"**PR:** {pr_url}")
            lines.append("")

        lines.append("---")
        lines.append("")

    return "\n".join(lines)


# ═══════════════════════════════════════════════════════════════════════════
# Context Loading (for injection into analysis)
# ═══════════════════════════════════════════════════════════════════════════

def load_memory_context(workspace_id: str, tenant_id: str) -> str:
    """
    Load MEMORY.md content for injection into analysis context.
    Falls back to regeneration from DB if file doesn't exist.
    """
    try:
        from workspace.store import read_file as store_read

        content = store_read(tenant_id, "workspace", workspace_id, "MEMORY.md")
        if content and len(content) > 100:
            return content

        # Fallback: generate from DB
        regenerate_memory_file(workspace_id, tenant_id)
        content = store_read(tenant_id, "workspace", workspace_id, "MEMORY.md")
        if content:
            return content

    except Exception as e:
        print(f"[workspace_memory] load_memory_context error: {e}", flush=True)

    return ""


def relevant_block(workspace_id: str, tenant_id: str, task_text: str, *, limit: int = 4,
                   min_sim: float = 0.3, session_id: str = "") -> str:
    """Phase 8 read path (wired into spec_gen): the workspace's recent completed
    milestones most similar to task_text — ranked with the Arabic-aware
    v2/text_sim (the FTS('english') search never matched Arabic). Returns a
    'WHAT WAS DONE BEFORE' block or ''. Records read/inject telemetry."""
    if not workspace_id or not task_text:
        return ""
    try:
        import db  # noqa: PLC0415
        from v2 import text_sim as _ts  # noqa: PLC0415
        entries = db.get_workspace_memory_entries(workspace_id, limit=50) or []
        scored = []
        for e in entries:
            hay = " ".join(str(e.get(k) or "") for k in ("task_summary", "solution", "project_name"))
            s = _ts.similarity(task_text, hay)
            if s >= min_sim:
                scored.append((s, e))
        scored.sort(key=lambda x: x[0], reverse=True)
        lines = []
        for s, e in scored[:limit]:
            files = e.get("files_changed") or []
            if isinstance(files, str):
                try:
                    files = json.loads(files)
                except Exception as _swallowed:  # noqa: BLE001
                    _wm_log.debug("best_effort_swallowed", where="workspace_memory.py:373", error=type(_swallowed).__name__)
                    files = []
            lines.append(f"- [{str(e.get('created_at') or '')[:10]}] {e.get('project_name') or ''}: "
                         f"{str(e.get('task_summary') or '')[:160]}"
                         + (f" — files: {', '.join(str(f) for f in files[:6])}" if files else "")
                         + (f" — PR {e.get('pr_url')}" if e.get("pr_url") else ""))
        block = ("## WHAT WAS DONE BEFORE in this workspace (related completed work)\n"
                 + "\n".join(lines)) if lines else ""
        try:
            from v2 import memory_health as _mh  # noqa: PLC0415
            _mh.record("workspace_memory", "read", tenant_id=tenant_id, session_id=session_id,
                       n=len(entries))
            if block:
                _mh.record("workspace_memory", "inject", tenant_id=tenant_id, session_id=session_id,
                           n=len(lines), chars=len(block))
        except Exception as _swallowed:  # noqa: BLE001
            _wm_log.debug("best_effort_swallowed", where="workspace_memory.py:388", error=type(_swallowed).__name__)
            pass
        return block
    except Exception as e:  # noqa: BLE001
        _wm_log.warning("workspace_memory.relevant_block_failed", error=type(e).__name__)
        try:
            from v2 import memory_health as _mh  # noqa: PLC0415
            _mh.error("workspace_memory", e, tenant_id=tenant_id, session_id=session_id)
        except Exception as _swallowed:  # noqa: BLE001
            _wm_log.debug("best_effort_swallowed", where="workspace_memory.py:396", error=type(_swallowed).__name__)
            pass
        return ""


def search_memory_for_task(workspace_id: str, task_text: str, limit: int = 5) -> str:
    """
    Search workspace memory for entries relevant to a new task.
    Returns formatted markdown block for context injection.
    """
    try:
        import db
        results = db.search_workspace_memory(workspace_id, task_text, limit)
        if not results:
            return ""

        lines = ["## Relevant Past Tasks (from workspace memory)", ""]
        for i, r in enumerate(results, 1):
            lines.append(f"### {i}. {r.get('task_summary', 'Task')}")
            if r.get("root_cause"):
                lines.append(f"**Root cause:** {r['root_cause']}")
            lines.append(f"**Solution:** {r.get('solution', '')}")
            files = r.get("files_changed") or []
            if files:
                lines.append(f"**Files:** {', '.join(f'`{f}`' for f in files[:5])}")
            patterns = r.get("patterns_learned") or []
            for p in patterns[:2]:
                lines.append(f"- {p}")
            lines.append("")

        return "\n".join(lines)

    except Exception as e:
        print(f"[workspace_memory] search error: {e}", flush=True)
        return ""


# ═══════════════════════════════════════════════════════════════════════════
# Reflect — Periodic synthesis of task history into SKILLS.md
# ═══════════════════════════════════════════════════════════════════════════

REFLECT_INTERVAL = 20  # Run Reflect every N completed tasks
_reflect_counter: dict[str, int] = {}  # {workspace_id: count_since_last_reflect}


def maybe_reflect(workspace_id: str, tenant_id: str):
    """
    Check if it's time to run Reflect. Called after every save_completed_task.
    Reflect reads the last 20 task summaries and synthesizes higher-order
    insights into SKILLS.md — project-to-domain mappings, hotspot files,
    recurring patterns, architectural knowledge.
    """
    _reflect_counter[workspace_id] = _reflect_counter.get(workspace_id, 0) + 1
    if _reflect_counter[workspace_id] < REFLECT_INTERVAL:
        return
    _reflect_counter[workspace_id] = 0

    try:
        _run_reflect(workspace_id, tenant_id)
    except Exception as e:
        print(f"[reflect] Failed: {e}", flush=True)


def _run_reflect(workspace_id: str, tenant_id: str):
    """
    Synthesize task history into SKILLS.md learned patterns section.
    Uses Haiku — cheap, fast, one call.
    """
    import litellm

    import db

    entries = db.get_workspace_memory_entries(workspace_id, limit=20)
    if len(entries) < 5:
        return  # Not enough data to reflect

    # Build summary of recent tasks
    task_summaries = []
    for e in entries:
        project = e.get("project_name", "?")
        summary = e.get("task_summary", "")
        files = ", ".join((e.get("files_changed") or [])[:3])
        patterns = "; ".join((e.get("patterns_learned") or [])[:2])
        task_summaries.append(f"[{project}] {summary} | files: {files} | patterns: {patterns}")

    tasks_text = "\n".join(task_summaries)

    # One Haiku call to synthesize
    try:
        from claude_runner import _get_litellm_model, model_out_limit, quick_llm
        _wm_model, _ = _get_litellm_model("metadata")
        result = quick_llm(
            messages=[{
                "role": "user",
                "content": (
                    "You are analyzing task history for a software workspace. "
                    "Based on these completed tasks, extract ONLY patterns supported by 3+ examples.\n\n"
                    "Output format (markdown, one section):\n"
                    "## Learned Patterns\n"
                    "- [project_name]: handles [domain] — key files: [file1, file2]\n"
                    "- Pattern: [description] (seen N times)\n"
                    "- Hotspot: [file_path] (changed in N tasks)\n\n"
                    "Be concise. Max 10 bullet points. Only include confident patterns.\n\n"
                    f"Task history:\n{tasks_text}"
                ),
            }],
            task_type="metadata", max_tokens=model_out_limit(_wm_model),
        )
        reflect_output = result
    except Exception as e:
        print(f"[reflect] LLM call failed: {e}", flush=True)
        return

    if not reflect_output or len(reflect_output) < 50:
        return

    # Append to SKILLS.md (don't overwrite — add a section)
    from workspace.store import read_file as store_read
    from workspace.store import write_file as store_write

    current = store_read(tenant_id, "workspace", workspace_id, "SKILLS.md")
    if current:
        # Remove old Learned Patterns section if exists
        import re
        current = re.sub(r'\n## Learned Patterns\n[\s\S]*?(?=\n## |\Z)', '', current)
        updated = current.rstrip() + "\n\n" + reflect_output.strip() + "\n"
    else:
        updated = reflect_output

    store_write(tenant_id, "workspace", workspace_id, "SKILLS.md", updated)
    print(f"[reflect] Updated SKILLS.md with synthesized patterns ({len(reflect_output)} chars)", flush=True)
