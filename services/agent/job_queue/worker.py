"""
queue/worker.py — ARQ worker: runs heavy background tasks independently.

This process runs SEPARATELY from the API. When the API restarts,
the worker keeps running. When the worker restarts, the API keeps running.
Unfinished jobs stay in Redis and are picked up by the new worker.

Jobs:
  - run_analysis: full analysis with tool calls (25 rounds, 5 min)
  - run_execution: clone repo, apply changes, build verify, push PR
  - run_indexing: clone repo, scan files, index to DB, generate context
"""

import asyncio
import os
import sys
import time

# Ensure the app root is in the path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
from chat.maintenance import cleanup_ui_actions  # noqa: E402  CHAT-UX hourly card hygiene (cron)
from db_rls import job_tenant_scope  # noqa: E402  RLS M1: arq job → ambient tenant scope
from security.secret_purge import secret_scan_sweep  # noqa: E402  daily secret scanner (cron)

# ARQ cron job builder — imported here so cron_jobs assignment in
# WorkerSettings is plain class-attribute syntax. If arq isn't
# installed (rare; only happens on misconfigured envs), fall back
# to a no-op so the rest of the worker still imports.
try:
    from arq import cron as _arq_cron  # noqa: F401
    from arq import func as _arq_func  # per-function keep_result config
except ImportError:
    def _arq_cron(*args, **kwargs):  # type: ignore[no-redef]
        return None

    def _arq_func(coroutine, **kwargs):  # type: ignore[no-redef]
        return coroutine  # arq missing → raw coroutine (worker won't run anyway)


# ═══════════════════════════════════════════════════════════════════════
# Job: Analysis
# ═══════════════════════════════════════════════════════════════════════

async def run_analysis(ctx, session_id: str, classification_dict: dict, tenant_id: str):
    """LEGACY TOMBSTONE (P0.3, 2026-07-03). This job drove the deleted V1
    SessionOrchestrator; its only enqueuers lived inside that module. The
    registration stays so a stale queued job drains loudly instead of
    crashing the worker."""
    print(f"[worker] run_analysis TOMBSTONE hit: session={session_id[:8]} — "
          f"legacy V1 job ignored (orchestrator deleted in P0.3)", flush=True)


# ═══════════════════════════════════════════════════════════════════════
# Job: Repair-first spec generation (2026-06-18)
# ═══════════════════════════════════════════════════════════════════════

def _spec_gen_wallclock_sec() -> int:
    """Wall-clock ceiling for ONE spec_gen run (R2 — 2026-07-16 incident). A run
    past this is pathological — that day spec_gen ran 1040s then a repair cycle
    wedged the consumer and the customer waited ~40 min. Ops-tunable LIVE via the
    `spec_gen_wallclock_sec` flag; env SQ_SPEC_GEN_WALLCLOCK_SEC as fallback;
    default 900s (legit max observed ~628s, so 900 bounds the pathological case
    without cutting real runs). Floored at 120s. Never raises."""
    try:
        from flags import get as _fget
        raw = _fget("spec_gen_wallclock_sec",
                    default=os.getenv("SQ_SPEC_GEN_WALLCLOCK_SEC", "900"))
        return max(120, int(str(raw).strip()))
    except Exception:
        return 900


# Total INTERNAL attempts at spec_gen before we give up (wall-clock timeout
# path). Attempt 2 is a fresh job, enqueued by attempt 1's timeout handler.
_SPEC_GEN_TIMEOUT_ATTEMPTS = 2


def _specgen_failure_reply(retrying: bool) -> str:
    """Customer-facing text when spec_gen times out or crashes.

    Founder rule (2026-07-05): an internal failure gets re-done INTERNALLY —
    it is NEVER the customer's job to resend. The retry path says "restarted,
    still on it"; the terminal path apologizes and explicitly tells them NOT
    to resend (the request is saved + flagged). The word "resend" must never
    appear as an ask."""
    if retrying:
        return (
            "This is taking longer than it should on my side — I've "
            "restarted the work automatically and I'm still on it. "
            "Nothing needed from you."
        )
    return (
        "I hit a problem on my side and couldn't finish this request. "
        "It's saved on our end and the team has been notified — "
        "you don't need to send it again."
    )


async def run_spec_gen(ctx, session_id: str, spec_request: str, tenant_id: str,
                       attempt: int = 1):
    """Generate a spec + run the validator↔LLM repair funnel in the worker.

    Hosts the repair loop OUT of the request thread so its multiple
    generate_spec calls aren't killed by V2_DISPATCH_TIMEOUT. Thin wrapper —
    all the logic lives in SpecOrchestrator.handle_spec_gen_job so the
    orchestrator's session/discovery/persist/clarify context stays in one
    place (mirrors run_analysis → _run_analysis_background). Only reached
    when spec-repair is on (the request path gates the enqueue)."""
    print(f"[worker] spec_gen starting: session={session_id[:8]}", flush=True)
    start = time.time()
    from v2.customer_outbound import bind_job
    bind_job(session_id, tenant_id)  # this job's messages thread under its request
    # ── Per-session in-flight lock (2026-07-02): 2 spec_gens ran CONCURRENTLY; arq's _job_id
    # dedupe only holds while the job is QUEUED — the key drops once the
    # job starts, so a message sent mid-run re-enqueues the same id and
    # runs in parallel (double LLM burn + racing writes to one session).
    # A redis NX lock covers the whole run. Fail-open: no redis / lock
    # error → run anyway (never block real work on lock plumbing).
    _lock_key = f"squadcode:specgen_lock:{session_id}"
    _redis = (ctx or {}).get("redis")
    _lock_held = False
    if _redis is not None:
        try:
            _lock_held = bool(await _redis.set(_lock_key, "1", nx=True, ex=1800))
            if not _lock_held:
                print(f"[worker] spec_gen SKIPPED: session={session_id[:8]} — "
                      f"another gen already in flight for this session",
                      flush=True)
                try:
                    import db as _db
                    from shared import wa_send
                    s = _db.get_v2_session_by_id(session_id)
                    if s:
                        await wa_send(
                            s["phone"],
                            "Still working on your previous request — "
                            "one moment 🙏",
                            channel=s.get("channel", "web"),
                            chat_id=s.get("chat_id", s["phone"]),
                        )
                except Exception:
                    pass
                return
        except Exception as _lk_err:  # noqa: BLE001
            print(f"[worker] spec_gen lock unavailable (fail-open): {_lk_err}",
                  flush=True)
            _lock_held = False  # nothing to release later

    try:
        from shared import wa_send
        from v2.orchestration.spec_orchestrator import SpecOrchestrator
        orch = SpecOrchestrator(wa_send)
        # R2: bound the run by wall-clock. Past the ceiling is pathological
        # (2026-07-16: 1040s + repair wedged the consumer); stop it cleanly.
        await asyncio.wait_for(
            orch.handle_spec_gen_job(
                session_id=session_id, spec_request=spec_request, tenant_id=tenant_id,
            ),
            timeout=_spec_gen_wallclock_sec(),
        )
        print(f"[worker] spec_gen done: session={session_id[:8]} "
              f"({round(time.time()-start,1)}s)", flush=True)
    except asyncio.TimeoutError:
        # R2 (2026-07-16 incident) — spec_gen blew past the wall-clock ceiling.
        # Founder rule (2026-07-05): internal failure → INTERNAL re-do, never
        # a "please resend" to the customer. Attempt 1 re-enqueues a fresh job
        # (deferred so `finally` releases the per-session lock first) and tells
        # the customer we restarted; the LAST attempt fails honestly with no
        # ask. Do NOT re-raise: an arq retry of THIS job id would just hang
        # for another ceiling's worth of time.
        _elapsed = round(time.time() - start, 1)
        print(f"[worker] spec_gen TIMEOUT: session={session_id[:8]} after "
              f"{_elapsed}s (cap {_spec_gen_wallclock_sec()}s, "
              f"attempt {attempt}/{_SPEC_GEN_TIMEOUT_ATTEMPTS})", flush=True)
        try:
            from observability.logging import get_logger
            get_logger("squadcode.worker").error(
                "spec_gen_wallclock_timeout", session_id=session_id[:12],
                elapsed_sec=_elapsed, cap_sec=_spec_gen_wallclock_sec(),
                attempt=attempt)
        except Exception:
            pass
        retry_queued = False
        if attempt < _SPEC_GEN_TIMEOUT_ATTEMPTS:
            try:
                from job_queue.enqueue import _get_pool, _retain_task
                _pool = await _get_pool()
                if _pool is not None:
                    # New _job_id: arq dedups on job id, and the original
                    # `specgen:{sid}` key may linger — a retry under the same
                    # id would be silently dropped (the 2026-07-02 trap).
                    await _pool.enqueue_job(
                        "run_spec_gen",
                        session_id=session_id,
                        spec_request=spec_request,
                        tenant_id=tenant_id,
                        attempt=attempt + 1,
                        _job_id=f"specgen:{session_id[:12]}:a{attempt + 1}",
                        _defer_by=10,
                    )
                    retry_queued = True
                else:
                    # No ARQ (dev / worker down): retry inline, deferred past
                    # the lock release in `finally`.
                    async def _deferred_retry():
                        await asyncio.sleep(10)
                        await run_spec_gen({}, session_id, spec_request,
                                           tenant_id, attempt=attempt + 1)
                    _retain_task(asyncio.create_task(_deferred_retry()))
                    retry_queued = True
            except Exception as _rq_err:  # noqa: BLE001
                from observability.logging import get_logger
                get_logger("squadcode.worker").error(
                    "spec_gen_timeout_retry_enqueue_failed",
                    session_id=session_id[:12], error=str(_rq_err))
        try:
            import db as _db
            from shared import wa_send
            s = _db.get_v2_session_by_id(session_id)
            if s:
                await wa_send(
                    s["phone"],
                    _specgen_failure_reply(retrying=retry_queued),
                    channel=s.get("channel", "web"),
                    chat_id=s.get("chat_id", s["phone"]),
                )
                if not retry_queued:
                    _db.update_v2_session(session_id, state="failed")
        except Exception:
            pass
        # deliberately no `raise` — terminal or retried above, no retry-hang.
    except Exception as e:
        print(f"[worker] spec_gen FAILED: session={session_id[:8]} — {e}", flush=True)
        # Never leave the customer silent on a worker crash — soft notify.
        # The `raise` below makes arq re-run this job (max_tries), so the
        # system retries INTERNALLY (founder rule 2026-07-05): tell the
        # customer we're retrying, never ask them to resend; only the LAST
        # try fails the session.
        _job_try = int((ctx or {}).get("job_try") or 1)
        _will_retry = _job_try < int(os.getenv("ARQ_MAX_TRIES", "2") or 2)
        try:
            import db as _db
            from shared import wa_send
            s = _db.get_v2_session_by_id(session_id)
            if s:
                await wa_send(
                    s["phone"],
                    _specgen_failure_reply(retrying=_will_retry),
                    channel=s.get("channel", "web"),
                    chat_id=s.get("chat_id", s["phone"]),
                )
                if not _will_retry:
                    _db.update_v2_session(session_id, state="failed")
        except Exception:
            pass
        raise
    finally:
        if _lock_held and _redis is not None:
            try:
                await _redis.delete(_lock_key)
            except Exception as _ul_err:  # noqa: BLE001
                # ex=1800 self-heals a missed release.
                print(f"[worker] spec_gen lock release failed "
                      f"(ttl will clear it): {_ul_err}", flush=True)


