"""
preview.py — Live Preview Loop

Flow:
  1. Executor creates PR
  2. Vercel/Netlify/Railway deploys preview automatically
  3. GitHub sends webhook (deployment_status or issue_comment)
     or: poll_vercel_for_branch queries Vercel API directly after PR
  4. We detect preview URL and send it to the requester via WhatsApp
  5. Requester tests and replies with checkmark or X {feedback}
  6. Checkmark → auto-merge PR | X → re-open to agent with feedback
"""
import asyncio
import json
import os
import re
from datetime import datetime, timezone

import httpx

import channels as _channels
from approval.queue import _load as load_queue
from approval.queue import get_request, update_field, update_status
from identity.github_token import get_github_token

GITHUB_TOKEN = get_github_token()

# ── Known preview bot patterns ─────────────────────────────────────────
PREVIEW_BOTS  = {"vercel[bot]", "netlify[bot]", "railway[bot]", "render[bot]", "github-actions[bot]"}
URL_PATTERN   = re.compile(r'https?://[^\s\)\"\'<>]+', re.IGNORECASE)
PREVIEW_HINTS = ["preview", "deployment", "deployed", "live at", "preview url", "visit the resulting deployment"]

# ── Queue helpers ──────────────────────────────────────────────────────
def find_request_by_branch(branch_name: str) -> dict | None:
    """Returns the request associated with a specific branch."""
    queue = load_queue()
    for req in queue.values():
        changes = _extract_changes(req)
        if changes.get("branch_name") == branch_name:
            return req
    return None


def find_request_by_pr_url(pr_url: str) -> dict | None:
    """Returns the request associated with a PR URL."""
    queue = load_queue()
    for req in queue.values():
        result = req.get("result", {})
        if result.get("pr_url") == pr_url:
            return req
        # Also check the payload
        changes = _extract_changes(req)
        if changes.get("pr_url") == pr_url:
            return req
    return None


def set_preview_url(rid: str, preview_url: str):
    """Saves the preview URL in the request and sets pending_preview=True."""
    update_field(rid, preview_url=preview_url, pending_preview=True,
                 preview_sent_at=datetime.now(timezone.utc).isoformat())


def get_pending_preview(phone: str) -> dict | None:
    """Returns the request awaiting user confirmation on the preview."""
    from identity.resolver import canonical_phone
    from identity.resolver import load_json as _lj
    _canon_phone = canonical_phone(phone)

    # Build set of all possible phones for this user (phone + @lid aliases)
    _user_phones = {phone, _canon_phone}
    try:
        _users = _lj("users")
        # Add any user with the same name or pointing to the same base phone
        _base_user = _users.get(_canon_phone, {})
        for _k, _v in _users.items():
            if _v.get("phone") == _canon_phone or _v.get("phone") == phone:
                _user_phones.add(_k)
            # If they have the same name and role → same person
            if (_v.get("name") == _base_user.get("name") and
                    _v.get("role") == _base_user.get("role") and
                    _base_user.get("name")):
                _user_phones.add(_k)
    except Exception:
        pass

    queue = load_queue()
    for req in queue.values():
        _payload = req.get("payload") or {}
        if _payload.get("pending_preview") and req.get("requester") in _user_phones:
            return req
    return None


def clear_pending_preview(rid: str):
    """Clears the pending preview state after response."""
    update_field(rid, pending_preview=False)


def _extract_changes(req: dict) -> dict:
    """Extracts changes dict from the request."""
    try:
        raw = req.get("payload", {}).get("changes_json", "{}")
        return json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return {}


# ── Preview URL extraction ──────────────────────────────────────────────
def extract_preview_url(text: str, author: str = "") -> str | None:
    """
    Extracts preview URL from GitHub comment text.
    Handles Vercel/Netlify/Railway/Render.
    """
    # Check if text mentions deployment/preview
    text_lower = text.lower()
    is_deployment_msg = any(hint in text_lower for hint in PREVIEW_HINTS)

    # Check the author (known bot or deployment message)
    is_bot = any(bot in author.lower() for bot in PREVIEW_BOTS)

    if not is_deployment_msg and not is_bot:
        return None

    # Extract first suitable URL
    urls = URL_PATTERN.findall(text)
    for url in urls:
        # Skip GitHub URLs themselves — we want the external preview URL
        if "github.com" in url:
            continue
        # Skip some static assets
        if any(ext in url for ext in [".png", ".jpg", ".svg", ".ico"]):
            continue
        # First external URL = the preview URL
        return url.rstrip(")")

    return None


