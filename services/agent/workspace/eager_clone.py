"""Eager workspace clone — pre-warm `LocalRepoManager` cache.

Phase 1 of the workspace-pre-warming work (2026-06-04, sub-agent
investigation a955). The 60-90s cold-clone-of-the-day hits when a
spec runs against a project whose repos have never been cloned on
the current EB instance. Eagerly cloning at TENANT-ONBOARDING time
moves that wall-time out of the customer's hot path.

Design (from the investigation report):

  Trigger: GitHub App `installation` webhook OR explicit operator
  call to /api/admin/eager_clone.
  Action: walk every project under the tenant. For each, build a
  LocalRepoManager and call ensure_repo() on every repo. The
  existing `_reused_local` fast-path in claude_runner picks the
  cache up automatically at spec-execute time.

Constraints:
  - Background only — never block the webhook response.
  - Per-tenant cap on disk: only clone the TOP-N most-recently-used
    projects (`projects.last_used_at` ordering). Default N=5 per
    tenant; tunable via `EAGER_CLONE_PROJECTS_PER_TENANT`.
  - Failure-safe: a single project's clone failure must not stop
    others.
  - Idempotent: if the repo is already on disk, `ensure_repo` is
    a no-op-fast-fetch.

Pre-clones are durable across specs but ephemeral across EB
instance rotation. The ASG can swap an instance at any time; the
next spec on the fresh instance pays the cold cost once, then
ALB sticky-session keeps subsequent specs warm.
"""

from __future__ import annotations

import asyncio
import os
import traceback
from dataclasses import dataclass, field


@dataclass
class EagerCloneResult:
    """One eager-clone run's outcome — surfaced in logs + ops API."""
    tenant_id: str
    project_count: int = 0
    repo_count: int = 0
    succeeded: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    # (project_name + alias, error_message)
    duration_ms: int = 0
    skipped_reason: str = ""

    def summary(self) -> str:
        if self.skipped_reason:
            return f"[eager_clone] tenant={self.tenant_id[:14]} SKIPPED ({self.skipped_reason})"
        return (
            f"[eager_clone] tenant={self.tenant_id[:14]} "
            f"projects={self.project_count} repos={self.repo_count} "
            f"ok={self.succeeded} fail={len(self.failed)} "
            f"dur={self.duration_ms}ms"
        )


def _projects_per_tenant_cap() -> int:
    """Disk safety cap: how many projects per tenant we'll pre-clone.
    Default 5 — covers the common 'a few repos per customer' shape
    without blowing 30GB of EBS on a single tenant."""
    try:
        v = int((os.getenv("EAGER_CLONE_PROJECTS_PER_TENANT") or "5").strip())
        return max(1, v)
    except (TypeError, ValueError):
        return 5


def _eager_clone_enabled() -> bool:
    """Master kill switch. Default ON since 2026-11-09 (flagship2); env > flag
    store row eager-clone-enabled (no restart) > default."""
    return True


def _select_projects_for_tenant(tenant_id: str) -> list[dict]:
    """Pick the top-N most-recently-used projects under `tenant_id`.

    Returns project dicts with at least `id` + `repos`. Empty list on
    DB error (the function is best-effort — never blocks).
    """
    try:
        import db as _db
        cap = _projects_per_tenant_cap()
        with _db.get_cursor() as cur:
            # ORDER BY last_used_at DESC NULLS LAST so projects that
            # have never been used (last_used_at IS NULL) sort to the
            # end. Newly onboarded tenants will have all NULLs — we
            # pick the first N by id as a stable fallback.
            cur.execute(
                """
                SELECT id, name, repos, workspace_id, tenant_id
                FROM projects
                WHERE tenant_id = %s
                ORDER BY last_used_at DESC NULLS LAST, id
                LIMIT %s
                """,
                (tenant_id, cap),
            )
            rows = cur.fetchall() or []
            return [dict(r) for r in rows]
    except Exception as e:
        print(
            f"[eager_clone] project selection failed for "
            f"tenant={tenant_id[:14]}: {type(e).__name__}: {e}",
            flush=True,
        )
        return []


