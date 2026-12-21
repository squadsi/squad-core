"""
proactive/observability.py — Unified observability event → auto-fix dispatcher.

Replaces the old handle_error_report() which used the legacy agent.
Uses run_claude_code (v2 pipeline) and respects per-workspace action settings.

Actions:
  auto_fix — immediately runs the agent and opens a PR
  ask      — sends WhatsApp message to approvers, waits for confirmation
  ignore   — does nothing
"""
from __future__ import annotations

import asyncio
import datetime
from typing import Optional

import httpx

from config import cfg

_SEVERITY_ORDER = {"fatal": 0, "error": 1, "warning": 2, "info": 3}


# ── Owner message (through channels: web outbox + any installed chat add-on) ──

async def _wa(phone: str, msg: str) -> None:
    try:
        import channels  # noqa: PLC0415
        await channels.send_text(phone, msg)
    except Exception as e:
        print(f"[observability] send error: {e}", flush=True)


# ── Settings helpers ───────────────────────────────────────────────────────

def _get_settings(workspace_id: str, project_id: str, source: str) -> dict:
    """Return observability settings for workspace+project+source. Falls back to workspace default."""
    try:
        from db import get_cursor
        with get_cursor() as cur:
            # Try project-specific first, fall back to workspace-level
            cur.execute("""
                SELECT action, min_severity FROM observability_settings
                WHERE workspace_id = %s AND source = %s
                  AND (project_id = %s OR project_id = '')
                ORDER BY CASE WHEN project_id = %s THEN 0 ELSE 1 END
                LIMIT 1
            """, (workspace_id, source, project_id, project_id))
            row = cur.fetchone()
            if row:
                return {"action": row["action"], "min_severity": row["min_severity"]}
    except Exception as e:
        print(f"[observability] settings lookup failed: {e}", flush=True)
    # Default: ask — never auto-fix without explicit opt-in
    return {"action": "ask", "min_severity": "error"}


def _severity_meets_threshold(event_severity: str, min_severity: str) -> bool:
    """Returns True if event_severity is at least as severe as min_severity."""
    return _SEVERITY_ORDER.get(event_severity, 3) <= _SEVERITY_ORDER.get(min_severity, 1)


def _get_project(project_id: str) -> Optional[dict]:
    try:
        from identity.resolver import load_json
        projects = load_json("projects")
        p = projects.get(project_id)
        if p:
            p["id"] = project_id
        return p
    except Exception:
        return None


def _get_approvers(project_id: str) -> list[str]:
    try:
        from identity.permissions import get_approvers
        return get_approvers(project_id) or []
    except Exception:
        return []


# ── Task prompt builders ───────────────────────────────────────────────────

def _build_sentry_task(title: str, message: str, stack_trace: str, url: str) -> str:
    parts = [
        "## Production Error — Sentry Alert\n",
        f"**Error:** {title}",
    ]
    if message:
        parts.append(f"**Message:** {message}")
    if url:
        parts.append(f"**Sentry URL:** {url}")
    if stack_trace:
        parts.append(f"\n**Stack Trace:**\n```\n{stack_trace[:3000]}\n```")
    parts += [
        "\n## Task",
        "1. Read the files and line numbers mentioned in the stack trace",
        "2. Identify the root cause of this error",
        "3. Write a minimal, safe fix with proper error handling",
        "4. Do not change unrelated code",
        "5. Open a PR with the fix",
    ]
    return "\n".join(parts)


def _build_grafana_task(title: str, message: str, rule_url: str, labels: dict) -> str:
    parts = [
        "## Production Alert — Grafana\n",
        f"**Alert:** {title}",
    ]
    if message:
        parts.append(f"**Details:** {message}")
    if labels:
        label_str = ", ".join(f"{k}={v}" for k, v in list(labels.items())[:8])
        parts.append(f"**Labels:** {label_str}")
    if rule_url:
        parts.append(f"**Rule URL:** {rule_url}")
    parts += [
        "\n## Task",
        "1. Investigate what this alert indicates about the codebase",
        "2. Look for inefficient queries, missing indexes, memory leaks, or error-prone code paths",
        "3. Identify the most likely code-level cause",
        "4. Implement a fix and open a PR",
        "5. If the alert is infrastructure-only and not fixable in code, explain why",
    ]
    return "\n".join(parts)


