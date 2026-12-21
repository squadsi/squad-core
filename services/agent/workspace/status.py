"""
status.py — Database-backed status tracking for workspaces and projects

Provides accurate, real-time status tracking for:
- Workspace status (overall health, indexing progress, context files)
- Project status (indexing, context files, repos)
- Repo status (indexing progress, file counts)
- Context file status (generated, updated, missing)

All status is persisted to PostgreSQL and updated in real-time during operations.
All DB access uses db.get_cursor() context manager to prevent connection pool leaks.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Literal, Optional

import db

# ═══════════════════════════════════════════════════════════════════════════
# Status Enums and Models
# ═══════════════════════════════════════════════════════════════════════════

class OverallStatus(str, Enum):
    """Overall status for workspace/project."""
    PENDING = "pending"           # Never indexed
    INDEXING = "indexing"         # Indexing in progress
    GENERATING = "generating"     # Generating context files
    READY = "ready"              # All healthy
    PARTIAL = "partial"          # Some repos indexed, some not
    ERROR = "error"              # Has errors
    STALE = "stale"              # Needs re-indexing (files changed)


class RepoStatus(str, Enum):
    """Status for individual repo."""
    PENDING = "pending"
    QUEUED = "queued"
    INDEXING = "indexing"
    INDEXED = "indexed"
    ERROR = "error"


class ContextFileStatus(str, Enum):
    """Status for context files."""
    MISSING = "missing"
    GENERATING = "generating"
    READY = "ready"
    STALE = "stale"
    ERROR = "error"


@dataclass
class WorkspaceStatusRecord:
    """Workspace status record."""
    workspace_id: str
    tenant_id: Optional[str]
    status: str  # OverallStatus
    projects_total: int = 0
    projects_indexed: int = 0
    repos_total: int = 0
    repos_indexed: int = 0
    files_total: int = 0
    context_claude: str = "missing"  # ContextFileStatus
    context_agents: str = "missing"
    context_skills: str = "missing"
    context_reasoning: str = "missing"
    context_memory: str = "missing"
    last_indexed_at: Optional[str] = None
    last_error: Optional[str] = None
    updated_at: Optional[str] = None


@dataclass
class ProjectStatusRecord:
    """Project status record."""
    project_id: str
    workspace_id: Optional[str]
    tenant_id: Optional[str]
    status: str  # OverallStatus
    repos_total: int = 0
    repos_indexed: int = 0
    files_total: int = 0
    context_claude: str = "missing"
    context_readme: str = "missing"
    context_agents: str = "missing"
    context_reasoning: str = "missing"
    last_indexed_at: Optional[str] = None
    last_error: Optional[str] = None
    indexing_started_at: Optional[str] = None
    updated_at: Optional[str] = None


@dataclass
class RepoStatusRecord:
    """Repository status record."""
    project_id: str
    repo_name: str
    full_repo: str
    status: str  # RepoStatus
    files_indexed: int = 0
    indexing_started_at: Optional[str] = None
    indexed_at: Optional[str] = None
    error_message: Optional[str] = None
    progress_percent: int = 0
    current_operation: Optional[str] = None
    updated_at: Optional[str] = None


# ═══════════════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════════════

def _now() -> str:
    """Current timestamp as ISO string."""
    return datetime.now(timezone.utc).isoformat()


# ═══════════════════════════════════════════════════════════════════════════
# Schema Initialization
# ═══════════════════════════════════════════════════════════════════════════

def init_status_schema():
    """Initialize status tracking tables - handled by db.init_schema()."""
    print("[status] Schema initialized")


# ═══════════════════════════════════════════════════════════════════════════
# Workspace Status Operations
# ═══════════════════════════════════════════════════════════════════════════

def get_workspace_status(workspace_id: str) -> Optional[WorkspaceStatusRecord]:
    """Get status for a workspace."""
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM workspace_status WHERE workspace_id = %s", (workspace_id,))
        row = cur.fetchone()

    if row:
        return WorkspaceStatusRecord(**dict(row))
    return None


def upsert_workspace_status(status: WorkspaceStatusRecord) -> WorkspaceStatusRecord:
    """Insert or update workspace status."""
    status.updated_at = _now()

    with db.get_cursor() as cur:
        cur.execute("""
            INSERT INTO workspace_status (
                workspace_id, tenant_id, status, projects_total, projects_indexed,
                repos_total, repos_indexed, files_total,
                context_claude, context_agents, context_skills, context_reasoning,
                last_indexed_at, last_error, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (workspace_id) DO UPDATE SET
                tenant_id = EXCLUDED.tenant_id,
                status = EXCLUDED.status,
                projects_total = EXCLUDED.projects_total,
                projects_indexed = EXCLUDED.projects_indexed,
                repos_total = EXCLUDED.repos_total,
                repos_indexed = EXCLUDED.repos_indexed,
                files_total = EXCLUDED.files_total,
                context_claude = EXCLUDED.context_claude,
                context_agents = EXCLUDED.context_agents,
                context_skills = EXCLUDED.context_skills,
                context_reasoning = EXCLUDED.context_reasoning,
                last_indexed_at = EXCLUDED.last_indexed_at,
                last_error = EXCLUDED.last_error,
                updated_at = EXCLUDED.updated_at
            RETURNING *
        """, (
            status.workspace_id, status.tenant_id, status.status,
            status.projects_total, status.projects_indexed,
            status.repos_total, status.repos_indexed, status.files_total,
            status.context_claude, status.context_agents, status.context_skills,
            status.context_reasoning,
            status.last_indexed_at, status.last_error, status.updated_at
        ))
        cur.fetchone()

    return status


def update_workspace_status_field(workspace_id: str, **kwargs) -> Optional[WorkspaceStatusRecord]:
    """Update specific fields in workspace status."""
    existing = get_workspace_status(workspace_id)
    if not existing:
        existing = WorkspaceStatusRecord(
            workspace_id=workspace_id,
            tenant_id=kwargs.get("tenant_id"),
            status=kwargs.get("status", OverallStatus.PENDING.value)
        )

    for key, value in kwargs.items():
        if hasattr(existing, key):
            setattr(existing, key, value)

    return upsert_workspace_status(existing)


# ═══════════════════════════════════════════════════════════════════════════
# Project Status Operations
# ═══════════════════════════════════════════════════════════════════════════

def get_project_status(project_id: str) -> Optional[ProjectStatusRecord]:
    """Get status for a project."""
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM project_status WHERE project_id = %s", (project_id,))
        row = cur.fetchone()

    if row:
        return ProjectStatusRecord(**dict(row))
    return None


def get_projects_status_by_workspace(workspace_id: str) -> list[ProjectStatusRecord]:
    """Get all project statuses in a workspace."""
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM project_status WHERE workspace_id = %s", (workspace_id,))
        rows = cur.fetchall()

    results = []
    for row in rows:
        try:
            data = dict(row)
            data.setdefault('status', 'pending')
            data.setdefault('workspace_id', workspace_id)
            data.setdefault('tenant_id', None)
            results.append(ProjectStatusRecord(**data))
        except Exception as e:
            print(f"[status] Error parsing project status row: {e}")
    return results


def upsert_project_status(status: ProjectStatusRecord) -> ProjectStatusRecord:
    """Insert or update project status."""
    status.updated_at = _now()

    with db.get_cursor() as cur:
        cur.execute("""
            INSERT INTO project_status (
                project_id, workspace_id, tenant_id, status,
                repos_total, repos_indexed, files_total,
                context_claude, context_readme, context_agents,
                last_indexed_at, last_error, indexing_started_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (project_id) DO UPDATE SET
                workspace_id = EXCLUDED.workspace_id,
                tenant_id = EXCLUDED.tenant_id,
                status = EXCLUDED.status,
                repos_total = EXCLUDED.repos_total,
                repos_indexed = EXCLUDED.repos_indexed,
                files_total = EXCLUDED.files_total,
                context_claude = EXCLUDED.context_claude,
                context_readme = EXCLUDED.context_readme,
                context_agents = EXCLUDED.context_agents,
                last_indexed_at = EXCLUDED.last_indexed_at,
                last_error = EXCLUDED.last_error,
                indexing_started_at = EXCLUDED.indexing_started_at,
                updated_at = EXCLUDED.updated_at
            RETURNING *
        """, (
            status.project_id, status.workspace_id, status.tenant_id, status.status,
            status.repos_total, status.repos_indexed, status.files_total,
            status.context_claude, status.context_readme, status.context_agents,
            status.last_indexed_at, status.last_error, status.indexing_started_at, status.updated_at
        ))
        cur.fetchone()

    return status


def update_project_status_field(project_id: str, **kwargs) -> Optional[ProjectStatusRecord]:
    """Update specific fields in project status."""
    existing = get_project_status(project_id)
    if not existing:
        existing = ProjectStatusRecord(
            project_id=project_id,
            workspace_id=kwargs.get("workspace_id"),
            tenant_id=kwargs.get("tenant_id"),
            status=kwargs.get("status", OverallStatus.PENDING.value)
        )

    for key, value in kwargs.items():
        if hasattr(existing, key):
            setattr(existing, key, value)

    return upsert_project_status(existing)


# ═══════════════════════════════════════════════════════════════════════════
# Repo Status Operations
# ═══════════════════════════════════════════════════════════════════════════

def get_repo_status(project_id: str, repo_name: str) -> Optional[RepoStatusRecord]:
    """Get status for a repository."""
    with db.get_cursor() as cur:
        cur.execute(
            "SELECT * FROM repo_status WHERE project_id = %s AND repo_name = %s",
            (project_id, repo_name)
        )
        row = cur.fetchone()

    if row:
        return RepoStatusRecord(**dict(row))
    return None


def get_repos_status_by_project(project_id: str) -> list[RepoStatusRecord]:
    """Get all repo statuses for a project."""
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM repo_status WHERE project_id = %s", (project_id,))
        rows = cur.fetchall()

    results = []
    for row in rows:
        try:
            data = dict(row)
            data.setdefault('status', 'pending')
            data.setdefault('full_repo', '')
            results.append(RepoStatusRecord(**data))
        except Exception as e:
            print(f"[status] Error parsing repo status row: {e}")
    return results


def get_all_repos_status() -> dict[str, list[RepoStatusRecord]]:
    """Get all repo statuses grouped by project_id. Single query for efficiency."""
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM repo_status")
        rows = cur.fetchall()

    results: dict[str, list[RepoStatusRecord]] = {}
    for row in rows:
        try:
            data = dict(row)
            data.setdefault('status', 'pending')
            data.setdefault('full_repo', '')
            pid = data.get('project_id', '')
            if pid not in results:
                results[pid] = []
            results[pid].append(RepoStatusRecord(**data))
        except Exception as e:
            print(f"[status] Error parsing repo status row: {e}")
    return results


def upsert_repo_status(status: RepoStatusRecord) -> RepoStatusRecord:
    """Insert or update repo status."""
    status.updated_at = _now()

    with db.get_cursor() as cur:
        cur.execute("""
            INSERT INTO repo_status (
                project_id, repo_name, full_repo, status,
                files_indexed, indexing_started_at, indexed_at,
                error_message, progress_percent, current_operation, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (project_id, repo_name) DO UPDATE SET
                full_repo = EXCLUDED.full_repo,
                status = EXCLUDED.status,
                files_indexed = EXCLUDED.files_indexed,
                indexing_started_at = EXCLUDED.indexing_started_at,
                indexed_at = EXCLUDED.indexed_at,
                error_message = EXCLUDED.error_message,
                progress_percent = EXCLUDED.progress_percent,
                current_operation = EXCLUDED.current_operation,
                updated_at = EXCLUDED.updated_at
            RETURNING *
        """, (
            status.project_id, status.repo_name, status.full_repo, status.status,
            status.files_indexed, status.indexing_started_at, status.indexed_at,
            status.error_message, status.progress_percent, status.current_operation,
            status.updated_at
        ))
        cur.fetchone()

    return status


def update_repo_status_field(project_id: str, repo_name: str, **kwargs) -> Optional[RepoStatusRecord]:
    """Update specific fields in repo status."""
    existing = get_repo_status(project_id, repo_name)
    if not existing:
        existing = RepoStatusRecord(
            project_id=project_id,
            repo_name=repo_name,
            full_repo=kwargs.get("full_repo", ""),
            status=RepoStatus.PENDING.value
        )

    for key, value in kwargs.items():
        if hasattr(existing, key):
            setattr(existing, key, value)

    return upsert_repo_status(existing)


# ═══════════════════════════════════════════════════════════════════════════
# High-Level Status Operations
# ═══════════════════════════════════════════════════════════════════════════

def start_project_indexing(project_id: str, workspace_id: str = None, tenant_id: str = None, repos: list[str] = None):
    """Mark project as indexing started."""
    now = _now()

    update_project_status_field(
        project_id,
        workspace_id=workspace_id,
        tenant_id=tenant_id,
        status=OverallStatus.INDEXING.value,
        indexing_started_at=now,
        last_error=None,
        repos_total=len(repos) if repos else 0
    )

    if workspace_id:
        update_workspace_status_field(
            workspace_id,
            tenant_id=tenant_id,
            status=OverallStatus.INDEXING.value
        )

    if repos:
        for repo_name in repos:
            update_repo_status_field(
                project_id, repo_name,
                status=RepoStatus.QUEUED.value,
                progress_percent=0,
                error_message=None
            )


def start_repo_indexing(project_id: str, repo_name: str, full_repo: str):
    """Mark a specific repo as indexing started."""
    update_repo_status_field(
        project_id, repo_name,
        full_repo=full_repo,
        status=RepoStatus.INDEXING.value,
        indexing_started_at=_now(),
        progress_percent=0,
        current_operation="Fetching files..."
    )


def update_repo_progress(project_id: str, repo_name: str, progress: int, operation: str = None):
    """Update repo indexing progress (0-100)."""
    update_repo_status_field(
        project_id, repo_name,
        progress_percent=progress,
        current_operation=operation
    )


def complete_repo_indexing(project_id: str, repo_name: str, files_indexed: int, error: str = None):
    """Mark repo indexing as complete."""
    now = _now()
    status = RepoStatus.ERROR.value if error else RepoStatus.INDEXED.value

    update_repo_status_field(
        project_id, repo_name,
        status=status,
        files_indexed=files_indexed,
        indexed_at=now,
        progress_percent=100,
        error_message=error,
        current_operation=None
    )

    _recalculate_project_status(project_id)


def complete_project_indexing(project_id: str, total_files: int, error: str = None):
    """Mark project indexing as complete."""
    now = _now()
    status = OverallStatus.ERROR.value if error else OverallStatus.READY.value

    update_project_status_field(
        project_id,
        status=status,
        files_total=total_files,
        last_indexed_at=now,
        last_error=error,
        indexing_started_at=None
    )

    project_status = get_project_status(project_id)
    if project_status and project_status.workspace_id:
        _recalculate_workspace_status(project_status.workspace_id)


def update_context_file_status(
    entity_type: Literal["workspace", "project"],
    entity_id: str,
    file_type: Literal["claude", "readme", "agents", "skills", "reasoning"],
    status: ContextFileStatus,
    tenant_id: str = None
):
    """Update context file status."""
    field_name = f"context_{file_type}"
    print(f"[status] Updating {entity_type}/{entity_id} {file_type}={status.value}")

    if entity_type == "workspace":
        update_workspace_status_field(entity_id, tenant_id=tenant_id, **{field_name: status.value})
    else:
        update_project_status_field(entity_id, tenant_id=tenant_id, **{field_name: status.value})


def _recalculate_project_status(project_id: str):
    """Recalculate project aggregate status from repo statuses."""
    repos = get_repos_status_by_project(project_id)
    if not repos:
        return

    total = len(repos)
    indexed = sum(1 for r in repos if r.status == RepoStatus.INDEXED.value)
    files_total = sum(r.files_indexed for r in repos)
    has_error = any(r.status == RepoStatus.ERROR.value for r in repos)
    has_pending = any(r.status in [RepoStatus.PENDING.value, RepoStatus.QUEUED.value] for r in repos)
    is_indexing = any(r.status == RepoStatus.INDEXING.value for r in repos)

    if is_indexing:
        status = OverallStatus.INDEXING.value
    elif has_error:
        status = OverallStatus.ERROR.value
    elif has_pending:
        status = OverallStatus.PARTIAL.value
    elif indexed == total:
        status = OverallStatus.READY.value
    else:
        status = OverallStatus.PARTIAL.value

    update_project_status_field(
        project_id,
        repos_total=total,
        repos_indexed=indexed,
        files_total=files_total,
        status=status
    )


def _recalculate_workspace_status(workspace_id: str):
    """Recalculate workspace aggregate status from project statuses."""
    projects = get_projects_status_by_workspace(workspace_id)
    if not projects:
        return

    total_projects = len(projects)
    indexed_projects = sum(1 for p in projects if p.status == OverallStatus.READY.value)
    total_repos = sum(p.repos_total for p in projects)
    indexed_repos = sum(p.repos_indexed for p in projects)
    total_files = sum(p.files_total for p in projects)
    has_error = any(p.status == OverallStatus.ERROR.value for p in projects)
    is_indexing = any(p.status == OverallStatus.INDEXING.value for p in projects)

    if is_indexing:
        status = OverallStatus.INDEXING.value
    elif has_error:
        status = OverallStatus.ERROR.value
    elif indexed_projects == total_projects and total_projects > 0:
        status = OverallStatus.READY.value
    elif indexed_projects > 0:
        status = OverallStatus.PARTIAL.value
    else:
        status = OverallStatus.PENDING.value

    update_workspace_status_field(
        workspace_id,
        projects_total=total_projects,
        projects_indexed=indexed_projects,
        repos_total=total_repos,
        repos_indexed=indexed_repos,
        files_total=total_files,
        status=status
    )


# ═══════════════════════════════════════════════════════════════════════════
# API Response Helpers
# ═══════════════════════════════════════════════════════════════════════════

def get_workspace_status_summary(workspace_id: str) -> dict:
    """Get workspace status as API-friendly dict."""
    status = get_workspace_status(workspace_id)
    if not status:
        return {
            "workspace_id": workspace_id,
            "status": OverallStatus.PENDING.value,
            "projects": {"total": 0, "indexed": 0},
            "repos": {"total": 0, "indexed": 0},
            "files": 0,
            "context_files": {
                "claude": ContextFileStatus.MISSING.value,
                "agents": ContextFileStatus.MISSING.value,
                "skills": ContextFileStatus.MISSING.value,
                "reasoning": ContextFileStatus.MISSING.value
            },
            "last_indexed_at": None,
            "last_error": None
        }

    return {
        "workspace_id": status.workspace_id,
        "status": status.status,
        "projects": {
            "total": status.projects_total,
            "indexed": status.projects_indexed
        },
        "repos": {
            "total": status.repos_total,
            "indexed": status.repos_indexed
        },
        "files": status.files_total,
        "context_files": {
            "claude": status.context_claude,
            "agents": status.context_agents,
            "skills": status.context_skills,
            "reasoning": status.context_reasoning
        },
        "last_indexed_at": status.last_indexed_at,
        "last_error": status.last_error,
        "updated_at": status.updated_at
    }


def _reconcile_from_index_meta(project_id: str) -> None:
    """One-shot read-time heal: if `index_meta` shows files indexed for
    a repo but `repo_status` is stuck at 'pending', write the correct
    'indexed' state. Creates a missing project_status row if needed.

    GUARD against racing a live run:
      - Skip rows whose status is currently 'indexing' or 'queued' — a
        run is actively writing those, don't trample.
      - Skip rows whose last update is recent (<RECONCILE_GRACE_SEC, default
        180s). If a run is mid-vectors-or-atlas (the long silent phases
        after FTS commits), index_meta.file_count is already > 0 but
        repo_status is still legitimately 'indexing'. Healing too eagerly
        flips project_status to 'ready' and the UI loading bar disappears
        mid-run (founder bug 2026-05-11).
      - Only heal rows whose status is 'pending'/'error'/(missing) AND
        haven't been touched in the grace window.

    Why this exists: a separate class of bugs (asyncio task GC, scanner
    bypass) could leave repo_status stuck while the FTS index was
    perfectly populated. UI showed 0% readiness for fully-indexed repos.
    This function bridges that gap WITHOUT interfering with live runs.
    """
    import os as _os
    grace_sec = int(_os.getenv("SQ_RECONCILE_GRACE_SEC", "180") or 180)
    try:
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT repo_name, full_repo, file_count, indexed_at "
                "FROM index_meta WHERE project_id = %s AND file_count > 0",
                (project_id,),
            )
            meta_rows = cur.fetchall() or []
        if not meta_rows:
            return
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(seconds=grace_sec)
        any_healed = False
        for r in meta_rows:
            d = dict(r) if hasattr(r, "keys") else r
            repo_name = d.get("repo_name") if isinstance(d, dict) else d[0]
            full_repo = d.get("full_repo") if isinstance(d, dict) else d[1]
            file_count = d.get("file_count") if isinstance(d, dict) else d[2]
            indexed_at = d.get("indexed_at") if isinstance(d, dict) else d[3]
            if not repo_name:
                continue
            existing = get_repo_status(project_id, repo_name)
            # Already healthy — nothing to do.
            if existing and existing.status == RepoStatus.INDEXED.value:
                continue
            # Live run in flight — must NOT trample.
            if existing and existing.status in (
                RepoStatus.INDEXING.value, RepoStatus.QUEUED.value,
            ):
                continue
            # Recently-updated row that hasn't yet flipped to 'indexed' —
            # likely still mid-pipeline (vectors/atlas/etc). Wait it out.
            if existing and existing.updated_at:
                try:
                    upd = existing.updated_at
                    if isinstance(upd, str):
                        upd = datetime.fromisoformat(upd.replace("Z", "+00:00"))
                    if upd > cutoff:
                        continue
                except Exception:
                    pass
            # Stale + safe to heal.
            update_repo_status_field(
                project_id, repo_name,
                full_repo=full_repo or (existing.full_repo if existing else ""),
                status=RepoStatus.INDEXED.value,
                files_indexed=int(file_count or 0),
                indexed_at=indexed_at.isoformat() if indexed_at else _now(),
                progress_percent=100,
                error_message=None,
                current_operation=None,
            )
            any_healed = True
        if any_healed:
            _recalculate_project_status(project_id)
    except Exception as e:
        print(f"[status] reconcile failed for {project_id}: {e}", flush=True)


def get_project_status_summary(project_id: str) -> dict:
    """Get project status as API-friendly dict."""
    # Heal stale bookkeeping rows before reading — see _reconcile_from_index_meta.
    _reconcile_from_index_meta(project_id)
    status = get_project_status(project_id)
    repos = get_repos_status_by_project(project_id)

    if not status:
        return {
            "project_id": project_id,
            "status": OverallStatus.PENDING.value,
            "repos": {"total": 0, "indexed": 0, "details": []},
            "files": 0,
            "context_files": {
                "claude": ContextFileStatus.MISSING.value,
                "readme": ContextFileStatus.MISSING.value,
                "agents": ContextFileStatus.MISSING.value
            },
            "indexing_in_progress": False,
            "last_indexed_at": None,
            "last_error": None
        }

    return {
        "project_id": status.project_id,
        "workspace_id": status.workspace_id,
        "status": status.status,
        "repos": {
            "total": status.repos_total,
            "indexed": status.repos_indexed,
            "details": [
                {
                    "name": r.repo_name,
                    "full_repo": r.full_repo,
                    "status": r.status,
                    "files": r.files_indexed,
                    "progress": r.progress_percent,
                    "operation": r.current_operation,
                    "indexed_at": r.indexed_at,
                    "error": r.error_message
                }
                for r in repos
            ]
        },
        "files": status.files_total,
        "context_files": {
            "claude": status.context_claude,
            "readme": status.context_readme,
            "agents": status.context_agents
        },
        "indexing_in_progress": status.status == OverallStatus.INDEXING.value,
        "indexing_started_at": status.indexing_started_at,
        "last_indexed_at": status.last_indexed_at,
        "last_error": status.last_error,
        "updated_at": status.updated_at
    }


# Initialize schema on import
try:
    init_status_schema()
except Exception as e:
    print(f"[status] Schema init warning: {e}")
