"""workspace/cleanup.py — periodic workspace_files orphan removal.

The `workspace_files` table holds a few categories of rows:

  scope='project'    — repo metadata files (CLAUDE.md, SKILLS.md, etc.)
                       per project. ~5 rows per project. Should disappear
                       when the project is deleted.
  scope='workspace'  — workspace-level context files. Same lifecycle as
                       the workspace.
  scope='wa_auth'    — WhatsApp Baileys authentication state (pre-keys,
                       sessions). DO NOT clean — Baileys owns its own
                       key lifecycle and the bytes here are session-
                       critical until the bot reconnects.
  scope='lock'       — recovery agent's leadership lock. DO NOT clean.

Pre-2026-05-01 nothing pruned these. With the FKs we added in
migration 034, deleting a tenant cascades to most analytics — but
NOT to workspace_files (the column is `scope_id`, not the
parent's id). This cron fills that gap.

What this cron does
-------------------
1. Orphan project rows: scope='project' AND scope_id ∉ projects.id
2. Orphan workspace rows: scope='workspace' AND scope_id ∉ workspaces.id
3. Tenant orphans for safe-to-clean scopes: tenant_id ∉ tenants.id

Hard rules
----------
* Never touch scope='wa_auth' or scope='lock' — those have their own
  lifecycle.
* Cap at 5000 deletes per run so a long-running customer with lots
  of historical data doesn't lock the table for the world.
* Log per-category counts so the operator can see what got pruned.

Schedule: nightly at 03:00 UTC (handled by job_queue/worker.py via
arq.cron — same mechanism that runs sweep_auto_approvals).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

import db
from observability.logging import get_logger

_log = get_logger("squadcode.cleanup")

# Configurable via env so a misbehaving cleanup can be widened/throttled
# without a deploy.
_MAX_DELETES_PER_RUN = 5000

# Scopes this cron WILL NOT touch under any circumstance.
_PROTECTED_SCOPES = frozenset({"wa_auth", "lock"})


@dataclass
class CleanupResult:
    project_orphans_deleted: int = 0
    workspace_orphans_deleted: int = 0
    tenant_orphans_deleted: int = 0
    capped_early: bool = False
    elapsed_ms: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return (
            self.project_orphans_deleted
            + self.workspace_orphans_deleted
            + self.tenant_orphans_deleted
        )


def _delete_capped(sql: str, params: tuple, cap: int) -> int:
    """DELETE … WHERE … LIMIT cap, returns rowcount.

    Postgres doesn't support LIMIT on DELETE directly — we use the
    `WHERE id IN (SELECT id ... LIMIT cap)` trick. Caller passes the
    full WHERE clause; we wrap it.
    """
    sql_capped = f"""
        DELETE FROM workspace_files
         WHERE id IN (
             SELECT id FROM workspace_files
              WHERE {sql}
              LIMIT %s
         )
    """
    return db.execute(sql_capped, params + (cap,))


def cleanup_once(*, max_deletes: int = _MAX_DELETES_PER_RUN) -> CleanupResult:
    """Single cleanup pass. Returns a structured result for logging."""
    started = time.time()
    out = CleanupResult()
    budget = max_deletes

    # ── 1. Orphan project rows ─────────────────────────────────────────
    if budget > 0:
        try:
            n = _delete_capped(
                """scope = 'project'
                   AND NOT EXISTS (
                       SELECT 1 FROM projects p WHERE p.id = workspace_files.scope_id
                   )""",
                (),
                budget,
            )
            out.project_orphans_deleted = max(0, n)
            budget -= out.project_orphans_deleted
        except Exception as e:  # noqa: BLE001
            out.errors.append(f"project_orphans: {type(e).__name__}: {e}")

    # ── 2. Orphan workspace rows ───────────────────────────────────────
    if budget > 0:
        try:
            n = _delete_capped(
                """scope = 'workspace'
                   AND NOT EXISTS (
                       SELECT 1 FROM workspaces w WHERE w.id = workspace_files.scope_id
                   )""",
                (),
                budget,
            )
            out.workspace_orphans_deleted = max(0, n)
            budget -= out.workspace_orphans_deleted
        except Exception as e:  # noqa: BLE001
            out.errors.append(f"workspace_orphans: {type(e).__name__}: {e}")

    # ── 3. Tenant orphans on safe scopes ───────────────────────────────
    # Only scopes that are NOT in _PROTECTED_SCOPES. wa_auth + lock have
    # their own lifecycle and must not be touched even if the tenant
    # row is missing (e.g. wa_auth is keyed by 'default' across all
    # tenants and would catch an empty tenant_id otherwise).
    if budget > 0:
        try:
            placeholders = ", ".join(["%s"] * len(_PROTECTED_SCOPES))
            n = _delete_capped(
                f"""scope NOT IN ({placeholders})
                   AND NOT EXISTS (
                       SELECT 1 FROM tenants t WHERE t.id = workspace_files.tenant_id
                   )""",
                tuple(sorted(_PROTECTED_SCOPES)),
                budget,
            )
            out.tenant_orphans_deleted = max(0, n)
            budget -= out.tenant_orphans_deleted
        except Exception as e:  # noqa: BLE001
            out.errors.append(f"tenant_orphans: {type(e).__name__}: {e}")

    out.capped_early = (budget <= 0)
    out.elapsed_ms = int((time.time() - started) * 1000)

    if out.total or out.errors:
        _log.info(
            "workspace_files.cleanup",
            project_orphans=out.project_orphans_deleted,
            workspace_orphans=out.workspace_orphans_deleted,
            tenant_orphans=out.tenant_orphans_deleted,
            capped=out.capped_early,
            elapsed_ms=out.elapsed_ms,
            errors=out.errors[:3],
        )

    return out
