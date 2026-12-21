"""
identity/language.py
━━━━━━━━━━━━━━━━━━━━
Role-based language translation for agent communication.

Only tech_support gets plain language (owner decision 2026-10-20).
Every other role gets code-level detail.

This module translates agent output — NOT user input.
All users can request tasks in any language they want.
The agent always understands both. The RESPONSE adapts.
"""

from .permissions import NON_TECHNICAL_ROLES, TECHNICAL_ROLES, get_role


def get_user_language(phone: str, project_id: str) -> str:
    """Returns 'technical' or 'business' based on user's role."""
    role = get_role(phone, project_id)
    if role in NON_TECHNICAL_ROLES:  # no role / unknown → technical
        return "business"
    return "technical"


def translate_task_result(result: dict, language: str) -> str:
    """
    Translate a task result into the appropriate language.

    result dict should contain:
        - summary: str (what was done)
        - pr_url: str | None
        - files_changed: list[str] | None
        - error: str | None
        - diff_summary: str | None
    """
    summary = result.get("summary", "Task completed")
    pr_url = result.get("pr_url")
    files_changed = result.get("files_changed", [])
    error = result.get("error")
    diff_summary = result.get("diff_summary")

    if language == "technical":
        return _format_technical(summary, pr_url, files_changed, error, diff_summary)
    return _format_business(summary, pr_url, error)


def _format_technical(summary: str, pr_url: str | None, files_changed: list, error: str | None, diff_summary: str | None) -> str:
    """Full technical detail — file paths, diff summary, PR link."""
    lines = []

    if error:
        lines.append(f"*Error:* {error}")
        return "\n".join(lines)

    lines.append(summary)

    if files_changed:
        lines.append("")
        lines.append(f"*Files changed ({len(files_changed)}):*")
        for f in files_changed[:10]:
            lines.append(f"  `{f}`")
        if len(files_changed) > 10:
            lines.append(f"  _...and {len(files_changed) - 10} more_")

    if diff_summary:
        lines.append("")
        lines.append(f"*Diff:* {diff_summary}")

    if pr_url:
        lines.append("")
        lines.append(f"*PR:* {pr_url}")

    return "\n".join(lines)


def _format_business(summary: str, pr_url: str | None, error: str | None) -> str:
    """Plain language — no code, no file paths, just what happened."""
    if error:
        return f"Something went wrong: {_simplify_error(error)}"

    lines = [_simplify_summary(summary)]

    if pr_url:
        lines.append("\nA code change has been submitted for review.")

    return "\n".join(lines)


def _simplify_summary(summary: str) -> str:
    """Strip technical jargon from summary for business users."""
    # Remove file paths
    import re
    cleaned = re.sub(r'`[^`]+`', '', summary)
    # Remove common technical phrases
    replacements = {
        "null check": "a safety check",
        "guard clause": "a safety check",
        "refactored": "improved",
        "refactor": "improvement",
        "endpoint": "feature",
        "middleware": "system layer",
        "JWT": "login token",
        "token": "credential",
        "migration": "database update",
        "schema": "data structure",
        "API": "service",
        "PR": "code change",
        "pull request": "code change",
        "merge": "applied",
        "deployed": "live",
        "CI": "automated checks",
        "pipeline": "automated process",
        "linting": "code quality check",
    }
    result = cleaned
    for tech, plain in replacements.items():
        result = re.sub(rf'\b{re.escape(tech)}\b', plain, result, flags=re.IGNORECASE)
    return result.strip()


def _simplify_error(error: str) -> str:
    """Make errors understandable for non-technical users."""
    import re
    # Strip stack traces
    if "Traceback" in error:
        lines = error.split("\n")
        last_line = lines[-1].strip() if lines else error
        return f"A technical error occurred: {last_line}"
    # Strip file paths
    cleaned = re.sub(r'`[^`]+`', '', error)
    cleaned = re.sub(r'at \S+:\d+', '', cleaned)
    return cleaned.strip() or "An unexpected error occurred."


# ── Approval message formatting ──────────────────────────────────────────

def format_approval_request(task_summary: str, pr_url: str | None, language: str) -> str:
    """Format an approval request message based on recipient's language."""
    if language == "technical":
        lines = [
            "*Approval Required*",
            "",
            task_summary,
        ]
        if pr_url:
            lines.append(f"\n*PR:* {pr_url}")
        lines.append("\nReply ✅ to approve or ❌ to reject.")
        return "\n".join(lines)

    return (
        f"*A code change needs your approval.*\n\n"
        f"{_simplify_summary(task_summary)}\n\n"
        f"Reply ✅ to approve or ❌ to reject."
    )


def format_completion_notification(task_summary: str, pr_url: str | None, language: str) -> str:
    """Format a task completion notification based on recipient's language."""
    if language == "technical":
        lines = [f"*Task Complete:* {task_summary}"]
        if pr_url:
            lines.append(f"*PR:* {pr_url}")
        return "\n".join(lines)

    simple = _simplify_summary(task_summary)
    if pr_url:
        return f"Done! {simple}\nThe code change has been submitted."
    return f"Done! {simple}"