# ═══════════════════════════════════════════════════════════════════════
# Job: Execution
# ═══════════════════════════════════════════════════════════════════════

async def run_execution(ctx, session_id: str):
    """LEGACY TOMBSTONE (P0.3) — see run_analysis."""
    print(f"[worker] run_execution TOMBSTONE hit: session={session_id[:8]} — "
          f"legacy V1 job ignored (orchestrator deleted in P0.3)", flush=True)


# ═══════════════════════════════════════════════════════════════════════
# Job: Indexing
# ═══════════════════════════════════════════════════════════════════════

class _SkipDocs(Exception):
    """Index unchanged / failed, or the docs breaker is open → no context-file regeneration."""


def _log_skip_docs(project_id: str, why: str) -> None:
    from observability.logging import get_logger  # noqa: PLC0415
    get_logger("squadcode.worker").info("context_files_skipped", project=project_id[:16], reason=why)


def _bg_index_done(project_id: str, tenant_id: str, project_dict: dict, results: list,
                   has_error: bool) -> tuple[bool, str]:
    """Book the index run (breaker) and decide whether docs regenerate (loopfix 2026-11-10)."""
    from job_queue import bg_guard  # noqa: PLC0415
    errs = "; ".join(str(r.get("message") or "")[:80] for r in results if isinstance(r, dict) and not r.get("ok"))
    bg_guard.record("index", project_id, tenant_id, ok=not has_error, produced=bg_guard.index_useful(results),
                    error=errs, project_name=str(project_dict.get("name") or project_id))
    return bg_guard.docs_decision(project_id, results)


def _bg_docs_done(project_id: str, tenant_id: str, project_dict: dict, error: str) -> None:
    from job_queue import bg_guard  # noqa: PLC0415
    bg_guard.record("docs", project_id, tenant_id, ok=not error, produced=not error, error=error,
                    project_name=str(project_dict.get("name") or project_id))


