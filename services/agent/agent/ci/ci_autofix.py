"""
agent/ci/ci_autofix.py — Auto-fix CI failures.

When CI fails after a Squad PR:
1. Read the failure logs
2. Build a fix task from the error
3. Execute fix using claude_runner
4. Force-push to the same branch
5. CI re-runs automatically
"""

from __future__ import annotations


async def attempt_ci_fix(
    repo_full: str,
    branch: str,
    project_id: str,
    project: dict,
    phone: str,
    session_id: str,
    failure_logs: str,
    original_task: str,
    github_token: str,
    attempt: int = 1,
) -> dict:
    """
    Attempt to fix a CI failure.

    Returns: {"ok": bool, "commit_sha": str, "message": str}
    """
    from claude_runner import run_claude_code

    step4 = ("4. If an existing test fails because of the previous change, fix the production code; "
             "do NOT add or edit tests unless the user asked for tests — if only the test could "
             "change, stop and say so\n")
    fix_task = (
        f"## CI Failure — Fix Attempt {attempt}\n\n"
        f"The previous changes were pushed but CI failed. Fix the CI failure.\n\n"
        f"### Original Task\n{original_task[:500]}\n\n"
        f"### CI Error Output\n```\n{failure_logs[:3000]}\n```\n\n"
        f"### Instructions\n"
        f"1. READ the error output carefully\n"
        f"2. Identify what broke (build error, test failure, lint error)\n"
        f"3. Fix ONLY what the CI error reports — do not change unrelated code\n"
        + step4 +
        "5. If the error is a build failure, fix the compilation error\n"
        "6. Make the MINIMUM change to make CI pass\n"
        "7. Do NOT run git commit, git push, or create a PR — the framework handles that\n"
    )

    result = await run_claude_code(
        task=fix_task,
        project_id=project_id,
        project=project,
        phone=phone,
        task_id=f"{session_id}_cifix_{attempt}",
        pinned_sha="",  # Use current branch HEAD
    )

    if result.get("ok") and result.get("files_changed"):
        return {
            "ok": True,
            "files_changed": result.get("files_changed", []),
            "commit_sha": result.get("commit_sha", ""),
            "message": f"CI fix attempt {attempt}: {len(result.get('files_changed', []))} files changed",
        }

    return {
        "ok": False,
        "files_changed": [],
        "commit_sha": "",
        "message": result.get("response", "Fix attempt produced no changes"),
    }


