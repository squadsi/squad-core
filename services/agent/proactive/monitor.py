"""
proactive/monitor.py — AI monitors and fixes automatically without anyone asking
Triggered from webhook when CI/CD fails or Sentry reports an error
"""
import os

import httpx

import channels as _channels
from identity.github_token import get_github_token

WA_SECRET = os.getenv("INTERNAL_WA_SECRET", "")

async def _wa(phone: str, msg: str):
    try:
        # WhatsApp needs phone number without + (e.g.: 905348707240)
        clean_phone = phone.lstrip("+")
        headers = {"x-wa-secret": WA_SECRET} if WA_SECRET else {}
        async with httpx.AsyncClient(timeout=15) as c:
            await _channels.legacy_post("send", json={"to": clean_phone, "message": msg},
                         headers=headers)
    except Exception as e:
        print(f"[proactive wa error] {e}")

async def handle_ci_failure(
    project_id: str,
    repo_name:  str,
    full_repo:  str,
    branch:     str,
    check_name: str,
    error_log:  str,
    details_url:str,
):
    """
    Triggered when CI/CD fails.
    Analyzes the error and launches the agent to try to fix automatically.
    """
    try:
        from agent import session as sess
        from agent.core import build_agent, run_agent
        from approval.notifier import notify_approvers
        from approval.queue import create_request, get_request
        from identity.permissions import get_approvers
        from identity.resolver import load_json
        from stats.tracker import track

        projects  = load_json("projects")
        project   = projects.get(project_id)
        if not project:
            return

        approvers = get_approvers(project_id)
        if not approvers:
            return

        # Notify team that AI will try to fix
        for phone in approvers:
            await _wa(phone,
                f"🤖 *Squad — Auto Fix*\n"
                f"Detected CI/CD failure on `{branch}`\n"
                f"Check: {check_name}\n\n"
                f"⚙️ Analyzing the issue and attempting automatic fix..."
            )

        # Build the agent
        # use first admin as "requester" for proactive session
        system_phone = approvers[0]
        sess.set_project(system_phone + "_proactive", project_id)

        agent, tools, system_prompt = build_agent(project, "developer", project_id=project_id)

        # Message for the agent
        prompt = (
            f"CI/CD failed on branch `{branch}` in repo `{repo_name}`.\n"
            f"Check name: {check_name}\n\n"
            f"Error log:\n```\n{error_log[:2000]}\n```\n\n"
            f"Failure details: {details_url}\n\n"
            f"Task:\n"
            f"1. Search the codebase for the root cause\n"
            f"2. Prepare a complete fix\n"
            f"3. Use request_approval with all changes"
        )

        response = await run_agent(agent, [], prompt, tools=tools, system_prompt=system_prompt)

        # Track statistics
        track(project_id, system_phone, "proactive_fix")

        # If approval requested — send to approvers
        if "APPROVAL_REQUESTED::" in response or "needs approval" in response.lower():
            # Extract approval data
            approval_data = _extract_approval(response)
            if approval_data:
                rid = create_request(
                    requester=system_phone,
                    project_id=project_id,
                    action=approval_data.get("action", "proactive_fix"),
                    description=f"[AUTO] {approval_data.get('description', '')}",
                    payload={"changes_json": approval_data.get("changes_json", "{}")},
                )
                request = get_request(rid)
                await notify_approvers(approvers, request)

                clean = response.replace(
                    f"APPROVAL_REQUESTED::{approval_data['action']}::{approval_data['description']}::{approval_data['changes_json']}", ""
                ).strip()

                for phone in approvers:
                    await _wa(phone,
                        f"🤖 *Automatic fix ready for review*\n"
                        f"Branch: `{branch}`\n\n"
                        f"{clean}\n\n"
                        f"✅ {rid} — to approve\n"
                        f"❌ {rid} — to reject"
                    )
        else:
            # Agent explained the problem but couldn't fix
            for phone in approvers:
                await _wa(phone,
                    f"🤖 *CI Failure Analysis*\n"
                    f"Branch: `{branch}`\n\n"
                    f"{response[:500]}\n\n"
                    f"⚠️ Needs manual intervention"
                )

    except Exception as e:
        print(f"[proactive] error: {e}")