# ── GitHub API helpers ──────────────────────────────────────────────────
async def get_pr_for_branch(full_repo: str, branch: str) -> dict | None:
    """Gets the open PR for a specific branch."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                f"https://api.github.com/repos/{full_repo}/pulls",
                params={"head": f"{full_repo.split('/')[0]}:{branch}", "state": "open"},
                headers={"Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"},
            )
            prs = r.json()
            return prs[0] if prs else None
    except Exception as e:
        print(f"[preview] get_pr error: {e}")
        return None


async def sensitive_deploy_merge_block(full_repo: str, pr_number: int) -> list[str] | None:
    """Sensitive deploy/CI/infra files in the PR ([] = safe to merge; None =
    unknown → do NOT merge). Such a PR must be reviewed + merged by a human on
    GitHub — even when a super-admin requested the files (2026-09-08 incident)."""
    from security.superadmin_deploy import pr_sensitive_deploy_files
    return await pr_sensitive_deploy_files(full_repo, pr_number, GITHUB_TOKEN)


async def merge_pr(full_repo: str, pr_number: int, commit_message: str = "") -> bool:
    """Merges the PR via GitHub API. Refuses (False) when the PR carries
    sensitive deploy/CI/infra files or its file list can't be read."""
    _blocked = await sensitive_deploy_merge_block(full_repo, pr_number)
    if _blocked is None or _blocked:
        from security.superadmin_deploy import log_merge_blocked
        log_merge_blocked(full_repo, pr_number, _blocked, via="preview_confirm")
        return False
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.put(
                f"https://api.github.com/repos/{full_repo}/pulls/{pr_number}/merge",
                headers={"Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"},
                json={
                    "commit_title": commit_message or "Merge: fix confirmed by requester via Squad",
                    "merge_method": "squash",
                },
            )
            return r.status_code == 200
    except Exception as e:
        print(f"[preview] merge_pr error: {e}")
        return False


# ── WhatsApp notification ───────────────────────────────────────────────
async def send_preview_notification(phone: str, rid: str, preview_url: str,
                                     action: str, project_id: str):
    """Sends a message to the requester with the preview URL."""
    msg = (
        f"🚀 *Your fix is live — test it now!*\n\n"
        f"Fix: {action}\n"
        f"Project: {project_id}\n\n"
        f"🔗 Preview: {preview_url}\n\n"
        f"Test it and reply:\n"
        f"✅ — fix works, merge it\n"
        f"❌ {rid} — something's wrong (add details)"
    )
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            await _channels.legacy_post("send", json={"to": phone, "message": msg})
    except Exception as e:
        print(f"[preview] send error: {e}")


# ── Main handlers ───────────────────────────────────────────────────────
async def handle_deployment_status(payload: dict):
    """
    Receives deployment_status webhook from GitHub.
    Triggered when Vercel/Netlify/Railway succeeds in building the preview.
    """
    deployment  = payload.get("deployment", {})
    state       = payload.get("state", "")           # success | failure | pending
    env_url     = payload.get("target_url") or payload.get("environment_url", "")
    environment = deployment.get("environment", "")  # Preview | Production | staging
    branch      = deployment.get("ref", "").replace("refs/heads/", "")
    repo        = payload.get("repository", {}).get("full_name", "")

    # We only care about successful preview environments
    is_preview = any(w in environment.lower() for w in ["preview", "staging", "pr-", "deploy-preview"])
    is_production = environment.lower() in ("production", "prod")

    if state != "success" or not env_url:
        return

    # Production deploy → "went live" notification
    if is_production:
        req = find_request_by_branch(branch)
        if req:
            phone = req.get("requester", "")
            if phone:
                from webhooks.github import _wa_send
                await _wa_send(phone,
                    f"🚀 *The fix is now live on Production!*\n"
                    f"🌐 {env_url or 'Check your site'}"
                )
        return

    if not is_preview:
        return  # Skip other environments

    print(f"[preview] deployment success on {branch}: {env_url}")

    req = find_request_by_branch(branch)
    if not req:
        return

    rid      = req["id"]
    phone    = req.get("requester", "")
    action   = req.get("action", "")
    proj_id  = req.get("project_id", "")

    if not phone:
        return

    set_preview_url(rid, env_url)
    await send_preview_notification(phone, rid, env_url, action, proj_id)