async def run_indexing(ctx, project_id: str, project_dict: dict, admins: list[str],
                       force_full: bool = False):
    """Index a project's repos. Called from routers/indexing.py.

    force_full=True passes through to scanner.index_repo to bypass the
    delta optimizer and re-process every file.
    """
    if __import__("job_queue.project_guard", fromlist=["_"]).project_gone(project_id):   # deleted meanwhile
        return {"skipped": "project_deleted"}
    print(f"[worker] Indexing starting: project={project_id[:8]}", flush=True)
    start = time.time()

    try:
        from indexer.scanner import index_repo
        from shared import wa_send
        from workspace.index_events import emit as _ev
        from workspace.status import (
            complete_project_indexing,
            complete_repo_indexing,
            start_repo_indexing,
        )

        loop = asyncio.get_event_loop()
        tenant_id = project_dict.get("tenant_id")
        workspace_id = project_dict.get("workspace_id", "default")
        repos = project_dict.get("repos", {})
        total_files = 0
        has_error = False
        results = []

        _ev(project_id, "worker.picked_up",
            message=f"ARQ worker picked up indexing job ({len(repos)} repos)",
            details={"repos": list(repos.keys()), "tenant_id": tenant_id})

        # Get GitHub token
        github_token = None
        if tenant_id:
            try:
                from api.github_app import get_token_for_tenant
                github_token = await get_token_for_tenant(tenant_id)
                if github_token:
                    _ev(project_id, "worker.token_acquired",
                        message="GitHub App installation token acquired for tenant",
                        details={"tenant_id": tenant_id, "length": len(github_token)})
                else:
                    _ev(project_id, "worker.token_missing", level="warn",
                        message="GitHub App returned no token for tenant — will fall back to global PAT")
            except Exception as _te:
                _ev(project_id, "worker.token_lookup_failed", level="warn",
                    message=f"GitHub App token lookup raised: {str(_te)[:200]}",
                    error=str(_te)[:500])

        for repo_name, repo_info in repos.items():
            if isinstance(repo_info, dict):
                full_repo = repo_info.get("url", "").replace("https://github.com/", "").replace(".git", "")
                repo_branch = repo_info.get("branch")
            else:
                full_repo = str(repo_info).replace("https://github.com/", "").replace(".git", "")
                repo_branch = None

            start_repo_indexing(project_id, repo_name, full_repo)

            try:
                _token = github_token
                _branch = repo_branch
                from job_queue.heavy_parse import aindex_repo  # child process + hard kill
                result = await aindex_repo(index_repo, project_id, repo_name, full_repo,
                                           token=_token, branch=_branch, force_full=force_full)
                result["repo"] = repo_name
                results.append(result)

                files = result.get("files_indexed", 0)
                error = result.get("message") if not result.get("ok") else None
                complete_repo_indexing(project_id, repo_name, files, error)

                if not result.get("ok"):
                    has_error = True
            except Exception as e:
                complete_repo_indexing(project_id, repo_name, 0, str(e))
                results.append({"repo": repo_name, "ok": False, "message": str(e)})
                has_error = True

        total_files = sum(r.get("files_indexed", 0) for r in results if isinstance(r, dict))
        _docs_go, _docs_why = await loop.run_in_executor(
            None, _bg_index_done, project_id, tenant_id or "", project_dict, results, has_error)
        if not _docs_go:
            _ev(project_id, "context_files.skipped", details={"reason": _docs_why},
                message=f"Context files / workspace docs not regenerated: {_docs_why}")

        # Generate context files
        _ctx_start = time.time()
        try:
            if not _docs_go:
                raise _SkipDocs(_docs_why)
            from indexer.context_builder import update_project_context_files
            from workspace.workspace_updater import regenerate_workspace_files

            _ev(project_id, "context_files.start",
                message="Generating CLAUDE.md / AGENTS.md / README.md")

            # Bug #44: no asyncio.wait_for(timeout=120) here (founder rule: no auto-kill;
            # it killed cold-start indexing of large repos). Unbounded; stall_guard covers it.
            await loop.run_in_executor(None, update_project_context_files, project_id, project_dict)
            await loop.run_in_executor(None, regenerate_workspace_files, workspace_id, tenant_id)
            await loop.run_in_executor(None, lambda: __import__("v2.graph_store", fromlist=["_"]).build_for_project(project_id, project_dict, ev=_ev))  # code graph
            _ev(project_id, "context_files.complete",
                message="Context files written",
                details={"duration_ms": int((time.time() - _ctx_start) * 1000)})
            await loop.run_in_executor(None, _bg_docs_done, project_id, tenant_id or "", project_dict, "")
        except _SkipDocs:
            _log_skip_docs(project_id, _docs_why)
        except Exception as ctx_err:
            print(f"[worker] Context generation warning: {ctx_err}", flush=True)
            _ev(project_id, "context_files.failed", level="warn",
                message="Context generation failed (indexing still completes)",
                error=str(ctx_err)[:500])
            await loop.run_in_executor(None, _bg_docs_done, project_id, tenant_id or "", project_dict,
                                       str(ctx_err)[:200] or type(ctx_err).__name__)

        complete_project_indexing(project_id, total_files, error=None if not has_error else "Some repos had errors")
        if has_error:
            _ev(project_id, "project.complete_with_errors", level="warn",
                message=f"Project finished with errors — {total_files} files indexed",
                details={"total_files": total_files,
                         "repo_results": [
                             {"repo": r.get("repo"), "ok": r.get("ok"),
                              "files": r.get("files_indexed", 0)}
                             for r in results if isinstance(r, dict)
                         ]})
        else:
            _ev(project_id, "project.complete",
                message=f"All repos indexed — {total_files} files total",
                details={"total_files": total_files,
                         "duration_ms": int((time.time() - start) * 1000)})

        # Notify admins
        msg = f"✅ *{project_dict.get('name', project_id)} indexing complete!*\n📂 {total_files} files indexed"
        from job_queue.index_notice import claim as _claim_notice  # noqa: PLC0415 — once per result, not per re-index
        _notify = await loop.run_in_executor(None, _claim_notice, project_id, total_files, bool(force_full))
        for phone in admins if _notify else []:
            try:
                await wa_send(phone, msg)
            except Exception:
                pass

        duration = round(time.time() - start, 1)
        print(f"[worker] Indexing done: {project_id[:8]} — {total_files} files ({duration}s)", flush=True)

    except Exception as e:
        print(f"[worker] Indexing FAILED: {project_id[:8]} — {e}", flush=True)
        try:
            from workspace.status import complete_project_indexing
            complete_project_indexing(project_id, 0, error=str(e)[:200])
        except Exception:
            pass
        try:
            from workspace.index_events import emit as _ev
            _ev(project_id, "worker.crashed", level="error",
                message=f"Worker raised: {str(e)[:200]}",
                details={"exception_type": type(e).__name__},
                error=str(e)[:500])
        except Exception:
            pass
        raise


# ═══════════════════════════════════════════════════════════════════════
# ARQ Worker Settings
# ═══════════════════════════════════════════════════════════════════════

async def startup(ctx):
    """Called when the worker starts."""
    from observability.log_pii import install_pii_log_guard  # no phones/JIDs in any worker log line
    install_pii_log_guard()
    print("[worker] ARQ worker starting...", flush=True)
    from security import decision_actor as _decision_actor  # Phase 6 / 19: the service
    _decision_actor.mark_service("worker")
    _arm_worker_deadman()  # BEFORE any slow init: a startup wedge (hung DB/redis) still self-restarts
    from job_queue.orphan_indexing import clear_orphan_indexing_inprogress  # dead predecessor → re-run
    await clear_orphan_indexing_inprogress((ctx or {}).get("redis"))
    await __import__("reliability.deploy_drain", fromlist=["_"]).restart_hygiene()  # drain off; no checkout on a base
    # Initialize DB
    try:
        import db
        db.init_schema()
    except Exception:
        pass
    # ── 2026-05-24 cost-meter hook ────────────────────────────────────
    # The worker runs background LLM tasks (run_analysis, run_execution,
    # run_indexing → atlas extraction LLM-per-node, atlas_recluster_and_
    # narrate cron, refresh_stale_atlas_projects cron). Without this
    # install, every call from those tasks bypasses cost.litellm_hook
    # and AWS bills you for spend that's invisible in the `costs` table.
    # Symptom (2026-05-24 incident): AWS invoice showed 169M GLM-5
    # input tokens in 48h; the costs table only captured 9.7M of them.
    # 94% of LLM spend was invisible because the worker never called
    # install_hook() at boot. The agent container's main.py DOES install
    # the hook — this brings the worker to parity.
    try:
        from cost import install_hook as _install_cost_hook
        _install_cost_hook()
    except Exception as _hook_err:  # noqa: BLE001
        print(f"[worker] cost meter hook install failed (non-fatal — worker LLM spend will be "
              f"invisible to the costs table): {_hook_err}", flush=True)
    # ── 2026-07-01 API↔core split ─────────────────────────────────────
    # Relocate the `background.jobs` DB-polled worker (repo indexing, AI
    # analysis, context generation, workspace setup) OFF the API (agent)
    # container and INTO this isolated core worker. Previously main.py's
    # lifespan started it in-process next to uvicorn, so a heavy indexing
    # run competed for CPU/RAM with customer request-serving — a blast
    # radius the isolation work is closing. The API container now sets
    # DISABLE_BACKGROUND_WORKERS=true (skips its poller) and this worker
    # picks the jobs up instead. Same DB-claim path, same poll loop, just
    # relocated — net poller count is unchanged (was N agent containers,
    # now N worker containers). Independent kill switch so the two sides
    # can be toggled separately.
    if (os.getenv("DISABLE_WORKER_BACKGROUND_JOBS", "") or "").strip().lower() == "true":
        print("[worker] background.jobs poller SKIPPED (DISABLE_WORKER_BACKGROUND_JOBS=true)", flush=True)
    else:
        try:
            from background.jobs import init_jobs_table, start_worker
            init_jobs_table()
            start_worker()
            print("[worker] background.jobs poller started ✅ (repo index / analyze / context / workspace setup)", flush=True)
        except Exception as _bg_err:  # noqa: BLE001
            print(f"[worker] background.jobs poller FAILED to start: {_bg_err}", flush=True)
    from job_queue.durable_runner import start_runner_safely  # week-3 durable queue
    start_runner_safely()
    print("[worker] ARQ worker ready", flush=True)


async def shutdown(ctx):
    """Called when the worker stops."""
    print("[worker] ARQ worker shutting down...", flush=True)
    # 2026-07-02 deploy-isolation B.1 (graceful drain): on SIGTERM (deploy),
    # drain the relocated background.jobs poller — stop claiming new jobs and
    # let the in-flight one finish — instead of a hard mid-job kill. Run in a
    # thread so the blocking join doesn't stall the shutdown event loop.
    from background.jobs import stop_worker
    from job_queue.durable_runner import drain_all
    await drain_all(stop_worker)  # week-3 item 7: + durable runner drain, concurrently


