"""Checkouts for the single agent: clone each project of the request side by side."""
from __future__ import annotations

import asyncio
import os
import shutil

from observability.logging import get_logger
from v2 import workspace_pool as _ws_pool
from workspace.child_env import scrubbed_run

from .core import Repo

_log = get_logger("squadcode.single_agent")
ROOT = os.path.join(os.getenv("WORKSPACES_ROOT", "/workspaces"), "single_agent")


def criteria_of(spec: dict) -> list:
    ac = (spec or {}).get("acceptance_criteria")
    if isinstance(ac, dict):
        ac = ac.get("criteria") or ac.get("items") or list(ac.values())
    out = []
    for c in ac or []:
        out.append(str(c.get("criterion") or c.get("text") or "") if isinstance(c, dict) else str(c))
    return [c for c in out if c]


def project_ids_of(todos: list) -> list:
    pids: list = []
    for t in todos or []:
        for p in t.get("project_ids") or []:
            if p and p not in pids:
                pids.append(p)
    return pids


def tenant_name(tenant_id: str) -> str:
    try:
        import db  # noqa: PLC0415
        row = db.fetch_one("SELECT name FROM tenants WHERE id = %s", (tenant_id,)) or {}
        return str(row.get("name") or tenant_id)
    except Exception as e:  # noqa: BLE001
        _log.debug("single_agent.tenant_name_failed", error=type(e).__name__)
        return tenant_id


async def clone(path: str, project: dict, pid: str, sp2, branch: str = "") -> tuple[str, str]:
    """Fresh checkout of `branch` (default: the project's base branch) at `path`.
    Returns (repo_full, checked_out_branch). Raises RuntimeError on failure."""
    repo_full, token = await sp2._resolve_repo_full_and_token(project, pid)
    ref = branch or sp2._base_branch_of(project, pid)
    authed = f"https://x-access-token:{token}@github.com/{repo_full}.git"
    ok = await asyncio.to_thread(_ws_pool.reclone_from_remote, path, authed, ref)
    if not ok:
        raise RuntimeError(f"clone failed for {pid} ({ref})")
    return repo_full, ref


def new_branch(path: str, name: str) -> None:
    scrubbed_run(["git", "checkout", "-q", "-b", name], cwd=path, capture_output=True, timeout=60)


async def prepare(root: str, pids: list, projects: dict, sp2, branches: dict | None = None) -> list:
    """Clone every project under `root`/<project_id>, all at once (prep-time fix 2026-12-13: one after the
    other before). Each repo keeps its own fresh checkout of its own branch. Raises on any failure."""
    os.makedirs(root, exist_ok=True)

    async def one(pid):
        project = projects.get(pid) or {}
        path = os.path.join(root, pid)
        repo_full, _ = await clone(path, project, pid, sp2, (branches or {}).get(pid, ""))
        return Repo(dir_name=pid, path=path, project_id=pid,
                    project_name=str(project.get("name") or pid), repo_full=repo_full)
    return list(await asyncio.gather(*(one(pid) for pid in pids)))


def remove(root: str) -> None:
    shutil.rmtree(root, ignore_errors=True)
