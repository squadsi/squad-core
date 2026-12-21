"""v2/empty_repo.py — a repository with no commit yet gets a clear message up front, not a doomed run.

An empty GitHub repo (created without a README) has no branch: Squad cannot start a work branch from it, and the first
branch it pushes becomes the repo's default, so the pull request has no base (pr_base_guard: the doomed self-PR is
skipped and the customer is told at the END, after the whole run). Squad never creates commits or branches on the
customer's default branch itself, so the request is answered at intake instead:

  «📭 squadsi/sandbox has no commits yet, so Squad has nothing to start a branch from and cannot open a pull request.
   Add a first commit on GitHub (for example «Add a README» on the repository page), then send your request again.»

Rule: the request stops when EVERY repo of the requester's projects is empty, or when the request names a project /
repo that is empty. Other requests go on (an unrelated empty repo never blocks work elsewhere). A repo seen with
commits is cached for 10 minutes (it never becomes empty again); an empty one is re-checked on every request.
Never raises: on any error the request goes on as before.
"""
from __future__ import annotations

import asyncio
import re
import time
from typing import Optional

from observability.logging import get_logger

log = get_logger("squad.empty_repo")

_HAS_COMMITS: dict = {}          # repo_full -> ts seen non-empty
_TTL_S = 600.0
_GH = re.compile(r"^(?:https?://github\.com/|git@github\.com:)", re.I)


def repo_full(v: object) -> str:
    """'owner/name' from a projects.repos value (full name, https / ssh URL)."""
    s = _GH.sub("", str(v or "").strip()).rstrip("/")
    s = s[:-4] if s.endswith(".git") else s
    return s if re.fullmatch(r"[\w.-]+/[\w.-]+", s) else ""


def repos_of(projects: Optional[dict]) -> list:
    """[(project name, repo_full)] of every repo of the projects."""
    out = []
    for pid, p in (projects or {}).items():
        p = p or {}
        repos = p.get("repos") or {}
        vals = repos.values() if isinstance(repos, dict) else (repos if isinstance(repos, list) else [])
        for v in vals:
            rf = repo_full(v)
            if rf:
                out.append((str(p.get("name") or pid), rf))
    return out


def _token(tenant_id: str, rf: str) -> str:
    try:
        from identity.github_token import get_github_token  # noqa: PLC0415
        return get_github_token(tenant_id, rf) or ""
    except Exception as e:  # noqa: BLE001
        log.debug("empty_repo.token_failed", error=type(e).__name__)
        return ""


def find_empty(pairs: list, tenant_id: str = "", host=None) -> list:
    """The repo_full names among pairs that have no commit yet. Sync (one light API call per unknown repo)."""
    if host is None:
        import githost  # noqa: PLC0415
        host = githost.current()
    now = time.time()
    out = []
    for _name, rf in pairs:
        if now - _HAS_COMMITS.get(rf, 0.0) < _TTL_S:
            continue
        try:
            empty = bool(host.is_empty(rf, _token(tenant_id, rf) if host.name == "github" else ""))
        except Exception as e:  # noqa: BLE001
            log.debug("empty_repo.check_failed", repo=rf, error=type(e).__name__)
            empty = False
        if empty:
            out.append(rf)
        else:
            _HAS_COMMITS[rf] = now
    return out


def notice(repos: list, lang: str = "en") -> str:
    """PURE. The requester's message for the empty repos."""
    names = ", ".join(dict.fromkeys(repos))
    if str(lang or "").lower().startswith("ar"):
        return (f"📭 المستودع {names} ما فيه أي commit لسا، فما في فرع يبدأ منه Squad وما بيقدر يفتح pull request.\n"
                "أضف أول commit على GitHub (مثلاً «Add a README» من صفحة المستودع)، وبعدين ابعت طلبك من جديد.")
    plural = len(dict.fromkeys(repos)) > 1
    return (f"📭 {names} {'have' if plural else 'has'} no commits yet, so Squad has nothing to start a branch from and "
            "cannot open a pull request.\n"
            "Add a first commit on GitHub (for example «Add a README» on the repository page), then send your request "
            "again.")


def blocking(pairs: list, empty: list, text: str) -> list:
    """PURE. The empty repos that stop this request: all of them when every repo is empty, else the empty ones the
    request names (by project or repo name)."""
    if not empty:
        return []
    if len({rf for _, rf in pairs}) == len(set(empty)):
        return list(dict.fromkeys(empty))
    low = str(text or "").lower()
    named = []
    for name, rf in pairs:
        if rf in empty and any(re.search(r"(?<![\w.-])" + re.escape(w.lower()) + r"(?![\w-])", low)
                               for w in (name, rf, rf.split("/")[-1]) if w):
            named.append(rf)
    return list(dict.fromkeys(named))


def onboarding(repos: Optional[dict], tenant_id: str = "") -> dict:
    """POST /api/projects: {'empty_repos': [...], 'empty_repo_hint': '…'} for the new project's repos that have no
    commit yet ({} otherwise) — the operator learns it at setup, not after the first request. Never raises."""
    try:
        pairs = repos_of({"new": {"name": "new", "repos": repos or {}}})
        empty = find_empty(pairs, tenant_id) if pairs else []
        return {"empty_repos": empty, "empty_repo_hint": notice(empty)} if empty else {}
    except Exception as e:  # noqa: BLE001
        log.warning("empty_repo.onboarding_failed", error=type(e).__name__)
        return {}


async def gate(projects: Optional[dict], text: str, tenant_id: str = "", lang: str = "en") -> str:
    """The message that answers a request on an empty repo ('' = go on). Never raises."""
    try:
        pairs = repos_of(projects)
        if not pairs:
            return ""
        empty = await asyncio.to_thread(find_empty, pairs, tenant_id)
        stop = blocking(pairs, empty, text)
        if not stop:
            return ""
        log.warning("empty_repo.request_stopped", repos=stop[:5])
        return notice(stop, lang)
    except Exception as e:  # noqa: BLE001
        log.warning("empty_repo.gate_failed", error=type(e).__name__)
        return ""


__all__ = ["blocking", "find_empty", "gate", "notice", "onboarding", "repo_full", "repos_of"]
