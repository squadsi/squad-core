"""
v2/orchestration/preview_phases.py — image-based preview deploys.

Pipeline shape:

  build_preview_for_workspace(...)
      │
      ▼   (builder: docker build | nixpacks → push to ECR)
  image URI
      │
      ▼   (coolify.deploy_image → pulls from ECR → runs → fqdn)
  PreviewHandle { url, application_uuid, ... }
      │
      ▼
  customer clicks preview URL, approves/rejects in WhatsApp/Telegram

No git clone on Coolify's side. Customer's source stays in Squad's
infrastructure. The preview is the DELIVERABLE shown to the customer —
human approval is the gate, not automated Playwright assertions.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

from integrations import builder_client, coolify, preview_config
from workspace.child_env import scrubbed_run as _scrubbed_run

_log = logging.getLogger(__name__)

def _preview_enabled_flag() -> bool:
    return os.getenv("SQ_PREVIEW_ENABLED", "false").lower() in {"1", "true", "yes"}

def _verify_enabled_flag() -> bool:
    return os.getenv("SQ_PREVIEW_VERIFY", "true").lower() in {"1", "true", "yes"}


@dataclass
class PreviewResult:
    """Returned by build_preview_for_workspace.

    status values:
      - "skipped"      : flag off, no preview config, or builder not configured
      - "built"        : image built + pushed + deployed; URL ready for customer
      - "build_failed" : builder returned non-zero exit on build/push
      - "deploy_failed": Coolify couldn't pull / run the image
      - "error"        : unexpected exception
    """

    status: str
    repo: str
    branch: str
    preview_url: str | None = None
    image_uri: str | None = None
    application_uuid: str | None = None
    deployment_row_id: int | None = None
    build_stdout_tail: str = ""
    build_stderr_tail: str = ""
    error: str | None = None
    duration_s: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status == "built"

    @property
    def summary(self) -> str:
        if self.status == "built":
            return f"Preview live at {self.preview_url}"
        if self.error:
            return f"[{self.status}] {self.error}"
        return self.status


def _enabled() -> bool:
    return _preview_enabled_flag() and coolify.enabled() and builder_client.enabled()


# ── Backend skip ────────────────────────────────────────────────────────
# Backend projects (.NET API, Python service, Go service, etc.) have
# nothing for the customer to preview in a browser. Building a Coolify
# preview for them is pure waste — the build burns minutes, deploy
# always fails (no exposed port / no UI), and the customer sees a
# "preview build failed" message that's both wrong and confusing.
#
# Frontend stacks live under `node-*` AND must show a frontend tell
# (next.config / angular.json / vite.config / index.html). A Node API
# (express/fastify with no UI files) is treated as backend.
#
# Lives here, not in preview_config, because we want to skip even when
# someone (or auto-provisioning) inserted a stale row for a backend repo.

_FRONTEND_TELLS = (
    "angular.json",
    "next.config.js",
    "next.config.mjs",
    "next.config.ts",
    "nuxt.config.js",
    "nuxt.config.ts",
    "vite.config.js",
    "vite.config.ts",
    "svelte.config.js",
    "svelte.config.ts",
    "remix.config.js",
    "astro.config.mjs",
    "index.html",
)


def _is_frontend_workspace(workspace_path: str) -> bool:
    """Return True only if the workspace looks like a frontend project.

    Logic:
      - Detect stack via buildspec_gen.detect_stack
      - If stack is anything other than node-* → backend (False)
      - For node-* → require at least one frontend tell file
    """
    try:
        from integrations.buildspec_gen import detect_stack
    except Exception:
        # Detector unavailable — be conservative and treat as backend
        # so we never burn a coolify build on the wrong project.
        return False

    info = detect_stack(workspace_path)
    name = (info.name or "").lower()
    if not name.startswith("node"):
        return False

    for tell in _FRONTEND_TELLS:
        if os.path.isfile(os.path.join(workspace_path, tell)):
            return True
    # public/ + package.json with browser deps would also be frontend,
    # but checking the tell-files above is enough for the projects we
    # actually ship. Node apps without any frontend tell = backend.
    return False


async def build_preview_for_workspace(
    *,
    workspace_path: str,
    repo: str,
    branch: str,
    session_id: str | None = None,
    milestone_id: str | None = None,
    tag_prefix: str | None = None,
    extra_env: dict[str, str] | None = None,
    tenant_id: str | None = None,
    project_id: str | None = None,
) -> PreviewResult:
    """Build a Docker image from the local workspace, push to ECR, deploy
    via Coolify, return the preview URL.

    workspace_path must be an absolute path under /workspaces that the
    builder can see (same shared volume).
    """
    started = time.time()

    if not _verify_enabled_flag() or not _enabled():
        return PreviewResult(
            status="skipped",
            repo=repo,
            branch=branch,
            error="preview disabled (SQ_PREVIEW_ENABLED / SQ_PREVIEW_VERIFY)",
            duration_s=time.time() - started,
        )

    # Backend projects don't get previewed. Hard skip BEFORE the
    # preview_config lookup — protects against stale config rows
    # pointing a backend repo at coolify.
    if not _is_frontend_workspace(workspace_path):
        _log.info(
            "preview skipped — backend or non-frontend workspace at %s "
            "(repo=%s)", workspace_path, repo,
        )
        return PreviewResult(
            status="skipped",
            repo=repo,
            branch=branch,
            error="backend project — no preview built",
            duration_s=time.time() - started,
        )

    cfg = preview_config.get_preview_config(repo)
    if not cfg:
        return PreviewResult(
            status="skipped",
            repo=repo,
            branch=branch,
            error=f"no preview config for {repo}",
            duration_s=time.time() - started,
        )

    build_pack = cfg.get("build_pack", "nixpacks")
    if build_pack not in ("nixpacks", "dockerfile"):
        return PreviewResult(
            status="skipped",
            repo=repo,
            branch=branch,
            error=f"preview config build_pack={build_pack!r} not supported (nixpacks|dockerfile)",
            duration_s=time.time() - started,
        )

    tag = builder_client.make_preview_tag(tag_prefix or (milestone_id or session_id or "preview"))

    deployment_row_id = preview_config.record_preview_deployment(
        session_id=session_id,
        milestone_id=milestone_id,
        repo=repo,
        branch=branch,
        phase="verify",
        coolify_application_uuid="pending",
        status="pending",
    )

    # 1. Build the image.
    try:
        build = await builder_client.build_preview(
            cwd=workspace_path,
            tag=tag,
            build_pack=build_pack,
        )
    except builder_client.BuilderError as e:
        preview_config.mark_preview_failed(
            deployment_row_id, error=f"builder unreachable: {e}",
        )
        return PreviewResult(
            status="error", repo=repo, branch=branch,
            deployment_row_id=deployment_row_id,
            error=f"builder unreachable: {e}",
            duration_s=time.time() - started,
        )

    if not build.ok:
        # Compose a self-explanatory error: one-line summary + the
        # last 1500 chars of the actual stderr (or stdout when stderr
        # is empty — some failures only print to stdout).  Without
        # this, the operator + the customer see a useless "build
        # failed: rc=1" with no clue what broke.
        _stderr_tail = (build.stderr_tail or build.stdout_tail or "").strip()
        _summary = build.error or f"build rc={build.returncode}"
        _full_err = (
            f"{_summary}"
            + (f"\n--- builder output (tail) ---\n{_stderr_tail[-1500:]}"
               if _stderr_tail else "")
        )
        preview_config.mark_preview_failed(
            deployment_row_id,
            error=_full_err,
        )
        return PreviewResult(
            status="build_failed", repo=repo, branch=branch,
            image_uri=build.image_uri, deployment_row_id=deployment_row_id,
            build_stdout_tail=build.stdout_tail, build_stderr_tail=build.stderr_tail,
            error=_full_err,
            duration_s=time.time() - started,
        )

    # 2. Deploy via Coolify (pulls from ECR).
    project_name = cfg.get("coolify_project_name") or _slug_to_project(repo)
    app_name = _short_app_name(repo, tag)
    env_vars = _resolve_env_template(cfg.get("env_template") or {})
    if extra_env:
        env_vars.update(extra_env)
    ports = cfg.get("ports_exposes") or (
        str(cfg["internal_port"]) if cfg.get("internal_port") else None
    )

    # ── Coolify-native path (Phase 1.5) ───────────────────────────
    # Long-lived App per (tenant, project, repo). New revisions
    # cycle DEPLOYMENTS on the SAME app — stable URL, history
    # preserved, customer can revert. Requires tenant_id + project_id
    # to scope the Coolify project; falls through to legacy path
    # without them.
    _native = coolify.native_enabled() and bool(tenant_id) and bool(project_id)
    if _native:
        try:
            cool_proj_uuid, app_uuid, was_created = await coolify.find_or_create_preview_app(
                tenant_id=tenant_id or "",
                project_id=project_id or "",
                repo=repo,
                initial_image=build.image_uri,
                ports_exposes=ports,
                environment_variables=env_vars,
                description=f"Preview env for {repo}",
            )
            _log.info(
                "coolify-native preview: tenant=%s project=%s repo=%s "
                "app_uuid=%s created=%s",
                tenant_id, project_id, repo, app_uuid, was_created,
            )
            if was_created:
                # First deploy was scheduled by create_dockerimage_app
                # (instant_deploy=False). Trigger explicitly + wait.
                deployment_uuid = await coolify.deploy_application(app_uuid)
                app_record = await coolify.wait_ready(app_uuid, deployment_uuid)
                fqdn = str(app_record.get("fqdn") or "")
                if not fqdn:
                    raise coolify.CoolifyError(
                        f"Coolify app {app_uuid} has no fqdn after first deploy"
                    )
                handle = coolify.PreviewHandle(
                    application_uuid=app_uuid,
                    project_uuid=cool_proj_uuid,
                    deployment_uuid=deployment_uuid,
                    fqdn=fqdn,
                    status=str(app_record.get("status", "running")),
                    branch=branch,
                    repo=repo,
                    server_uuid=str(app_record.get("server_uuid", "")),
                )
            else:
                # Existing app — swap image tag + redeploy. Same URL.
                handle = await coolify.deploy_revision_to_app(
                    app_uuid=app_uuid,
                    image=build.image_uri,
                    environment_variables=env_vars,
                )
                handle.branch = branch
                handle.repo = repo
        except coolify.CoolifyError as e:
            preview_config.mark_preview_failed(
                deployment_row_id, error=f"Coolify-native deploy failed: {e}",
            )
            return PreviewResult(
                status="deploy_failed", repo=repo, branch=branch,
                image_uri=build.image_uri, deployment_row_id=deployment_row_id,
                error=f"{e} (body={e.body})",
                duration_s=time.time() - started,
            )
    else:
        # Legacy path: create-app-per-preview, delete on cleanup.
        # Stays the default until coolify-native is canaried green.
        try:
            handle = await coolify.deploy_image(
                project_name=project_name,
                image=build.image_uri,
                app_name=app_name,
                ports_exposes=ports,
                environment_variables=env_vars,
            )
        except coolify.CoolifyError as e:
            preview_config.mark_preview_failed(
                deployment_row_id, error=f"Coolify deploy failed: {e}",
            )
            return PreviewResult(
                status="deploy_failed", repo=repo, branch=branch,
                image_uri=build.image_uri, deployment_row_id=deployment_row_id,
                error=f"{e} (body={e.body})",
                duration_s=time.time() - started,
            )

    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE preview_deployments
                SET status='running',
                    coolify_application_uuid=%s,
                    coolify_deployment_uuid=%s,
                    coolify_project_uuid=%s,
                    fqdn=%s, url=%s, ready_at=NOW()
                WHERE id=%s
                """,
                (handle.application_uuid, handle.deployment_uuid, handle.project_uuid,
                 handle.fqdn, handle.url, deployment_row_id),
            )
    except Exception as e:
        _log.warning("preview_deployments update failed (non-fatal): %s", e)

    return PreviewResult(
        status="built", repo=repo, branch=branch,
        preview_url=handle.url, image_uri=build.image_uri,
        application_uuid=handle.application_uuid,
        deployment_row_id=deployment_row_id,
        duration_s=time.time() - started,
    )