def _parse_redis_settings():
    from arq.connections import RedisSettings
    url = os.getenv("REDIS_URL", "redis://redis:6379/0")
    url = url.replace("redis://", "")
    parts = url.split("/")
    host_port = parts[0]
    db_num = int(parts[1]) if len(parts) > 1 else 0
    if ":" in host_port:
        host, port = host_port.split(":")
        port = int(port)
    else:
        host = host_port
        port = 6379
    return RedisSettings(host=host, port=port, database=db_num)


# Redis key the worker refreshes to prove its ARQ consumer is ALIVE (not
# just that the container is up + redis pings). The enqueue side reads this
# before routing spec-gen to the worker; a stale/missing key means the
# consumer is wedged → run the job inline in the agent instead of stranding
# the customer in silence (2026-07-12 incident: worker container "healthy"
# per its redis-ping healthcheck but the arq consumer dead for ~6h → every
# enqueued spec-gen hung until the 24h zombie sweep cancelled it).
WORKER_ALIVE_KEY = "squadcode:worker:alive"
WORKER_ALIVE_TTL = int(os.getenv("SQ_WORKER_ALIVE_TTL", "90"))

# Worker deadman (2026-08-05) + stall stack dump (freezefix 2026-11-09): job_queue/deadman.py.
from job_queue import deadman as _deadman  # noqa: E402
from job_queue.atlas_stagger import atlas_refresh_pump  # noqa: E402,F401  (cron, freezefix 2026-11-09)
from job_queue.deadman import (  # noqa: E402,F401  (names kept for callers/tests)
    _arm_worker_deadman,
    _deadman_enabled,
    _deadman_should_exit,
    _deadman_threshold_sec,
)
from v2.journey.resume import (
    journey_orphan_sweep,  # noqa: E402  (cron, sq-draft 2026-11-20: killed journey checks re-run)
)


async def worker_heartbeat(ctx):
    """Cron (every 30s): stamp WORKER_ALIVE_KEY with a short TTL. If the arq
    consumer stops pulling jobs, this cron stops firing, the key expires, and
    the enqueue side falls back to inline execution. Cheap SET; never raises."""
    _redis = (ctx or {}).get("redis")
    if _redis is None:
        return
    try:
        await _redis.set(WORKER_ALIVE_KEY, str(int(time.time())), ex=WORKER_ALIVE_TTL)
        await _deadman.afeed()  # loop is live: reset the deadman + re-arm the stall stack dump
        from job_queue.consumer_watchdog import consume_restart_request  # noqa: PLC0415
        await consume_restart_request(_redis)  # the web watchdog saw a wedge: graceful restart (2026-12-22)
    except Exception as _hb_err:  # noqa: BLE001
        print(f"[worker] heartbeat set failed (non-fatal): {type(_hb_err).__name__}", flush=True)


async def sweep_auto_approvals(ctx):
    """Cron-style task: walks the v2_sessions table for parked sessions
    whose auto-approve window has elapsed and fires a synthetic approve
    on each. Single-flighting is enforced by the atomic claim in
    auto_approve.fire(); two workers running this concurrently is safe.

    Default cadence: every 30 s (see WorkerSettings.cron_jobs below).
    """
    # 2026-05-25 — per-cron leader election (see cron_lock.py).
    # Without this, 3 worker containers all fire this cron at the
    # same instant. ARQ's `unique=True` doesn't dedupe across replicas
    # when they have separate Redis state.
    from job_queue.cron_lock import try_acquire_cron_lock
    if not try_acquire_cron_lock("sweep_auto_approvals", ttl_seconds=60):
        return {"checked": 0, "fired": 0, "elapsed_ms": 0, "skipped": "leader_lock"}
    try:
        from v2.orchestration import auto_approve
        result = await auto_approve.sweep_once(limit=50)
        # Sweep is silent unless something happened — keeps the worker
        # log readable. auto_approve.sweep_once() logs on its own when
        # there's anything to report.
        return result
    except Exception as e:
        print(f"[worker] sweep_auto_approvals error: {e}", flush=True)
        return {"checked": 0, "fired": 0, "elapsed_ms": 0, "error": str(e)[:200]}


async def contract_compliance_seed_sweep(ctx):
    """Cron-style task: post a default-pass squadcode/contract-compliance status
    on ungoverned HUMAN PRs so the REQUIRED check never hangs a developer's PR
    (2026-07-23 incident). Never overwrites a real verdict; only seeds MISSING.
    """
    from job_queue.cron_lock import try_acquire_cron_lock
    if not try_acquire_cron_lock("contract_compliance_seed", ttl_seconds=120):
        return {"skipped": "leader_lock"}
    try:
        from v2.contracts.compliance_seed import seed_compliance_once
        result = await seed_compliance_once()
        if result.get("seeded"):
            print(f"[worker] contract_compliance_seed posted "
                  f"{result['seeded']} default-pass status(es) across "
                  f"{result['repos']} repo(s)", flush=True)
        return result
    except Exception as e:
        print(f"[worker] contract_compliance_seed error: {e}", flush=True)
        return {"repos": 0, "seeded": 0, "error": str(e)[:200]}


async def cleanup_workspace_files(ctx):
    """Nightly cron-style task: prune orphan rows from `workspace_files`.

    Targets the small repo-metadata categories (scope='project',
    scope='workspace') and any non-protected rows whose tenant has
    been deleted. Skips wa_auth + lock scopes — those have their own
    lifecycle and are session-critical.

    Runs once a day at 03:00 UTC. Bounded by wf-cleanup-max-deletes
    (default 5000) per pass. Even at the cap, we'd run again the next
    night and converge.
    """
    from job_queue.cron_lock import try_acquire_cron_lock
    if not try_acquire_cron_lock("cleanup_workspace_files", ttl_seconds=3600):
        return {"skipped": "leader_lock"}
    try:
        from workspace.cleanup import cleanup_once
        result = cleanup_once()
        if result.total or result.errors:
            print(
                f"[worker] cleanup_workspace_files: "
                f"project={result.project_orphans_deleted} "
                f"workspace={result.workspace_orphans_deleted} "
                f"tenant={result.tenant_orphans_deleted} "
                f"capped={result.capped_early} "
                f"errors={result.errors[:3]} "
                f"elapsed_ms={result.elapsed_ms}",
                flush=True,
            )
        return {
            "project": result.project_orphans_deleted,
            "workspace": result.workspace_orphans_deleted,
            "tenant": result.tenant_orphans_deleted,
            "capped": result.capped_early,
            "elapsed_ms": result.elapsed_ms,
        }
    except Exception as e:
        print(f"[worker] cleanup_workspace_files error: {e}", flush=True)
        return {"error": str(e)[:200]}


