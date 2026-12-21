"""workspace/branch_resolver.py — ONE answer to "which branch do we clone?".

2026-11-01 (Acme ini_677e5dfb8a, goal 1 / milestone 52): every step merged,
then the end-of-goal real run failed every 5 min with
``clone Acme/acmev1@main failed: Remote branch main not found``.
Squad's project rows said default_branch='main' for V1 / Main App / Landing,
but GitHub's defaults are newversion / review / master. Each clone site picked
its own branch (goal_run, runtime_diag, route_truth, the preflight diff base, the
bug reproducer, the indexer, local_repo's retry) and only some fell back to the
real default.

Rule (used by every site):
  * the configured branch, when it exists on GitHub;
  * else the repo's GitHub default branch (cached 1 h);
  * when we fell back: log clone_branch_fallback and HEAL the project row
    (projects.default_branch + a matching repos entry branch) to the real
    default, with one project.default_branch_healed audit_log row
;
  * unknown (GitHub unreachable) -> the configured branch (callers keep their
    own branch-not-found retry, see is_missing_branch_error).
Never raises.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger(__name__)

_GH = "https://api.github.com"
_DEFAULT_TTL_S = 3600
_EXISTS_TTL_S = 600
_lock = threading.Lock()
_default_cache: dict[str, tuple[str, float]] = {}
_exists_cache: dict[tuple[str, str], tuple[bool, float]] = {}

_MISSING_MARKERS = ("remote branch", "not found in upstream", "couldn't find remote ref")


def is_missing_branch_error(stderr: str) -> bool:
    """git clone/fetch stderr says the requested branch does not exist."""
    s = (stderr or "").lower()
    return any(m in s for m in _MISSING_MARKERS)


def _slug(repo: str) -> str:
    s = (repo or "").strip()
    if s.startswith("git@github.com:"):
        s = s[len("git@github.com:"):]
    elif "github.com/" in s:
        s = s.split("github.com/", 1)[1]
    if s.endswith(".git"):
        s = s[:-4]
    return s.strip("/")


def _token(repo_full: str, token: Optional[str]) -> str:
    if token:
        return token
    try:
        from identity.github_token import get_github_token_for_repo  # noqa: PLC0415
        return get_github_token_for_repo(repo_full) or ""
    except Exception as e:  # noqa: BLE001
        log.debug("clone_branch_token_failed", repo=repo_full, error=type(e).__name__)
        return ""


def _get(url: str, token: str, http=None):
    hdr = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        hdr["Authorization"] = "token " + token
    if http is not None:
        return http.get(url, headers=hdr)
    import httpx  # noqa: PLC0415
    with httpx.Client(timeout=10, follow_redirects=True) as c:
        return c.get(url, headers=hdr)


def invalidate(repo_full: str) -> None:
    repo_full = _slug(repo_full)
    with _lock:
        _default_cache.pop(repo_full, None)
        for k in [k for k in _exists_cache if k[0] == repo_full]:
            _exists_cache.pop(k, None)


def github_default_branch(repo_full: str, token: Optional[str] = None, *, http=None) -> str:
    """The repo's GitHub default branch ('' when unknown). Cached 1 h."""
    repo_full = _slug(repo_full)
    if "/" not in repo_full:
        return ""
    now = time.time()
    with _lock:
        hit = _default_cache.get(repo_full)
        if hit and hit[1] > now and hit[0]:
            return hit[0]
    try:
        r = _get(f"{_GH}/repos/{repo_full}", _token(repo_full, token), http)
        if r.status_code == 200:
            d = ((r.json() or {}).get("default_branch") or "").strip()
            if d:
                with _lock:
                    _default_cache[repo_full] = (d, now + _DEFAULT_TTL_S)
                return d
        log.warning("clone_branch_default_lookup_http", repo=repo_full, status=r.status_code)
    except Exception as e:  # noqa: BLE001
        log.warning("clone_branch_default_lookup_failed", repo=repo_full,
                    error=f"{type(e).__name__}: {str(e)[:160]}")
    return ""


def branch_exists(repo_full: str, branch: str, token: Optional[str] = None, *,
                  http=None) -> Optional[bool]:
    """True / False from GitHub; None when it could not be asked. Cached 10 min."""
    repo_full = _slug(repo_full)
    if not (repo_full and branch):
        return None
    now = time.time()
    key = (repo_full, branch)
    with _lock:
        hit = _exists_cache.get(key)
        if hit and hit[1] > now:
            return hit[0]
    try:
        from urllib.parse import quote  # noqa: PLC0415
        r = _get(f"{_GH}/repos/{repo_full}/branches/{quote(branch, safe='')}",
                 _token(repo_full, token), http)
        if r.status_code in (200, 404):
            ok = r.status_code == 200
            with _lock:
                _exists_cache[key] = (ok, now + _EXISTS_TTL_S)
            return ok
    except Exception as e:  # noqa: BLE001
        log.warning("clone_branch_exists_failed", repo=repo_full, branch=branch,
                    error=f"{type(e).__name__}: {str(e)[:160]}")
    return None


