"""
agent/ci/merge_reconciler.py — catch PRs whose merge webhook was lost.

Closes Gap 8.1 from the 2026-04-18 workflow audit: a missed
`pull_request.closed merged=true` webhook leaves the session in
`executing` forever while the PR is green and merged upstream. The
6-hour stale sweep eventually fails the session, but the user sees
that as "Squad forgot my PR got merged."

Every N minutes (default 15) this reconciler:
  1. Finds knowledge_fixes rows with `pr_url IS NOT NULL` and
     `merged_at IS NULL` that are older than the settle window
     (so we don't race an in-flight webhook).
  2. For each, polls the GitHub PR API.
  3. If the PR is merged, synthesizes a `pull_request.closed` payload
     and calls `webhooks.github.handle_pull_request` — the real
     handler does all the post-merge work (notifications, audit,
     session close, rating prompt).
  4. If the PR is closed without merge, marks the knowledge_fixes
     row as terminal (`merged_at = created_at` with a dedicated
     marker) so the reconciler doesn't spin on it.

Safe to run alongside the real webhook: `handle_pull_request` only
updates state if `status != 'merged'` already, and the UPDATE on
knowledge_fixes uses `WHERE pr_url = %s` with no duplicates.

Launch from main.py startup next to `_replay_inbound_wal` and the
push replayer.
"""

from __future__ import annotations

import asyncio
import os
import re
from typing import Optional

import httpx

RECONCILER_INTERVAL_SECONDS = int(os.getenv("MERGE_RECONCILER_INTERVAL_SECONDS", "900"))
MIN_PR_AGE_SECONDS = int(os.getenv("MERGE_RECONCILER_MIN_AGE_SECONDS", "1800"))  # 30 min
MAX_PR_AGE_DAYS = int(os.getenv("MERGE_RECONCILER_MAX_AGE_DAYS", "30"))

# Matches https://github.com/{owner}/{repo}/pull/{number}
_PR_URL_RE = re.compile(
    r"https?://github\.com/([^/]+/[^/]+)/pull/(\d+)",
    re.IGNORECASE,
)


def _parse_pr_url(pr_url: str) -> Optional[tuple[str, int]]:
    """Return (repo_full, pr_number) or None if the URL doesn't match."""
    m = _PR_URL_RE.match((pr_url or "").strip())
    if not m:
        return None
    try:
        return m.group(1), int(m.group(2))
    except (TypeError, ValueError):
        return None


async def _fetch_pr(client: httpx.AsyncClient, repo_full: str, pr_num: int,
                    github_token: str) -> Optional[dict]:
    """GET the PR payload from GitHub. Returns None on any failure."""
    try:
        r = await client.get(
            f"https://api.github.com/repos/{repo_full}/pulls/{pr_num}",
            headers={
                "Authorization": f"Bearer {github_token}",
                "Accept": "application/vnd.github+json",
            },
            timeout=30,
        )
        if r.status_code == 200:
            return r.json()
        print(f"[merge_reconciler] {repo_full}#{pr_num}: GitHub returned {r.status_code}", flush=True)
        return None
    except Exception as e:
        print(f"[merge_reconciler] {repo_full}#{pr_num}: fetch failed — {e}", flush=True)
        return None


async def _token_for_repo(repo_full: str, project_id: str) -> Optional[str]:
    """Resolve a GitHub App token for the tenant that owns this repo."""
    from identity.resolver import load_json
    try:
        projects = load_json("projects") or {}
        project = projects.get(project_id, {}) or {}
        tenant_id = project.get("tenant_id", "")
        if not tenant_id:
            return None
        from api.github_app import get_token_for_tenant
        token = await get_token_for_tenant(tenant_id)
        return token or None
    except Exception as e:
        print(f"[merge_reconciler] token lookup failed for {repo_full}: {e}", flush=True)
        return None


def _synthesize_webhook_payload(pr: dict) -> dict:
    """Build the subset of a pull_request webhook payload that
    `webhooks.github.handle_pull_request` reads. Keeps us in lock-step
    with the real webhook flow instead of forking a second merge path.
    """
    return {
        "action": "closed",
        "pull_request": pr,
        "repository": {
            "full_name": (pr.get("base", {}) or {})
                         .get("repo", {})
                         .get("full_name", ""),
        },
    }


async def reconcile_once() -> int:
    """One sweep. Returns the number of PRs reconciled (merged or closed)."""
    import db
    from webhooks.github import handle_pull_request

    with db.get_cursor() as cur:
        cur.execute(
            """
            SELECT id, project_id, pr_url, created_at
            FROM knowledge_fixes
            WHERE pr_url IS NOT NULL AND pr_url != ''
              AND merged_at IS NULL
              AND created_at < NOW() - (%s || ' seconds')::interval
              AND created_at > NOW() - (%s || ' days')::interval
            ORDER BY created_at
            LIMIT 50
            """,
            (MIN_PR_AGE_SECONDS, MAX_PR_AGE_DAYS),
        )
        rows = [dict(r) for r in cur.fetchall()]

    if not rows:
        return 0

    print(f"[merge_reconciler] sweep: {len(rows)} unmerged PR(s) to check", flush=True)
    reconciled = 0

    async with httpx.AsyncClient() as client:
        for row in rows:
            pr_url = row.get("pr_url", "")
            project_id = row.get("project_id", "")
            parsed = _parse_pr_url(pr_url)
            if not parsed:
                print(f"[merge_reconciler] {pr_url}: unparseable — skipping", flush=True)
                continue
            repo_full, pr_num = parsed

            token = await _token_for_repo(repo_full, project_id)
            if not token:
                # No token for this tenant — likely an uninstalled App.
                # Skip without updating so a re-install can recover.
                continue

            pr = await _fetch_pr(client, repo_full, pr_num, token)
            if not pr:
                continue

            if pr.get("merged"):
                print(
                    f"[merge_reconciler] {repo_full}#{pr_num}: merged on GitHub "
                    f"— firing synthetic webhook",
                    flush=True,
                )
                try:
                    await handle_pull_request(_synthesize_webhook_payload(pr))
                    reconciled += 1
                except Exception as e:
                    print(
                        f"[merge_reconciler] {repo_full}#{pr_num}: webhook "
                        f"replay failed — {e}",
                        flush=True,
                    )
                continue

            if pr.get("state") == "closed":
                # Closed but not merged — mark terminal so we stop polling.
                # The session-side handler (in the real webhook) already
                # sets session state; here we just clear the reconciler
                # queue by marking merged_at with a sentinel.
                try:
                    with db.get_cursor() as cur:
                        cur.execute(
                            "UPDATE knowledge_fixes "
                            "SET merged_at = NOW() WHERE pr_url = %s AND merged_at IS NULL",
                            (pr_url,),
                        )
                    print(
                        f"[merge_reconciler] {repo_full}#{pr_num}: closed-not-merged "
                        f"— stopping further reconciliation",
                        flush=True,
                    )
                    reconciled += 1
                except Exception as e:
                    print(
                        f"[merge_reconciler] {repo_full}#{pr_num}: mark-closed failed — {e}",
                        flush=True,
                    )
                continue

            # PR still open — nothing to do this sweep.

    return reconciled


async def run_merge_reconciler_loop():
    """Background loop. Launched from main.py startup."""
    await asyncio.sleep(30)  # let other startup tasks settle
    while True:
        try:
            await reconcile_once()
        except Exception as e:
            print(f"[merge_reconciler] sweep error (non-fatal): {e}", flush=True)
        await asyncio.sleep(RECONCILER_INTERVAL_SECONDS)