async def handle_issue_comment(payload: dict):
    """
    Receives issue_comment webhook.
    Vercel/Netlify post preview URL as a comment on the PR.
    """
    action  = payload.get("action", "")
    comment = payload.get("comment", {})
    issue   = payload.get("issue", {})
    repo    = payload.get("repository", {}).get("full_name", "")

    if action not in ("created", "edited"):
        return
    if not issue.get("pull_request"):
        return  # Not a PR comment

    author = comment.get("user", {}).get("login", "")
    body   = comment.get("body", "")

    # Extract preview URL
    preview_url = extract_preview_url(body, author)
    if not preview_url:
        return

    # Identify the PR branch from the PR API
    pr_url   = issue.get("pull_request", {}).get("url", "")
    pr_number = issue.get("number")

    # Get the branch from the PR
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                pr_url,
                headers={"Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"},
            )
            pr_data = r.json()
            branch  = pr_data.get("head", {}).get("ref", "")
    except Exception:
        return

    if not branch:
        return

    req = find_request_by_branch(branch)
    if not req:
        return

    rid     = req["id"]
    phone   = req.get("requester", "")
    action_name = req.get("action", "")
    proj_id = req.get("project_id", "")

    if not phone:
        return

    print(f"[preview] found preview URL via comment on {branch}: {preview_url}")
    set_preview_url(rid, preview_url)
    await send_preview_notification(phone, rid, preview_url, action_name, proj_id)


async def handle_preview_confirmed(phone: str, rid: str | None = None) -> dict:
    """
    User sent checkmark — searches for pending preview request and merges.
    rid is optional — if not provided, takes the first pending request for the user.
    """
    if rid:
        req = get_request(rid)
    else:
        req = get_pending_preview(phone)

    if not req:
        return {"reply": "✅ Got it! But I couldn't find a pending preview to confirm."}

    req_id      = req["id"]
    _req_payload = req.get("payload") or {}
    preview_url = _req_payload.get("preview_url", "") or req.get("preview_url", "")
    proj_id     = req.get("project_id", "")
    changes     = _extract_changes(req)
    branch      = changes.get("branch_name", "")
    repo_alias  = changes.get("repo", "")

    # Get the full_repo
    try:
        from identity.resolver import load_json
        projects = load_json("projects")
        full_repo = projects.get(proj_id, {}).get("repos", {}).get(repo_alias, "")
    except Exception:
        full_repo = ""

    # Perform merge
    merged = False
    _deploy_block: list[str] | None = []
    if full_repo and branch:
        pr = await get_pr_for_branch(full_repo, branch)
        if pr:
            _deploy_block = await sensitive_deploy_merge_block(full_repo, pr["number"])
            if _deploy_block == []:
                merged = await merge_pr(full_repo, pr["number"],
                                        f"fix: {req.get('action','')} — confirmed by requester")

    clear_pending_preview(req_id)
    update_status(req_id, "merged" if merged else "preview_confirmed", phone)

    if merged:
        reply = f"🎉 *Merged!* The fix is now in production.\n\nBranch `{branch}` → merged ✅"
    elif _deploy_block is None or _deploy_block:
        reply = (f"✅ Confirmed! This PR touches deploy/CI/infra files, so it is NOT auto-merged — "
                 f"please review and merge it on GitHub: branch `{branch}`")
    else:
        reply = f"✅ Confirmed! Merge it manually: branch `{branch}`\n\nCouldn't auto-merge (check permissions)."

    # ── Request rating after confirmation ─────────────────────────────────────────
    rating_msg = (
        "\n\n━━━━━━━━━━━━━━━\n"
        "⭐ *How was the fix?*\n\n"
        "1 Excellent\n2 Good\n3 Acceptable\n4 Poor"
    )
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            await _channels.legacy_post("send", json={
                "to": phone,
                "message": reply + rating_msg,
            })
        # Save rating task in session
        try:
            from approval.queue import update_field as _uf
            _uf(req_id, **{"pending_rating_task": req_id})
        except Exception:
            pass
        return {"reply": None}  # Message was sent directly
    except Exception:
        return {"reply": reply}


