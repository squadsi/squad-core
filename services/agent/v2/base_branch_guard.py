"""v2/base_branch_guard.py — Squad never commits onto, or pushes, a repository's base branch (sq-final-msg-fix,
owner 2026-11-22).

Live case spec_6683ad14 (Example, Studyportal#260 + Backend v1): step 1 (Backend v1) cloned the per-(spec, project)
pool workspace at 09:44:54 and was stopped before `git checkout -b squadcode/…`, so the checkout stayed on `main`.
Step 2 reused that checkout; claude_runner's persistent-workspace path adopts whatever branch HEAD is on
(`branch = git rev-parse --abbrev-ref HEAD` → `main`), committed there, and the per-todo / finalize push
(`git push origin main`) put two unreviewed commits straight onto Example-Academy/v1API main (519aa4d5, afbfe468).
PR-open then saw base == head and told the owner the repo was "brand-new and empty" — so the request's second repo
had no PR and the owner's final message listed only Studyportal#260.

never-push-base (env > feature_flags row > default ON; "off" = previous behaviour):
  * work_branch(): a reused checkout sitting on a base branch never becomes the work branch — the generated
    `squadcode/…` branch is created at the current HEAD instead (`git checkout -B`, local commits kept);
  * refuse_push(): `git push origin <base>` is refused at both push chokepoints (claude_runner, push_lock).
A base branch = not a `squadcode/` branch AND (a well-known base name, the project's default branch, or the
remote's HEAD). PURE helpers; never raises.
"""
from __future__ import annotations

import os
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.base_branch_guard")

_OFF = ("0", "off", "false", "no")
BASE_NAMES = frozenset({"main", "master", "develop", "development", "dev", "staging", "stage", "production",
                        "prod", "release", "trunk", "default", "gh-pages", "head"})
WORK_PREFIX = __import__("branding").branch_prefix()


def enabled(tenant_id: str = "") -> bool:
    return True


def is_base(branch: str, *, default_branch: str = "", remote_head: str = "") -> bool:
    """PURE. True when `branch` is the repository's base (never a Squad work branch)."""
    b = str(branch or "").strip()
    if not b or __import__("branding").is_own_branch(b):
        return False
    if b.lower() in BASE_NAMES:
        return True
    return b in {str(x or "").strip() for x in (default_branch, remote_head) if str(x or "").strip()}


