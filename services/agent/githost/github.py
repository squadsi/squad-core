"""githost.github — GitHub (REST v3). Clone URLs carry the installation / user token."""
from __future__ import annotations

import httpx

from githost.base import GitHost, PullRequest

_API = "https://api.github.com"


def _hdr(token: str) -> dict:
    h = {"Accept": "application/vnd.github+json"}
    if token:
        h["Authorization"] = f"token {token}"
    return h


def _pr(repo_full: str, j: dict) -> PullRequest:
    return PullRequest(number=int(j.get("number") or 0), url=j.get("html_url") or "", repo=repo_full,
                       head=(j.get("head") or {}).get("ref") or "", base=(j.get("base") or {}).get("ref") or "",
                       title=j.get("title") or "", body=j.get("body") or "", draft=bool(j.get("draft")),
                       state="merged" if j.get("merged_at") else (j.get("state") or "open"),
                       head_sha=(j.get("head") or {}).get("sha") or "")


class GitHubHost(GitHost):
    name = "github"

    def clone_url(self, repo_full: str, token: str = "") -> str:
        if token:
            return f"https://x-access-token:{token}@github.com/{repo_full}.git"
        return f"https://github.com/{repo_full}.git"

    def is_empty(self, repo_full: str, token: str = "") -> bool:
        """GitHub answers 409 «Git Repository is empty.» on /commits of a repo without a commit."""
        try:
            r = httpx.get(f"{_API}/repos/{repo_full}/commits", headers=_hdr(token), params={"per_page": 1},
                          timeout=10)
            return r.status_code == 409
        except httpx.HTTPError as e:
            __import__("observability.logging", fromlist=["get_logger"]).get_logger("githost.github").debug(
                "githost.github.is_empty_failed", repo=repo_full, error=type(e).__name__)
            return False

    async def open_pull_request(self, repo_full: str, *, head: str, base: str, title: str, body: str = "",
                                draft: bool = False, token: str = "") -> PullRequest | None:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{_API}/repos/{repo_full}/pulls", headers=_hdr(token),
                             json={"title": title, "body": body, "head": head, "base": base,
                                   **({"draft": True} if draft else {})})
        return _pr(repo_full, r.json()) if r.status_code == 201 else None

    async def find_open_pull_request(self, repo_full: str, head: str, token: str = "") -> PullRequest | None:
        owner = repo_full.split("/", 1)[0]
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"{_API}/repos/{repo_full}/pulls", headers=_hdr(token),
                            params={"head": f"{owner}:{head}", "state": "open"})
        rows = r.json() if r.status_code == 200 else []
        return _pr(repo_full, rows[0]) if rows else None

    async def get_pull_request(self, repo_full: str, number: int, token: str = "") -> PullRequest | None:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"{_API}/repos/{repo_full}/pulls/{number}", headers=_hdr(token))
        return _pr(repo_full, r.json()) if r.status_code == 200 else None
