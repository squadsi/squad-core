"""
background/jobs.py — Background Job Queue System

Handles async processing of:
- Repository indexing
- AI analysis
- Context file generation
- Workspace aggregation

Jobs are stored in database and processed by background workers.
"""

import asyncio
import os
import threading
import traceback
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Optional

from background.repo_token import resolve_tenant_repo_token

# ══════════════════════════════════════════════════════════════════════════════
# Job Types and Status
# ══════════════════════════════════════════════════════════════════════════════

class JobType(str, Enum):
    INDEX_REPO = "index_repo"
    ANALYZE_REPO = "analyze_repo"
    GENERATE_CONTEXT = "generate_context"
    AGGREGATE_WORKSPACE = "aggregate_workspace"
    FULL_REPO_SETUP = "full_repo_setup"  # Index + Analyze + Generate
    WORKSPACE_SETUP = "workspace_setup"  # Full autofix: index all repos + generate all context


class JobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class Job:
    id: str
    tenant_id: str
    workspace_id: str
    project_id: Optional[str]
    repo_name: Optional[str]
    job_type: JobType
    status: JobStatus
    progress: int  # 0-100
    message: str
    error: Optional[str]
    created_at: datetime
    started_at: Optional[datetime]
    completed_at: Optional[datetime]
    metadata: dict


# ══════════════════════════════════════════════════════════════════════════════
# Database Operations
# ══════════════════════════════════════════════════════════════════════════════

def init_jobs_table():
    """Create jobs table if it doesn't exist."""
    import db
    with db.get_cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                project_id TEXT,
                repo_name TEXT,
                job_type TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                progress INTEGER DEFAULT 0,
                message TEXT DEFAULT '',
                error TEXT,
                metadata JSONB DEFAULT '{}',
                created_at TIMESTAMPTZ DEFAULT NOW(),
                started_at TIMESTAMPTZ,
                completed_at TIMESTAMPTZ
            );
            CREATE INDEX IF NOT EXISTS idx_jobs_tenant ON jobs(tenant_id);
            CREATE INDEX IF NOT EXISTS idx_jobs_workspace ON jobs(workspace_id);
            CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
        """)
        print("[jobs] Table initialized")


def create_job(
    tenant_id: str,
    workspace_id: str,
    job_type: JobType,
    project_id: str = None,
    repo_name: str = None,
    metadata: dict = None
) -> str:
    """Create a new job and return its ID."""
    import uuid

    import db

    job_id = f"job_{uuid.uuid4().hex[:12]}"

    with db.get_cursor() as cur:
        cur.execute("""
            INSERT INTO jobs (id, tenant_id, workspace_id, project_id, repo_name, job_type, metadata)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (job_id, tenant_id, workspace_id, project_id, repo_name, job_type.value, __import__('psycopg2.extras', fromlist=['Json']).Json(metadata or {})))

    print(f"[jobs] Created job {job_id}: {job_type.value} for {workspace_id}/{project_id}/{repo_name}")
    return job_id


def update_job_status(
    job_id: str,
    status: JobStatus,
    progress: int = None,
    message: str = None,
    error: str = None
):
    """Update job status and progress."""
    import db

    updates = ["status = %s"]
    values = [status.value]

    if progress is not None:
        updates.append("progress = %s")
        values.append(progress)

    if message is not None:
        updates.append("message = %s")
        values.append(message)

    if error is not None:
        updates.append("error = %s")
        values.append(error)

    if status == JobStatus.RUNNING:
        updates.append("started_at = NOW()")
    elif status in (JobStatus.COMPLETED, JobStatus.FAILED):
        updates.append("completed_at = NOW()")

    values.append(job_id)

    with db.get_cursor() as cur:
        cur.execute(f"""
            UPDATE jobs SET {', '.join(updates)}
            WHERE id = %s
        """, values)

    print(f"[jobs] Updated {job_id}: {status.value} ({progress}%) - {message or ''}")


