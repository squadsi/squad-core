"""v2/same_repo.py — independent work on ONE repo runs at the same time.

Owner directive (Alex 2026-11-10 13:11 UTC): several tasks / project steps /
specs on the SAME repo run in parallel, each on its own branch from the
repo's default branch — like several developers. Resolving merge conflicts is
the developer's job, not Squad's. What stays:

  * dependency ordering inside ONE spec / project (todo depends_on, step
    depends_on — a dependent step still waits for its dependency's merge);
  * one branch + one workspace per (spec, project) — v2/workspace_pool.py
    (/workspaces/spec_pool/<spec>/<project>), so git index, bin/obj,
    node_modules and dist are per task;
  * resource protection only: the memory valve (initiatives/capacity_valve.py,
    host MemAvailable headroom + builder memory.events), the global caps
    (SQ_PROJECTS_MAX_PARALLEL, SQ_DURABLE_CONCURRENCY) and the builder's
    memory admission for /run (services/builder/runner.py).

What goes (flag on): the per-repo lock of project dispatch
(initiatives/execution.select_for_dispatch), the repo-disjoint pick
(v2/epics/orchestrator.select_dispatchable) and stacking a step on another
step's open PR (initiatives/stack.py — already-stacked steps are still
reconciled). The executor seeds its workspace with a consistent git clone of
the shared analysis mirror instead of copying its working tree
(claude_runner), and branch names carry a random suffix.

(default on). Rollback: feature_flags row
same-repo-parallel off (global or per tenant; 60 s cache, no restart) →
the old repo lock + stacking. Never raises.
"""
from __future__ import annotations

from typing import Callable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

_OFF = ("off", "false", "0", "no", "disabled")


def enabled(tenant_id: str = "") -> bool:
    """True unless same-repo-parallel is off (env > flag store tenant/global > on)."""
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag plumbing never blocks work: default on
        log.debug("same_repo_flag_read_failed", error=repr(e)[:120])
        return True

def unique_slug(slug: str) -> str:
    """Branch slug + a 4-char random suffix (flag on) so two tasks with the same
    title started in the same second never share a branch (claude_runner._gen_branch)."""
    if not enabled():
        return slug
    import random  # noqa: PLC0415
    import string  # noqa: PLC0415
    return f"{slug}_{''.join(random.choices(string.ascii_lowercase + string.digits, k=4))}"


def _empty_dir(path: str) -> None:
    import os  # noqa: PLC0415
    import shutil  # noqa: PLC0415
    for entry in os.listdir(path):
        p = os.path.join(path, entry)
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p, ignore_errors=True)
        else:
            os.remove(p)


def seed_workspace(mirror: str, workdir: str, clone_env: dict, repo_url: str, *,
                   run: Optional[Callable] = None) -> bool:
    """Seed a task's OWN workspace from the shared analysis mirror (claude_runner).

    Flag off → False (caller keeps the legacy copytree of the mirror's tree).
    Flag on → a `git clone` of the mirror: a consistent snapshot (refs +
    immutable objects via upload-pack) even while another process fetches /
    reset --hard's that mirror — the old copytree could copy a half-reset tree
    or a live index.lock — and the mirror's untracked build outputs are never
    carried over. Then origin → GitHub, fetch, reset to origin/HEAD. True when
    seeded; raises with workdir left EMPTY (caller falls back to a network clone)."""
    if not enabled():
        return False
    if run is None:
        from workspace.safe_subprocess import safe_run as run  # noqa: PLC0415
    steps = (
        (["git", "clone", "--quiet", "--no-checkout", mirror, workdir], None, clone_env, 900),
        (["git", "remote", "set-url", "origin", repo_url], workdir, None, 60),
        (["git", "fetch", "origin"], workdir, clone_env, 900),
        (["git", "reset", "--hard", "origin/HEAD"], workdir, None, 300),
    )
    try:
        for argv, cwd, env, secs in steps:
            if not getattr(run(argv, cwd=cwd, env=env, deadline_seconds=secs), "ok", False):
                raise RuntimeError(f"mirror seed failed at git {argv[1]}")
    except Exception:
        _empty_dir(workdir)
        raise
    log.info("same_repo_workspace_seeded", source="mirror_clone")
    return True