async def reindex_stuck_projects(ctx):
    """Self-healing cron: detect projects whose indexing never completed
    and re-trigger them. Founder rule 2026-05-11 — "I need a permanent
    solution not a manual fix".

    A project is "stuck" when ALL of:
      - created > SQ_REINDEX_STUCK_MIN_AGE_SEC ago (default 300s; gives
        the original enqueue_indexing call time to finish a slow first
        clone before we re-trigger)
      - NO index_meta row exists for any of its repos (= clone or
        scanner failed before reaching the success path)
      - the project still has repos defined (not deleted, not empty)
      - we haven't already given up: settings.indexing_attempts < 3

    For each stuck project we bump the counter, log loudly, and call
    enqueue_indexing(). The actual indexer is idempotent — wipes
    partial state per-repo and re-clones. After 3 unsuccessful re-
    triggers, settings.indexing_attempts = 3 and the sweep skips it
    forever (operator must investigate + manually clear the counter).

    Cadence: every 5 minutes (cron block below). Safe to run on
    multiple workers: each retry call enqueues an ARQ job whose
    unique=True key is built from project_id, so duplicates collapse.
    """
    from job_queue.cron_lock import try_acquire_cron_lock
    if not try_acquire_cron_lock("reindex_stuck_projects", ttl_seconds=600):
        return {"skipped": "leader_lock"}
    try:
        import db as _rdb
        from identity.resolver import load_json as _rload

        min_age = int(os.getenv("SQ_REINDEX_STUCK_MIN_AGE_SEC", "300") or 300)

        with _rdb.get_cursor() as cur:
            # Projects past the min-age threshold with NO index_meta row.
            # NOTE: index_meta is keyed on (project_id, repo_name); we
            # consider a project stuck if it has zero rows for ANY repo —
            # partial indexing (some repos succeeded, some didn't) is
            # ALSO a stuck state and worth re-trigger.
            cur.execute(
                """
                SELECT p.id, p.tenant_id, p.workspace_id, p.name, p.repos, p.settings,
                       EXTRACT(EPOCH FROM p.created_at) AS created_ts
                FROM projects p
                WHERE p.created_at < NOW() - (%s || ' seconds')::INTERVAL
                  AND COALESCE(p.repos::text, '{}') NOT IN ('{}', 'null', '')
                  AND NOT EXISTS (
                      SELECT 1 FROM index_meta im
                      WHERE im.project_id = p.id AND im.file_count > 0
                  )
                LIMIT 25
                """,
                (str(min_age),),
            )
            rows = cur.fetchall() or []
        if not rows:
            return {"checked": 0, "retriggered": 0}

        retriggered = 0
        skipped_exhausted = 0
        for r in rows:
            d = dict(r) if hasattr(r, "keys") else dict(zip(
                ["id", "tenant_id", "workspace_id", "name", "repos", "settings", "created_ts"], r,
            ))
            pid = d["id"]
            settings = d.get("settings") or {}
            if isinstance(settings, str):
                import json as _rjson
                try:
                    settings = _rjson.loads(settings)
                except Exception:
                    settings = {}
            attempts = int(settings.get("indexing_attempts", 0) or 0)
            if attempts >= 3:
                skipped_exhausted += 1
                continue
            if __import__("job_queue.project_guard", fromlist=["_"]).project_gone(pid):   # deleted meanwhile
                continue

            # Bump attempt counter BEFORE enqueueing — if the worker crashes
            # mid-enqueue we still won't retry forever.
            settings["indexing_attempts"] = attempts + 1
            settings["last_reindex_attempt_at"] = int(time.time())
            try:
                _rdb.update_project(pid, {"settings": settings})
            except Exception as _ue:
                print(f"[reindex_stuck] settings bump failed for {pid}: {_ue}", flush=True)
                continue

            # Resolve admins for the wa_send notification at the end of
            # run_indexing. Best-effort — empty list is fine.
            try:
                memberships = _rload("memberships") or {}
                admins = []
                for uid, m in memberships.items():
                    projects = (m or {}).get("projects") or {}
                    if projects.get(pid) == "owner" or projects.get("*") == "owner":
                        admins.append(uid)
            except Exception:
                admins = []

            project_dict = {
                "id": pid,
                "tenant_id": d.get("tenant_id"),
                "workspace_id": d.get("workspace_id") or "default",
                "name": d.get("name") or pid,
                "repos": d.get("repos") or {},
            }
            try:
                from job_queue.enqueue import enqueue_indexing
                await enqueue_indexing(pid, project_dict, admins)
                retriggered += 1
                print(
                    f"[reindex_stuck] retriggered {pid} ({d.get('name')!r}) — "
                    f"attempt {attempts + 1}/{3}",
                    flush=True,
                )
            except Exception as _ee:
                print(f"[reindex_stuck] enqueue failed for {pid}: {_ee}", flush=True)

        return {
            "checked": len(rows),
            "retriggered": retriggered,
            "skipped_exhausted": skipped_exhausted,
        }
    except Exception as e:
        print(f"[worker] reindex_stuck_projects error: {e}", flush=True)
        return {"error": str(e)[:200]}


async def atlas_recluster_and_narrate(ctx):
    """Phase 5B (2026-05-14): re-cluster atlas topics + regenerate
    project & workspace narratives.

    Runs once a week (Mondays 04:00 UTC). For each workspace with atlas
    data:
      1. atlas.clustering.cluster_workspace() — k-means + LLM-labels
         each cluster, writes atlas_topics rows + topic_id on every
         node.
      2. atlas.narratives.regenerate_project_narrative() for each
         project — Haiku writes a 3-5 sentence project description,
         embedded for semantic search.
      3. atlas.narratives.regenerate_workspace_narrative() once per
         workspace — workspace-level overview.

    Cost: ~$0.10 per workspace per run (LLM-label clusters + project
    narratives). One run a week = ~$0.40/month at current scale.
    """
    from job_queue.cron_lock import try_acquire_cron_lock
    if not try_acquire_cron_lock("atlas_recluster_and_narrate", ttl_seconds=7200):
        return {"skipped": "leader_lock"}
    try:
        import db as _rdb
        from atlas.clustering import cluster_workspace
        from atlas.db import tenant_cursor as _tcur
        from atlas.narratives import (
            regenerate_project_narrative,
            regenerate_workspace_narrative,
        )

        summary = {"workspaces": 0, "projects": 0, "errors": 0}
        with _rdb.get_ops_cursor("cron:atlas_recluster:list_workspaces") as cur:
            cur.execute(
                """
                SELECT DISTINCT tenant_id, workspace_id
                FROM project_atlas
                WHERE workspace_id IS NOT NULL
                """
            )
            workspaces = cur.fetchall() or []

        for ws_row in workspaces:
            tenant_id = ws_row["tenant_id"]
            workspace_id = ws_row["workspace_id"]
            try:
                # OFFLOAD the heavy sync work (k-means + LLM labels) to a
                # thread — calling it directly BLOCKED the arq event loop for
                # minutes overnight, starving worker_heartbeat → the deadman
                # force-restarted the worker (2026-08-06 wedges 03:34/04:19).
                await asyncio.to_thread(cluster_workspace, tenant_id, workspace_id)
            except Exception as _ce:
                print(f"[atlas.cron] cluster failed ws={workspace_id}: {_ce}", flush=True)
                summary["errors"] += 1
            # Pull this workspace's project list to regenerate per-project narratives.
            with _tcur(tenant_id) as cur:
                cur.execute(
                    "SELECT DISTINCT project_id FROM project_atlas "
                    "WHERE tenant_id=%s AND workspace_id=%s",
                    (tenant_id, workspace_id),
                )
                pids = [r["project_id"] for r in (cur.fetchall() or [])]
            for pid in pids:
                try:
                    await asyncio.to_thread(
                        regenerate_project_narrative, tenant_id, workspace_id, pid)
                    summary["projects"] += 1
                except Exception as _pe:
                    print(f"[atlas.cron] narrative failed proj={pid}: {_pe}", flush=True)
                    summary["errors"] += 1
            try:
                await asyncio.to_thread(
                    regenerate_workspace_narrative, tenant_id, workspace_id)
            except Exception as _we:
                print(f"[atlas.cron] workspace narrative failed ws={workspace_id}: {_we}", flush=True)
                summary["errors"] += 1
            summary["workspaces"] += 1
        return summary
    except Exception as e:
        print(f"[worker] atlas_recluster_and_narrate error: {e}", flush=True)
        return {"error": str(e)[:200]}


async def relink_workspace_job(ctx, tenant_id: str, workspace_id: str):
    """Per-workspace link rebuild as an ARQ job. Wraps link_workspace()
    so the admin /api/atlas/relink endpoint can enqueue it via ARQ
    instead of asyncio.create_task (which gets GC'd in FastAPI).

    Returns the link summary so the ARQ result store has the breakdown.
    """
    try:
        from atlas import link_workspace
        summary = await asyncio.to_thread(link_workspace, tenant_id, workspace_id)  # inline starved the heartbeat -> deadman exit
        total_new = sum(
            int(v) for k, v in summary.items()
            if k != "errors" and isinstance(v, (int, float))
        )
        print(
            f"[atlas.relink] ARQ job complete "
            f"tenant={tenant_id[:18]} workspace={workspace_id[:18]} "
            f"total_new_links={total_new} by_type={summary}",
            flush=True,
        )
        return {
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "total_new_links": total_new,
            "by_type": summary,
        }
    except Exception as e:
        print(
            f"[atlas.relink] ARQ job FAILED "
            f"tenant={tenant_id[:18]} workspace={workspace_id[:18]}: {e}",
            flush=True,
        )
        return {"error": str(e)[:200]}