async def reproduce_bug(
    *,
    repo: str,
    branch: str,
    spec: dict[str, Any],
    session_id: str | None = None,
) -> PreviewResult:
    """Reproduce-phase entrypoint: stand up a live preview of `repo`@`branch`
    so the analysis pass can inspect the actual rendered behavior of a
    bug-shaped todo.

    History (2026-06-16 fix): commit 792bba4 ("image-based Coolify previews,
    drop git-auth + Playwright") rewrote this module and DELETED the old
    `reproduce_bug`, but left the caller (`spec_pipeline._maybe_launch_
    reproduce`) referencing it → every bug-spec run logged
    "module 'preview_phases' has no attribute 'reproduce_bug'" and the
    reproduce phase silently never ran. This adapter restores it on top of
    the new image-based `build_preview_for_workspace`.

    Returns a PreviewResult (status="skipped" when preview is disabled, the
    repo isn't frontend, or no clone is on disk — never raises into the
    pipeline; the caller already guards, and so do we).
    """
    # Resolve the on-disk clone the new builder needs. The repo slug is
    # owner/repo; the workspace layout keys clones by project/alias, so we
    # locate the clone whose git remote matches this repo.
    workspace_path = ""
    try:
        from workspace.local_repo import WORKSPACES_ROOT  # noqa: PLC0415
        _root = WORKSPACES_ROOT
        _slug = (repo or "").strip().lower().removesuffix(".git")
        if _root and _root.exists():
            for _proj_dir in _root.iterdir():
                if not _proj_dir.is_dir():
                    continue
                for _clone in _proj_dir.iterdir():
                    if not (_clone / ".git").exists():
                        continue
                    try:
                        import subprocess  # noqa: PLC0415
                        _r = _scrubbed_run(
                            ["git", "remote", "get-url", "origin"],
                            cwd=str(_clone), capture_output=True,
                            text=True, timeout=5,
                        )
                        if _slug and _slug in _r.stdout.strip().lower():
                            workspace_path = str(_clone)
                            break
                    except Exception:
                        continue
                if workspace_path:
                    break
    except Exception as _ws_err:  # noqa: BLE001
        _log.info("reproduce_bug: workspace resolve skipped: %s", _ws_err)

    if not workspace_path:
        return PreviewResult(
            status="skipped", repo=repo, branch=branch,
            error="no on-disk clone found for reproduce preview",
        )

    return await build_preview_for_workspace(
        workspace_path=workspace_path,
        repo=repo,
        branch=branch,
        session_id=session_id,
        tag_prefix="reproduce",
    )


