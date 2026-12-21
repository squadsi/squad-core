"""job_queue/cost_scope.py — cost attribution for every arq job and cron.

Cost-attribution fix 2026-10-26. Each job runs inside a cost.context entry
scope: source "arq:<name>" (recorded as costs.metadata.entry) plus the ids its
arguments carry (tenant_id, session_id, project_id, project_dict.tenant_id ...),
so the LLM calls it makes — including those in threads it spawns — land on the
right tenant. functools.wraps keeps __name__, so arq job names are unchanged.
"""
from __future__ import annotations

from cost.context import job_attributed

JOBS = (
    "run_analysis",
    "run_execution",
    "run_indexing",
    "run_spec_gen",
    "relink_workspace_job",
    "worker_heartbeat",
    "sweep_auto_approvals",
    "contract_compliance_seed_sweep",
    "cleanup_workspace_files",
    "reindex_stuck_projects",
    "atlas_recluster_and_narrate",
    "refresh_atlas_links",
    "refresh_stale_atlas_projects",
    "atlas_refresh_pump",
    "zombie_sweep",
    "stuck_indexing_watchdog",
    "resume_pending_retries",
    "lessons_maintenance",
    "write_guard_invariant_monitor",
    "cleanup_ui_actions",
    "secret_scan_sweep",
    "journey_orphan_sweep",
)


def attribute_jobs(ns: dict) -> None:
    """Wrap every job function named in JOBS in namespace ns (the worker
    module's globals) — called once, before WorkerSettings reads them."""
    for name in JOBS:
        fn = ns.get(name)
        if fn is not None and not getattr(fn, "_cost_attributed", None):
            ns[name] = job_attributed(fn, source="arq:" + name)