# ── Main dispatcher ────────────────────────────────────────────────────────

async def dispatch_observability_event(
    project_id: str,
    workspace_id: str,
    source: str,           # sentry | grafana
    title: str,
    message: str,
    severity: str = "error",
    stack_trace: str = "",
    url: str = "",
    labels: dict | None = None,
) -> None:
    """
    Main entry point. Called from webhook handlers.
    Respects workspace action settings (auto_fix | ask | ignore).
    """
    labels = labels or {}
    settings = _get_settings(workspace_id, project_id, source)
    action   = settings["action"]
    min_sev  = settings["min_severity"]

    if action == "ignore":
        return

    if not _severity_meets_threshold(severity, min_sev):
        print(f"[observability] severity={severity} below threshold={min_sev}, skipping", flush=True)
        return

    project   = _get_project(project_id)
    approvers = _get_approvers(project_id)

    if not project:
        print(f"[observability] project {project_id} not found", flush=True)
        return

    icon = "🚨" if source == "sentry" else "📊"
    source_label = "Sentry" if source == "sentry" else "Grafana"

    if source == "sentry":
        task = _build_sentry_task(title, message, stack_trace, url)
    else:
        task = _build_grafana_task(title, message, url, labels)

    if action == "auto_fix":
        await _auto_fix(
            project_id=project_id,
            project=project,
            approvers=approvers,
            task=task,
            title=title,
            source_label=source_label,
            icon=icon,
        )
    elif action == "ask":
        await _ask_approvers(
            project_id=project_id,
            project=project,
            approvers=approvers,
            task=task,
            title=title,
            source_label=source_label,
            icon=icon,
            url=url,
        )


def _build_log_incident_task(title: str, sample: str, project_name: str) -> str:
    """Task prompt for a fix triggered from the log-incident queue."""
    return "\n".join([
        f"# Production log incident — {project_name}",
        "",
        "A recurring error was detected in this project's LIVE logs. Find the ROOT",
        "CAUSE and fix it — do not paper over the symptom.",
        "",
        "## Error class",
        title,
        "",
        "## Sample log line",
        "```",
        (sample or "")[:1500],
        "```",
        "",
        "## Task",
        "1. Localize where this error originates in the code.",
        "2. State the root cause briefly.",
        "3. Apply a minimal, correct fix and open a PR.",
        "If the cause is outside this repo (infra/config/credentials), say so clearly",
        "instead of guessing at a code change.",
    ])