async def handle_preview_rejected(phone: str, feedback: str, rid: str | None = None) -> dict:
    """
    User sent X — saves the feedback and reopens the issue for the agent.
    """
    if rid:
        req = get_request(rid)
    else:
        req = get_pending_preview(phone)

    if not req:
        return {"reply": "❌ Noted. Send me the issue details and I'll fix it."}

    req_id   = req["id"]
    feedback = feedback.strip() or "Fix didn't work as expected."

    clear_pending_preview(req_id)
    update_status(req_id, "preview_rejected", phone, result={"feedback": feedback})

    return {
        "reply": (
            f"❌ Got it — fix didn't work.\n\n"
            f"Feedback: _{feedback}_\n\n"
            f"I'll re-analyze and prepare a new fix. Send me the project context and I'll get started."
        )
    }


# ── Proactive Vercel polling ────────────────────────────────────────────
async def poll_vercel_for_branch(
    token: str,
    branch: str,
    rid: str,
    phone: str,
    action: str,
    proj_id: str,
    wa_send_fn=None,
    channel: str = "web",
    chat_id: str = None,
):
    """
    After PR is created, queries Vercel API about branch deployment
    until it becomes READY, then sends preview URL to user and asks for confirmation.

    Runs in background — max 5 minutes.
    """
    max_attempts = 20   # 20 * 15s = 5 min
    delay_sec    = 15
    VERCEL_API   = "https://api.vercel.com/v6/deployments"
    headers      = {"Authorization": f"Bearer {token}"}

    print(f"[preview:vercel_poll] started branch={branch} proj={proj_id}")

    for attempt in range(max_attempts):
        await asyncio.sleep(delay_sec)
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                r = await client.get(
                    VERCEL_API,
                    params={"limit": 5, "meta-githubCommitRef": branch},
                    headers=headers,
                )
                if r.status_code != 200:
                    print(f"[preview:vercel_poll] attempt {attempt}: HTTP {r.status_code}")
                    continue

                deployments = r.json().get("deployments", [])
                for dep in deployments:
                    state   = dep.get("state", "")
                    dep_url = dep.get("url", "")

                    if state == "READY" and dep_url:
                        preview_url = f"https://{dep_url}" if not dep_url.startswith("http") else dep_url
                        print(f"[preview:vercel_poll] READY → {preview_url}")

                        # Save in the queue
                        set_preview_url(rid, preview_url)

                        # Send preview message
                        msg = (
                            f"🚀 *The fix is ready — test it now!*\n\n"
                            f"🔗 Preview: {preview_url}\n\n"
                            f"Test and reply:\n"
                            f"✅ — It's fixed, merge it\n"
                            f"❌ — There's an issue (explain what)"
                        )
                        if wa_send_fn:
                            await wa_send_fn(phone, msg, channel=channel, chat_id=chat_id or phone)
                        else:
                            await send_preview_notification(phone, rid, preview_url, action, proj_id)
                        return

                    elif state == "ERROR":
                        print(f"[preview:vercel_poll] deployment ERROR for branch={branch} — stopping poll")
                        return

        except Exception as e:
            print(f"[preview:vercel_poll] attempt {attempt} error: {e}")

    print(f"[preview:vercel_poll] timeout after {max_attempts} attempts for branch={branch}")
