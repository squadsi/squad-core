"""
agent/ci/ci_monitor.py — Monitor CI status on PRs and auto-fix failures.

Flow:
  1. After PR created, poll check runs until complete
  2. If all pass → notify user "CI green"
  3. If any fail → read failure logs → auto-fix → force-push → retry
  4. Max retries configurable (default 3)
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Optional

import httpx


@dataclass
class CIResult:
    status: str          # "success", "failure", "pending", "timeout"
    conclusion: str      # "success", "failure", "cancelled", "timed_out"
    failed_checks: list  # [{"name": "Build", "output": "error text"}]
    all_checks: list     # [{"name": "Build", "status": "completed", "conclusion": "success"}]
    run_url: str = ""


async def wait_for_ci(
    repo_full: str,
    branch: str,
    commit_sha: str,
    github_token: str,
    timeout_minutes: int = 0,  # kept for back-compat; ignored — we poll until CI completes
    poll_interval: int = 15,
) -> CIResult:
    """
    Poll GitHub check runs until all complete.
    Returns CIResult with pass/fail details. No timeout — polls indefinitely
    until every check run reaches a terminal conclusion.
    """
    headers = {
        "Authorization": f"Bearer {github_token}",
        "Accept": "application/vnd.github+json",
    }

    print(f"[ci_monitor] Waiting for CI on {repo_full}@{commit_sha[:8]} (unlimited)", flush=True)

    i = 0
    while True:
        i += 1
        await asyncio.sleep(poll_interval if i > 1 else 5)  # First check after 5s

        try:
            async with httpx.AsyncClient() as client:
                # Gap 7.1: workflow-level status may reveal an
                # `action_required` gate (GitHub's first-time-contributor
                # / fork-PR approval prompt) BEFORE any check-runs are
                # even created. Polling check-runs alone would sit here
                # forever. Query workflow runs first; if every run is
                # waiting for manual approval, exit immediately with a
                # user-actionable result.
                try:
                    wr_resp = await client.get(
                        f"https://api.github.com/repos/{repo_full}/actions/runs",
                        params={"head_sha": commit_sha, "per_page": 10},
                        headers=headers,
                    )
                    if wr_resp.status_code == 200:
                        wr_list = wr_resp.json().get("workflow_runs", []) or []
                        if wr_list:
                            waiting = [
                                w for w in wr_list
                                if (w.get("status") == "waiting"
                                    or w.get("conclusion") == "action_required")
                            ]
                            if waiting and len(waiting) == len(wr_list):
                                print(
                                    f"[ci_monitor] CI gated: {len(waiting)} workflow_run(s) "
                                    f"need manual approval (action_required)",
                                    flush=True,
                                )
                                return CIResult(
                                    status="action_required",
                                    conclusion="action_required",
                                    failed_checks=[],
                                    all_checks=[
                                        {
                                            "name": w.get("name", "workflow"),
                                            "status": w.get("status", ""),
                                            "conclusion": w.get("conclusion", ""),
                                        }
                                        for w in waiting
                                    ],
                                    run_url=waiting[0].get("html_url", ""),
                                )
                except Exception as _wr_err:
                    # workflow_runs endpoint unreachable — fall through
                    # to check-runs polling. This is additive; we don't
                    # regress on the existing happy path.
                    print(f"[ci_monitor] workflow_runs probe failed (non-fatal): {_wr_err}", flush=True)

                r = await client.get(
                    f"https://api.github.com/repos/{repo_full}/commits/{commit_sha}/check-runs",
                    headers=headers,
                )
                if r.status_code != 200:
                    print(f"[ci_monitor] Check runs API returned {r.status_code}", flush=True)
                    continue

                data = r.json()
                check_runs = data.get("check_runs", [])

                if not check_runs:
                    # No checks yet — CI might not be configured or still queuing
                    if i >= 4:  # After 60s with no checks, assume no CI
                        print("[ci_monitor] No check runs found after 60s — assuming no CI", flush=True)
                        return CIResult(
                            status="success", conclusion="no_ci",
                            failed_checks=[], all_checks=[], run_url="",
                        )
                    continue

                # Check if all are completed
                all_completed = all(cr["status"] == "completed" for cr in check_runs)
                if not all_completed:
                    in_progress = sum(1 for cr in check_runs if cr["status"] != "completed")
                    print(f"[ci_monitor] Poll {i+1}: {in_progress} checks still running", flush=True)
                    continue

                # All completed — check conclusions
                all_checks = [
                    {
                        "name": cr["name"],
                        "status": cr["status"],
                        "conclusion": cr["conclusion"],
                    }
                    for cr in check_runs
                ]

                failed = []
                for cr in check_runs:
                    if cr["conclusion"] not in ("success", "neutral", "skipped"):
                        output = cr.get("output", {})
                        failed.append({
                            "name": cr["name"],
                            "conclusion": cr["conclusion"],
                            "output": (output.get("summary") or output.get("text") or "")[:2000],
                            "url": cr.get("html_url", ""),
                        })

                if failed:
                    print(f"[ci_monitor] CI FAILED: {[f['name'] for f in failed]}", flush=True)
                    return CIResult(
                        status="failure", conclusion="failure",
                        failed_checks=failed, all_checks=all_checks,
                        run_url=failed[0].get("url", ""),
                    )

                print(f"[ci_monitor] CI PASSED: {len(check_runs)} checks green", flush=True)
                return CIResult(
                    status="success", conclusion="success",
                    failed_checks=[], all_checks=all_checks,
                )

        except Exception as e:
            print(f"[ci_monitor] Poll error: {e}", flush=True)
            # Keep polling — transient errors should not abort the wait.


async def get_ci_failure_logs(
    repo_full: str,
    run_id: int,
    github_token: str,
) -> str:
    """Download CI failure logs from a specific run."""
    headers = {
        "Authorization": f"Bearer {github_token}",
        "Accept": "application/vnd.github+json",
    }

    try:
        async with httpx.AsyncClient() as client:
            # Get jobs for this run
            r = await client.get(
                f"https://api.github.com/repos/{repo_full}/actions/runs/{run_id}/jobs",
                headers=headers,
            )
            if r.status_code != 200:
                return f"Could not fetch CI logs (HTTP {r.status_code})"

            jobs = r.json().get("jobs", [])
            failed_jobs = [j for j in jobs if j.get("conclusion") == "failure"]

            if not failed_jobs:
                return "No failed jobs found."

            # Get logs for first failed job
            job = failed_jobs[0]
            steps = job.get("steps", [])
            failed_steps = [s for s in steps if s.get("conclusion") == "failure"]

            logs = [f"Failed job: {job['name']}"]
            for step in failed_steps:
                logs.append(f"\nFailed step: {step['name']}")

            # Try to get the full log
            log_r = await client.get(
                f"https://api.github.com/repos/{repo_full}/actions/jobs/{job['id']}/logs",
                headers=headers,
                follow_redirects=True,
            )
            if log_r.status_code == 200:
                full_log = log_r.text
                # Extract last 3000 chars (usually contains the error)
                logs.append(f"\n--- Log output (last 3000 chars) ---\n{full_log[-3000:]}")

            return "\n".join(logs)

    except Exception as e:
        return f"Error fetching CI logs: {e}"


def format_ci_result_for_user(result: CIResult, language: str = "technical") -> str:
    """Format CI result for WhatsApp notification."""
    if result.status == "success":
        if result.conclusion == "no_ci":
            return ""  # Don't mention CI if there's none
        checks = ", ".join(c["name"] for c in result.all_checks[:5])
        return f"✅ CI passed! ({checks})"

    # result.status "timeout" is no longer produced — wait_for_ci polls
    # indefinitely — but keep the branch as a defensive no-op in case an
    # older caller synthesizes a timeout result for other reasons.
    if result.status == "timeout":
        return "⏳ CI still running. Check GitHub Actions for status."

    if result.status == "failure":
        if language == "business":
            return "❌ The automated checks found issues. Working on fixing them..."

        # Technical output
        lines = ["❌ CI failed:"]
        for f in result.failed_checks[:3]:
            lines.append(f"  • {f['name']}: {f['conclusion']}")
            if f.get("output"):
                # First 200 chars of error
                lines.append(f"    {f['output'][:200]}")
        return "\n".join(lines)

    return f"CI status: {result.status}"