async def fix_log_incident(
    *, project_id: str, project: dict, title: str, sample: str,
    approvers: Optional[list] = None,
) -> dict:
    """Force a Squad fix for a log incident (a MANUAL super-admin trigger, so it
    bypasses the ask/ignore settings). Runs the agent, opens a PR, notifies the
    approvers, and RETURNS the result so the caller can update the incident row.
    Never raises — returns {ok, pr_url, response}."""
    approvers = approvers if approvers is not None else _get_approvers(project_id)
    task = _build_log_incident_task(title, sample, (project or {}).get("name", project_id))
    icon, source_label = "🧾", "Log Incident"
    for phone in approvers:
        await _wa(phone, f"{icon} *{source_label} — Fix Started*\nError: {title[:120]}\n\n"
                         f"⚙️ Squad is analyzing and fixing…")
    try:
        from claude_runner import run_claude_code
        result = await run_claude_code(
            task=task, project_id=project_id, project=project,
            phone=approvers[0] if approvers else "",
            task_id=f"obs_logincident_{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d%H%M%S')}",
        )
        pr = result.get("pr_url") or ""
        if result.get("ok") and pr:
            msg = (f"✅ *{source_label} — PR Opened*\n\nError: {title[:120]}\nPR: {pr}")
            files = result.get("files_changed", [])
            if files:
                msg += "\n\nFiles:\n" + "\n".join(f"• `{f}`" for f in files[:8])
        elif result.get("ok"):
            msg = (f"ℹ️ *{source_label} — Analysis Complete*\n\nError: {title[:120]}\n\n"
                   f"{result.get('response', '')[:400]}")
        else:
            msg = (f"❌ *{source_label} — Fix Failed*\n\nError: {title[:120]}\n\n"
                   f"{result.get('response', 'Unknown error')[:300]}\n\n_Needs manual investigation_")
        for phone in approvers:
            await _wa(phone, msg)
        return {"ok": bool(result.get("ok")), "pr_url": pr, "response": (result.get("response") or "")[:400]}
    except Exception as e:  # noqa: BLE001 — a failed fix must surface, not crash the caller
        print(f"[observability] fix_log_incident error: {e}", flush=True)
        for phone in approvers:
            await _wa(phone, f"❌ *{source_label} — Fix Error*\n{title[:100]}\n\nAgent failed: {str(e)[:200]}")
        return {"ok": False, "pr_url": "", "response": str(e)[:200]}


async def _auto_fix(
    project_id: str,
    project: dict,
    approvers: list[str],
    task: str,
    title: str,
    source_label: str,
    icon: str,
) -> None:
    """Immediately run the agent and open a PR."""
    for phone in approvers:
        await _wa(phone,
            f"{icon} *{source_label} — Auto Fix Started*\n"
            f"Error: {title[:120]}\n\n"
            f"⚙️ Squad is analyzing and fixing automatically…"
        )

    try:
        from claude_runner import run_claude_code
        result = await run_claude_code(
            task=task,
            project_id=project_id,
            project=project,
            phone=approvers[0] if approvers else "",
            task_id=f"obs_{source_label.lower()}_{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d%H%M%S')}",
        )

        if result.get("ok") and result.get("pr_url"):
            msg = (
                f"✅ *{source_label} Auto Fix — PR Opened*\n\n"
                f"Error: {title[:120]}\n"
                f"PR: {result['pr_url']}\n"
            )
            files = result.get("files_changed", [])
            if files:
                msg += "\nFiles:\n" + "\n".join(f"• `{f}`" for f in files[:8])
        elif result.get("ok"):
            msg = (
                f"ℹ️ *{source_label} Analysis Complete*\n\n"
                f"Error: {title[:120]}\n\n"
                f"{result.get('response', '')[:400]}"
            )
        else:
            msg = (
                f"❌ *{source_label} Auto Fix Failed*\n\n"
                f"Error: {title[:120]}\n\n"
                f"{result.get('response', 'Unknown error')[:300]}\n\n"
                f"_Needs manual investigation_"
            )

        for phone in approvers:
            await _wa(phone, msg)

    except Exception as e:
        print(f"[observability] auto_fix error: {e}", flush=True)
        for phone in approvers:
            await _wa(phone,
                f"❌ *{source_label} Auto Fix Error*\n"
                f"Error: {title[:100]}\n\n"
                f"Agent failed: {str(e)[:200]}\n"
                f"_Check logs for details_"
            )


async def _ask_approvers(
    project_id: str,
    project: dict,
    approvers: list[str],
    task: str,
    title: str,
    source_label: str,
    icon: str,
    url: str,
) -> None:
    """Notify approvers and ask if they want Squad to fix it."""
    project_name = project.get("name", project_id)
    msg = (
        f"{icon} *{source_label} Alert — {project_name}*\n\n"
        f"*{title[:120]}*\n"
    )
    if url:
        msg += f"\n🔗 {url}\n"
    msg += (
        f"\nShould Squad investigate and open a fix PR?\n\n"
        f"Reply: *fix {project_id}* to auto-fix\n"
        f"Or ignore this message to skip"
    )
    for phone in approvers:
        await _wa(phone, msg)