async def refresh_atlas_links(ctx):
    """Phase 7 (2026-05-17): daily cron — re-run atlas link discovery
    for EVERY workspace, regardless of whether any project was re-indexed.

    Rationale: link_workspace() runs as the last step of run_indexing
    (scanner.py:1318), but only fires when a project is actively
    indexed. Workspaces with fresh node data + no recent indexing
    activity (e.g. Acme 2026-05-17: 23,827 nodes, 0 links) get
    stuck because nothing triggers the linker. New linker passes
    (frontend_calls_endpoint, calls, imports — added in Phase 2 / 3)
    would also stay unapplied to older workspaces without this.

    Pure DB pass — no clones, no LLM, no Git. Idempotent: re-running
    UPSERTs links via the unique constraint on (src, dst, link_type).
    Cap (default unlimited).

    Cadence: 04:15 UTC daily — runs AFTER refresh_stale_atlas_projects
    (03:30) and cleanup_workspace_files (03:00), so any newly-indexed
    nodes from those jobs are already in the table.
    """
    from job_queue.cron_lock import try_acquire_cron_lock
    if not try_acquire_cron_lock("refresh_atlas_links", ttl_seconds=3600):
        return {"skipped": "leader_lock"}
    try:
        import db as _rdb
        from atlas import link_workspace as _link

        with _rdb.get_ops_cursor("cron:refresh_atlas_links:list_workspaces") as cur:
            cur.execute(
                """
                SELECT DISTINCT tenant_id, workspace_id, COUNT(*) AS node_count
                FROM project_atlas
                WHERE tenant_id IS NOT NULL AND workspace_id IS NOT NULL
                GROUP BY tenant_id, workspace_id
                ORDER BY node_count DESC
                """
                + "",
            )
            workspaces = cur.fetchall() or []

        if not workspaces:
            return {"workspaces": 0, "total_new_links": 0, "errors": 0}

        results = {
            "workspaces": 0,
            "total_new_links": 0,
            "errors": 0,
            "by_type": {},
        }
        for w in workspaces:
            tid = w["tenant_id"]
            wsid = w["workspace_id"]
            try:
                # Offload the sync DB link-pass off the event loop (a large
                # workspace's UPSERT sweep can block worker_heartbeat).
                summary = await asyncio.to_thread(_link, tid, wsid)
                results["workspaces"] += 1
                for k, v in summary.items():
                    if k == "errors":
                        continue
                    if isinstance(v, (int, float)):
                        results["total_new_links"] += int(v)
                        results["by_type"][k] = results["by_type"].get(k, 0) + int(v)
            except Exception as _e:
                results["errors"] += 1
                print(
                    f"[atlas.relink] failed ws={wsid[:18]} tenant={tid[:18]}: {_e}",
                    flush=True,
                )

        print(
            f"[atlas.relink] cron: workspaces={results['workspaces']} "
            f"new_links={results['total_new_links']} "
            f"by_type={results['by_type']} errors={results['errors']}",
            flush=True,
        )
        return results
    except Exception as e:
        print(f"[worker] refresh_atlas_links error: {e}", flush=True)
        return {"error": str(e)[:200]}