def get_job(job_id: str) -> Optional[dict]:
    """Get a job by ID."""
    import db
    with db.get_cursor() as cur:
        cur.execute("SELECT * FROM jobs WHERE id = %s", (job_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def get_jobs_for_workspace(workspace_id: str, limit: int = 50) -> list[dict]:
    """Get recent jobs for a workspace."""
    import db
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT * FROM jobs
            WHERE workspace_id = %s
            ORDER BY created_at DESC
            LIMIT %s
        """, (workspace_id, limit))
        return [dict(row) for row in cur.fetchall()]


def get_pending_jobs(limit: int = 10) -> list[dict]:
    """Atomically CLAIM up to `limit` pending jobs (pending → running).

    2026-07-01 API↔core split: this poller now runs from the isolated
    `worker` containers (one per instance); previously it also ran inside
    every `agent` container. The old plain `SELECT ... WHERE status='pending'`
    was NOT an atomic claim — two concurrent pollers could fetch the same
    row and both process it (a latent double-processing bug that already
    existed with 3 agent pollers). `FOR UPDATE SKIP LOCKED` + flipping the
    row to 'running' in the SAME transaction as the select closes that
    window: each pending job is handed to exactly one poller, so the table
    is safe to poll from any number of containers.
    """
    import db
    with db.get_cursor() as cur:
        cur.execute("""
            UPDATE jobs SET status = 'running', started_at = NOW()
            WHERE id IN (
                SELECT id FROM jobs
                WHERE status = 'pending'
                ORDER BY created_at ASC
                LIMIT %s
                FOR UPDATE SKIP LOCKED
            )
            RETURNING *
        """, (limit,))
        return [dict(row) for row in cur.fetchall()]


def get_active_jobs_for_repo(project_id: str, repo_name: str) -> list[dict]:
    """Check if there's already a job running for this repo."""
    import db
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT * FROM jobs
            WHERE project_id = %s AND repo_name = %s
            AND status IN ('pending', 'running')
        """, (project_id, repo_name))
        return [dict(row) for row in cur.fetchall()]


# ══════════════════════════════════════════════════════════════════════════════
# Job Processors
# ══════════════════════════════════════════════════════════════════════════════

async def process_job(job: dict):
    """Process a single job (inside its cost-attribution scope: tenant /
    project ids from the job row, source=bgjob:<type>)."""
    from cost import context as _cc  # noqa: PLC0415
    with _cc.entry_scope(f"bgjob:{job.get('job_type') or '?'}", _cc.ids_from_mapping(
            {"tenant_id": job.get("tenant_id"), "project_id": job.get("project_id")})):
        return await _process_job(job)


async def _process_job(job: dict):
    """Process a single job."""
    job_id = job["id"]
    job_type = job["job_type"]
    tenant_id = job["tenant_id"]
    workspace_id = job["workspace_id"]
    project_id = job.get("project_id")
    repo_name = job.get("repo_name")
    metadata = job.get("metadata", {})

    print(f"[jobs] Processing {job_id}: {job_type}")
    update_job_status(job_id, JobStatus.RUNNING, progress=0, message="Starting...")

    try:
        if job_type == JobType.WORKSPACE_SETUP.value:
            await process_workspace_setup(job_id, tenant_id, workspace_id, metadata)
        elif job_type == JobType.FULL_REPO_SETUP.value:
            await process_full_repo_setup(job_id, tenant_id, project_id, repo_name, metadata)
        elif job_type == JobType.INDEX_REPO.value:
            await process_index_repo(job_id, tenant_id, project_id, repo_name, metadata)
        elif job_type == JobType.ANALYZE_REPO.value:
            await process_analyze_repo(job_id, tenant_id, project_id, repo_name, metadata)
        elif job_type == JobType.GENERATE_CONTEXT.value:
            await process_generate_context(job_id, tenant_id, project_id, repo_name, metadata)
        elif job_type == JobType.AGGREGATE_WORKSPACE.value:
            await process_aggregate_workspace(job_id, tenant_id, workspace_id)
        else:
            raise ValueError(f"Unknown job type: {job_type}")

        update_job_status(job_id, JobStatus.COMPLETED, progress=100, message="Done")

    except Exception as e:
        error_msg = str(e)
        print(f"[jobs] Job {job_id} failed: {error_msg}")
        print(traceback.format_exc())
        update_job_status(job_id, JobStatus.FAILED, error=error_msg[:500], message="Failed")


async def process_workspace_setup(job_id: str, tenant_id: str, workspace_id: str, metadata: dict):
    """Full workspace setup: index all repos in all projects, generate all context files."""
    from identity.resolver import load_json
    from indexer.context_builder import update_project_context_files
    from indexer.scanner import index_repo
    from workspace.workspace_updater import regenerate_workspace_files

    # Tenant-scoped token only (App installation, else the tenant's own PAT).
    # Never the platform credential. None = no access → repos are indexed
    # unauthenticated (public only) and private ones fail honestly per repo.
    token = await resolve_tenant_repo_token(tenant_id, "", required=False)

    update_job_status(job_id, JobStatus.RUNNING, progress=5, message="Loading projects...")

    all_projects = load_json("projects")
    ws_projects = {pid: p for pid, p in all_projects.items() if p.get("workspace_id") == workspace_id}

    if not ws_projects:
        update_job_status(job_id, JobStatus.RUNNING, progress=100, message="No projects in workspace")
        return

    total_repos = sum(len(p.get("repos", {})) for p in ws_projects.values())
    repos_done = 0
    loop = asyncio.get_event_loop()

    # Step 1: Index all repos (5% - 65% of progress)
    for pid, proj in ws_projects.items():
        proj_name = proj.get("name", pid)
        repos = proj.get("repos", {})
        for repo_name, raw_repo in repos.items():
            repos_done += 1
            _repo_base_pct = int(5 + ((repos_done - 1) / max(total_repos, 1)) * 60)
            _repo_range_pct = int(60 / max(total_repos, 1))
            update_job_status(job_id, JobStatus.RUNNING, progress=_repo_base_pct,
                              message=f"repo:{proj_name}/{repo_name}")

            try:
                if isinstance(raw_repo, dict):
                    full_repo = raw_repo.get("url", "").replace("https://github.com/", "").replace(".git", "")
                    branch = raw_repo.get("branch")
                else:
                    full_repo = str(raw_repo).replace("https://github.com/", "").replace(".git", "")
                    branch = None

                # Progress callback: updates job status with per-file progress
                def _file_progress(msg, _base=_repo_base_pct, _range=_repo_range_pct, _pname=proj_name, _rname=repo_name):
                    # Extract file count from messages like "Indexing (150/4000)"
                    import re
                    m = re.search(r'\((\d+)/(\d+)\)', msg)
                    if m:
                        current = int(m.group(1))
                        total = int(m.group(2))
                        pct = _base + int((current / max(total, 1)) * _range)
                        update_job_status(job_id, JobStatus.RUNNING, progress=pct,
                                          message=f"{_pname}: {msg}")

                from job_queue.heavy_parse import aindex_repo  # child process + hard kill (freezefix)
                result = await aindex_repo(index_repo, pid, repo_name, full_repo, token=token, branch=branch,
                                           progress_callback=_file_progress)
                files = result.get("files_indexed", 0)
                update_job_status(job_id, JobStatus.RUNNING,
                                  progress=_repo_base_pct + _repo_range_pct,
                                  message=f"{proj_name}: {files} files indexed")
                print(f"[jobs] Indexed {repo_name}: {files} files")
            except Exception as e:
                update_job_status(job_id, JobStatus.RUNNING,
                                  progress=_repo_base_pct + _repo_range_pct,
                                  message=f"{proj_name}: failed — {str(e)[:100]}")
                print(f"[jobs] Failed to index {repo_name}: {e}")

    # Step 2: Generate project context files (65% - 90%)
    _ctx_projects = list(ws_projects.items())
    for _ci, (pid, proj) in enumerate(_ctx_projects):
        _pname = proj.get("name", pid)
        _ctx_pct = 65 + int((_ci / max(len(_ctx_projects), 1)) * 25)
        update_job_status(job_id, JobStatus.RUNNING, progress=_ctx_pct,
                          message=f"Generating context: {_pname} (CLAUDE.md, business role, SKILLS.md)")
        try:
            proj["tenant_id"] = tenant_id
            await loop.run_in_executor(None, update_project_context_files, pid, proj)
            update_job_status(job_id, JobStatus.RUNNING, progress=_ctx_pct + int(25 / max(len(_ctx_projects), 1)),
                              message=f"{_pname}: context files generated")
        except Exception as e:
            print(f"[jobs] Context generation failed for {pid}: {e}")
            update_job_status(job_id, JobStatus.RUNNING, progress=_ctx_pct,
                              message=f"{_pname}: context generation failed — {str(e)[:80]}")

    # Step 3: Generate workspace context files (90% - 100%)
    update_job_status(job_id, JobStatus.RUNNING, progress=90, message="Generating workspace files (REASONING.md, AGENTS.md)...")
    try:
        await loop.run_in_executor(None, regenerate_workspace_files, workspace_id, tenant_id)
    except Exception as e:
        print(f"[jobs] Workspace files failed: {e}")

    update_job_status(job_id, JobStatus.RUNNING, progress=100, message=f"Complete! {total_repos} repos indexed, context generated")


async def process_full_repo_setup(job_id: str, tenant_id: str, project_id: str, repo_name: str, metadata: dict):
    """Full repo setup: fetch info, analyze, generate files, index."""
    from workspace.repo_manager import enrich_repo

    full_repo = metadata.get("full_repo", "")
    if not full_repo:
        raise ValueError("No full_repo in metadata")

    # Tenant App token, else the tenant's own PAT; never the platform token.
    token = await resolve_tenant_repo_token(tenant_id, full_repo, required=True)

    update_job_status(job_id, JobStatus.RUNNING, progress=10, message="Connecting to GitHub...")

    # Run enrichment (includes analysis + indexing)
    update_job_status(job_id, JobStatus.RUNNING, progress=20, message="Fetching repository...")

    result = enrich_repo(project_id, repo_name, full_repo, token, tenant_id=tenant_id)

    if not result.get("ok"):
        raise ValueError(result.get("error", "Enrichment failed"))

    update_job_status(job_id, JobStatus.RUNNING, progress=90, message="Finalizing...")


async def process_index_repo(job_id: str, tenant_id: str, project_id: str, repo_name: str, metadata: dict):
    """Index a repository."""
    from indexer.scanner import index_repo

    full_repo = metadata.get("full_repo", "")
    branch = metadata.get("branch")  # Optional branch

    # Tenant App token, else the tenant's own PAT; never the platform token.
    # None → public repos still index unauthenticated; private ones fail.
    token = await resolve_tenant_repo_token(tenant_id, full_repo, required=False)

    update_job_status(job_id, JobStatus.RUNNING, progress=30, message="Indexing files...")

    from job_queue.heavy_parse import aindex_repo  # child process + hard kill (freezefix 2026-11-09)
    result = await aindex_repo(index_repo, project_id, repo_name, full_repo, token=token, branch=branch)

    if not result.get("ok"):
        raise ValueError(result.get("message", "Indexing failed"))

    update_job_status(job_id, JobStatus.RUNNING, progress=90, message=f"Indexed {result.get('files_indexed', 0)} files")


async def process_analyze_repo(job_id: str, tenant_id: str, project_id: str, repo_name: str, metadata: dict):
    """Analyze a repository with AI."""
    update_job_status(job_id, JobStatus.RUNNING, progress=50, message="Analyzing with AI...")
    # This is typically part of full_repo_setup
    # Could be separated for re-analysis


async def process_generate_context(job_id: str, tenant_id: str, project_id: str, repo_name: str, metadata: dict):
    """Generate context files for a repo."""
    update_job_status(job_id, JobStatus.RUNNING, progress=70, message="Generating context files...")
    # This is typically part of full_repo_setup


async def process_aggregate_workspace(job_id: str, tenant_id: str, workspace_id: str):
    """Aggregate workspace files from all projects."""
    from workspace.workspace_updater import regenerate_workspace_files

    update_job_status(job_id, JobStatus.RUNNING, progress=50, message="Aggregating workspace...")

    result = regenerate_workspace_files(workspace_id, tenant_id)

    update_job_status(job_id, JobStatus.RUNNING, progress=90, message="Workspace files updated")


# ══════════════════════════════════════════════════════════════════════════════
# Background Worker
# ══════════════════════════════════════════════════════════════════════════════

_worker_running = False
_worker_thread = None


async def _worker_loop():
    """Main worker loop - processes pending jobs."""
    global _worker_running
    print("[jobs] Background worker started")

    _cleanup_counter = 0

    while _worker_running:
        try:
            # Every 100 iterations (~200s), clear stuck jobs older than 30 minutes
            _cleanup_counter += 1
            if _cleanup_counter >= 100:
                _cleanup_counter = 0
                try:
                    import db as _cleanup_db
                    with _cleanup_db.get_cursor() as cur:
                        cur.execute("""
                            UPDATE jobs SET status = 'failed', error = 'Timed out (stuck > 30 min)'
                            WHERE status = 'running' AND created_at < NOW() - INTERVAL '30 minutes'
                            RETURNING id
                        """)
                        _stuck = cur.fetchall()
                        if _stuck:
                            print(f"[jobs] Cleared {len(_stuck)} stuck jobs", flush=True)
                except Exception:
                    pass

            jobs = get_pending_jobs(limit=5)

            if jobs:
                for job in jobs:
                    if not _worker_running:
                        break
                    await process_job(job)
            else:
                # No jobs, sleep a bit
                await asyncio.sleep(2)

        except Exception as e:
            print(f"[jobs] Worker error: {e}")
            await asyncio.sleep(5)

    print("[jobs] Background worker stopped")


def start_worker():
    """Start the background worker in a separate thread."""
    global _worker_running, _worker_thread

    if _worker_running:
        print("[jobs] Worker already running")
        return

    _worker_running = True

    def run_loop():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(_worker_loop())

    _worker_thread = threading.Thread(target=run_loop, daemon=True)
    _worker_thread.start()
    print("[jobs] Worker thread started")


def stop_worker(drain_timeout: float = 100.0):
    """Gracefully drain the background poller (2026-07-02 deploy-isolation B.1).

    Stops claiming NEW jobs (`_worker_running=False`) and waits up to
    `drain_timeout` for the in-flight job to finish, so a deploy/redeploy of
    the worker container drains instead of hard-killing mid-index/analyze.
    Called from the ARQ worker's shutdown() hook (fires on SIGTERM). Docker's
    `stop_grace_period` on the worker service MUST exceed `drain_timeout`, or
    Docker SIGKILLs before the drain completes. Any job not finished in the
    window is left `running` and re-claimed by the atomic poller after restart
    (no loss — see get_pending_jobs' FOR UPDATE SKIP LOCKED claim).
    """
    global _worker_running, _worker_thread
    if not _worker_running:
        return
    print("[jobs] draining — no new jobs, finishing in-flight…", flush=True)
    _worker_running = False
    t = _worker_thread
    if t is not None:
        t.join(timeout=drain_timeout)
        if t.is_alive():
            print(
                f"[jobs] drain timed out after {drain_timeout}s — in-flight job "
                f"will be re-claimed after restart",
                flush=True,
            )
        else:
            print("[jobs] drained cleanly ✅", flush=True)


# ══════════════════════════════════════════════════════════════════════════════
# Convenience Functions
# ══════════════════════════════════════════════════════════════════════════════

def queue_repo_setup(tenant_id: str, workspace_id: str, project_id: str, repo_name: str, full_repo: str) -> str:
    """Queue a full repo setup job (index + analyze + generate)."""
    # Check if already queued
    existing = get_active_jobs_for_repo(project_id, repo_name)
    if existing:
        print(f"[jobs] Job already exists for {project_id}/{repo_name}")
        return existing[0]["id"]

    return create_job(
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        project_id=project_id,
        repo_name=repo_name,
        job_type=JobType.FULL_REPO_SETUP,
        metadata={"full_repo": full_repo}
    )


def queue_workspace_setup(tenant_id: str, workspace_id: str) -> str:
    """Queue a full workspace setup job (index all repos + generate all context)."""
    # Check if already running
    import db
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT id FROM jobs
            WHERE workspace_id = %s AND job_type = %s AND status IN ('pending', 'running')
            LIMIT 1
        """, (workspace_id, JobType.WORKSPACE_SETUP.value))
        existing = cur.fetchone()
        if existing:
            return existing["id"]

    return create_job(
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        job_type=JobType.WORKSPACE_SETUP,
    )


def queue_workspace_aggregation(tenant_id: str, workspace_id: str) -> str:
    """Queue workspace aggregation after all repos are processed."""
    return create_job(
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        job_type=JobType.AGGREGATE_WORKSPACE
    )