async def stop_preview_by_handle(application_uuid: str, deployment_row_id: int | None = None) -> None:
    """Stop a previously-deployed preview.

    Behavior depends on Coolify mode:
      - native (coolify-native true): STOP only — preserve the
        long-lived app + deployment history so customer can revert.
        Apps are eventually GC'd by `reap_idle_preview_apps` after
        7 days idle.
      - legacy: stop + delete — same as before (one-app-per-preview
        pattern can't preserve history anyway).
    """
    if coolify.native_enabled():
        try:
            await coolify.stop_preview_app(application_uuid)
        except Exception as e:
            _log.warning("stop_preview_app (native) %s: %s", application_uuid, e)
        if deployment_row_id:
            try:
                preview_config.mark_preview_stopped(deployment_row_id)
            except Exception:
                pass
        return

    handle = coolify.PreviewHandle(
        application_uuid=application_uuid,
        project_uuid="",
        deployment_uuid="",
        fqdn="",
        status="",
        branch="",
        repo="",
        server_uuid="",
    )
    try:
        await coolify.stop_preview(handle, delete=True)
    except Exception as e:
        _log.warning("stop_preview %s: %s", application_uuid, e)
    if deployment_row_id:
        try:
            preview_config.mark_preview_stopped(deployment_row_id)
        except Exception:
            pass


