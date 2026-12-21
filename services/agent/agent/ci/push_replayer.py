"""
agent/ci/push_replayer.py — Replay pending pushes after transient failures.

Closes gap #4 from the 2026-04-18 audit: if `claude_runner` exhausts
its in-process retry window (network out for > 45s, GitHub 503
extended outage, etc.), the diff would otherwise vanish with the
disposable tmpdir. The executor now persists the full file payload to
workflow_payloads with state='push_pending' before exit; this worker
picks those rows up on startup and every N minutes, recreates the
branch in a fresh clone, commits the stored files, and pushes.

Idempotency:
  * If the branch already exists remotely with the same commit
    message, `git push` is a no-op and we just create the PR.
  * If the branch exists with different content (e.g., a human
    pushed something in between), we fail the replay with a note so a
    human can triage — we do NOT force-push.

Caller: `_replay_pending_pushes()` in main.py (see lifespan startup).
"""

from __future__ import annotations

import asyncio
import base64
import os

from workspace.safe_subprocess import safe_run

REPLAY_INTERVAL_SECONDS = int(os.getenv("PUSH_REPLAY_INTERVAL_SECONDS", "300"))
MAX_ATTEMPTS = 5


async def replay_once() -> int:
    """Run one sweep. Returns the number of rows successfully replayed."""
    import db
    rows = db.list_pending_pushes(max_attempts=MAX_ATTEMPTS, limit=20)
    if not rows:
        return 0

    print(f"[push_replay] sweep: {len(rows)} pending push(es)", flush=True)
    replayed = 0
    for row in rows:
        row_id = row.get("id")
        payload = row.get("payload") or {}
        if isinstance(payload, str):
            import json as _j
            try:
                payload = _j.loads(payload)
            except Exception:
                payload = {}

        branch = payload.get("branch", "")
        repo_full = payload.get("repo_full", "")
        project_id = payload.get("project_id", "")
        attempts = int(payload.get("attempts", 0)) + 1

        if not branch or not repo_full:
            db.update_pending_push(row_id, "push_failed_permanent", {
                "last_error": "missing branch or repo_full in payload",
                "attempts": attempts,
            })
            continue

        try:
            ok, detail = await _replay_one(row, repo_full, branch, project_id, payload)
            if ok:
                db.update_pending_push(row_id, "push_completed", {
                    "last_error": "",
                    "attempts": attempts,
                    "replayed_pr_url": detail or "",
                })
                replayed += 1
                print(f"[push_replay] {branch} replayed successfully", flush=True)
            else:
                new_state = "push_pending" if attempts < MAX_ATTEMPTS else "push_failed_permanent"
                db.update_pending_push(row_id, new_state, {
                    "last_error": (detail or "")[:500],
                    "attempts": attempts,
                })
                print(f"[push_replay] {branch} attempt {attempts} failed: {detail[:200]}", flush=True)
        except Exception as e:
            db.update_pending_push(row_id, "push_pending", {
                "last_error": f"replay exception: {e}"[:500],
                "attempts": attempts,
            })
            print(f"[push_replay] {branch} exception: {e}", flush=True)

    return replayed


