"""
jira_poller.py — Active Jira ticket poller (the "beat")

Runs as a background task every N minutes.
Gets open tickets from Jira and sends them to the agent automatically.

Trigger conditions:
  1. label = "squadcode"           -> any ticket type
  2. issuetype = Bug + priority >= High  -> without label
  3. issuetype = Bug + unresolved > 24h  -> without label

Dedup: PostgreSQL jira_seen table
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone

import httpx

import channels as _channels
import db
from observability.log_privacy import text_tag

POLL_INTERVAL_MINUTES = int(os.getenv("JIRA_POLL_MINUTES", "5"))
HIGH_PRIORITIES = {"highest", "blocker", "critical", "urgent", "high"}


# ── PostgreSQL dedup store ────────────────────────────────────────────

def _is_seen(ticket_id: str) -> bool:
    with db.get_cursor() as cur:
        cur.execute("SELECT 1 FROM jira_seen WHERE ticket_id = %s", (ticket_id,))
        return cur.fetchone() is not None


def _mark_seen(ticket_id: str, project_id: str, status: str = "queued"):
    with db.get_cursor() as cur:
        cur.execute("""
            INSERT INTO jira_seen (ticket_id, project_id, status, first_seen, processed_at)
            VALUES (%s, %s, %s, NOW(), NOW())
            ON CONFLICT (ticket_id) DO UPDATE SET
                status       = EXCLUDED.status,
                processed_at = NOW()
        """, (ticket_id, project_id, status))


def _update_status(ticket_id: str, status: str):
    with db.get_cursor() as cur:
        cur.execute(
            "UPDATE jira_seen SET status=%s, processed_at=NOW() WHERE ticket_id=%s",
            (status, ticket_id)
        )


def get_seen_tickets(limit: int = 50) -> list[dict]:
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT ticket_id, project_id, status, first_seen, processed_at "
            "FROM jira_seen ORDER BY first_seen DESC LIMIT %s",
            (limit,)
        )
        return [dict(r) for r in cur.fetchall()]


# ── Jira API helpers ──────────────────────────────────────────────────

def _get_jira_configs() -> list[dict]:
    """
    Gets all connected Jira integrations.
    Each entry: {jira_url, email, token, project_key, sq_project_id}
    """
    try:
        from webhooks.integrations import get_all
        cfg = get_all()
        entries = []
        for proj_key, data in cfg.get("jira", {}).items():
            if data.get("jira_url") and data.get("jira_email") and data.get("jira_token"):
                entries.append({
                    "jira_url":      data["jira_url"],
                    "email":         data["jira_email"],
                    "token":         data["jira_token"],
                    "project_key":   proj_key,
                    "sq_project_id": data.get("project_id", proj_key),
                })
        return entries
    except Exception as e:
        print(f"[jira_poller] config error: {e}")
        return []


def _should_fix(issue: dict) -> tuple[bool, str]:
    """
    Returns (should_fix, reason) based on issue fields.
    """
    fields    = issue.get("fields", {})
    labels    = [l.lower() for l in fields.get("labels", [])]
    issue_type = fields.get("issuetype", {}).get("name", "").lower()
    priority   = fields.get("priority", {}).get("name", "Medium").lower()
    created    = fields.get("created", "")

    # 1. Explicit squadcode label
    if "squadcode" in labels:
        return True, "squadcode label"

    # 2. Bug with high priority
    if issue_type == "bug" and priority in HIGH_PRIORITIES:
        return True, f"bug + {priority} priority"

    # 3. Bug unresolved for > 24h
    if issue_type == "bug" and created:
        try:
            created_dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
            age = datetime.now(timezone.utc) - created_dt
            if age > timedelta(hours=24):
                return True, f"bug unresolved for {int(age.total_seconds()//3600)}h"
        except Exception:
            pass

    return False, ""


async def _wa(phone: str, msg: str):
    try:
        async with httpx.AsyncClient(timeout=8) as c:
            await _channels.legacy_post("send", json={"to": phone, "message": msg})
    except Exception as e:
        print(f"[jira_poller wa] {e}")


def _extract_description(fields: dict) -> str:
    desc = fields.get("description", "") or ""
    if isinstance(desc, dict):
        from webhooks.jira import _extract_adf_text
        desc = _extract_adf_text(desc)
    return desc[:1000]


# ── Core polling logic ────────────────────────────────────────────────

async def _poll_one(cfg: dict):
    """Pulls tickets from one Jira project and processes new ones."""
    base      = cfg["jira_url"].rstrip("/")
    auth      = (cfg["email"], cfg["token"])
    proj_key  = cfg["project_key"]
    sq_pid    = cfg["sq_project_id"]

    # JQL: unresolved issues, last 48h, sorted newest first
    jql = (
        f'project = "{proj_key}" '
        f'AND resolution = Unresolved '
        f'AND created >= -48h '
        f'ORDER BY created DESC'
    )

    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(
                f"{base}/rest/api/3/search",
                params={"jql": jql, "maxResults": 20,
                        "fields": "summary,description,issuetype,priority,labels,created,status,assignee"},
                auth=auth,
            )
        if r.status_code != 200:
            print(f"[jira_poller] Jira API error {r.status_code} for {proj_key}")
            return

        issues = r.json().get("issues", [])
        print(f"[jira_poller] {proj_key}: {len(issues)} issues fetched")

        for issue in issues:
            key = issue.get("key", "")
            if not key or _is_seen(key):
                continue

            should, reason = _should_fix(issue)
            if not should:
                _mark_seen(key, sq_pid, status="skipped")
                continue

            # Mark as queued before firing
            _mark_seen(key, sq_pid, status="queued")

            fields  = issue.get("fields", {})
            summary = fields.get("summary", "No summary")
            desc    = _extract_description(fields)
            issue_url = f"{base}/browse/{key}"
            priority  = fields.get("priority", {}).get("name", "?")
            itype     = fields.get("issuetype", {}).get("name", "Issue")

            print(f"[jira_poller] → queuing {key} ({text_tag(summary)}) (reason: {reason})")

            # Fire proactive fix
            asyncio.create_task(_fix_ticket(
                sq_project_id=sq_pid,
                ticket_key=key,
                title=f"[Jira {key}] {summary}",
                description=desc,
                issue_url=issue_url,
                priority=priority,
                issue_type=itype,
                reason=reason,
            ))

    except Exception as e:
        print(f"[jira_poller] poll error for {proj_key}: {e}")


async def _fix_ticket(
    sq_project_id: str,
    ticket_key: str,
    title: str,
    description: str,
    issue_url: str,
    priority: str,
    issue_type: str,
    reason: str,
):
    """Runs the agent on a Jira ticket and requests approval."""
    try:
        from agent.core import build_agent, run_agent
        from approval.notifier import notify_approvers
        from approval.queue import create_request, get_request
        from identity.permissions import get_approvers
        from identity.resolver import load_json
        from proactive.monitor import _extract_approval
        from stats.tracker import track

        projects  = load_json("projects")
        project   = projects.get(sq_project_id)
        if not project:
            print(f"[jira_poller] project not found: {sq_project_id}")
            _update_status(ticket_key, "error_no_project")
            return

        approvers = get_approvers(sq_project_id)
        if not approvers:
            print(f"[jira_poller] no approvers for: {sq_project_id}")
            _update_status(ticket_key, "error_no_approvers")
            return

        # Notify team
        prio_emoji = {"blocker": "🚨", "critical": "🔴", "highest": "🔴",
                      "urgent": "🟠", "high": "🟡"}.get(priority.lower(), "🔵")
        for phone in approvers:
            await _wa(phone,
                f"{prio_emoji} *New Jira ticket*\n"
                f"🎫 {ticket_key} — {issue_type} ({priority})\n"
                f"📝 {title.replace('[Jira ' + ticket_key + '] ', '')}\n"
                f"🔍 Reason: {reason}\n"
                f"🔗 {issue_url}\n\n"
                f"🤖 Squad analyzing and preparing fix..."
            )

        _update_status(ticket_key, "analyzing")

        system_phone = approvers[0]
        agent, tools, system_prompt = build_agent(project, "developer", project_id=sq_project_id)

        prompt = (
            f"New Jira ticket needs fixing:\n\n"
            f"🎫 {ticket_key}: {title}\n"
            f"Type: {issue_type} | Priority: {priority}\n"
            f"Link: {issue_url}\n\n"
            f"Description:\n{description}\n\n"
            f"Search for related code and prepare an accurate fix."
        )

        response = await run_agent(
            agent, [], prompt,
            tools=tools, system_prompt=system_prompt
        )
        track(sq_project_id, system_phone, "proactive_fix")

        approval_data = _extract_approval(response)
        if approval_data:
            rid = create_request(
                requester=system_phone,
                project_id=sq_project_id,
                action=f"jira_fix_{ticket_key}",
                description=f"[Jira {ticket_key}] {title}",
                payload={"changes_json": approval_data.get("changes_json", "{}")},
            )
            await notify_approvers(approvers, get_request(rid))
            _update_status(ticket_key, "fix_proposed")
        else:
            # No code fix — send analysis
            for phone in approvers:
                await _wa(phone,
                    f"🤖 *Analysis {ticket_key}*\n\n"
                    f"{response[:800]}\n\n"
                    f"🔗 {issue_url}"
                )
            _update_status(ticket_key, "analysis_sent")

    except Exception as e:
        print(f"[jira_poller] fix error for {ticket_key}: {e}")
        _update_status(ticket_key, f"error: {str(e)[:100]}")


# ── Beat loop ─────────────────────────────────────────────────────────

_beat_task: asyncio.Task | None = None

async def _beat_loop():
    """Main loop — runs every POLL_INTERVAL_MINUTES minutes."""
    print(f"[jira_poller] beat started — polling every {POLL_INTERVAL_MINUTES}m")
    while True:
        try:
            configs = _get_jira_configs()
            if configs:
                print(f"[jira_poller] polling {len(configs)} Jira project(s)...")
                await asyncio.gather(*[_poll_one(cfg) for cfg in configs])
            else:
                pass  # No Jira integrations configured yet
        except Exception as e:
            print(f"[jira_poller] beat error: {e}")

        await asyncio.sleep(POLL_INTERVAL_MINUTES * 60)


def start_beat():
    """Starts the beat as a background task."""
    global _beat_task
    if _beat_task and not _beat_task.done():
        return  # already running
    loop = asyncio.get_event_loop()
    _beat_task = loop.create_task(_beat_loop())
    print("[jira_poller] beat task created")


def stop_beat():
    global _beat_task
    if _beat_task:
        _beat_task.cancel()
        _beat_task = None
        print("[jira_poller] beat stopped")


async def poll_now() -> dict:
    """Runs immediate poll — useful for testing or manual trigger."""
    configs = _get_jira_configs()
    if not configs:
        return {"ok": False, "message": "No Jira integrations configured"}
    await asyncio.gather(*[_poll_one(cfg) for cfg in configs])
    return {"ok": True, "message": f"Polled {len(configs)} project(s)"}
