"""
integrations/preview_config.py — DB access for per-project Coolify preview config.

Thin read/write layer over the `project_preview_config`, `project_pair_config`,
and `preview_deployments` tables introduced in migration 028.

Preview config is keyed by `repo` (e.g. "exampleacademy/Studyportal") so that
onboarding a new repo is a row-insert, not a schema change. Secrets NEVER land
in `env_template` — it stores only keys and shell placeholders that the pipeline
resolves against the tenant's vault at preview-creation time.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from db import get_cursor

_log = logging.getLogger(__name__)


def get_preview_config(repo: str) -> dict[str, Any] | None:
    """Return the preview config row for a repo, or None if previews are not
    enabled for this repo. Matched case-insensitively on the full repo slug."""
    try:
        with get_cursor() as cur:
            cur.execute(
                """
                SELECT id, repo, coolify_project_uuid, coolify_server_uuid,
                       coolify_project_name, build_pack, build_context_path,
                       ports_exposes, env_template, service_name, internal_port,
                       healthcheck_path, enabled, notes
                FROM project_preview_config
                WHERE LOWER(repo) = LOWER(%s) AND enabled = TRUE
                """,
                (repo,),
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        _log.warning("get_preview_config(%s) failed: %s", repo, e)
        return None


def upsert_preview_config(
    *,
    repo: str,
    coolify_project_name: str,
    build_pack: str = "nixpacks",
    coolify_project_uuid: str | None = None,
    coolify_server_uuid: str | None = None,
    build_context_path: str = ".",
    ports_exposes: str | None = None,
    env_template: dict[str, str] | None = None,
    service_name: str | None = None,
    internal_port: int | None = None,
    healthcheck_path: str = "/",
    notes: str | None = None,
) -> dict[str, Any]:
    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO project_preview_config
                (repo, coolify_project_uuid, coolify_server_uuid, coolify_project_name,
                 build_pack, build_context_path, ports_exposes, env_template,
                 service_name, internal_port, healthcheck_path, notes)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s)
            ON CONFLICT (repo) DO UPDATE SET
                coolify_project_uuid = EXCLUDED.coolify_project_uuid,
                coolify_server_uuid = EXCLUDED.coolify_server_uuid,
                coolify_project_name = EXCLUDED.coolify_project_name,
                build_pack = EXCLUDED.build_pack,
                build_context_path = EXCLUDED.build_context_path,
                ports_exposes = EXCLUDED.ports_exposes,
                env_template = EXCLUDED.env_template,
                service_name = EXCLUDED.service_name,
                internal_port = EXCLUDED.internal_port,
                healthcheck_path = EXCLUDED.healthcheck_path,
                notes = EXCLUDED.notes,
                updated_at = NOW()
            RETURNING id, repo, coolify_project_name, build_pack
            """,
            (
                repo,
                coolify_project_uuid,
                coolify_server_uuid,
                coolify_project_name,
                build_pack,
                build_context_path,
                ports_exposes,
                json.dumps(env_template or {}),
                service_name,
                internal_port,
                healthcheck_path,
                notes,
            ),
        )
        return dict(cur.fetchone())


def get_pair_config(frontend_repo: str, backend_repo: str) -> dict[str, Any] | None:
    try:
        with get_cursor() as cur:
            cur.execute(
                """
                SELECT id, frontend_repo, backend_repo, frontend_env_key,
                       backend_service_alias, extra_env, notes
                FROM project_pair_config
                WHERE LOWER(frontend_repo) = LOWER(%s)
                  AND LOWER(backend_repo) = LOWER(%s)
                """,
                (frontend_repo, backend_repo),
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        _log.warning("get_pair_config(%s, %s) failed: %s", frontend_repo, backend_repo, e)
        return None


def upsert_pair_config(
    *,
    frontend_repo: str,
    backend_repo: str,
    frontend_env_key: str,
    backend_service_alias: str | None = None,
    extra_env: dict[str, str] | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO project_pair_config
                (frontend_repo, backend_repo, frontend_env_key,
                 backend_service_alias, extra_env, notes)
            VALUES (%s, %s, %s, %s, %s::jsonb, %s)
            ON CONFLICT (frontend_repo, backend_repo) DO UPDATE SET
                frontend_env_key = EXCLUDED.frontend_env_key,
                backend_service_alias = EXCLUDED.backend_service_alias,
                extra_env = EXCLUDED.extra_env,
                notes = EXCLUDED.notes
            RETURNING id, frontend_repo, backend_repo, frontend_env_key
            """,
            (
                frontend_repo,
                backend_repo,
                frontend_env_key,
                backend_service_alias,
                json.dumps(extra_env or {}),
                notes,
            ),
        )
        return dict(cur.fetchone())


def record_preview_deployment(
    *,
    session_id: str | None,
    milestone_id: str | None,
    repo: str,
    branch: str,
    phase: str,
    coolify_application_uuid: str,
    coolify_deployment_uuid: str | None = None,
    coolify_project_uuid: str | None = None,
    fqdn: str | None = None,
    url: str | None = None,
    status: str = "pending",
) -> int:
    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO preview_deployments
                (session_id, milestone_id, repo, branch, phase,
                 coolify_application_uuid, coolify_deployment_uuid,
                 coolify_project_uuid, fqdn, url, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                session_id,
                milestone_id,
                repo,
                branch,
                phase,
                coolify_application_uuid,
                coolify_deployment_uuid,
                coolify_project_uuid,
                fqdn,
                url,
                status,
            ),
        )
        return int(cur.fetchone()["id"])


def mark_preview_ready(deployment_row_id: int, *, fqdn: str, url: str) -> None:
    with get_cursor() as cur:
        cur.execute(
            """
            UPDATE preview_deployments
            SET status = 'running', fqdn = %s, url = %s, ready_at = NOW()
            WHERE id = %s
            """,
            (fqdn, url, deployment_row_id),
        )


def mark_preview_failed(deployment_row_id: int, *, error: str) -> None:
    with get_cursor() as cur:
        cur.execute(
            """
            UPDATE preview_deployments
            SET status = 'failed', error = %s, stopped_at = NOW()
            WHERE id = %s
            """,
            (error[:2000], deployment_row_id),
        )


def mark_preview_stopped(deployment_row_id: int) -> None:
    with get_cursor() as cur:
        cur.execute(
            """
            UPDATE preview_deployments
            SET status = 'stopped', stopped_at = NOW()
            WHERE id = %s
            """,
            (deployment_row_id,),
        )