def _resolve_env_template(template: dict[str, Any] | None) -> dict[str, str]:
    """Template values of the form `$VAR` / `${VAR}` are resolved against
    process env. Literals pass through. Secrets never live in the template."""
    if not template:
        return {}
    out: dict[str, str] = {}
    for key, raw in template.items():
        if not isinstance(raw, str):
            out[key] = str(raw)
            continue
        if raw.startswith("${") and raw.endswith("}"):
            out[key] = os.getenv(raw[2:-1], "")
        elif raw.startswith("$"):
            out[key] = os.getenv(raw[1:], "")
        else:
            out[key] = raw
    return out


def _slug_to_project(repo: str) -> str:
    return repo.replace("/", "-").replace("_", "-").lower()[:56]


def _short_app_name(repo: str, tag: str) -> str:
    base = repo.split("/")[-1].lower()
    return f"{base[:20]}-{tag[:12]}"[:40]


# ─────────────────────────────────────────────────────────────────────
# Janitor — reap idle preview deployments (Phase 1.5/1.6)
# ─────────────────────────────────────────────────────────────────────


async def reap_idle_preview_deployments(
    *,
    idle_hours: int = 24,
    delete_after_hours: int = 168,
) -> dict[str, int]:
    """Janitor entry point. Stops preview deployments idle longer
    than `idle_hours`, deletes apps idle longer than `delete_after_hours`
    (default 7 days). Reads `preview_deployments` table for state.

    Designed to be invoked by a cron/scheduler (Phase 1.6) every
    1-4 hours. Returns counts so the cron can log/emit metrics.

    Honors Coolify mode:
      - native: stop after idle_hours, delete after delete_after_hours
      - legacy: stop + delete on first sweep (matches old "one-shot"
        semantics; nothing to preserve there)
    """
    stopped = 0
    deleted = 0
    errors = 0

    try:
        import db
    except Exception as e:
        _log.warning("reap: db import failed: %s", e)
        return {"stopped": 0, "deleted": 0, "errors": 1}

    _native = coolify.native_enabled()

    try:
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT id, coolify_application_uuid, status, created_at, ready_at
                FROM preview_deployments
                WHERE status IN ('running', 'pending')
                  AND coolify_application_uuid IS NOT NULL
                  AND coolify_application_uuid <> ''
                  AND coolify_application_uuid <> 'pending'
                  AND COALESCE(ready_at, created_at) < NOW() - (%s || ' hours')::interval
                ORDER BY COALESCE(ready_at, created_at) ASC
                LIMIT 200
                """,
                (str(int(idle_hours)),),
            )
            rows = cur.fetchall() or []
    except Exception as e:
        _log.warning("reap: query failed: %s", e)
        return {"stopped": 0, "deleted": 0, "errors": 1}

    for row in rows:
        # row may be a tuple or DictCursor row depending on db config.
        try:
            row_id = row[0] if not isinstance(row, dict) else row["id"]
            app_uuid = row[1] if not isinstance(row, dict) else row["coolify_application_uuid"]
            ready_at = row[4] if not isinstance(row, dict) else row.get("ready_at")
        except Exception:
            errors += 1
            continue

        if not app_uuid:
            continue

        # Determine action based on age + mode.
        try:
            from datetime import datetime, timezone
            anchor = ready_at or (row[3] if not isinstance(row, dict) else row.get("created_at"))
            if anchor is None:
                anchor = datetime.now(timezone.utc)
            age_hours = (datetime.now(timezone.utc) - anchor).total_seconds() / 3600.0
        except Exception:
            age_hours = float(idle_hours)  # safe default — at least stop

        try:
            if _native:
                if age_hours >= delete_after_hours:
                    await coolify.delete_application(app_uuid)
                    deleted += 1
                else:
                    await coolify.stop_preview_app(app_uuid)
                    stopped += 1
            else:
                # Legacy: stop + delete on first sweep.
                await coolify.stop_preview(
                    coolify.PreviewHandle(
                        application_uuid=app_uuid, project_uuid="",
                        deployment_uuid="", fqdn="", status="",
                        branch="", repo="", server_uuid="",
                    ),
                    delete=True,
                )
                deleted += 1
        except Exception as e:
            errors += 1
            _log.warning("reap: cleanup failed for app=%s: %s", app_uuid, e)
            continue

        # Update row status.
        try:
            with db.get_cursor() as cur:
                cur.execute(
                    "UPDATE preview_deployments SET status='stopped', stopped_at=NOW() WHERE id=%s",
                    (row_id,),
                )
        except Exception as e:
            _log.warning("reap: row %s update failed: %s", row_id, e)
            errors += 1

    _log.info(
        "reap_idle_preview_deployments done: stopped=%d deleted=%d errors=%d "
        "(idle_h=%d delete_h=%d native=%s)",
        stopped, deleted, errors, idle_hours, delete_after_hours, _native,
    )
    return {"stopped": stopped, "deleted": deleted, "errors": errors}
