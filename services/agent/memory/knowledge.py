"""
memory/knowledge.py — Squad Memory (Codebase Knowledge Graph)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Each fix = data point. The system learns from every bug it fixes.
Over time it becomes smarter than any new developer on the team.

The Moat: This cumulative memory cannot be copied.

Now backed by PostgreSQL for multi-tenant SaaS.
"""

import db

# ── Write ─────────────────────────────────────────────────────────────

def record_fix(
    project_id: str,
    description: str,
    files_changed: list[str] = None,
    root_cause: str = "",
    solution: str = "",
    pr_url: str = "",
    time_saved_min: int = 45,
    bug_type: str = "unknown",
    repo: str = "",
) -> int:
    """Record a new fix in memory."""
    # Use the first file as the primary file_path
    file_path = (files_changed or [""])[0] if files_changed else ""

    fix = db.record_knowledge_fix(
        project_id=project_id,
        repo=repo,
        file_path=file_path,
        bug_type=bug_type,
        description=description,
        root_cause=root_cause,
        solution=solution,
        lines_changed=len(files_changed or []),
        time_saved_min=time_saved_min,
        pr_url=pr_url,
    )

    # Record additional files as hotspots
    for fp in (files_changed or [])[1:]:
        if fp:
            try:
                db.record_knowledge_fix(
                    project_id=project_id,
                    repo=repo,
                    file_path=fp,
                    bug_type="",
                    description="",
                    root_cause="",
                    solution="",
                    lines_changed=0,
                    time_saved_min=0,
                    pr_url="",
                )
            except Exception:
                pass  # Ignore hotspot update errors

    return fix.get("id", 0)


def mark_merged(pr_url: str):
    """When PR is merged — update merge time."""
    db.mark_fix_merged(pr_url)


# ── Read ──────────────────────────────────────────────────────────────

def get_project_memory(project_id: str) -> dict:
    """
    Get complete memory for a project —
    useful for loading into the agent's system prompt.
    """
    knowledge = db.get_project_knowledge(project_id)

    stats = knowledge.get("stats", {})
    total_mins = stats.get("total_time_saved") or 0

    return {
        "total_fixes": stats.get("total_fixes") or 0,
        "total_hours_saved": round(total_mins / 60, 1) if total_mins else 0,
        "patterns": knowledge.get("patterns", []),
        "hotspots": knowledge.get("hotspots", []),
        "recent_fixes": knowledge.get("recent_fixes", []),
    }


def format_memory_for_agent(project_id: str) -> str:
    """
    Format memory as text to add to the agent's system prompt.
    Helps it avoid recurring errors and know sensitive files.
    """
    mem = get_project_memory(project_id)
    if not mem["total_fixes"]:
        return ""

    lines = [
        f"## Squad Memory - {mem['total_fixes']} fixes learned",
        "",
    ]

    if mem["patterns"]:
        lines.append("### Recurring Bug Patterns (avoid these):")
        for p in mem["patterns"][:5]:
            lines.append(f"- **{p.get('pattern_type', 'unknown')}** (x{p.get('frequency', 1)}): {p.get('description', '')}")
        lines.append("")

    if mem["hotspots"]:
        lines.append("### High-Risk Files (touched most often):")
        for h in mem["hotspots"][:5]:
            lines.append(f"- `{h.get('file_path', '')}` - fixed {h.get('fix_count', 0)} times")
        lines.append("")

    if mem["recent_fixes"]:
        lines.append("### Recent Fixes (don't repeat):")
        for f in mem["recent_fixes"][:3]:
            root_cause = f.get("root_cause", "")
            desc = f.get("description", "")[:80]
            if root_cause:
                lines.append(f"- {desc} -> root cause: {root_cause[:60]}")
        lines.append("")

    return "\n".join(lines)


def get_memory_summary(project_id: str) -> str:
    """Short summary for WhatsApp."""
    mem = get_project_memory(project_id)
    if not mem["total_fixes"]:
        return "Squad Memory: No fixes saved yet."

    lines = [
        f"*Squad Memory - {mem['total_fixes']} fix(es) learned*",
        f"{mem['total_hours_saved']}h saved total",
        "",
    ]

    if mem["patterns"]:
        lines.append("*Most recurring bug types:*")
        for p in mem["patterns"][:3]:
            lines.append(f"* {p.get('pattern_type', 'unknown')} x{p.get('frequency', 1)}")

    if mem["hotspots"]:
        lines.append("\n*Most frequently changed files:*")
        for h in mem["hotspots"][:3]:
            lines.append(f"* `{h.get('file_path', '')}` ({h.get('fix_count', 0)} fixes)")

    return "\n".join(lines)
