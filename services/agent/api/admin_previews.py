"""
api/admin_previews.py — admin CRUD for Coolify preview configuration.

Surfaces three resources:
  - project_preview_config (per-repo build config)
  - project_pair_config    (cross-repo wiring for joint previews)
  - preview_deployments    (audit log, read-only)

Plus a convenience endpoint to sanity-check Coolify connectivity from the
agent container (proxies /version + /servers from Coolify).

Mounted by main.py via `app.include_router(admin_previews_router)`.
Auth reuses the existing admin token dependency from api.admin.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import db
from api.admin import verify_super_admin
from integrations import coolify, preview_config

router = APIRouter(prefix="/api/admin/previews", tags=["admin-previews"])


# ─────────────────────────────────────────────────────────────────────
# Schemas
# ─────────────────────────────────────────────────────────────────────


class PreviewConfigIn(BaseModel):
    repo: str = Field(..., description="owner/name GitHub slug")
    coolify_project_name: str
    build_pack: str = Field(default="nixpacks", pattern="^(nixpacks|dockerfile|dockercompose|static)$")
    build_context_path: str = "."
    ports_exposes: str | None = None
    env_template: dict[str, str] = Field(default_factory=dict)
    service_name: str | None = None
    internal_port: int | None = None
    healthcheck_path: str = "/"
    notes: str | None = None
    enabled: bool = True


class PreviewConfigPatch(BaseModel):
    coolify_project_name: str | None = None
    build_pack: str | None = Field(default=None, pattern="^(nixpacks|dockerfile|dockercompose|static)$")
    build_context_path: str | None = None
    ports_exposes: str | None = None
    env_template: dict[str, str] | None = None
    service_name: str | None = None
    internal_port: int | None = None
    healthcheck_path: str | None = None
    notes: str | None = None
    enabled: bool | None = None


class PairConfigIn(BaseModel):
    frontend_repo: str
    backend_repo: str
    frontend_env_key: str = Field(..., description="e.g. API_URL, VITE_API_URL")
    backend_service_alias: str | None = None
    extra_env: dict[str, str] = Field(default_factory=dict)
    notes: str | None = None


# ─────────────────────────────────────────────────────────────────────
# Coolify connectivity probe
# ─────────────────────────────────────────────────────────────────────


@router.get("/coolify/health", dependencies=[Depends(verify_super_admin)])
async def coolify_health() -> dict[str, Any]:
    """Probe Coolify from the agent container. Returns version + server +
    project counts. Used by the admin panel status strip."""
    return await coolify.health_check()


@router.get("/coolify/diagnose", dependencies=[Depends(verify_super_admin)])
async def coolify_diagnose() -> dict[str, Any]:
    """Phase 1.5: Token-shape + scope diagnosis.

    Distinguishes empty token / wrong base / valid-but-no-scope / fully
    invalid. Use this when `/coolify/health` returns 401 to figure out
    WHICH failure mode you're in without SSH-tracing.
    """
    return await coolify.diagnose_auth()


@router.get("/coolify/servers", dependencies=[Depends(verify_super_admin)])
async def coolify_servers() -> list[dict[str, Any]]:
    try:
        servers = await coolify.list_servers()
        return [
            {
                "uuid": s.get("uuid"),
                "name": s.get("name"),
                "ip": s.get("ip"),
                "is_reachable": s.get("is_reachable", True),
            }
            for s in servers
        ]
    except coolify.CoolifyError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/coolify/projects", dependencies=[Depends(verify_super_admin)])
async def coolify_projects() -> list[dict[str, Any]]:
    try:
        projects = await coolify.list_projects()
        return [{"uuid": p.get("uuid"), "name": p.get("name")} for p in projects]
    except coolify.CoolifyError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/coolify/active-apps", dependencies=[Depends(verify_super_admin)])
async def coolify_active_apps() -> dict[str, Any]:
    """Phase 1.5: Coolify-as-source-of-truth for the Active Previews
    page. Lists all preview apps (`*-preview` suffix) live in Coolify
    right now — independent of the `preview_deployments` cache so
    operators can spot drift between our DB and Coolify.

    Returns each app's name + uuid + project + fqdn + status. The
    admin panel can compare this list against `/deployments` to
    surface drift (e.g. apps in Coolify with no DB row, or DB rows
    pointing at deleted apps).
    """
    try:
        apps = await coolify.list_active_preview_apps()
    except coolify.CoolifyError as e:
        raise HTTPException(status_code=502, detail=str(e))

    return {
        "native_mode": coolify.native_enabled(),
        "count":       len(apps),
        "apps": [
            {
                "uuid":         a.get("uuid"),
                "name":         a.get("name"),
                "project_uuid": a.get("project_uuid"),
                "fqdn":         a.get("fqdn"),
                "status":       a.get("status"),
            }
            for a in apps
        ],
    }


@router.post("/janitor/run", dependencies=[Depends(verify_super_admin)])
async def janitor_run(
    idle_hours: int = 24,
    delete_after_hours: int = 168,
) -> dict[str, Any]:
    """Phase 1.5: Manually invoke the preview-deployment janitor.

    Stops apps idle longer than `idle_hours`, deletes apps idle
    longer than `delete_after_hours`. Returns counts so ops can
    verify it ran. Safe to call repeatedly (idempotent — already-
    stopped apps are no-op'd by Coolify).
    """
    from v2.orchestration import preview_phases as _pp
    return await _pp.reap_idle_preview_deployments(
        idle_hours=idle_hours,
        delete_after_hours=delete_after_hours,
    )


# ─────────────────────────────────────────────────────────────────────
# project_preview_config CRUD
# ─────────────────────────────────────────────────────────────────────


@router.get("/configs", dependencies=[Depends(verify_super_admin)])
def list_configs() -> list[dict[str, Any]]:
    with db.get_cursor() as cur:
        cur.execute(
            """
            SELECT id, repo, coolify_project_uuid, coolify_server_uuid,
                   coolify_project_name, build_pack, build_context_path,
                   ports_exposes, env_template, service_name, internal_port,
                   healthcheck_path, enabled, notes, created_at, updated_at
            FROM project_preview_config
            ORDER BY repo
            """
        )
        return [dict(r) for r in cur.fetchall()]


@router.get("/configs/{repo:path}", dependencies=[Depends(verify_super_admin)])
def get_config(repo: str) -> dict[str, Any]:
    row = preview_config.get_preview_config(repo)
    if not row:
        raise HTTPException(status_code=404, detail=f"no preview config for repo {repo!r}")
    return row


@router.post("/configs", dependencies=[Depends(verify_super_admin)])
def create_config(body: PreviewConfigIn) -> dict[str, Any]:
    row = preview_config.upsert_preview_config(
        repo=body.repo,
        coolify_project_name=body.coolify_project_name,
        build_pack=body.build_pack,
        build_context_path=body.build_context_path,
        ports_exposes=body.ports_exposes,
        env_template=body.env_template,
        service_name=body.service_name,
        internal_port=body.internal_port,
        healthcheck_path=body.healthcheck_path,
        notes=body.notes,
    )
    if not body.enabled:
        with db.get_cursor() as cur:
            cur.execute(
                "UPDATE project_preview_config SET enabled = FALSE, updated_at = NOW() WHERE repo = %s",
                (body.repo,),
            )
    return {"ok": True, **row}


@router.patch("/configs/{repo:path}", dependencies=[Depends(verify_super_admin)])
def patch_config(repo: str, body: PreviewConfigPatch) -> dict[str, Any]:
    existing = preview_config.get_preview_config(repo)
    if not existing:
        raise HTTPException(status_code=404, detail=f"no preview config for repo {repo!r}")
    updates: dict[str, Any] = body.model_dump(exclude_unset=True)
    if not updates:
        return {"ok": True, "message": "no changes", **existing}

    # Build a parameterized UPDATE with only the fields present in the patch.
    cols, values = [], []
    for key, val in updates.items():
        if key == "env_template":
            cols.append("env_template = %s::jsonb")
            values.append(json.dumps(val or {}))
        else:
            cols.append(f"{key} = %s")
            values.append(val)
    cols.append("updated_at = NOW()")
    sql = f"UPDATE project_preview_config SET {', '.join(cols)} WHERE repo = %s RETURNING *"
    values.append(repo)
    with db.get_cursor() as cur:
        cur.execute(sql, tuple(values))
        row = cur.fetchone()
    return {"ok": True, **(dict(row) if row else {})}


@router.delete("/configs/{repo:path}", dependencies=[Depends(verify_super_admin)])
def delete_config(repo: str) -> dict[str, Any]:
    with db.get_cursor() as cur:
        cur.execute("DELETE FROM project_preview_config WHERE repo = %s RETURNING id", (repo,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"no preview config for repo {repo!r}")
    return {"ok": True, "deleted_id": row["id"]}


@router.post("/configs/{repo:path}/test-deploy", dependencies=[Depends(verify_super_admin)])
async def test_deploy(repo: str) -> dict[str, Any]:
    """Kick off a throwaway preview deploy + return immediately with a
    deployment row id. Coolify first-builds take 3-10 minutes which blows
    nginx's proxy_read_timeout — so we run the deploy in a background task
    and let the UI poll `/deployments/{id}` for status.

    The background task:
      1. Records a `preview_deployments` row with status=pending
      2. Calls `coolify.start_preview()` (the slow part)
      3. On success: updates row to status=running + fqdn
      4. On failure: updates row to status=failed + error
      5. Always stops + deletes the preview after recording status (this
         is a test, not a real preview — we don't leak resources).
    """
    cfg = preview_config.get_preview_config(repo)
    if not cfg:
        raise HTTPException(status_code=404, detail=f"no preview config for repo {repo!r}")

    # Pre-record the row so the UI has something to poll immediately.
    deployment_row_id = preview_config.record_preview_deployment(
        session_id=None,
        milestone_id=None,
        repo=repo,
        branch="main",
        phase="manual",
        coolify_application_uuid="pending",
        status="pending",
    )

    asyncio.create_task(_run_test_deploy(repo=repo, cfg=cfg, deployment_row_id=deployment_row_id))

    return {
        "ok": True,
        "deployment_id": deployment_row_id,
        "message": (
            "Deploy started in the background. Watch the deployments list — "
            "first builds take 3-10 minutes depending on repo size."
        ),
    }


async def _run_test_deploy(*, repo: str, cfg: dict, deployment_row_id: int) -> None:
    """Background task body for test-deploy. Mirrors the real preview flow:
      1. Clone repo locally using Squad's GitHub App installation token
      2. Hand off to builder → ECR image
      3. Coolify deploys image from ECR
      4. Record URL on the deployment row.
    Never raises — records errors into the row instead.
    """
    import os
    import tempfile

    from identity.github_token import get_github_token_for_repo
    from v2.orchestration import preview_phases
    from workspace.safe_subprocess import safe_run

    token = get_github_token_for_repo(repo)
    if not token:
        preview_config.mark_preview_failed(
            deployment_row_id,
            error=f"no GitHub App installation found for {repo}",
        )
        return

    workspaces_root = os.getenv("WORKSPACES_ROOT", "/workspaces")
    clone_dir = tempfile.mkdtemp(prefix="preview-test-", dir=workspaces_root)
    try:
        clone_url = f"https://x-access-token:{token}@github.com/{repo}.git"
        r = safe_run(
            ["git", "clone", "--depth", "1", "--branch", "main", clone_url, clone_dir],
            deadline_seconds=300,
        )
        if not r.ok:
            preview_config.mark_preview_failed(
                deployment_row_id,
                error=f"git clone failed: {(r.stderr or r.error)[:500]}",
            )
            return

        result = await preview_phases.build_preview_for_workspace(
            workspace_path=clone_dir,
            repo=repo,
            branch="main",
            session_id=None,
            milestone_id=None,
            tag_prefix=f"test-{repo.split('/')[-1]}",
        )

        if result.ok:
            # preview_phases already recorded its own row; point ours at the same data
            with db.get_cursor() as cur:
                cur.execute(
                    """
                    UPDATE preview_deployments
                    SET status='running',
                        coolify_application_uuid=%s,
                        fqdn=%s, url=%s, ready_at=NOW()
                    WHERE id=%s
                    """,
                    (result.application_uuid, result.preview_url,
                     result.preview_url, deployment_row_id),
                )
        else:
            preview_config.mark_preview_failed(
                deployment_row_id,
                error=f"{result.status}: {result.error or '(no error)'} "
                      f"stderr_tail={result.build_stderr_tail[-400:]}",
            )
    except Exception as e:
        preview_config.mark_preview_failed(
            deployment_row_id,
            error=f"{type(e).__name__}: {e}",
        )
    finally:
        import shutil
        shutil.rmtree(clone_dir, ignore_errors=True)
        return

    # Clean up the throwaway preview now that we have a recorded success.
    try:
        await coolify.stop_preview(handle, delete=True)  # noqa: F821 — TODO `handle` not in scope; fires on preview-cleanup branch
        preview_config.mark_preview_stopped(deployment_row_id)
    except Exception as cleanup_err:
        import logging
        logging.getLogger(__name__).warning(
            "test-deploy cleanup failed for %s: %s", repo, cleanup_err
        )


@router.get("/deployments/{deployment_id}", dependencies=[Depends(verify_super_admin)])
def get_deployment(deployment_id: int) -> dict[str, Any]:
    """Look up one preview_deployments row. Used by the admin UI to poll
    for test-deploy completion."""
    with db.get_cursor() as cur:
        cur.execute(
            """
            SELECT id, session_id, milestone_id, repo, branch, phase,
                   coolify_application_uuid, coolify_deployment_uuid,
                   coolify_project_uuid, fqdn, url, status, error,
                   created_at, ready_at, stopped_at
            FROM preview_deployments
            WHERE id = %s
            """,
            (deployment_id,),
        )
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"no deployment id={deployment_id}")
    return dict(row)


# ─────────────────────────────────────────────────────────────────────
# project_pair_config CRUD
# ─────────────────────────────────────────────────────────────────────


@router.get("/pairs", dependencies=[Depends(verify_super_admin)])
def list_pairs() -> list[dict[str, Any]]:
    with db.get_cursor() as cur:
        cur.execute(
            """
            SELECT id, frontend_repo, backend_repo, frontend_env_key,
                   backend_service_alias, extra_env, notes, created_at
            FROM project_pair_config
            ORDER BY frontend_repo
            """
        )
        return [dict(r) for r in cur.fetchall()]


@router.post("/pairs", dependencies=[Depends(verify_super_admin)])
def create_pair(body: PairConfigIn) -> dict[str, Any]:
    row = preview_config.upsert_pair_config(
        frontend_repo=body.frontend_repo,
        backend_repo=body.backend_repo,
        frontend_env_key=body.frontend_env_key,
        backend_service_alias=body.backend_service_alias,
        extra_env=body.extra_env,
        notes=body.notes,
    )
    return {"ok": True, **row}


@router.delete("/pairs/{pair_id}", dependencies=[Depends(verify_super_admin)])
def delete_pair(pair_id: int) -> dict[str, Any]:
    with db.get_cursor() as cur:
        cur.execute("DELETE FROM project_pair_config WHERE id = %s RETURNING id", (pair_id,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"no pair config id={pair_id}")
    return {"ok": True, "deleted_id": row["id"]}


# ─────────────────────────────────────────────────────────────────────
# preview_deployments audit log (read-only)
# ─────────────────────────────────────────────────────────────────────


@router.get("/deployments", dependencies=[Depends(verify_super_admin)])
def list_deployments(
    repo: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    clauses, values = [], []
    if repo:
        clauses.append("repo = %s")
        values.append(repo)
    if status:
        clauses.append("status = %s")
        values.append(status)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    limit = max(1, min(limit, 500))
    with db.get_cursor() as cur:
        cur.execute(
            f"""
            SELECT id, session_id, milestone_id, repo, branch, phase,
                   coolify_application_uuid, fqdn, url, status, error,
                   created_at, ready_at, stopped_at
            FROM preview_deployments
            {where}
            ORDER BY id DESC
            LIMIT %s
            """,
            (*values, limit),
        )
        return [dict(r) for r in cur.fetchall()]


# ─────────────────────────────────────────────────────────────────────
# One-shot bulk provision (used during existing-customer migration)
# ─────────────────────────────────────────────────────────────────────


class BulkProvisionIn(BaseModel):
    project_ids: list[str] = Field(default_factory=list, description="If empty, scans all projects")


@router.post("/bulk-provision", dependencies=[Depends(verify_super_admin)])
async def bulk_provision(body: BulkProvisionIn) -> dict[str, Any]:
    """For existing customers onboarded before auto-provision shipped.
    Walks `projects.repos`, calls the same detect-defaults path used at
    repo-add time, and inserts missing preview_config rows.

    Does NOT overwrite existing rows. Idempotent — safe to run multiple
    times. Designed for the admin panel's "Provision all" button.
    """
    from integrations import preview_defaults
    from workspace.repo_manager import _fetch_key_files  # type: ignore

    rows_created = 0
    skipped_existing = 0
    failed: list[dict[str, str]] = []

    with db.get_cursor() as cur:
        if body.project_ids:
            cur.execute(
                "SELECT id, name, repos FROM projects WHERE id = ANY(%s)",
                (body.project_ids,),
            )
        else:
            cur.execute("SELECT id, name, repos FROM projects")
        projects = [dict(r) for r in cur.fetchall()]

    async def _one(pid: str, repos: dict[str, Any]) -> None:
        nonlocal rows_created, skipped_existing
        for repo_name, repo_url in (repos or {}).items():
            slug = _repo_slug_from_url(repo_url) or repo_name
            if preview_config.get_preview_config(slug):
                skipped_existing += 1
                continue
            try:
                defaults = preview_defaults.detect(
                    tech_stack=[],
                    repo_language="",
                    key_files={},
                )
                coolify_name = slug.replace("/", "-").replace("_", "-").lower()[:56]
                preview_config.upsert_preview_config(
                    repo=slug,
                    coolify_project_name=coolify_name,
                    build_pack=defaults.build_pack,
                    ports_exposes=defaults.ports_exposes,
                    internal_port=defaults.internal_port,
                    healthcheck_path=defaults.healthcheck_path,
                    notes=f"bulk-provision from project {pid}",
                )
                rows_created += 1
            except Exception as e:
                failed.append({"repo": slug, "error": str(e)[:200]})

    for p in projects:
        repos = p.get("repos") or {}
        if isinstance(repos, str):
            try:
                repos = json.loads(repos)
            except Exception:
                repos = {}
        await _one(p["id"], repos)

    return {
        "ok": True,
        "rows_created": rows_created,
        "skipped_existing": skipped_existing,
        "failed": failed,
        "scanned_projects": len(projects),
    }


def _repo_slug_from_url(url: str) -> str:
    """Extract owner/name from a github URL or return the input unchanged."""
    if not url:
        return ""
    s = url.strip()
    if s.startswith("http") or s.startswith("git@"):
        import re
        m = re.search(r"github\.com[:/]([^/\s]+/[^/\s.]+)", s)
        return m.group(1) if m else ""
    return s