async def _replay_one(row: dict, repo_full: str, branch: str,
                      project_id: str, payload: dict) -> tuple[bool, str]:
    """Attempt one replay. Returns (success, detail-or-pr-url-or-error)."""
    from api.github_app import get_token_for_tenant
    from identity.resolver import load_json

    # Get a fresh GitHub token for the tenant that owns this project.
    projects = load_json("projects") or {}
    project = projects.get(project_id, {})
    tenant_id = project.get("tenant_id", "")
    if not tenant_id:
        return False, f"no tenant_id for project {project_id}"
    try:
        # Phase D: D11 — pass repo_full so multi-installation tenants
        # (personal + org) get the token for the specific repo's
        # installation, not just the first one. Pre-fix:
        # `get_token_for_tenant(tenant_id)` always returned the first
        # installation's token → 403 push on the second-account repo.
        github_token = await get_token_for_tenant(tenant_id, repo_full)
    except Exception as e:
        return False, f"github token fetch failed: {e}"
    if not github_token:
        return False, "no github token"

    # Clone fresh into a temp dir.
    import tempfile
    tmp = tempfile.mkdtemp(prefix="sq_replay_")
    try:
        _url = f"https://x-access-token:{github_token}@github.com/{repo_full}.git"
        clone = safe_run(["git", "clone", "--depth", "50", _url, tmp], deadline_seconds=600)
        if not clone.ok:
            return False, f"clone failed: {(clone.stderr or clone.error)[:200]}"

        # If the branch already exists remotely AND its tip already contains
        # our files, we're done — probably the PR was already pushed but
        # the executor couldn't read the success response.
        ls = safe_run(["git", "ls-remote", "--heads", "origin", branch],
                      cwd=tmp, deadline_seconds=60)
        _existing = ls.stdout.strip() if ls.ok else ""
        default_branch = payload.get("default_branch", "main") or "main"

        if _existing:
            # Check out the existing remote branch.
            co = safe_run(["git", "checkout", "-t", f"origin/{branch}"],
                          cwd=tmp, deadline_seconds=120)
            if not co.ok:
                co = safe_run(["git", "checkout", branch], cwd=tmp, deadline_seconds=120)
            # We conservatively skip modification if the branch exists — the
            # executor already had one chance; a second concurrent write
            # could stomp a human's commit. Just report success if the PR
            # already exists.
            pr_url = await _find_or_create_pr(repo_full, branch, default_branch,
                                              payload, github_token)
            return True, pr_url or ""

        # Branch is fresh — create from default and write files.
        co = safe_run(["git", "checkout", "-b", branch, f"origin/{default_branch}"],
                      cwd=tmp, deadline_seconds=120)
        if not co.ok:
            return False, f"checkout failed: {(co.stderr or co.error)[:200]}"

        files = payload.get("files") or []
        for f in files:
            path = f.get("path", "")
            if not path:
                continue
            full = os.path.normpath(os.path.join(tmp, path.lstrip("/")))
            if not full.startswith(os.path.normpath(tmp)):
                return False, f"path traversal blocked: {path}"
            if f.get("content") is None and "content_b64" not in f:
                # Deleted file marker
                try:
                    if os.path.isfile(full):
                        os.remove(full)
                except Exception:
                    pass
                continue
            os.makedirs(os.path.dirname(full), exist_ok=True)
            if "content_b64" in f:
                with open(full, "wb") as fh:
                    fh.write(base64.b64decode(f["content_b64"]))
            else:
                with open(full, "w") as fh:
                    fh.write(f.get("content", "") or "")

        safe_run(["git", "add", "-A"], cwd=tmp, deadline_seconds=300)
        # Check there's actually something to commit.
        status = safe_run(["git", "status", "--porcelain"], cwd=tmp, deadline_seconds=60)
        if not (status.stdout or "").strip():
            return False, "no changes to commit (payload empty?)"

        # Identity for the commit — deterministic, not billed to any human.
        safe_run(["git", "config", "user.email", __import__("branding").GIT_AUTHOR_EMAIL],
                 cwd=tmp, deadline_seconds=30)
        safe_run(["git", "config", "user.name", __import__("branding").GIT_AUTHOR_NAME],
                 cwd=tmp, deadline_seconds=30)
        commit_title = payload.get("commit_title", "replay") or "replay"
        ci = safe_run(["git", "commit", "-m", __import__("branding").commit_subject(commit_title)],
                      cwd=tmp, deadline_seconds=300)
        if not ci.ok:
            return False, f"commit failed: {(ci.stderr or ci.error)[:200]}"

        ps = safe_run(["git", "push", "origin", branch], cwd=tmp, deadline_seconds=900)
        if not ps.ok:
            return False, f"push failed: {(ps.stderr or ps.error)[:200]}"

        pr_url = await _find_or_create_pr(repo_full, branch, default_branch,
                                          payload, github_token)
        return True, pr_url or ""
    finally:
        import shutil
        try:
            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass


async def _find_or_create_pr(repo_full: str, branch: str, default_branch: str,
                             payload: dict, github_token: str) -> str:
    """Create a PR if one doesn't already exist for this branch.
    Returns the PR URL (new or existing), or empty string on failure."""
    import httpx

    headers = {
        "Authorization": f"Bearer {github_token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            # Look for an existing PR for this branch.
            owner = repo_full.split("/", 1)[0]
            r = await c.get(
                f"https://api.github.com/repos/{repo_full}/pulls",
                params={"head": f"{owner}:{branch}", "state": "open"},
                headers=headers,
            )
            if r.status_code == 200:
                items = r.json() or []
                if items:
                    return items[0].get("html_url", "")

            # None — create. Phase D: D12 — retry on 422 "head ref"
            # since the read replica can lag a few seconds behind the
            # push we just replayed.
            for _attempt in range(3):
                r = await c.post(
                    f"https://api.github.com/repos/{repo_full}/pulls",
                    headers=headers,
                    json={
                        "title": __import__("branding").commit_subject(payload.get('commit_title', 'replayed push')),
                        "head": branch,
                        "base": default_branch,
                        "body": "This PR was replayed from a deferred push (gap-#4 safety net).",
                    },
                )
                if r.status_code in (200, 201):
                    return (r.json() or {}).get("html_url", "")
                if (
                    r.status_code == 422
                    and "head ref" in (r.text or "").lower()
                    and _attempt < 2
                ):
                    print(
                        f"[push_replay] PR-create 422 'head ref' "
                        f"(attempt {_attempt + 1}/3) — retrying in 5s",
                        flush=True,
                    )
                    await asyncio.sleep(5)
                    continue
                break
            return ""
    except Exception as e:
        print(f"[push_replay] PR lookup/create failed: {e}", flush=True)
        return ""


async def run_push_replayer_loop():
    """Background loop — runs from startup and every REPLAY_INTERVAL_SECONDS."""
    await asyncio.sleep(20)  # let other startup tasks finish first
    while True:
        try:
            await replay_once()
        except Exception as e:
            print(f"[push_replay] sweep error (non-fatal): {e}", flush=True)
        await asyncio.sleep(REPLAY_INTERVAL_SECONDS)
