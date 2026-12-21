# ⚠️ DEPRECATED: REDUNDANT — Duplicates workspace_memory.py functionality. Should be merged or deleted.

"""
fix_memory.py — Fix Memory: stores past bug fixes for context injection

Every time a bug is fixed and a PR is created, we store it here.
Next time a similar request comes in — we retrieve the top 3 similar fixes and inject them into the agent context.

Now backed by PostgreSQL with tsvector full-text search.
"""

import db

# ── Write ──────────────────────────────────────────────────────────────

def save_fix(
    project_id: str,
    issue_text: str,
    fix_summary: str,
    files_changed: list[str],
    pr_url: str = "",
):
    """
    Save a successful fix to memory.
    issue_text  = original request from the user
    fix_summary = summary of what the agent did (from final_text)
    """
    try:
        fix = db.save_fix_memory(
            project_id=project_id,
            issue_text=issue_text,
            fix_summary=fix_summary,
            files_changed=files_changed or [],
            pr_url=pr_url,
        )
        print(f"[fix_memory] Saved fix #{fix.get('id')} for {project_id}")
    except Exception as e:
        print(f"[fix_memory] save_fix error: {e}")


# ── Search ─────────────────────────────────────────────────────────────

def search_similar(project_id: str, issue_text: str, limit: int = 3) -> list[dict]:
    """
    Search memory for similar fixes in the same project.
    Returns: [{issue_text, fix_summary, files_changed, pr_url, created_at}, ...]
    """
    if not issue_text or not issue_text.strip():
        return []

    try:
        rows = db.search_fix_memory(project_id, issue_text, limit)

        results = []
        for row in rows:
            created_at = row.get("created_at")
            if created_at:
                created_at = str(created_at)[:10]

            results.append({
                "issue_text": row.get("issue_text", ""),
                "fix_summary": row.get("fix_summary", ""),
                "files_changed": row.get("files_changed") or [],
                "pr_url": row.get("pr_url") or "",
                "created_at": created_at or "",
            })

        return results

    except Exception as e:
        print(f"[fix_memory] search error: {e}")
        return []


def get_recent_fixes(project_id: str, limit: int = 5) -> list[dict]:
    """Get the N most recent fixes for a project (no search)."""
    try:
        rows = db.get_recent_fix_memory(project_id, limit)
        return [
            {
                "issue_text": r.get("issue_text", ""),
                "fix_summary": r.get("fix_summary", ""),
                "files_changed": r.get("files_changed") or [],
                "pr_url": r.get("pr_url") or "",
                "created_at": str(r.get("created_at"))[:10] if r.get("created_at") else "",
            }
            for r in rows
        ]
    except Exception as e:
        print(f"[fix_memory] get_recent error: {e}")
        return []


# ── Format for injection ───────────────────────────────────────────────

def format_memory_block(fixes: list[dict]) -> str:
    """
    Format a list of past fixes as markdown to inject into the system prompt.
    """
    if not fixes:
        return ""

    lines = ["## Fix Memory - Similar past fixes\n"]
    lines.append("(Use as reference - do not copy verbatim)\n")

    for i, fix in enumerate(fixes, 1):
        files = ", ".join(fix["files_changed"][:5]) if fix["files_changed"] else "unknown"
        pr = f" - [PR]({fix['pr_url']})" if fix["pr_url"] else ""
        lines.append(
            f"### {i}. Request: {fix['issue_text'][:120]}\n"
            f"**Fix:** {fix['fix_summary'][:300]}\n"
            f"**Files:** `{files}`{pr}\n"
            f"**Date:** {fix['created_at']}\n"
        )

    return "\n".join(lines)
