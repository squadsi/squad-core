"""
ci_watcher.py — Monitors CI after opening PR and handles results

Flow:
  PR created
    → poll CI every 30s (max 10 min)
    → CI passes  → notify user
    → CI fails   → fetch logs → re-run agent to fix → push → poll again
    → CI timeout → notify user
    → No CI      → notify user to setup CI
"""
import asyncio
import os
import re

import requests as req_lib

from identity.github_token import get_github_token

MAX_WAIT_SECONDS = 600     # 10 minutes
POLL_INTERVAL    = 30      # Every 30 seconds
MAX_RETRIES      = 2       # Max 2 fix attempts
LOG_MAX_CHARS    = 3000    # Longest log we give to the agent


def _get_token() -> str:
    return get_github_token()


def _gh_headers() -> dict:
    return {
        "Authorization": f"Bearer {_get_token()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def get_latest_run(full_repo: str, branch: str) -> dict | None:
    """Gets the latest workflow run for the specified branch"""
    url = f"https://api.github.com/repos/{full_repo}/actions/runs?branch={branch}&per_page=5"
    try:
        resp = req_lib.get(url, headers=_gh_headers(), timeout=10)
        if resp.status_code != 200:
            return None
        runs = resp.json().get("workflow_runs", [])
        # Exclude ci-setup branch runs
        runs = [r for r in runs if r.get("head_branch") == branch]
        return runs[0] if runs else None
    except Exception:
        return None


def get_failure_logs(run_id: int, full_repo: str) -> str:
    """Gets logs from the failed jobs in the CI run"""
    try:
        # Get the jobs
        jobs_url = f"https://api.github.com/repos/{full_repo}/actions/runs/{run_id}/jobs"
        resp = req_lib.get(jobs_url, headers=_gh_headers(), timeout=10)
        if resp.status_code != 200:
            return "⚠️ Could not fetch CI job details"

        jobs = resp.json().get("jobs", [])
        failed_jobs = [j for j in jobs if j.get("conclusion") == "failure"]

        if not failed_jobs:
            return "⚠️ No failed jobs found (may have been cancelled)"

        logs_text = []
        for job in failed_jobs[:2]:  # First 2 failed jobs only
            job_name = job.get("name", "unknown")
            logs_text.append(f"❌ Job: {job_name}")

            # Collect failed steps
            steps = job.get("steps", [])
            failed_steps = [s for s in steps if s.get("conclusion") == "failure"]
            for step in failed_steps[:3]:
                logs_text.append(f"  • Failed step: {step.get('name', '?')}")

            # Get the full logs for the job
            log_url = f"https://api.github.com/repos/{full_repo}/actions/jobs/{job['id']}/logs"
            log_resp = req_lib.get(log_url, headers=_gh_headers(), timeout=15, allow_redirects=True)
            if log_resp.status_code == 200:
                raw_log = log_resp.text
                # Truncate — get last 3000 chars (usually contains the error)
                if len(raw_log) > LOG_MAX_CHARS:
                    raw_log = "...[truncated]\n" + raw_log[-LOG_MAX_CHARS:]
                # Clean ANSI codes
                raw_log = re.sub(r'\x1b\[[0-9;]*m', '', raw_log)
                raw_log = re.sub(r'\r', '', raw_log)
                logs_text.append(f"\n```\n{raw_log}\n```")

        return "\n".join(logs_text)
    except Exception as e:
        return f"⚠️ Error fetching logs: {e}"


async def poll_ci(full_repo: str, branch: str, timeout: int = MAX_WAIT_SECONDS) -> dict:
    """
    Waits for CI to complete and returns the result.
    Returns: {"status": "success"|"failure"|"timeout"|"no_run", "run": dict|None, "logs": str}
    """
    elapsed = 0
    run = None

    # Wait a bit for the run to appear (GitHub may delay 10-20 seconds)
    for _ in range(6):
        await asyncio.sleep(15)
        run = get_latest_run(full_repo, branch)
        if run:
            break

    if not run:
        return {"status": "no_run", "run": None, "logs": ""}

    while elapsed < timeout:
        run = get_latest_run(full_repo, branch)
        if not run:
            await asyncio.sleep(POLL_INTERVAL)
            elapsed += POLL_INTERVAL
            continue

        status     = run.get("status")      # queued / in_progress / completed
        conclusion = run.get("conclusion")  # success / failure / cancelled / None

        if status == "completed":
            if conclusion == "success":
                return {"status": "success", "run": run, "logs": ""}
            else:
                logs = get_failure_logs(run["id"], full_repo)
                return {"status": "failure", "run": run, "logs": logs}

        await asyncio.sleep(POLL_INTERVAL)
        elapsed += POLL_INTERVAL

    return {"status": "timeout", "run": run, "logs": ""}


async def watch_and_fix(
    pr_url: str,
    branch: str,
    full_repo: str,
    phone: str,
    project_id: str,
    project: dict,
    lang: str,
    channel: str,
    chat_id: str,
    original_task: str,
    send_fn,          # async fn(phone, msg, channel, chat_id)
    max_retries: int = MAX_RETRIES,
):
    """
    The main CI watching loop:
    1. Waits for CI
    2. If fails → gets logs → asks agent to fix → pushes → retries
    3. If succeeds or times out → notifies user
    """
    attempt = 0

    while attempt <= max_retries:
        result = await poll_ci(full_repo, branch)

        if result["status"] == "no_run":
            await send_fn(
                phone,
                f"ℹ️ *CI not enabled*\n"
                f"The repo has no GitHub Actions workflow.\n"
                f"🔗 PR: {pr_url}\n\n"
                f"💡 I can add CI automatically — send: `/setup-ci`",
                channel, chat_id
            )
            return

        if result["status"] == "timeout":
            run_url = result["run"].get("html_url", pr_url) if result["run"] else pr_url
            await send_fn(
                phone,
                f"⏰ *CI still running*\n"
                f"10 minutes passed and tests haven't finished.\n"
                f"🔗 {run_url}",
                channel, chat_id
            )
            return

        if result["status"] == "success":
            run_url = result["run"].get("html_url", pr_url)
            from approval.legacy_ready import gate_notice  # legacy-ready-via-gate
            await send_fn(
                phone,
                await gate_notice(pr_url, f"✅ *CI passed!*\n"
                f"All tests passed successfully.\n"
                f"🔗 PR ready to merge: {pr_url}\n"
                f"🔗 CI run: {run_url}", lang=lang, tail=f"🔗 CI run: {run_url}"),
                channel, chat_id
            )
            return

        # ── CI failed ──────────────────────────────────────────────
        run_url = result["run"].get("html_url", pr_url)
        logs    = result["logs"]

        if attempt >= max_retries:
            await send_fn(
                phone,
                f"❌ *CI failed after {max_retries} fix attempts*\n"
                f"You need to check the logs manually.\n"
                f"🔗 CI: {run_url}\n"
                f"🔗 PR: {pr_url}",
                channel, chat_id
            )
            return

        # Notify user that there's an issue and we're fixing it
        attempt += 1
        await send_fn(
            phone,
            f"⚠️ *CI failed — fix attempt {attempt}/{max_retries}*\n"
            f"🔍 Reading errors and trying to fix...\n"
            f"🔗 {run_url}",
            channel, chat_id
        )

        # Run the agent to fix CI errors
        try:
            await _auto_fix_ci_failure(
                logs=logs,
                branch=branch,
                full_repo=full_repo,
                phone=phone,
                project_id=project_id,
                project=project,
                lang=lang,
                channel=channel,
                chat_id=chat_id,
                original_task=original_task,
                send_fn=send_fn,
            )
        except Exception as e:
            print(f"[ci_watcher] auto-fix error: {e}")
            await send_fn(
                phone,
                f"❌ Auto-fix failed: {str(e)[:200]}\n"
                f"🔗 PR: {pr_url}",
                channel, chat_id
            )
            return

        # Wait a bit for the new CI to start
        await asyncio.sleep(20)


async def _auto_fix_ci_failure(
    logs: str,
    branch: str,
    full_repo: str,
    phone: str,
    project_id: str,
    project: dict,
    lang: str,
    channel: str,
    chat_id: str,
    original_task: str,
    send_fn,
):
    """
    Runs the agent with CI error logs to fix the code on the same branch.
    """
    from agent import session as sess
    from agent.core import build_agent, run_agent

    # Build the prompt for the agent with CI errors
    fix_prompt = (
        f"The CI pipeline failed on branch `{branch}` after your recent changes.\n\n"
        f"## Original Task\n{original_task[:300]}\n\n"
        f"## CI Failure Logs\n{logs}\n\n"
        f"## Instructions\n"
        f"1. Read the CI logs carefully — identify the exact error\n"
        f"2. Use read_full_file to read the failing file(s)\n"
        f"3. Fix the error by editing the file(s) directly on branch `{branch}`\n"
        f"4. Do NOT create a new branch or open a new PR — commit directly to `{branch}`\n"
        f"5. After fixing, confirm what you changed"
    )

    history = sess.get_history(phone)

    # Build agent in execution_mode (without request_approval — edits directly)
    agent, tools, system_prompt = build_agent(
        project=project,
        role="feature_enabler",
        project_id=project_id,
        lang=lang,
        execution_mode=True,  # no approval — edit directly on branch
    )

    response = await run_agent(
        agent=agent,
        session_history=history,
        user_message=fix_prompt,
        tools=tools,
        system_prompt=system_prompt,
        recursion_limit=60,   # CI fix = limited and focused
    )

    # Save in session
    project_name = project.get("name", project_id)
    sess.add_message(phone, "user",      fix_prompt[:200], project_name=project_name, lang=lang)
    sess.add_message(phone, "assistant", response,          project_name=project_name, lang=lang)

    print(f"[ci_watcher] auto-fix response: {response[:200]}")