async def refresh_stale_atlas_projects(ctx):
    """Phase 3C (2026-05-14): daily cron — refresh atlas for projects
    whose last successful index is >24h stale.

    Differs from `reindex_stuck_projects` (which targets projects that
    NEVER indexed): this targets projects that DID index but have
    drifted. Triggered by:
      • indexed_at < NOW() - 24h  → atlas accuracy has decayed
      • OR last_indexed_sha is missing (legacy rows pre-delta-indexer)

    Uses delta path (`force_full=False`) so cost is proportional to
    actual changes since last index — typical re-extract takes <30s.

    Cadence: 03:00 UTC daily. PR-merge webhook (Phase 3B) handles
    real-time freshness; this is the safety net for repos without
    a webhook installed, repos with failed webhooks, and any drift
    the webhook missed (force-pushes, rebases, etc.)."""
    from job_queue.cron_lock import try_acquire_cron_lock
    if not try_acquire_cron_lock("refresh_stale_atlas_projects", ttl_seconds=3600):
        return {"skipped": "leader_lock"}
    try:
        import db as _rdb
        from identity.resolver import load_json as _rload

        stale_hours = int(os.getenv("SQ_ATLAS_STALE_HOURS", "24") or 24)

        with _rdb.get_cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT m.project_id, m.tenant_id,
                       MAX(m.indexed_at) AS last_indexed, COALESCE(SUM(m.file_count), 0) AS files,
                       EXTRACT(EPOCH FROM (NOW() - MAX(m.indexed_at)))/3600 AS hours_stale
                FROM index_meta m
                GROUP BY m.project_id, m.tenant_id
                HAVING EXTRACT(EPOCH FROM (NOW() - MAX(m.indexed_at)))/3600 >= %s
                ORDER BY MAX(m.indexed_at) ASC
                LIMIT %s
                """,
                (stale_hours, 50),
            )
            stale = cur.fetchall() or []

        if not stale:
            return {"checked": 0, "enqueued": 0}

        projects = _rload("projects") or {}
        from job_queue import atlas_stagger as _stag  # max 2 at a time, big repos last
        if (ctx or {}).get("redis") is not None and await asyncio.to_thread(_stag.enabled):
            return await _stag.plan(ctx["redis"], stale, projects)
        enqueued = 0
        for row in stale:
            pid = row["project_id"]
            proj = projects.get(pid)
            if not proj:
                continue  # project deleted from config
            admins = list(proj.get("admins") or []) or ["atlas-cron"]
            from job_queue import bg_guard as _bgg  # breaker / tenant budget (loopfix 2026-11-10)
            if not _bgg.background_index_allowed(pid, row.get("tenant_id") or "")[0]:
                continue
            try:
                from job_queue.enqueue import enqueue_indexing
                await enqueue_indexing(pid, proj, admins, force_full=False)
                enqueued += 1
                print(
                    f"[atlas.refresh] enqueued delta re-index for "
                    f"project={pid[:14]} (stale={row['hours_stale']:.1f}h)",
                    flush=True,
                )
            except Exception as _e_enq:
                print(
                    f"[atlas.refresh] enqueue failed for {pid[:14]}: {_e_enq}",
                    flush=True,
                )

        return {"checked": len(stale), "enqueued": enqueued}
    except Exception as e:
        print(f"[worker] refresh_stale_atlas_projects error: {e}", flush=True)
        return {"error": str(e)[:200]}


async def zombie_sweep(ctx):
    """Cron-style zombie hunter — hourly.

    Marks any spec / milestone that's been in non-terminal state for
    >24h as failed. Without this cron, recovery layers would silently
    retry the same broken pipeline forever, accumulating zombie rows
    (90 specs + 213 milestones swept manually on 2026-05-24 because no
    automatic cap existed). This cron closes the architectural gap.

    Per-milestone retry cap (MAX_RECOVERY_RETRIES=3) is enforced
    inside _recover_stranded_milestones — once exhausted, the
    milestone is marked failed there. This cron is the SAFETY NET
    for milestones that somehow slip past per-retry counting (e.g.
    spec never had a recovery sweep find it, parent state advanced
    leaving an orphan, etc.). Either layer alone closes the gap;
    both together is belt + suspenders.
    """
    from job_queue.cron_lock import try_acquire_cron_lock
    if not try_acquire_cron_lock("zombie_sweep", ttl_seconds=3600):
        return {"skipped": "leader_lock"}
    try:
        from v2.recovery_agent import sweep_zombies_once
        result = await sweep_zombies_once()
        if result.get("specs") or result.get("milestones"):
            print(
                f"[worker] zombie_sweep killed specs={result['specs']} "
                f"milestones={result['milestones']} cleared_locks={result['locks']}",
                flush=True,
            )
    except Exception as e:  # noqa: BLE001
        print(f"[worker] zombie_sweep crashed (non-fatal): {e}", flush=True)


async def stuck_indexing_watchdog(ctx):
    """Mark indexing repos that have stalled past their watchdog as errored.

    Every minute, scan `repo_status` for rows with status='indexing'
    whose updated_at is older than SQ_INDEXING_WATCHDOG_SEC (default
    1200s = 20 min). The longest legitimate phase we've measured is
    vectors on a 1665-file repo at ~9 minutes; doubling for headroom
    gives a generous bound. Anything past this window is a real hang
    (asyncio cancel, container restart, Bedrock outage) and should
    surface to the operator instead of showing an eternal spinner.

    Transitions stuck rows to status='error' with a clear message so
    the UI shows "Indexing failed (stuck > N min)" via the existing
    error-banner code path. Project-level _recalculate fires after.

    Idempotent + safe to run on multiple workers: each tick re-evaluates
    `updated_at` against the cutoff; rows already flipped to 'error'
    are skipped by the WHERE clause.
    """
    from job_queue.cron_lock import try_acquire_cron_lock
    if not try_acquire_cron_lock("stuck_indexing_watchdog", ttl_seconds=120):
        return {"skipped": "leader_lock"}
    try:
        import db as _wdb
        from workspace.index_events import emit as _ev
        from workspace.status import (
            _recalculate_project_status,
            complete_repo_indexing,
        )

        # 40 min default — 3000-file repo can legitimately spend 15-20 min
        # in Gemini embeddings + 1-2 min atlas, plus headroom for transient
        # API throttles. Scanner heartbeats repo_status every 100 files
        # during vectors and every 200 during atlas, so genuine hangs still
        # surface within 40 min of NO activity.
        cutoff_sec = int(os.getenv("SQ_INDEXING_WATCHDOG_SEC", "2400") or 2400)
        with _wdb.get_cursor() as cur:
            cur.execute(
                """
                SELECT project_id, repo_name,
                       EXTRACT(EPOCH FROM (NOW() - updated_at)) AS stale_sec
                FROM repo_status
                WHERE status = 'indexing'
                  AND updated_at < NOW() - (%s || ' seconds')::INTERVAL
                LIMIT 50
                """,
                (str(cutoff_sec),),
            )
            stuck = cur.fetchall() or []
        if not stuck:
            return {"checked": 0, "killed": 0}

        killed = 0
        for r in stuck:
            d = dict(r) if hasattr(r, "keys") else dict(zip(
                ["project_id", "repo_name", "stale_sec"], r,
            ))
            pid = d["project_id"]
            repo = d["repo_name"]
            stale_min = int((d["stale_sec"] or 0) / 60)
            try:
                complete_repo_indexing(
                    pid, repo, 0,
                    f"Watchdog: run stalled for {stale_min} min with no progress",
                )
                _recalculate_project_status(pid)
                _ev(pid, "watchdog.killed", repo_name=repo, level="error",
                    message=f"Indexing was stuck for {stale_min} min — forcing error state",
                    details={"stale_seconds": int(d["stale_sec"] or 0),
                             "threshold_sec": cutoff_sec},
                    error=f"stuck > {stale_min}min")
                killed += 1
            except Exception as _ke:
                print(f"[watchdog] failed to kill {pid}/{repo}: {_ke}", flush=True)
        return {"checked": len(stuck), "killed": killed}
    except Exception as e:
        print(f"[worker] stuck_indexing_watchdog error: {e}", flush=True)
        return {"error": str(e)[:200]}


async def resume_pending_retries(ctx):
    """Cron-style task: re-dispatch milestones flagged via /retry.

    The customer's /retry command flips a milestone to status='pending'
    and tags data.retry_requested='true'. This function picks those up
    every minute and feeds them back into the existing pipeline via
    spec_pipeline.resume_milestone(). See v2/orchestration/resumer.py
    for the scan/lock semantics.

    Cadence: every 60 s. `unique=True` so two workers don't both scan
    the same window — internally there's also a per-spec advisory
    lock as a belt-and-braces measure for multi-worker fleets.
    """
    from job_queue.cron_lock import try_acquire_cron_lock
    if not try_acquire_cron_lock("resume_pending_retries", ttl_seconds=120):
        return {"skipped": "leader_lock"}
    try:
        from v2.orchestration import resumer
        return await resumer.resume_pending_retries()
    except Exception as e:
        print(f"[worker] resume_pending_retries error: {e}", flush=True)
        return {"error": str(e)[:200]}


async def lessons_maintenance(ctx):
    """Daily cron — learning-memory M3 sweep (decay / retire / stale-flag).

    Per-tenant because `lessons` is FORCE-RLS (migration 060): a single
    connection can only see one tenant's rows. We enumerate the tenant
    universe from projects.json (not RLS-bound) and run
    `lessons.run_maintenance(tenant_id=…)` for each — mirroring how
    refresh_stale_atlas_projects iterates. No-op when SQ_LESSONS_ENABLED is off.
    """
    from job_queue.cron_lock import try_acquire_cron_lock
    if not try_acquire_cron_lock("lessons_maintenance", ttl_seconds=3600):
        return {"skipped": "leader_lock"}
    try:
        from v2 import lessons as _lessons
        if not _lessons.lessons_enabled():
            return {"skipped": "flag_off"}
        from identity.resolver import load_json as _lload
        projects = _lload("projects") or {}
        tids = sorted({
            (p.get("tenant_id") or "").strip()
            for p in projects.values()
            if isinstance(p, dict) and (p.get("tenant_id") or "").strip()
        })
        totals = {"tenants": 0, "retired": 0, "stale": 0}
        for t in tids:
            r = _lessons.run_maintenance(tenant_id=t)
            if r.get("skipped") or r.get("error"):
                continue
            totals["tenants"] += 1
            totals["retired"] += int(r.get("retired", 0))
            totals["stale"] += int(r.get("stale", 0))
            # #8 north-star metric — emit per tenant for the dashboard.
            _rmr = _lessons.tenant_repeat_mistake_rate(t)
            if _rmr is not None:
                print(f"[lessons] repeat_mistake_rate tenant={t[:8]} = {_rmr}",
                      flush=True)
        return totals
    except Exception as e:
        print(f"[worker] lessons_maintenance error: {e}", flush=True)
        return {"error": str(e)[:200]}


async def write_guard_invariant_monitor(ctx):
    """harvest W1c — weekly prod-data check of the W1b honesty invariants.

    The write-guards enforce at write time, but CI's fresh DB is vacuous — so
    the real audit runs over live data here: specs 'completed' with zero
    PR-bearing milestones, and 'complete' milestones still carrying an error.
    Read-only; `run_invariant_monitor` logs an ops WARNING on any violation via
    the structured logger and never raises.
    """
    from job_queue.cron_lock import try_acquire_cron_lock
    if not try_acquire_cron_lock("write_guard_invariant_monitor", ttl_seconds=3600):
        return {"skipped": "leader_lock"}
    from v2.write_guard_monitor import run_invariant_monitor
    return run_invariant_monitor(window_days=7)

__import__("job_queue.cost_scope").cost_scope.attribute_jobs(globals())  # cost attribution: every job/cron in a cost.context scope

class WorkerSettings:
    """ARQ worker configuration.

    Founder rule: NO auto-kill of running tasks. Pre-2026-04-27 ARQ killed
    any job past 10 min via job_timeout=600 — silently, with no recovery
    visibility. Now defaults to 24h (effectively forever for our pipeline)
    and is env-tunable. does NOT shorten
    this; only ARQ_JOB_TIMEOUT_SECONDS controls it. ARQ requires a finite
    int, so we cannot set it to None.
    """
    # keep_result=0 on the dispatch jobs: else arq retains a FINISHED job's result
    # 1h → enqueue_job returns None (no job queued) for that hour → the None-guards
    # would drop the re-trigger. With it, None means "already queued in flight".
    functions = [_arq_func(run_analysis, name="run_analysis", keep_result=0),
                 _arq_func(run_execution, name="run_execution", keep_result=0),
                 _arq_func(run_indexing, name="run_indexing", keep_result=0),
                 _arq_func(job_tenant_scope(run_spec_gen), name="run_spec_gen", keep_result=0),
                 worker_heartbeat,
                 sweep_auto_approvals, cleanup_workspace_files,
                 resume_pending_retries, reindex_stuck_projects,
                 refresh_stale_atlas_projects, atlas_refresh_pump,
                 refresh_atlas_links, secret_scan_sweep,
                 # relink dedups on _job_id too → keep_result=0 (matches the 4 above).
                 _arq_func(job_tenant_scope(relink_workspace_job), name="relink_workspace_job", keep_result=0),
                 atlas_recluster_and_narrate,
                 stuck_indexing_watchdog,
                 zombie_sweep,
                 lessons_maintenance,
                 write_guard_invariant_monitor, cleanup_ui_actions]
    functions += [_arq_func(__import__("v2.orchestration.ci_red_autofix", fromlist=["_"]).run_ci_red_autofix, name="run_ci_red_autofix", keep_result=0)]  # F3
    # Cron schedule
    #   sweep_auto_approvals — every 30 s (on the 0 and 30 marks of each
    #     minute). User-perceived auto-approve latency is at most
    #     window + 30 s. `unique=False` so two workers can run the
    #     sweep concurrently — the atomic claim in auto_approve.fire()
    #     prevents double-fire.
    #   cleanup_workspace_files — nightly 03:00 UTC (off-peak); `unique=True`: two workers would fight for row locks.
    cron_jobs = [
        # Liveness heartbeat (30s, at startup); a wedged arq loop → key expires (90s TTL) → inline enqueue.
        _arq_cron(
            worker_heartbeat,
            second={0, 30},
            run_at_startup=True,
            unique=False,
        ),
        _arq_cron(
            sweep_auto_approvals,
            second={0, 30},
            run_at_startup=False,
            unique=False,
        ),
        # Default-pass seeding for the required contract-compliance check —
        # every 2 min. Unblocks human/ungoverned PRs that would otherwise hang
        # forever on a REQUIRED check SquadCode never posts for them (2026-07-23 incident).
        # Leader-locked; only seeds MISSING statuses on human branches, never overwrites a verdict.
        _arq_cron(
            contract_compliance_seed_sweep,
            minute={0, 2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22, 24, 26, 28, 30,
                    32, 34, 36, 38, 40, 42, 44, 46, 48, 50, 52, 54, 56, 58},
            run_at_startup=True,
            unique=False,
        ),
        _arq_cron(
            cleanup_workspace_files,
            hour={3}, minute={0},
            run_at_startup=False,
            unique=True,
        ),
        # Phase 3C atlas freshness sweep — once daily at 03:30 UTC
        # (30 min after cleanup so they don't contend). Catches any
        # project whose atlas hasn't refreshed in >24h. PR-merge
        # webhook (Phase 3B) handles real-time; this is the safety
        # net for repos without a webhook installed.
        _arq_cron(
            refresh_stale_atlas_projects,
            hour={3}, minute={30},
            run_at_startup=False,
            unique=True,
        ),
        _arq_cron(atlas_refresh_pump, second={40}, run_at_startup=False, unique=True),  # staggered refresh lanes
        _arq_cron(journey_orphan_sweep, minute={5, 15, 25, 35, 45, 55}, run_at_startup=False, unique=True),
        # Phase 7 atlas link backfill — daily at 04:15 UTC. Runs link
        # discovery (shares_table, frontend_calls_endpoint, etc.) for
        # EVERY workspace, regardless of whether anything was re-indexed.
        # Without this, workspaces with fresh node data + no recent
        # indexing activity (e.g. Acme 2026-05-17: 23,827 nodes,
        # 0 links) stay stuck because nothing else triggers the linker.
        # Pure DB pass — cheap + idempotent.
        _arq_cron(
            refresh_atlas_links,
            hour={4}, minute={15},
            run_at_startup=False,
            unique=True,
        ),
        # Learning-memory M3 sweep — daily at 04:45 UTC (after atlas links so
        # they don't contend). Decays / retires / stale-flags lessons per
        # tenant. No-op while SQ_LESSONS_ENABLED is off.
        _arq_cron(
            lessons_maintenance,
            hour={4}, minute={45},
            run_at_startup=False,
            unique=True,
        ),
        # Phase 5B atlas reclustering + narratives — weekly on Mondays at
        # 04:00 UTC. Combines k-means clustering across all workspaces +
        # Haiku-generated project & workspace narratives. ~$0.10 per
        # workspace per run, so ~$0.40/month at current scale.
        _arq_cron(
            atlas_recluster_and_narrate,
            weekday={0},     # Monday
            hour={4}, minute={0},
            run_at_startup=False,
            unique=True,
        ),
        # resume_pending_retries — every 60 s. `unique=True` keeps a
        # single fleet-wide scanner; even if Redis says only-one, the
        # per-spec advisory lock inside resumer.py prevents
        # double-dispatch under split-brain. 15 s debounce in the SQL
        # window also avoids fighting the live pipeline mid-write.
        _arq_cron(
            resume_pending_retries,
            second={0},
            run_at_startup=False,
            unique=True,
        ),
        # stuck_indexing_watchdog — every 60 s. Surfaces hangs as 'error'
        # state so the UI shows a real reason instead of an eternal
        # spinner. Threshold is SQ_INDEXING_WATCHDOG_SEC (default 1200s).
        _arq_cron(
            stuck_indexing_watchdog,
            second={15},
            run_at_startup=False,
            unique=True,
        ),
        # reindex_stuck_projects — every 5 min at :02 / :07 / :12 / ...
        # Offset by 2 s so we never collide with the :00 sweep tick on
        # a busy worker. `unique=True` so only one worker scans the
        # projects table per cycle — the SQL `LIMIT 25` + per-project
        # attempts counter ensures we converge without hammering.
        _arq_cron(
            reindex_stuck_projects,
            minute={0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55},
            second={2},
            run_at_startup=False,
            unique=True,
        ),
        # 2026-05-24 zombie_sweep — hourly at :07. Marks any spec /
        # milestone that's been in non-terminal state for >24h as
        # failed with a clear reason. Closes the architectural gap
        # that let recovery silently retry the same broken pipeline
        # forever (90 zombie specs / 213 milestones swept manually
        # on 2026-05-24 because no automatic cap existed). With this
        # cron in place, an inflight spec can't accumulate past the
        # 24h watermark without either succeeding or terminal-failing.
        _arq_cron(
            zombie_sweep,
            minute={7},
            run_at_startup=False,
            unique=True,
        ),
        _arq_cron(__import__("v2.orchestration.success_gate", fromlist=["_"]).success_gate_sweep,  # CI gate
                  minute=set(range(1, 60, 2)), second={20}, run_at_startup=False, unique=True),
        _arq_cron(cleanup_ui_actions, minute={23}, run_at_startup=False, unique=True),  # CHAT-UX hourly
        *__import__("job_queue.brain_sweeps", fromlist=["_"]).crons(_arq_cron),  # index drift + graph sweeps
        _arq_cron(secret_scan_sweep, hour={5}, minute={30}, run_at_startup=False, unique=True),  # secrets daily
        _arq_cron(__import__("telemetry").telemetry_daily, hour={4}, minute={17}, run_at_startup=False,
                  unique=True),  # opt-in anonymous counts (SQ_TELEMETRY, default off → returns at once)
        # harvest W1c write_guard_invariant_monitor — weekly, Tuesday 05:00 UTC.
        # Runs the W1b honesty invariants over live prod data (the vacuous-on-CI
        # check). Read-only; logs a WARNING on any violation. `unique=True` so a
        # single fleet-wide scanner runs per tick.
        _arq_cron(
            write_guard_invariant_monitor,
            weekday={1},     # Tuesday
            hour={5}, minute={0},
            run_at_startup=False,
            unique=True,
        ),
    ]

    on_startup = startup
    on_shutdown = shutdown
    redis_settings = _parse_redis_settings()
    # Bug #111: 5 is the empirical ceiling where Bedrock TPM doesn't
    # rate-limit during a 7-todo Example rebuild. Raise only after
    # Bedrock account quotas are increased; lower if you see throttle
    # errors during heavy concurrent work.
    max_jobs = int(os.getenv("ARQ_MAX_JOBS", "5") or 5)
    job_timeout = int(os.getenv("ARQ_JOB_TIMEOUT_SECONDS", "86400") or 86400)
    retry_jobs = True
    max_tries = int(os.getenv("ARQ_MAX_TRIES", "2") or 2)
    health_check_interval = 30

    @classmethod
    def get_redis_settings(cls):
        return cls.redis_settings