def remote_head(git: Callable[..., object]) -> str:
    """The remote's default branch from a checkout (`origin/HEAD` → 'main'); '' when unknown. Never raises."""
    try:
        r = git(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"])
        out = getattr(r, "stdout", "") or ""
        out = out.decode(errors="replace") if isinstance(out, bytes) else str(out)
        out = out.strip()
        return out.split("/", 1)[1] if out.startswith("origin/") else out
    except Exception as e:  # noqa: BLE001
        _log.debug("base_branch_guard.remote_head_failed", error=type(e).__name__)
        return ""


def work_branch(existing: str, generated: str, *, default_branch: str = "", remote: str = "",
                tenant_id: str = "") -> str:
    """PURE (+flag). The branch a reused checkout continues on: the existing one, unless it is a base branch —
    then the generated work branch (the caller creates it at HEAD, keeping local commits)."""
    ex = str(existing or "").strip()
    if not ex or ex == "HEAD":
        return generated
    if is_base(ex, default_branch=default_branch, remote_head=remote) and str(generated or "").strip() \
            and enabled(tenant_id):
        _log.warning("base_branch_guard.reused_checkout_on_base", existing=ex, branch=generated)
        return generated
    return ex


def refuse_push(branch: str, *, default_branch: str = "", remote: str = "", repo: str = "",
                tenant_id: str = "") -> str:
    """'' = the push may go; else the reason it is refused (the branch is the repository's base)."""
    if not is_base(branch, default_branch=default_branch, remote_head=remote):
        return ""
    if not enabled(tenant_id):
        return ""
    _log.error("base_branch_guard.push_refused", branch=str(branch)[:80], repo=str(repo)[:120])
    return (f"refused: Squad never pushes to the base branch '{branch}' of {repo or 'the repository'} — "
            f"the work belongs on a {__import__('branding').branch_prefix()} branch and a pull request")


def project_default(project: Optional[dict]) -> str:
    return str((project or {}).get("default_branch") or "").strip()


def reuse_branch(existing: str, generated: str, project: Optional[dict], git: Callable[..., object]) -> str:
    """claude_runner, reused pool checkout: the branch to continue on. A checkout left on the base branch (a sibling
    step stopped between clone and `checkout -b`) gets the generated work branch at HEAD (local commits kept)."""
    try:
        wb = work_branch(existing, generated, default_branch=project_default(project), remote=remote_head(git),
                         tenant_id=str((project or {}).get("tenant_id") or ""))
        if wb != existing:
            git(["git", "checkout", "-B", wb])
        return wb
    except Exception as e:  # noqa: BLE001 — never strand the step; the push guard still refuses a base push
        _log.warning("base_branch_guard.reuse_failed", error=type(e).__name__)
        return existing


def refused_result(branch: str, project: Optional[dict], repo: str, default_branch: str = "") -> Any:
    """claude_runner push: a failed SafeRunResult when the push targets a base branch, else None (push may go)."""
    reason = refuse_push(branch, default_branch=default_branch or project_default(project), repo=repo,
                         tenant_id=str((project or {}).get("tenant_id") or ""))
    if not reason:
        return None
    from workspace.safe_subprocess import SafeRunResult  # noqa: PLC0415
    return SafeRunResult(ok=False, returncode=1, stdout="", stderr=reason, duration_seconds=0.0, error=reason)


def sweep_pool_checkouts(root: str = "", *, run=None) -> dict:
    """Worker start: a pool checkout an interrupted step left on a base branch is never reused. No local commits →
    removed (the re-run clones fresh onto a squadcode/ branch); local commits → kept on squadcode/recovered-<spec>.
    → {removed, moved}. Never raises."""
    import shutil  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    out = {"removed": 0, "moved": 0}
    if not enabled():
        return out
    root = root or os.path.join(os.getenv("WORKSPACES_ROOT", "/workspaces"), "spec_pool")

    def _git(path: str, *a: str) -> str:
        r = (run or subprocess.run)(["git", *a], cwd=path, capture_output=True, text=True, timeout=30)
        return (getattr(r, "stdout", "") or "").strip() if getattr(r, "returncode", 1) == 0 else ""
    try:
        for spec in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            for pid in sorted(os.listdir(os.path.join(root, spec))):
                path = os.path.join(root, spec, pid)
                if not os.path.isdir(os.path.join(path, ".git")):
                    continue
                head = _git(path, "rev-parse", "--abbrev-ref", "HEAD")
                if not is_base(head, remote_head=remote_head(lambda a, p=path: (run or subprocess.run)(
                        a, cwd=p, capture_output=True, text=True, timeout=30))):
                    continue
                ahead = _git(path, "rev-list", "--count", f"origin/{head}..HEAD")
                if ahead in ("", "0"):
                    shutil.rmtree(path, ignore_errors=True)
                    out["removed"] += 1
                else:
                    _git(path, "checkout", "-B", f"{WORK_PREFIX}recovered-{spec[-12:]}")
                    out["moved"] += 1
                _log.warning("base_branch_guard.pool_checkout_on_base", spec=spec[:20], project=pid[:20],
                             branch=head, ahead=ahead or "0")
    except Exception as e:  # noqa: BLE001
        _log.warning("base_branch_guard.sweep_failed", error=type(e).__name__)
    return out


__all__ = ["BASE_NAMES", "WORK_PREFIX", "enabled", "is_base", "project_default", "refuse_push",
           "refused_result", "remote_head", "reuse_branch", "sweep_pool_checkouts", "work_branch"]