async def run_ci_cascade(
    repo_full: str,
    branch: str,
    commit_sha: str,
    project_id: str,
    project: dict,
    phone: str,
    session_id: str,
    original_task: str,
    github_token: str,
    max_retries: int = 3,
    # ci_timeout_minutes kept for back-compat; ignored — wait_for_ci polls
    # indefinitely until CI reaches a terminal conclusion.
    ci_timeout_minutes: int = 0,
    on_status=None,
) -> dict:
    """
    Full CI cascade with RATCHET: wait for CI → if fail → ratchet fix locally → push → verify.

    The ratchet tests LOCALLY before pushing, so each "attempt" is already pre-verified.
    This is 10-100x faster than the old blind push-and-pray loop.

    on_status: async callback(message: str) for progress updates.

    Returns: {
        "ci_passed": bool,
        "attempts": int,
        "final_sha": str,
        "message": str,
    }
    """
    from agent.ci.ci_monitor import wait_for_ci

    current_sha = commit_sha

    # ── Step 1: Wait for initial CI result ──
    if on_status:
        await on_status("⏳ Waiting for CI...")

    ci_result = await wait_for_ci(
        repo_full=repo_full,
        branch=branch,
        commit_sha=current_sha,
        github_token=github_token,
    )

    # CI passed on first try
    if ci_result.status == "success":
        if on_status:
            await on_status("✅ CI passed!")
        return {
            "ci_passed": True,
            "attempts": 1,
            "final_sha": current_sha,
            "message": "✅ CI passed!",
        }

    # No CI configured
    if ci_result.conclusion == "no_ci":
        return {
            "ci_passed": True,
            "attempts": 0,
            "final_sha": current_sha,
            "message": "No CI configured.",
        }

    # Gap 7.1: CI is gated on manual approval (first-time contributor
    # gate or fork-PR approval). Ratchet can't unblock this — a human
    # has to click "Approve and run" on GitHub. Exit with a user-actionable
    # message; leave the session in pending_review so the approver's
    # click (when they finally run the workflow) will trigger the
    # regular CI → merge path.
    if ci_result.conclusion == "action_required":
        if on_status:
            _run_url = ci_result.run_url or "GitHub → Actions tab"
            await on_status(
                "🔒 CI needs manual approval before it can run "
                f"(first-time contributor gate). Approve here:\n{_run_url}"
            )
        return {
            "ci_passed": False,
            "attempts": 0,
            "final_sha": current_sha,
            "message": (
                "CI is waiting for manual approval (action_required). "
                "Click 'Approve and run' on GitHub to start the workflow; "
                f"the PR is open at {_run_url}."
            ),
            "action_required": True,
            "run_url": ci_result.run_url,
        }

    # NOTE: the "CI timed out" branch was removed — wait_for_ci polls
    # indefinitely now and never returns status="timeout".

    # ── Step 2: CI failed — use RATCHET to fix locally before pushing ──
    if on_status:
        await on_status("❌ CI failed. Starting ratchet fix (testing locally before push)...")

    failure_logs = ""
    for check in ci_result.failed_checks:
        failure_logs += f"\n--- {check['name']} ---\n{check.get('output', 'No output')}\n"

    # Get the local clone path for the ratchet
    _cwd = ""
    try:
        from workspace.local_repo import LocalRepoManager
        repos = project.get("repos", {})
        if repos:
            mgr = LocalRepoManager(project_id, repos, github_token)
            alias = list(repos.keys())[0]
            _cwd = str(mgr.ensure_repo(alias))
            # Checkout the PR branch
            from workspace.safe_subprocess import safe_run as _sr
            _sr(["git", "fetch", "origin", branch], cwd=_cwd, deadline_seconds=900)
            # Branch may not exist locally — create tracking branch from remote
            _co = _sr(["git", "checkout", branch], cwd=_cwd, deadline_seconds=120)
            if not _co.ok:
                _sr(["git", "checkout", "-b", branch, f"origin/{branch}"], cwd=_cwd, deadline_seconds=120)
            _sr(["git", "pull", "origin", branch], cwd=_cwd, deadline_seconds=900)
    except Exception as e:
        print(f"[ci_cascade] Could not get local clone: {e}", flush=True)

    if _cwd:
        # Use ratchet — test locally, iterate fast
        from agent.ci.ratchet import run_ratchet

        ratchet_result = await run_ratchet(
            repo_full=repo_full,
            branch=branch,
            cwd=_cwd,
            project_id=project_id,
            project=project,
            phone=phone,
            session_id=session_id,
            failure_logs=failure_logs,
            original_task=original_task,
            github_token=github_token,
            max_iterations=max_retries * 3,  # More iterations since each is fast
            on_status=on_status,
        )

        if ratchet_result.success:
            # Ratchet fixed it locally and pushed. Wait for CI confirmation.
            if on_status:
                await on_status(f"✅ Ratchet fixed in {ratchet_result.iterations} iteration(s). Verifying CI...")

            ci_verify = await wait_for_ci(
                repo_full=repo_full,
                branch=branch,
                commit_sha=ratchet_result.commit_sha,
                github_token=github_token,
            )

            if ci_verify.status == "success":
                return {
                    "ci_passed": True,
                    "attempts": ratchet_result.iterations + 1,
                    "final_sha": ratchet_result.commit_sha,
                    "message": f"✅ CI passed after ratchet fix ({ratchet_result.iterations} iterations)!",
                }
            elif ci_verify.conclusion == "action_required":
                # Ratchet pushed a valid fix, but the new commit's CI is
                # also gated on manual approval. Surface the same gate
                # message as the initial path instead of claiming CI failed.
                _run_url = ci_verify.run_url or "GitHub → Actions tab"
                if on_status:
                    await on_status(
                        "🔒 Ratchet pushed the fix but CI needs manual approval. "
                        f"Approve here: {_run_url}"
                    )
                return {
                    "ci_passed": False,
                    "attempts": ratchet_result.iterations + 1,
                    "final_sha": ratchet_result.commit_sha,
                    "message": (
                        f"Ratchet fixed the code; CI is waiting for manual "
                        f"approval on the new commit. Approve at {_run_url}."
                    ),
                    "action_required": True,
                    "run_url": ci_verify.run_url,
                }
            else:
                # Local test passed but CI still fails (environment difference)
                return {
                    "ci_passed": False,
                    "attempts": ratchet_result.iterations + 1,
                    "final_sha": ratchet_result.commit_sha,
                    "message": "⚠️ Ratchet fix passed locally but CI still failing. Possible environment mismatch.",
                }

        else:
            return {
                "ci_passed": False,
                "attempts": ratchet_result.iterations,
                "final_sha": current_sha,
                "message": f"❌ Ratchet could not fix after {ratchet_result.iterations} iterations.\n{ratchet_result.message}",
            }

    else:
        # No local clone — fall back to old blind fix
        print("[ci_cascade] No local clone available, falling back to blind fix", flush=True)
        fix_result = await attempt_ci_fix(
            repo_full=repo_full, branch=branch,
            project_id=project_id, project=project,
            phone=phone, session_id=session_id,
            failure_logs=failure_logs, original_task=original_task,
            github_token=github_token, attempt=1,
        )

        if not fix_result["ok"]:
            return {
                "ci_passed": False,
                "attempts": 1,
                "final_sha": current_sha,
                "message": f"❌ Could not auto-fix: {fix_result['message']}",
            }

        current_sha = fix_result.get("commit_sha", current_sha)

        # Wait for CI on the blind fix
        ci_retry = await wait_for_ci(
            repo_full=repo_full, branch=branch,
            commit_sha=current_sha, github_token=github_token,
        )

        return {
            "ci_passed": ci_retry.status == "success",
            "attempts": 2,
            "final_sha": current_sha,
            "message": "✅ CI passed after fix!" if ci_retry.status == "success" else "❌ CI still failing after blind fix.",
        }