def _extract_approval(response: str) -> dict | None:
    if "APPROVAL_REQUESTED::" in response:
        parts = response.split("APPROVAL_REQUESTED::", 1)[1].split("::", 2)
        if len(parts) >= 3:
            return {"action": parts[0].strip(), "description": parts[1].strip(), "changes_json": parts[2].strip()}
    return None


async def handle_error_report(
    project_id: str,
    error_title: str,
    error_message: str,
    stack_trace: str,
    source: str = "sentry",
):
    """
    Triggered when Sentry or any error monitoring reports a new error.
    Same logic as CI failure but from different source.
    """
    try:
        from agent.core import build_agent, run_agent
        from approval.notifier import notify_approvers
        from approval.queue import create_request, get_request
        from identity.permissions import get_approvers
        from identity.resolver import load_json
        from stats.tracker import track

        projects  = load_json("projects")
        project   = projects.get(project_id)
        if not project:
            return

        approvers = get_approvers(project_id)
        if not approvers:
            return

        for phone in approvers:
            await _wa(phone,
                f"🚨 *Production Error*\n"
                f"Source: {source}\n"
                f"Error: {error_title}\n\n"
                f"🤖 Squad analyzing and attempting fix..."
            )

        system_phone = approvers[0]
        agent, tools, system_prompt = build_agent(project, "developer", project_id=project_id)

        prompt = (
            f"New error appeared in production:\n"
            f"Title: {error_title}\n"
            f"Message: {error_message}\n\n"
            f"Stack trace:\n```\n{stack_trace[:2000]}\n```\n\n"
            f"Search for the cause in the code and prepare the fix."
        )

        response = await run_agent(agent, [], prompt, tools=tools, system_prompt=system_prompt)
        track(project_id, system_phone, "proactive_fix")

        approval_data = _extract_approval(response)
        if approval_data:
            rid = create_request(
                requester=system_phone,
                project_id=project_id,
                action="proactive_error_fix",
                description=f"[AUTO from {source}] {error_title}",
                payload={"changes_json": approval_data.get("changes_json", "{}")},
            )
            await notify_approvers(approvers, get_request(rid))
        else:
            for phone in approvers:
                await _wa(phone, f"🤖 Error Analysis:\n{response[:600]}")

    except Exception as e:
        print(f"[proactive error_report] {e}")


# ── Startup Health Check ───────────────────────────────────────────────

async def run_startup_health_check():
    """
    Runs at server startup.
    Validates all settings and notifies admin of any issues.
    """
    issues = []
    ok_items = []

    # NOTE: Anthropic-direct API key check removed 2026-04-28. SquadCode
    # uses AWS Bedrock for Anthropic models (AWS_ACCESS_KEY_ID), not the
    # Anthropic-direct API. The old check produced a permanent false
    # warning on every boot.

    # ── Check GitHub connectivity (any tenant with a token) ─────────
    github_token = ""
    try:
        from identity.resolver import load_json as _load_tenants
        for _tid, _tdata in _load_tenants("tenants").items():
            _tk = get_github_token(_tid)
            if _tk:
                github_token = _tk
                break
    except Exception:
        pass
    if not github_token:
        issues.append("No GitHub token found on any tenant")
    else:
        try:
            async with httpx.AsyncClient(timeout=8) as c:
                r = await c.get(
                    "https://api.github.com/user",
                    headers={"Authorization": f"Bearer {github_token}"},
                )
            if r.status_code == 401:
                issues.append("❌ GitHub Token expired or invalid — `/set github-token ghp_xxx`")
            else:
                user = r.json().get("login", "unknown")
                ok_items.append(f"✅ GitHub Token ({user})")
        except Exception as e:
            issues.append(f"⚠️ GitHub: verification failed ({e})")

    # ── Send report to admin ──────────────────────────────────────
    # Startup health is internal diagnostics — log only, never message customers
    if issues:
        print(f"[health] Startup warnings: {issues}")
    else:
        print(f"[health] All checks passed: {ok_items}")