def _entry_url(v: Any) -> str:
    if isinstance(v, dict):
        return str(v.get("url") or v.get("full_repo") or "")
    return str(v or "")


def heal_project_branch(project_id: str, repo_full: str, old: str, new: str, *,
                        db_mod=None) -> bool:
    """Point the project's stored branch at the repo's real default branch.

    Only when the stored value still equals the branch that was missing (a
    concurrent operator edit wins) and only for the project's primary repo (the
    one projects.default_branch column is per project). A matching
    repos[alias] = {"url", "branch"} entry is healed too. One audit row."""
    if not (project_id and new and new != old):
        return False
    repo_full = _slug(repo_full)
    try:
        if db_mod is None:
            import db as db_mod  # noqa: PLC0415
        row = db_mod.fetch_one(
            "SELECT id, tenant_id, repos, default_branch FROM projects WHERE id = %s",
            (project_id,))
        if not row:
            return False
        repos = row.get("repos")
        if isinstance(repos, str):
            try:
                repos = json.loads(repos)
            except ValueError as e:
                log.warning("clone_branch_heal_bad_repos_json", project_id=project_id, error=str(e)[:80])
                repos = {}
        repos = dict(repos) if isinstance(repos, dict) else {}
        names = []
        changed_repos = False
        for alias, v in list(repos.items()):
            slug = _slug(_entry_url(v))
            names.append(slug)
            if isinstance(v, dict) and slug == repo_full and v.get("branch") == old:
                repos[alias] = {**v, "branch": new}
                changed_repos = True
        stored = (row.get("default_branch") or "").strip() or "main"
        heal_col = stored == (old or "main") and bool(names) and names[0] == repo_full
        if not (heal_col or changed_repos):
            return False
        sets, params = [], []
        if heal_col:
            sets.append("default_branch = %s")
            params.append(new)
        if changed_repos:
            sets.append("repos = %s::jsonb")
            params.append(json.dumps(repos))
        upd = db_mod.fetch_one(
            f"UPDATE projects SET {', '.join(sets)} WHERE id = %s "
            "AND COALESCE(NULLIF(default_branch, ''), 'main') = %s RETURNING id",
            (*params, project_id, stored))
        if not upd:
            return False
        try:
            from security import audit  # noqa: PLC0415
            audit.record("project.default_branch_healed", tenant_id=row.get("tenant_id") or "",
                         target=project_id, project_id=project_id,
                         details={"repo": repo_full, "from": old, "to": new,
                                  "column": heal_col, "repos_entry": changed_repos,
                                  "source": "github_default_branch",
                                  "reason": f"configured branch '{old}' does not exist on GitHub"})
        except Exception as e:  # noqa: BLE001
            log.warning("clone_branch_heal_audit_failed", error=str(e)[:160])
        log.info("clone_branch_healed", project_id=project_id, repo=repo_full, old=old, new=new)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("clone_branch_heal_failed", project_id=project_id, repo=repo_full,
                    error=f"{type(e).__name__}: {str(e)[:200]}")
        return False


def resolve_clone_branch(repo_full: str, configured: Optional[str], *,
                         token: Optional[str] = None, project_id: str = "",
                         site: str = "", http=None, db_mod=None) -> str:
    """The branch to clone / diff against for repo_full. Never raises.

    configured exists -> configured; else GitHub default (+ heal the project);
    unknown -> configured, else the default, else 'main'."""
    try:
        repo_full = _slug(repo_full)
        want = (configured or "").strip()
        tok = _token(repo_full, token) if repo_full else ""
        if want:
            ok = branch_exists(repo_full, want, tok, http=http)
            if ok is True or ok is None:
                return want
        real = github_default_branch(repo_full, tok, http=http)
        if not real:
            return want or "main"
        if want and real != want:
            log.warning("clone_branch_fallback", repo=repo_full, configured=want, default=real,
                        project_id=project_id or "", site=site or "")
            if project_id:
                heal_project_branch(project_id, repo_full, want, real, db_mod=db_mod)
        return real
    except Exception as e:  # noqa: BLE001
        log.warning("clone_branch_resolve_failed", repo=str(repo_full)[:120],
                    error=f"{type(e).__name__}: {str(e)[:160]}")
        return (configured or "").strip() or "main"


def heal_missing_branch(repo_full: str, branch: str, project_id: Optional[str] = "") -> str:
    """A clone of repo@branch just said 'branch not found': drop the caches, log,
    heal the project row. Returns the real default ('' unknown). Never raises."""
    log.warning("clone_branch_missing", repo=str(repo_full)[:120], branch=branch,
                project_id=project_id or "")
    invalidate(repo_full)
    return resolve_clone_branch(repo_full, branch, project_id=project_id or "",
                                site="clone_retry") if branch else ""


async def aresolve_clone_branch(repo_full: str, configured: Optional[str], **kw: Any) -> str:
    import asyncio  # noqa: PLC0415
    return await asyncio.to_thread(resolve_clone_branch, repo_full, configured, **kw)


__all__ = ["resolve_clone_branch", "aresolve_clone_branch", "github_default_branch",
           "branch_exists", "heal_project_branch", "heal_missing_branch", "is_missing_branch_error",
           "invalidate"]