def _clone_one_project(
    project: dict,
    tenant_id: str,
    result: EagerCloneResult,
) -> None:
    """Synchronously clone every repo configured on `project`.

    Failures are recorded in `result.failed`. Never raises out.
    """
    project_id = project.get("id") or ""
    project_name = project.get("name") or project_id
    repos_raw = project.get("repos") or {}
    # `projects.repos` is stored as JSONB { short_alias: "owner/repo" }
    if isinstance(repos_raw, str):
        try:
            import json as _j
            repos_raw = _j.loads(repos_raw)
        except Exception:
            repos_raw = {}
    if not isinstance(repos_raw, dict):
        repos_raw = {}
    if not project_id or not repos_raw:
        return

    result.project_count += 1

    try:
        from identity.github_token import get_github_token_for_repo
        from workspace.local_repo import LocalRepoManager
    except Exception as e:
        result.failed.append((
            f"{project_name}/*",
            f"import error: {type(e).__name__}: {e}",
        ))
        return

    for repo_alias, full_repo in repos_raw.items():
        result.repo_count += 1
        try:
            # Resolve a token per-repo (different repos may belong to
            # different GH App installations within the same tenant).
            token = get_github_token_for_repo(full_repo)
            if not token:
                result.failed.append((
                    f"{project_name}/{repo_alias}",
                    "no github token resolvable",
                ))
                continue

            mgr = LocalRepoManager(
                project_id=project_id,
                repos={repo_alias: full_repo},
                token=token,
            )
            mgr.ensure_repo(repo_alias)
            result.succeeded += 1
        except Exception as e:
            # `CloneFailedPermanently`, `PullAuthError`, network blips
            # all land here. Per the design, never stop the rest of
            # the eager-clone run — each repo is independent.
            result.failed.append((
                f"{project_name}/{repo_alias}",
                f"{type(e).__name__}: {str(e)[:200]}",
            ))


async def warm_workspace_pool_for_tenant(
    tenant_id: str,
    *,
    enforce_flag: bool = True,
) -> EagerCloneResult:
    """Eagerly clone every repo for `tenant_id`'s top-N projects.

    Runs the clones in a thread pool so the caller's event loop is
    never blocked. Returns an `EagerCloneResult` with per-repo
    outcomes — caller decides what to do with failures (typically
    log + move on; eager-clone is an OPTIMIZATION, not a
    correctness requirement).

    `enforce_flag` defaults to True — respects eager-clone-enabled.
    Pass False from explicit ops endpoints that want to run regardless.
    """
    import time
    result = EagerCloneResult(tenant_id=tenant_id)

    if enforce_flag and not _eager_clone_enabled():
        result.skipped_reason = "eager clone is off"
        print(result.summary(), flush=True)
        return result

    if not tenant_id:
        result.skipped_reason = "no tenant_id"
        return result

    projects = _select_projects_for_tenant(tenant_id)
    if not projects:
        result.skipped_reason = "tenant has no projects"
        print(result.summary(), flush=True)
        return result

    start = time.monotonic()
    try:
        await asyncio.gather(
            *(
                asyncio.to_thread(_clone_one_project, p, tenant_id, result)
                for p in projects
            ),
        )
    except Exception as e:
        result.failed.append((
            "<gather>",
            f"{type(e).__name__}: {str(e)[:200]}",
        ))
        traceback.print_exc()
    result.duration_ms = int((time.monotonic() - start) * 1000)

    print(result.summary(), flush=True)
    return result


def schedule_warm_in_background(tenant_id: str) -> None:
    """Fire-and-forget wrapper for callers that need a synchronous
    entry point (e.g. webhook handlers that must return 200 in <3s).

    Spawns an asyncio task on the running loop; falls back to a
    thread for the rare case the caller has no loop yet."""
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(warm_workspace_pool_for_tenant(tenant_id))
    except RuntimeError:
        # No running loop — spawn a thread that runs its own loop.
        import threading

        def _run():
            asyncio.run(warm_workspace_pool_for_tenant(tenant_id))
        threading.Thread(target=_run, daemon=True).start()


__all__ = [
    "EagerCloneResult",
    "warm_workspace_pool_for_tenant",
    "schedule_warm_in_background",
]
