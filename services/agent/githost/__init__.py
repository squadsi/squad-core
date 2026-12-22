"""githost/ — where repositories live and how pull requests are opened.

Squad clones a project's repos, pushes a work branch and opens a pull
request. By default that is GitHub (a GitHub App or a token). For CI and
offline runs a LOCAL git host is built in: bare repositories on disk, pull
requests as JSON records next to them — no network, no GitHub account.

    SQ_GIT_HOST=github   (default) — GitHub REST + https clone URLs
    SQ_GIT_HOST=local    — SQ_LOCAL_GIT_ROOT=/path/to/bare/repos
                           (<root>/<owner>/<repo>.git; PRs in <repo>.git/squad/prs.json)

Call sites ask `githost.current()`; GitHub-only code paths (checks, reviews,
webhooks) stay where they are and simply see no GitHub PR on a local host.
"""
from __future__ import annotations

import os

from githost.base import GitHost, PullRequest

_CACHE: dict[str, GitHost] = {}


def current() -> GitHost:
    kind = (os.getenv("SQ_GIT_HOST", "github") or "github").strip().lower()
    root = os.getenv("SQ_LOCAL_GIT_ROOT", "")
    key = f"{kind}:{root}"
    if key not in _CACHE:
        if kind == "local":
            from githost.local import LocalGitHost  # noqa: PLC0415
            _CACHE[key] = LocalGitHost(root)
            from githost import rest_shim  # noqa: PLC0415 — GitHub-shaped calls answered by the local host
            rest_shim.install()
        else:
            from githost.github import GitHubHost  # noqa: PLC0415
            _CACHE[key] = GitHubHost()
    return _CACHE[key]


def is_local() -> bool:
    """SQ_GIT_HOST=local — no CI ever runs on this host's pull requests (pytest #14853 run 2 waited 12.5 min)."""
    return (os.getenv("SQ_GIT_HOST", "github") or "github").strip().lower() == "local"


def auth_clone_url(repo_full: str, token: str = "") -> str:
    """The URL to clone / push repo_full on the current host (GitHub: token URL; local: file://)."""
    return current().clone_url(repo_full, token)


async def open_pr_url(repo_full: str, head: str, base: str, title: str, body: str, draft: bool) -> str | None:
    """Open (or find) a pull request on the current host; its URL or None."""
    pr = await current().open_pull_request(repo_full, head=head, base=base, title=title, body=body, draft=draft)
    return pr.url if pr else None


__all__ = ["GitHost", "PullRequest", "auth_clone_url", "current", "is_local", "open_pr_url"]
