from pathlib import Path as _Path

from dotenv import load_dotenv

from identity.github_token import get_github_token
from observability.log_privacy import text_meta, text_tag

# Load .env from project root (../../.env relative to this file)
_env_path = _Path(__file__).parent.parent.parent / ".env"
load_dotenv(_env_path)
# .env.local (same directory as main.py) seeds dev-only vars — never committed,
# never present in prod. We use override=False so values already set in the
# process environment (e.g. PM2 ecosystem env, PORT from `--port` arg) win.
# This prevents `.env.local`'s PORT=8001 (used by manual uvicorn) from clobbering
# the PM2-bound PORT=8000, which broke the slack_socket loopback POST.
_local_env_path = _Path(__file__).parent / ".env.local"
if _local_env_path.exists():
    load_dotenv(_local_env_path, override=False)

# Centralized config — validates all required env vars on startup. Must come
# after load_dotenv so env vars are populated before validation runs.
from config import cfg
from config import cfg as _obs_cfg  # already loaded above via `from config import cfg`

# ── Observability: logging + Sentry — init before anything else ──────────
from observability.logging import configure_logging
from observability.logging import get_logger as _get_logger

configure_logging(
    log_level=_obs_cfg.log_level,
    json_logs=_obs_cfg.log_format == "json",
)
_log = _get_logger("squadcode.main")

# Bug #1: schema init failure surfaced here for /healthz to report.
_SCHEMA_INIT_ERROR: str | None = None

# Bug #18/#19: strong-ref set so startup-spawned background tasks don't
# get garbage-collected mid-run. We .add() each Task and discard via
# add_done_callback. Module-level set so every spawn site can use it.
_bg_tasks: set = set()

# Bug #31: simple LID lookup circuit breaker globals.
_LID_CB_FAIL_COUNT: int = 0
_LID_CB_OPEN_UNTIL: float = 0.0

if _obs_cfg.sentry_dsn:
    import sentry_sdk
    from sentry_sdk.integrations.fastapi import FastApiIntegration
    from sentry_sdk.integrations.starlette import StarletteIntegration
    sentry_sdk.init(
        dsn=_obs_cfg.sentry_dsn,
        integrations=[StarletteIntegration(), FastApiIntegration()],
        traces_sample_rate=0.1,
        environment="production" if not _obs_cfg.dev_verbose else "development",
        send_default_pii=False,
    )
    _log.info("sentry_initialized")

import asyncio
import json
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

# Note: CORS origins updated for separated Next.js frontend apps
from pydantic import BaseModel

# V1 legacy imports — kept for V1 fallback code still present in /message handler.
# V2 is canonical; this block can be removed once V1 code is fully cleaned up.
try:
    from workflow.machine import get_machine
    from workflow.smart_router import should_skip_smart_routing, smart_route_message
    from workflow.states import State
except ImportError:
    get_machine = None  # type: ignore[assignment]
    State = None  # type: ignore[assignment]
    smart_route_message = None  # type: ignore[assignment]
    should_skip_smart_routing = None  # type: ignore[assignment]

import httpx

from admin.commands import (
    get_workspace_projects,
)
from admin.wa_handler import handle_admin_command, pop_pending_welcomes
from agent import session as sess
from agent.core import route_to_project
from agent.task_queue import (
    get_interrupted,
    get_task,
    mark_done,
    mark_interrupted,
    save_task,
)
from approval.notifier import notify_requester
from approval.queue import get_pending, get_request, update_status
from approval.rollback import rollback_request
from audit.logger import (
    ADMIN_COMMAND,
    FIX_APPROVED,
    FIX_EXECUTED,
    FIX_FAILED,
    FIX_REJECTED,
    PR_CREATED,
    ROLLBACK,
)
from audit.logger import log as audit_log
from i18n.strings import SUPPORTED_LANGS, WELCOME_MSG, t
from identity.permissions import (
    ROLE_DESCRIPTIONS,
    VALID_ROLES,
    assign_role,
    can,
    format_role_card,
    get_role,
    list_project_members,
)
from identity.resolver import get_user_lang, get_user_projects, is_admin, is_known_user, load_json, set_user_lang
from indexer.scanner import get_index_status, index_project
from proactive.jira_poller import start_beat as start_jira_beat
from proactive.monitor import run_startup_health_check
from stats.tracker import (
    format_monthly_report,
    format_usage_report,
    get_all_time_stats,
    track,
)
from webhooks.integrations import (
    list_integrations,
    remove_integration,
    set_integration,
)
from workspace.specs import create_spec, format_specs_summary

# ── v2 Architecture (feature-flagged) ──────────────────────────────────
try:
    from v2 import is_v2_enabled
    from v2.agents import Analyzer, Executor
    from v2.core import get_storage, init_state_machine
    from v2.handlers import InboundMessage, MessageHandler, create_v2_handler
    from v2.orchestration import CrossProjectOrchestrator, run_cross_project_task
    _V2_AVAILABLE = True
except ImportError as _v2_err:
    # Bug #68: v2 imports failing in production is a deploy regression
    # (V2 IS the production path now). Pre-fix this silently fell back to
    # `is_v2_enabled = lambda: False`, which routed every customer through
    # the legacy V1 path with no warning. Now we hard-fail in production
    # so an operator notices. Local dev can opt out with V2_ALLOW_FALLBACK=true.
    print(f"[v2] Import failed: {_v2_err}")
    _V2_AVAILABLE = False
    def is_v2_enabled(user=None): return False
    if os.getenv("SQUADCODE_ENV", "development") == "production" and \
       os.getenv("V2_ALLOW_FALLBACK", "false").strip().lower() not in {"1", "true", "yes"}:
        raise

def _install_consumer_watchdog(track) -> None:
    """R1 (2026-07-16 incident) — start the web-side wedged-consumer watchdog.
    Runs in the always-alive web process (an arq cron can't spot the worker's
    own wedge). Detect+alert by default; auto-recover is flag-gated. Ships safe
    (alert-only) — never blind to a stuck queue again. Disable via env."""
    if (os.getenv("DISABLE_CONSUMER_WATCHDOG", "") or "").strip().lower() == "true":
        return
    try:
        from job_queue.consumer_watchdog import run_consumer_watchdog
        track(run_consumer_watchdog())
        print("[startup] consumer watchdog started ✅", flush=True)
    except Exception as _cw_err:
        print(f"[startup] consumer watchdog install failed: {_cw_err}", flush=True)


@asynccontextmanager
def _phase6_service_start() -> None:
    """2026-10-29 Phase 6: this process is the running service — the only place a
    user's own channel event can come from (security/decision_actor.py, 19); it arms
    the DB decision guard (alembic 105 heartbeat) and, after a forced deploy, tells
    the owners whose runs were interrupted (reliability/deploy_guard.py, 20)."""
    from security import decision_actor as _decision_actor
    _decision_actor.mark_service("api")
    _decision_actor.schedule_heartbeat()
    try:
        from reliability import deploy_guard as _deploy_guard
        _deploy_guard.schedule_after_start()
    except Exception as _dg_err:  # noqa: BLE001
        _log.warning("startup.deploy_guard_not_scheduled", error=str(_dg_err)[:200])


async def lifespan(app: FastAPI):
    """Startup/shutdown lifecycle manager (replaces deprecated @app.on_event)."""
    _phase6_service_start()   # 2026-10-29: decision actor + guard heartbeat + deploy notices
    # Bug #12: hard-fail at startup if INTERNAL_WA_SECRET is empty.
    # When empty, the /message handler's hmac.compare_digest("","") returns
    # True, silently disabling auth. Either we have a real secret, or we
    # refuse to start (so an operator notices instead of running an open
    # webhook).
    _wa_secret = os.getenv("INTERNAL_WA_SECRET", "")
    if not _wa_secret:
        # squad-core: the secret only protects the bridge endpoint used by external
        # chat-channel plugins. Unset = that endpoint refuses every call (fail closed).
        print("[startup] INTERNAL_WA_SECRET unset: external chat-bridge endpoint disabled (fail closed)", flush=True)

    # First operator from env (SQ_OPERATOR_EMAIL) — or later: squad admin create.
    try:
        import operators as _operators
        _op = await asyncio.to_thread(_operators.ensure_from_env)
        if _op:
            print(f"[startup] operator ready: {_op.get('email')} ✅", flush=True)
    except Exception as _op_err:  # noqa: BLE001
        print(f"[startup] operator bootstrap skipped: {type(_op_err).__name__}", flush=True)

    # Re-install disconnect filters AFTER uvicorn has configured its own loggers (uvicorn
    # reconfigures handlers at server startup, clearing filters added at module-load time).
    _install_disconnect_filters()

    # Auto-meter every LiteLLM completion. Pipeline code sets billing
    # context (spec_id/tenant_id/stage) via cost.context; this hook
    # reads that context on every LLM response and records the charge.
    # Idempotent — safe if main.py is reloaded.
    try:
        from cost import install_hook as _install_cost_hook
        _install_cost_hook()
    except Exception as _e:
        print(f"[startup] cost meter hook install failed: {_e}", flush=True)

    # Startup — ensure all DB tables exist.
    # Bug #1: pre-fix this swallowed all exceptions. Now we log the failure
    # via structured logger AND mark a process-global flag so /healthz can
    # report degraded; we still continue (Alembic may handle it) but no
    # longer silently lose schema-init errors.
    global _SCHEMA_INIT_ERROR
    _SCHEMA_INIT_ERROR = None
    try:
        import db as _db
        _db.init_schema()
    except Exception as _schema_err:
        _SCHEMA_INIT_ERROR = str(_schema_err)
        try:
            _log.error("startup.init_schema_failed", error=str(_schema_err))
        except Exception:
            print(f"[startup] init_schema FAILED: {_schema_err}", flush=True)
        # Continue — Alembic may still apply migrations. Surface via /healthz.

    try:
        from workflow import init_registrar_db as _init_reg_db
        _init_reg_db()
    except Exception:
        pass  # V1 legacy — safe to ignore

    # Initialize background job system
    # Local-run guard: DISABLE_BACKGROUND_WORKERS=true skips the worker
    # so a laptop process doesn't compete with prod for queue items.
    #
    # 2026-07-01 API↔core split: in PROD this is now set =true so the API
    # (edge) container does NOT run heavy repo-index/analyze/workspace-setup
    # work in-process next to uvicorn. That poller was relocated to the
    # isolated `worker` (core) container — see job_queue/worker.py:startup.
    # Keeping the code path here for local single-process runs.
    if (os.getenv("DISABLE_BACKGROUND_WORKERS", "") or "").strip().lower() == "true":
        print("[startup] Background job worker SKIPPED (DISABLE_BACKGROUND_WORKERS=true)")
    else:
        try:
            from background.jobs import init_jobs_table, start_worker
            init_jobs_table()
            start_worker()
            print("[startup] Background job worker started ✅")
        except Exception as _e:
            print(f"[startup] Background job system failed: {_e}")

    # Initialize v2 state machine (if enabled)
    if _V2_AVAILABLE:
        try:
            from v2.core import get_storage, init_state_machine
            storage = get_storage()
            init_state_machine(storage)
            print("[v2] State machine initialized ✅")
        except Exception as _v2_init_err:
            print(f"[v2] Initialization failed: {_v2_init_err}")

    # Initialize /commands subsystem. install() wires v2/ implementations
    # into the Protocols and side-effect-imports the handler modules so
    # @register_handler decorators populate the registry. Failure here
    # disables /commands but does NOT block app start (legacy chat flow
    # still works).
    try:
        from commands import bootstrap as _cmd_bootstrap
        _cmd_bootstrap.install()
        print("[commands] /command subsystem installed ✅")
    except Exception as _cmd_err:
        print(f"[commands] install failed (slash commands disabled): {_cmd_err}")

    # Bug #18 + #19: hold strong refs to startup background tasks. Python's
    # GC can collect an unreferenced asyncio.Task object before its coroutine
    # completes — documented gotcha. We add every spawned task to _bg_tasks
    # and remove on completion via add_done_callback.
    def _track(coro):
        t = asyncio.create_task(coro)
        _bg_tasks.add(t)
        t.add_done_callback(_bg_tasks.discard)
        return t

    await asyncio.sleep(6)
    _track(run_startup_health_check())
    _install_consumer_watchdog(_track)  # R1: web-side wedged-consumer watchdog
    # Live LLM-call velocity monitor — register alert/kill callbacks +
    # capture this loop. No-op behavior until llm-velocity-monitor true,
    # so this is safe to install unconditionally (ships dark).
    try:
        from cost.velocity_wiring import install as _install_velocity
        _install_velocity()
    except Exception as _vw_err:
        print(f"[startup] velocity monitor install failed: {_vw_err}", flush=True)
    if (os.getenv("DISABLE_RECOVERY_AGENT", "") or "").strip().lower() == "true":
        print("[startup] _notify_interrupted_tasks + _recover_v2_sessions + _replay_inbound_wal SKIPPED (DISABLE_RECOVERY_AGENT=true)", flush=True)
    else:
        _track(_notify_interrupted_tasks())
        _track(_recover_v2_sessions())
        _track(_replay_inbound_wal())
    if (os.getenv("DISABLE_PUSH_REPLAYER", "") or "").strip().lower() == "true":
        print("[startup] Push replayer SKIPPED (DISABLE_PUSH_REPLAYER=true)", flush=True)
    else:
        try:
            from agent.ci.push_replayer import run_push_replayer_loop
            _track(run_push_replayer_loop())
            print("[startup] Push replayer loop started ✅", flush=True)
        except Exception as _pr_err:
            print(f"[startup] Push replayer failed to start: {_pr_err}", flush=True)
    if (os.getenv("DISABLE_MERGE_RECONCILER", "") or "").strip().lower() == "true":
        print("[startup] Merge reconciler SKIPPED (DISABLE_MERGE_RECONCILER=true)", flush=True)
    else:
        try:
            from agent.ci.merge_reconciler import run_merge_reconciler_loop
            _track(run_merge_reconciler_loop())
            print("[startup] Merge reconciler loop started ✅", flush=True)
        except Exception as _mr_err:
            print(f"[startup] Merge reconciler failed to start: {_mr_err}", flush=True)
    if (os.getenv("DISABLE_JIRA_POLL", "") or "").strip().lower() == "true":
        print("[startup] LID mapping + Jira beat SKIPPED (DISABLE_JIRA_POLL=true)", flush=True)
    else:
        _track(discover_all_lid_mappings())
        start_jira_beat()

    # ── Milestone-claim heartbeat (Pillar A, 2026-05-15) ──
    # Background task that updates heartbeat_at every 30s on every
    # milestone this container claimed. Recovery uses heartbeat
    # staleness + fingerprint mismatch to detect stranded executors
    # (previous container died mid-execute). See v2/heartbeat.py.
    try:
        from v2.heartbeat import (
            CONTAINER_FINGERPRINT as _CT_FP,
        )
        from v2.heartbeat import (
            start_heartbeat_task,
        )
        start_heartbeat_task()
        print(f"[startup] Milestone heartbeat started ✅ (fingerprint={_CT_FP})", flush=True)
    except Exception as _e:
        print(f"[startup] Milestone heartbeat failed to start: {_e}", flush=True)

    # ── Recovery Agent — handles restart recovery + continuous monitoring ──
    if (os.getenv("DISABLE_RECOVERY_AGENT", "") or "").strip().lower() == "true":
        print("[startup] Recovery agent SKIPPED (DISABLE_RECOVERY_AGENT=true)", flush=True)
    else:
        try:
            from v2.recovery_agent import run_recovery_agent
            _track(run_recovery_agent(wa_send))
            print("[startup] Recovery agent started ✅", flush=True)
        except Exception as _e:
            print(f"[startup] Recovery agent failed to start: {_e}", flush=True)

    # ── Pre-warm GitHub App installation tokens (2026-06-20 root-cause) ──
    # A fresh container mints each installation token ON FIRST USE. The first
    # /feature or /analyze on a tenant after a restart fires concurrent clones
    # across its repos while that token is COLD; some lose the mint race →
    # get_github_token_for_repo returns "" → unauth clone → "repository not
    # found" → (pre-fix) cached permanent → empty discovery → "couldn't
    # analyze". Warming every installation at boot removes the race entirely.
    # Best-effort, non-blocking, never fails startup.
    async def _prewarm_install_tokens():
        try:
            await asyncio.sleep(3)  # let startup settle
            from api.github_app import get_installation_token
            from identity.resolver import load_json as _lj
            seen: set[int] = set()
            for _tid, _t in (_lj("tenants") or {}).items():
                if not isinstance(_t, dict):
                    continue
                _raw = _t.get("github_app")
                for _inst in ([_raw] if isinstance(_raw, dict) else (_raw or [])):
                    if not isinstance(_inst, dict):
                        continue
                    _iid = _inst.get("installation_id")
                    if not _iid or int(_iid) in seen:
                        continue
                    seen.add(int(_iid))
                    try:
                        await get_installation_token(int(_iid))
                    except Exception as _we:
                        print(f"[startup] token pre-warm failed for "
                              f"installation {_iid}: {_we}", flush=True)
            print(f"[startup] GitHub token pre-warm done ✅ "
                  f"({len(seen)} installations)", flush=True)
        except Exception as _e:
            print(f"[startup] token pre-warm loop error: {_e}", flush=True)
    _track(_prewarm_install_tokens())

    # ── Feedback-window sweep — fires any confirmation window whose
    # 7s debounce has expired. Runs every 1s so a silent user gets
    # their intent processed promptly. Survives container restart
    # because the window is stored on session.data.pending_intent
    # (durable JSONB), not in memory.
    if (os.getenv("DISABLE_FEEDBACK_WINDOW_SWEEP", "") or "").strip().lower() == "true":
        print("[startup] Feedback-window sweep SKIPPED (DISABLE_FEEDBACK_WINDOW_SWEEP=true)", flush=True)
    else:
        try:
            async def _feedback_window_sweep_loop():
                await asyncio.sleep(5)  # let startup settle
                while True:
                    try:
                        from v2.orchestration.feedback_window import fire_expired_windows
                        await fire_expired_windows()
                    except Exception as _sw_err:
                        print(
                            f"[feedback_window] sweep iteration failed: {_sw_err}",
                            flush=True,
                        )
                    await asyncio.sleep(1.0)

            _track(_feedback_window_sweep_loop())
            print("[startup] Feedback-window sweep started ✅", flush=True)
        except Exception as _fw_err:
            print(f"[startup] Feedback-window sweep failed to start: {_fw_err}", flush=True)

    # ── Log-incident sweep (Observability P0): pull error signals from each
    # connected project's logs into the incident ledger. No-op unless
    # log-incidents is shadow/on; single-instance-guarded by a pg advisory
    # lock inside run_sweep_cycle, so running it on every worker is safe. ──
    try:
        async def _log_incident_sweep_loop():
            await asyncio.sleep(20)  # let startup + integrations settle
            while True:
                try:
                    from v2.live_logs.incidents import run_sweep_cycle
                    res = await asyncio.to_thread(run_sweep_cycle)
                    if res.get("recorded"):
                        print(f"[log_incidents] sweep {res}", flush=True)
                except Exception as _li_err:
                    print(f"[log_incidents] sweep iteration failed: {_li_err}", flush=True)
                await asyncio.sleep(300)  # every 5 minutes

        _track(_log_incident_sweep_loop())
        print("[startup] Log-incident sweep started ✅", flush=True)
    except Exception as _li0_err:
        print(f"[startup] Log-incident sweep failed to start: {_li0_err}", flush=True)

    # ── Auto spec-review sweep (2026-08-11): the founder review loop was manual,
    # so finished specs piled up un-reviewed. This rates every terminal spec
    # automatically (deterministic false-complete / no-proof / recurrence judge),
    # feeds low ratings to the failure ledger, and WhatsApps the founder on any
    # rate ≤ 2. No-op unless auto-review is on; single-instance-safe (each spec
    # is marked ischecked once, so a second worker just finds nothing to do). ──
    try:
        async def _auto_review_sweep_loop():
            await asyncio.sleep(45)  # after log-incident + integrations settle
            while True:
                try:
                    from v2.spec_auto_review import (
                        run_auto_review_cycle,
                    )
                    res = await asyncio.to_thread(run_auto_review_cycle, 8)
                    if res.get("reviewed"):
                        print(f"[auto_review] {res['reviewed']} reviewed, "
                              f"{len(res.get('low_rated') or [])} low", flush=True)
                    if res.get("low_rated"):
                        from ops_notify import notify_low_quality_specs
                        await notify_low_quality_specs(res["low_rated"])
                except Exception as _ar_err:
                    print(f"[auto_review] sweep iteration failed: {_ar_err}", flush=True)
                await asyncio.sleep(600)  # every 10 minutes

        _track(_auto_review_sweep_loop())
        print("[startup] Auto spec-review sweep started ✅", flush=True)
    except Exception as _ar0_err:
        print(f"[startup] Auto spec-review sweep failed to start: {_ar0_err}", flush=True)

    # ── Epics tick loop — advance executing epics one step ──
    try:
        async def _epic_tick_loop():
            await asyncio.sleep(75)  # after startup + orchestrator singleton settle
            while True:
                try:
                    from v2.epics.orchestrator import epic_tick
                    _orch = _get_spec_orchestrator()
                    if _orch is not None:
                        await epic_tick(orch=_orch)
                except Exception as _ep_err:  # noqa: BLE001
                    print(f"[epics] tick iteration failed: {_ep_err}", flush=True)
                await asyncio.sleep(300)  # every 5 minutes
        _track(_epic_tick_loop())
    except Exception as _ep0_err:
        print(f"[startup] Epics tick loop failed to start: {_ep0_err}", flush=True)

    # ── SISA 8 PM daily report (2026-08-12): the self-improvement agent's safe
    # dossier-only lane — at 20:00 (founder tz, GMT+3) send one report: today's
    # spec-review ratings + the top Squad defect to fix (a diagnosis dossier, NO
    # code written). No-op unless sisa is shadow/on. Single-instance via an
    # atomic self_fix_state claim so it fires ONCE fleet-wide, not per uvicorn
    # worker (the multi-instance race the fable review flagged). ──
    try:
        async def _sisa_daily_report_loop():
            import datetime as _dt
            await asyncio.sleep(60)
            while True:
                try:
                    from v2.sisa import (
                        claim_daily_report,
                        daily_report_text,
                        sisa_enabled,
                    )
                    if sisa_enabled():
                        _now3 = _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=3)
                        if _now3.hour == 20:
                            _day = _now3.date().isoformat()
                            if await asyncio.to_thread(claim_daily_report, _day):
                                _text = await asyncio.to_thread(daily_report_text)
                                from ops_notify import notify_sisa_daily
                                if await notify_sisa_daily(_text, day=_day) is None:  # receipt flag off → legacy line
                                    print(f"[sisa] daily report sent ({_day})", flush=True)
                except Exception as _sisa_err:
                    print(f"[sisa] daily-report loop iteration failed: {_sisa_err}", flush=True)
                await asyncio.sleep(300)  # check every 5 min

        _track(_sisa_daily_report_loop())
        print("[startup] SISA daily-report loop started ✅", flush=True)
    except Exception as _sisa0_err:
        print(f"[startup] SISA daily-report loop failed to start: {_sisa0_err}", flush=True)


    from inbox.runtime import boot as _inbox_boot  # Telegram boot + durable-inbox replay loop
    _track(_inbox_boot())
    yield

    # ── Graceful shutdown ────────────────────────────────────────

    # Drain in-flight tasks (up to 30s) before exiting.
    drain_timeout = 30
    if _in_flight_tasks > 0:
        print(f"[shutdown] Waiting for {_in_flight_tasks} in-flight tasks (max {drain_timeout}s)…", flush=True)
        waited = 0
        while _in_flight_tasks > 0 and waited < drain_timeout:
            await asyncio.sleep(1)
            waited += 1
        if _in_flight_tasks > 0:
            print(f"[shutdown] Drain timeout — {_in_flight_tasks} tasks still running. Sessions preserved in DB.", flush=True)
        else:
            print("[shutdown] All tasks drained cleanly.", flush=True)
    else:
        print("[shutdown] No in-flight tasks. Clean exit.", flush=True)

    # Release any kickoff locks this container still holds so a peer can
    # pick up the chain IMMEDIATELY instead of waiting out the TTL.
    # (2026-06-22: an orphaned kickoff_lock on container restart stalled a
    # spec ~28 min. Releasing on graceful shutdown closes that window for
    # deploys; a hard crash still falls back to the short KICKOFF_STALE_AFTER_S.)
    try:
        from v2.heartbeat import release_all_session_kickoffs
        _released = release_all_session_kickoffs()
        print(f"[shutdown] Released {_released} kickoff lock(s) for peer pickup.", flush=True)
    except Exception as _rel_err:
        print(f"[shutdown] kickoff-lock release skipped: {_rel_err}", flush=True)

    try:
        from background.jobs import stop_worker
        stop_worker()
    except Exception:
        pass


app = FastAPI(title="Squad Agent", lifespan=lifespan)

# Register consistent error handling
from api.response import register_error_handlers

register_error_handlers(app)


# ── Suppress upstream-disconnect noise ──
# When Slack (via ngrok in local dev) drops a connection mid-request,
# Starlette's BaseHTTPMiddleware machinery raises:
#   - ClientDisconnect (during body read)
#   - RuntimeError("No response returned") (TaskGroup unwind)
# These bubble up THROUGH the FastAPI exception_handler layer because
# they originate inside middleware, not the route. The only place to
# silence them is the loggers themselves. Three layers contribute:
#   - starlette.middleware.errors → "[api] Unhandled error: ..."
#   - uvicorn.error               → "ERROR: Exception in ASGI app"
#   - sentry_sdk                  → uses the same loggers
#
# We install a logging.Filter that drops any log record whose message
# contains "No response returned" or "ClientDisconnect" — these are
# always upstream drops, never our bugs. Real 500s still log normally.
import logging as _log_supp


class _DropUpstreamDisconnect(_log_supp.Filter):
    def filter(self, record: _log_supp.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        if "No response returned" in msg or "ClientDisconnect" in msg:
            return False  # drop the record
        # Some loggers attach the exception to record.exc_info
        if record.exc_info:
            exc = record.exc_info[1]
            if exc is not None:
                _s = str(exc)
                if "No response returned" in _s or "ClientDisconnect" in _s:
                    return False
        return True


_disconnect_filter = _DropUpstreamDisconnect()

_DISCONNECT_LOGGERS = (
    "starlette.middleware.errors",
    "uvicorn.error",
    "uvicorn.protocols.http.httptools_impl",
    "uvicorn",
    "sentry_sdk",
)


def _install_disconnect_filters() -> None:
    """Install (or re-install) disconnect filters on all relevant loggers.

    Called at module load AND again inside lifespan startup because uvicorn
    reconfigures logger handlers during its own startup sequence, which
    clears any filters added before the server begins accepting connections.
    """
    for _ln in _DISCONNECT_LOGGERS:
        _logger = _log_supp.getLogger(_ln)
        # Remove any previous copy so we don't stack duplicates on restart.
        _logger.filters = [f for f in _logger.filters if not isinstance(f, _DropUpstreamDisconnect)]
        _logger.addFilter(_disconnect_filter)
        # Also add to every handler already attached to this logger.
        for _h in _logger.handlers:
            _h.filters = [f for f in _h.filters if not isinstance(f, _DropUpstreamDisconnect)]
            _h.addFilter(_disconnect_filter)
    # Root logger handlers catch everything that propagates up.
    for _h in _log_supp.getLogger().handlers:
        _h.filters = [f for f in _h.filters if not isinstance(f, _DropUpstreamDisconnect)]
        _h.addFilter(_disconnect_filter)


_install_disconnect_filters()

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3001",          # Customer app (dev)
        "http://localhost:3002",          # Admin panel (dev)
        *(cfg.cors_origins if isinstance(cfg.cors_origins, list) else [cfg.cors_origins] if cfg.cors_origins and cfg.cors_origins != "*" else []),
    ] if cfg.cors_origins != "*" else ["*"],
    allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    # X-Requested-With: CSRF marker the frontends attach (security/csrf.py).
    allow_headers=["Authorization", "Content-Type", "X-Admin-Token", "X-Workspace-Token", "X-Session-Token", "X-Requested-With"],
    allow_credentials=True,
)

# ── CORS production guard ────────────────────────────────────────────────
# Bug #5: pre-fix this only printed a warning. With CORS_ORIGINS=* AND
# allow_credentials=True, FastAPI/Starlette silently strips '*' to a
# single origin (whatever the request came from), enabling CSRF on
# arbitrary origins. Now we hard-fail at startup in production.
_env = os.getenv("SQUADCODE_ENV", "development")
if _env == "production" and cfg.cors_origins == "*":
    raise RuntimeError(
        "CORS_ORIGINS=* with allow_credentials=True is a security hole "
        "(silent CSRF). Refusing to start in production. Set "
        "CORS_ORIGINS to a comma-separated list of explicit origins, "
        "e.g. CORS_ORIGINS=https://squad.example.com,https://admin.squad.example.com"
    )
elif cfg.cors_origins == "*":
    print("\n" + "=" * 60)
    print("  SECURITY WARNING: CORS_ORIGINS=* (dev mode)")
    print("  Set CORS_ORIGINS to actual domain(s) before going to prod.")
    print("=" * 60 + "\n")

# ── Security headers ──────────────────────────────────────────────────────
from security.headers import SecurityHeadersMiddleware

app.add_middleware(SecurityHeadersMiddleware)

# ── CSRF protection ──────────────────────────────────────────────────────
# Bug #128: Starlette runs middleware in REVERSE add order (last-added
# is the OUTERMOST). The intent here is:
#   request → WebhookVerify (validates signature, exempts UI) → CSRF →
#             handler.
# Webhooks (no CSRF token) are explicitly whitelisted in
# CSRFMiddleware.exempt_paths. Document the order so a future refactor
# can't accidentally swap them and break webhook delivery.
from security.csrf import CSRFMiddleware

app.add_middleware(CSRFMiddleware)

# ── Webhook signature verification ───────────────────────────────────────
from security.webhook_verify import WebhookVerifyMiddleware

app.add_middleware(WebhookVerifyMiddleware)

# ── API rate limiting ─────────────────────────────────────────────────────
from security.rate_limiter import APIRateLimitMiddleware

app.add_middleware(APIRateLimitMiddleware)

# ── Prometheus request timing middleware ──────────────────────────────────
import time as _time

from starlette.middleware.base import BaseHTTPMiddleware

from observability.metrics import http_request_duration_seconds, http_requests_total

_SKIP_METRICS_PATHS = {"/metrics", "/health", "/ready"}

class _PrometheusMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.url.path in _SKIP_METRICS_PATHS:
            return await call_next(request)
        _start = _time.perf_counter()
        response = await call_next(request)
        _dur = _time.perf_counter() - _start
        # Bug #4: pre-fix used the raw URL path as a label. Paths like
        # /api/projects/abc-123-def/runs/456 produce one label set per
        # unique ID, exploding cardinality and OOMing Prometheus over
        # time. Use the matched route template when available, fall
        # back to "/__other__" for unmatched paths.
        _route_path: str | None = None
        try:
            _route = request.scope.get("route")
            if _route is not None and getattr(_route, "path", None):
                _route_path = _route.path
        except Exception:
            _route_path = None
        _path = _route_path or "/__other__"
        _labels = {"method": request.method, "path": _path, "status_code": str(response.status_code)}
        http_request_duration_seconds.labels(**_labels).observe(_dur)
        http_requests_total.labels(**_labels).inc()
        return response

app.add_middleware(_PrometheusMiddleware)

from db_rls import TenantScopeMiddleware  # RLS M1: per-request tenant box (inert until flags on)

app.add_middleware(TenantScopeMiddleware)

# ── /metrics endpoint ──────────────────────────────────────────────────────
from fastapi.responses import Response as _Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics(request: Request):
    # Scrapers send Authorization: Bearer $SQ_METRICS_TOKEN; 401 when unset/wrong.
    from security.shared_tokens import verify_metrics_token
    verify_metrics_token(request)
    return _Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

# ── Shared utilities (wa_send, missions_mgr, indexing, diff utils) ────
from chat import pending as _chat_pending  # CHAT-UX P2: card replies (dedup window, no ack)
from inbox.ingress import track_message as _inbox_track  # alembic 099
from inbox.ingress import wal_written as _inbox_wal_written
from shared import (
    WA_URL,
    _get_index_lock,
    _index_and_notify,
    discover_all_lid_mappings,
    store_lid_mapping,
    wa_send,
    wa_typing,
)
from v2.customer_outbound import bind_inbound_message as _bind_inbound_message

# ── Quality Logger (dev-only) ──────────────────────────────────────
try:
    from quality.evaluator import alert_error as _q_alert_error
    from quality.logger import log_error, log_message
    _QUALITY_ON = True
except Exception as _qe:
    print(f"[quality] disabled: {_qe}")
    _QUALITY_ON = False
    # Bug #80: stubs return None explicitly so callers that check the
    # return value behave the same as when quality is disabled vs the
    # real implementation returning None on no-op.
    def log_message(*a, **kw):
        return None
    def log_error(*a, **kw):
        return None
    async def _q_alert_error(*a, **kw):
        return None


# WS /ws/missions was removed (W1): it accepted any websocket without auth and
# nothing ever broadcast on it (no producer for missions_mgr.broadcast).


# GET /api/missions lives in api/admin.py (Depends(verify_admin_token),
# tenant-scoped). W1 route-auth removed an unauthenticated duplicate here that
# was registered first and therefore shadowed it (it read a tasks.db helper
# that no longer exists, so it always returned []). Enforced by
# tests/test_route_auth_registry.py (shadowing check).


# ── PII-safe phone identifier for log lines ───────────────────────────
# Truncated SHA-256 of the phone number — short enough to scan visually,
# stable across log lines for the same caller, doesn't expose the raw
# number in logs that may flow to CloudWatch / Sentry / GitHub Actions.
def _hash6(phone: str) -> str:
    if not phone:
        return "??????"
    import hashlib as _hashlib
    return _hashlib.sha256(phone.encode("utf-8")).hexdigest()[:6]


# ── Identity resolver: phone or LID → known user phone ────────────────
async def _resolve_unknown_phone(phone: str) -> str | None:
    """Try to resolve an unknown LID to a known user phone.

    Returns the matched phone string on success, None if the user is
    truly unknown (caller should silently reject).

    Two strategies tried in order:
      1. wa_lid lookup in users table (DB-cached binding from prior resolve)
      2. WA service /wa/lid-owner/{lid} — resolves via WhatsApp's own
         identity graph, then caches the binding back to users.wa_lid
         so future requests skip the HTTP call.

    Method 3 ("first phone user gets the LID") was deleted 2026-04-26 —
    it allowed cross-account hijack in single-user tenants.
    """
    import db as _db

    # Bug #8: pre-fix, once a wa_lid was bound to a phone in users.wa_lid
    # the binding lived forever. WhatsApp can reassign a phone number to
    # a different person; subsequent messages from that LID would still
    # route to the prior owner's tenant. We now consult lid_observed_at
    # and re-verify via WA service every LID_REBIND_AFTER_SECONDS
    # (default 30 days). The column is added idempotently below.
    try:
        with _db.get_cursor() as _migr_cur:
            _migr_cur.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS lid_observed_at TIMESTAMPTZ"
            )
    except Exception:
        pass
    _LID_REBIND_AFTER_SECONDS = int(os.getenv("LID_REBIND_AFTER_SECONDS", str(30 * 24 * 3600)))

    try:
        # Method 1: Check if any user has this as wa_lid AND the binding
        # is fresh. A stale binding is treated as "needs re-verification"
        # and falls through to Method 2.
        with _db.get_cursor() as cur:
            cur.execute(
                "SELECT id, phone, lid_observed_at FROM users WHERE wa_lid = %s ORDER BY created_at ASC NULLS LAST, id ASC LIMIT 1",
                (phone,),
            )
            row = cur.fetchone()
            if row and row.get("phone"):
                _obs = row.get("lid_observed_at")
                _stale = False
                if _obs is None:
                    _stale = True
                else:
                    try:
                        from datetime import datetime
                        from datetime import timezone as _tz_lid
                        if isinstance(_obs, str):
                            _obs_dt = datetime.fromisoformat(_obs)
                        else:
                            _obs_dt = _obs
                        _now_dt = datetime.now(_tz_lid.utc)
                        if _obs_dt.tzinfo is None:
                            _obs_dt = _obs_dt.replace(tzinfo=_tz_lid.utc)
                        if (_now_dt - _obs_dt).total_seconds() > _LID_REBIND_AFTER_SECONDS:
                            _stale = True
                    except Exception:
                        _stale = True
                if _stale:
                    _log.info(
                        "lid.stale_binding",
                        phone=_hash6(phone), obs=str(_obs),
                    )
                    # Fall through to Method 2 to re-verify.
                else:
                    _log.info(
                        "lid.matched_by_wa_lid",
                        from_=_hash6(phone), to=_hash6(row["phone"]),
                    )
                    return row["phone"]

        # Method 2: Ask WhatsApp service to resolve LID
        # Bug #31: simple circuit breaker around the WA lookup. After
        # _LID_CB_THRESHOLD consecutive failures we open the circuit
        # for _LID_CB_OPEN_S seconds; lookups during that window return
        # immediately without holding _lid_timeout each time. Keeps the
        # ingress queue from stalling on a WA outage.
        global _LID_CB_FAIL_COUNT, _LID_CB_OPEN_UNTIL
        _LID_CB_THRESHOLD = int(os.getenv("LID_CB_THRESHOLD", "3"))
        _LID_CB_OPEN_S = int(os.getenv("LID_CB_OPEN_S", "30"))
        try:
            _open_until = _LID_CB_OPEN_UNTIL
        except NameError:
            _open_until = 0
        if _open_until and _time.time() < _open_until:
            _log.info("lid.cb_open", phone=_hash6(phone), open_until=_open_until)
            raise Exception("lid_cb_open")
        try:
            _lid_timeout = float(os.getenv("LID_LOOKUP_TIMEOUT_S", "5"))
            async with httpx.AsyncClient(timeout=_lid_timeout) as _lid_client:
                _lid_resp = await _lid_client.get(f"{WA_URL}/wa/lid-owner/{phone}")
                _lid_data = _lid_resp.json()
            # Success — close the circuit.
            globals()["_LID_CB_FAIL_COUNT"] = 0
            globals()["_LID_CB_OPEN_UNTIL"] = 0
            if _lid_data.get("ok") and _lid_data.get("phone"):
                _owner_phone = _lid_data["phone"].lstrip("+")
                _owner_user = _db.get_user_by_phone(_owner_phone)
                if _owner_user:
                    _db.update_user(_owner_user["id"], {"wa_lid": phone})
                    # Bug #8: stamp lid_observed_at so the TTL re-verify
                    # check above knows when this binding was last
                    # confirmed against WA's identity graph.
                    try:
                        with _db.get_cursor() as _obs_cur:
                            _obs_cur.execute(
                                "UPDATE users SET lid_observed_at = NOW() WHERE id = %s",
                                (_owner_user["id"],),
                            )
                    except Exception:
                        pass
                    from identity.resolver import invalidate_cache
                    invalidate_cache()
                    _log.info(
                        "lid.discovered_via_wa",
                        from_=_hash6(phone), to=_hash6(_owner_phone),
                    )
                    return _owner_phone
        except Exception as _le2:
            # WA service may be down or rebooting — surface as warning so
            # we can tell ingress failures from "user really unknown."
            _log.warning(
                "lid.method2_failed",
                phone=_hash6(phone), error=str(_le2),
            )
            # Bug #31: bump CB counter; open circuit after threshold.
            try:
                _fc = globals().get("_LID_CB_FAIL_COUNT", 0) + 1
                globals()["_LID_CB_FAIL_COUNT"] = _fc
                if _fc >= _LID_CB_THRESHOLD:
                    globals()["_LID_CB_OPEN_UNTIL"] = _time.time() + _LID_CB_OPEN_S
                    _log.warning(
                        "lid.cb_opened",
                        fail_count=_fc, open_seconds=_LID_CB_OPEN_S,
                    )
            except Exception:
                pass
    except Exception as _lid_err:
        _log.warning(
            "lid.resolution_failed",
            phone=_hash6(phone), error=str(_lid_err),
        )

    return None


# ── Acknowledgment ("📥 Received — processing...") ─────────────────────
# Fires within ~500ms of every inbound message that's NOT a fast-path
# reply. Skipped for short replies (✅/❌/yes/no/single chars) and slash
# commands that respond instantly — for those, the real reply lands
# before an ack would, so an ack would be confusing noise.

# Module constants (B-E + B-B): tunable + diff-friendly + no inline magic.
_ACK_SKIP_MAX_SHORT_LEN = 2  # ≤2 chars (digits, "n", "ok" tail) = no ack
_ACK_SKIP_EMOJI_PREFIXES = ("✅", "❌", "👍", "👎")  # bug #113: consistent literal form
# Bug #75: pre-fix this list was English-only. Arabic/Turkish/Spanish
# users typing "نعم" / "evet" / "sí" got an ack + the real reply as two
# separate messages — ugly UX. Now we cover the common short
# affirmations across SUPPORTED_LANGS.
_ACK_SKIP_WORDS = frozenset({
    # English
    "ok", "yes", "no", "y", "n",
    "cancel", "stop", "status", "?",
    "/tasks", "/open", "/help", "tasks", "help",
    # Arabic (yes / no / cancel / stop)
    "نعم", "لا", "الغاء", "إلغاء", "توقف",
    # Turkish
    "evet", "hayır", "iptal", "dur",
    # Spanish
    "sí", "si",
    # French / Portuguese / German / Italian / Russian short affirmations
    "oui", "non", "sim", "não", "ja", "nein", "sì",
    "да", "нет",
})
_ACK_SKIP_SLASH_PREFIXES = ("/reopen", "/link", "/logmode", "/devmode")
# Bug #33: pre-fix default 8s was shorter than wa_send's internal retry
# budget (~21s), so legitimate retries got cancelled mid-loop and the
# WA connection was left in a half-sent state. Default raised to 30s
# (just above the inner retry budget).
_ACK_SEND_TIMEOUT_S = float(os.getenv("ACK_SEND_TIMEOUT_S", "30"))


# ── 2026-06-02 busy-state ack suppression ──────────────────────────
# When a customer re-sends a message while the session is already
# generating a spec (or executing), pre-fix we replied with TWO
# separate messages on top of the existing per-stage chatter:
#   📥 Received — processing...
#   🚧 Still working. Send ❌ to cancel.
# Three streams collided in their feed and looked like the agent
# went insane. The user's choice (2026-06-02): silent for the first
# 30 seconds after the first busy-reply, then ONE combined message
# if they keep sending.
#
# Key shape: sq:busy_replied:<phone> with TTL = window. SETNX returns
# true the first time → caller sends ONE busy reply and skips the ack.
# Subsequent calls within the window → caller skips BOTH ack and busy
# reply silently. After the window expires the next duplicate gets
# ONE more combined reply, and so on. Redis-backed when available so
# the 3 uvicorn workers agree; in-process fallback keeps it working
# in dev.
_BUSY_REPLY_WINDOW = int(os.getenv("BUSY_REPLY_WINDOW_SECONDS", "30"))
_busy_replied_mem: dict[str, float] = {}


def _claim_busy_reply_slot(phone: str) -> bool:
    """Atomic 'first busy reply in the window' check. Returns True
    when the caller SHOULD send the busy reply (and should skip the
    plain ack), False when the window is still active and the caller
    should stay silent."""
    if not phone:
        return False
    _key = f"sq:busy_replied:{phone}"
    r = _get_ingress_redis()
    if r is not None:
        try:
            claimed = r.set(_key, "1", nx=True, ex=_BUSY_REPLY_WINDOW)
            return bool(claimed)
        except Exception:
            pass
    now = _time.time()
    _busy_replied_mem_expired = [
        k for k, t in _busy_replied_mem.items()
        if now - t > _BUSY_REPLY_WINDOW
    ]
    for k in _busy_replied_mem_expired:
        _busy_replied_mem.pop(k, None)
    if phone in _busy_replied_mem:
        return False
    _busy_replied_mem[phone] = now
    return True


def _is_session_busy(phone: str, explicit_tenant_id: str | None = None) -> bool:
    """True iff this phone has an active v2_session in a WORK_STATE
    (spec_generating, spec_executing_parallel, etc). Used by the
    ack pre-check so a customer re-sending while the agent is mid-
    spec doesn't get a fresh 📥 ack on top of the existing chatter.

    Best-effort: a DB error returns False (caller behaves as today —
    send the ack), so a transient Postgres blip doesn't silently
    drop legitimate acks. ~1ms query on a phone-indexed table.
    W1/S3: tenant-scoped; no resolvable tenant → False (not busy).
    """
    from security.v2_tenant_scope import resolve_inbound_tenant
    tenant_id = resolve_inbound_tenant(phone, explicit_tenant_id, where="main._is_session_busy")
    if not phone or not tenant_id:
        return False
    try:
        import db as _db
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT 1 FROM v2_sessions
                WHERE tenant_id = %s AND phone = %s
                  AND state IN (
                    'spec_generating',
                    'spec_executing_parallel',
                    'spec_pending_approval',
                    'spec_pending_confirmation',
                    'spec_todos_pending_approval',
                    'discovery_in_progress'
                  )
                  AND updated_at > now() - interval '10 minutes'
                LIMIT 1
                """,
                (tenant_id, phone),
            )
            return cur.fetchone() is not None
    except Exception:
        return False


def _should_skip_ack(text: str) -> bool:
    """True if `text` is a fast-path reply that doesn't deserve an ack.

    Fast-path means: the real handler returns within ~1s (approval emoji,
    digit selection, slash command). Sending an ack for these would land
    AFTER the real reply and feel broken.
    """
    if not text:
        return True
    s = text.strip()
    if not s:
        return True
    if len(s) <= _ACK_SKIP_MAX_SHORT_LEN:
        return True
    if s.startswith(_ACK_SKIP_EMOJI_PREFIXES):
        return True
    lower = s.lower()
    if lower in _ACK_SKIP_WORDS:
        return True
    return any(lower.startswith(p) for p in _ACK_SKIP_SLASH_PREFIXES)


async def _send_ack_async(
    phone: str, channel: str, chat_id: str, lang: str = "en",
) -> None:
    """Send the localized "📥 Received — processing..." ack.

    Fire-and-forget — the caller spawns this via asyncio.create_task so
    the real reply isn't blocked on the ack's HTTP roundtrip. Bounded by
    `ACK_SEND_TIMEOUT_S` (default 8s) so a stuck WhatsApp bridge doesn't
    keep the task alive for `wa_send`'s internal 21s retry budget.

    Result is recorded in the `ack_sent_total{result, channel}` Counter
    so operators can chart success rate from /metrics.
    """
    from i18n.strings import STRINGS as _STRINGS
    from observability.metrics import ack_sent_total

    # Localize. Falls back to "en" if the user's lang isn't in the dict.
    _msg = _STRINGS.get("received_processing", {}).get(
        lang or "en",
        "📥 Got it — taking a look now...",
    )

    try:
        async with asyncio.timeout(_ACK_SEND_TIMEOUT_S):
            await wa_send(phone, _msg, channel, chat_id)
        ack_sent_total.labels(result="ok", channel=channel).inc()
    except (asyncio.TimeoutError, TimeoutError):
        ack_sent_total.labels(result="timeout", channel=channel).inc()
        _log.warning(
            "ack.timed_out",
            phone=_hash6(phone),
            channel=channel,
            timeout=_ACK_SEND_TIMEOUT_S,
        )
    except Exception as _ack_err:
        ack_sent_total.labels(result="failed", channel=channel).inc()
        _log.warning(
            "ack.send_failed",
            phone=_hash6(phone),
            channel=channel,
            error=str(_ack_err),
        )


# ── Ingress shared state — Redis-backed, in-memory fallback ──────────
# Pre-2026-04-26 these were per-process dicts. With 3 uvicorn workers
# the effective rate limit was 60/min and dedup missed any retry that
# hit a different worker. Redis fixes both. In-memory fallback only
# when Redis is unreachable (logged once at warning).
_DEDUP_WINDOW = int(os.getenv("DEDUP_WINDOW_SECONDS", "120"))
_recent_msgs_mem: dict[str, float] = {}  # in-memory fallback only

_redis_ingress = None
_redis_unavailable_logged = False


def _get_ingress_redis():
    """Lazy-init Redis client for dedup + rate-limit. Returns None on
    failure so callers fall back to in-memory state. The
    `_redis_unavailable_logged` flag prevents log spam."""
    global _redis_ingress, _redis_unavailable_logged
    if _redis_ingress is False:
        return None
    if _redis_ingress is not None:
        return _redis_ingress
    try:
        import redis as _redis
        _url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
        _client = _redis.from_url(
            _url, socket_connect_timeout=1, socket_timeout=1,
            decode_responses=True,
        )
        _client.ping()
        _redis_ingress = _client
        return _redis_ingress
    except Exception as _e:
        if not _redis_unavailable_logged:
            _log.warning("ingress.redis_unavailable", error=str(_e))
            _redis_unavailable_logged = True
        _redis_ingress = False
        return None

_DEDUP_APPROVAL_WINDOW = int(os.getenv("DEDUP_APPROVAL_WINDOW_S", "5"))


def _redis_was_ever_up() -> bool:
    """True if we contacted Redis at least once in this process."""
    return _redis_ingress not in (None, False)


def _is_dup(phone: str, text: str, tenant_id: str | None = None, channel: str = "",
            extra: str = "") -> bool:
    """Per-phone dedup. Approval tokens (\u2705 / \u274c / cancel / stop /
    status; CHAT-UX P2: decision-card replies) get a SHORTER window (5s).

    Bug #11: approval tokens were once exempt → retry storms double-fired execution.
    Bug #20: full SHA-256 hex (was [:16] = 64 bits, collision-prone).
    Bug #3: in-memory fallback is per-worker; with Redis down a webhook
    retry hitting a different worker IS processed twice. Logged loudly.
    """
    _stripped = text.strip()
    _card_short, _card_sfx = _chat_pending.dedup_hint(phone, text, tenant_id, channel)
    _is_approval = _card_short or _stripped in ("\u2705", "\u274c", "cancel", "stop", "status")
    _window = _DEDUP_APPROVAL_WINDOW if _is_approval else _DEDUP_WINDOW
    import hashlib as _h
    # extra: key-only material (attachments' dedup_suffix) — never fed to the
    # card/approval detection above, which must see the typed text alone.
    _key = f"sq:dedup:{phone}:{_h.sha256((text + _card_sfx + extra).encode('utf-8')).hexdigest()}"
    r = _get_ingress_redis()
    if r is not None:
        try:
            claimed = r.set(_key, "1", nx=True, ex=_window)
            return not bool(claimed)
        except Exception as _e:
            _log.warning("ingress.dedup_redis_failed", error=str(_e))

    now = _time.time()
    expired = [k for k, t in _recent_msgs_mem.items() if now - t > _window]
    for k in expired:
        _recent_msgs_mem.pop(k, None)
    if _key in _recent_msgs_mem:
        return True
    _recent_msgs_mem[_key] = now
    if not _redis_was_ever_up():
        _log.warning("ingress.dedup_no_redis_multiworker_risk", phone_suffix=(phone or "")[-6:])
    return False

# ── In-flight task counter (graceful shutdown drain) ──────────────────
_in_flight_tasks: int = 0

# ── Rate limiting ─────────────────────────────────────────────────────
_RATE_WINDOW = 60
_RATE_MAX = int(os.getenv("RATE_LIMIT_PER_MIN", "20"))
_rate_counts_mem: dict[str, list] = {}  # in-memory fallback only


def _is_rate_limited(phone: str) -> bool:
    """True if phone hit RATE_LIMIT_PER_MIN in the last 60s.
    Redis sliding-window via sorted set when available, in-memory fallback."""
    _key = f"sq:ratelimit:{phone}"
    r = _get_ingress_redis()
    if r is not None:
        try:
            # Bug #49 + #81: pre-fix the sorted-set member was
            # f"{now}:{os.getpid()}". Two problems:
            #  - PID-based namespacing made the limit per-(phone,pid),
            #    so a 3-worker user could send 3× the rate before any hit.
            #  - In high-concurrency same-second bursts, the same member
            #    could be added by two requests on the same worker, and
            #    zadd treats that as a single member → undercount.
            # Fix: use uuid4 for a guaranteed-unique member.
            import uuid as _uuid_rl
            now = _time.time()
            pipe = r.pipeline()
            pipe.zremrangebyscore(_key, 0, now - _RATE_WINDOW)
            pipe.zadd(_key, {f"{now}:{_uuid_rl.uuid4().hex}": now})
            pipe.zcard(_key)
            pipe.expire(_key, _RATE_WINDOW + 5)
            _, _, count, _ = pipe.execute()
            return count > _RATE_MAX
        except Exception as _e:
            _log.warning("ingress.ratelimit_redis_failed", error=str(_e))

    # In-memory fallback (single-process; degraded behavior on multi-worker)
    now = _time.time()
    window_start = now - _RATE_WINDOW
    times = _rate_counts_mem.get(phone, [])
    times = [t for t in times if t > window_start]
    if len(times) >= _RATE_MAX:
        _rate_counts_mem[phone] = times
        return True
    times.append(now)
    _rate_counts_mem[phone] = times
    return False


# Startup logic moved to lifespan() context manager above (on_event deprecated)


async def _recover_v2_sessions():
    """On startup, recover v2 sessions that were interrupted by deploy/restart."""
    await asyncio.sleep(8)  # Wait for WhatsApp/Slack to connect
    try:  # a parked repeat-guard question continues (actor=system); background
        from v2 import repeat_guard_release as _rgr  # so the early returns below never skip it
        _rgr_task = asyncio.create_task(_rgr.sweep(_get_spec_orchestrator, delay_s=20.0))
        _bg_tasks.add(_rgr_task)
        _rgr_task.add_done_callback(_bg_tasks.discard)
    except Exception as e:
        _log.warning("recovery.repeat_guard_release_failed", error=f"{type(e).__name__}: {str(e)[:200]}")
    try:
        import db as _rdb
        with _rdb.get_cursor() as cur:
            # Find sessions stuck in transient states.
            # `parent_session_id` distinguishes top-level sessions from
            # sprint child sessions — children get silent-fail so the
            # parent sprint's progress messages aren't duplicated with
            # a confusing "resend your task" for something the user
            # never directly started.
            # `sprint_executing` / `sprint_breaking_down` are included
            # so orphaned sprints (executor task died with the process)
            # get a user-actionable retry prompt instead of silently
            # staying stuck.
            # V1-only by design. The v2 spec_executing_parallel state
            # has its own recovery in v2/recovery_agent.py — leader-
            # elected, with periodic sweep (5d40460) catching orphans
            # within 30 min. Adding spec_executing_parallel here was
            # tried in 8dafaa7 — backfired hard: the 2-min threshold
            # fires DURING normal in-flight CodeBuild waits (5-10 min)
            # and races with the legitimate execution path on finalize.
            # 06:17 UTC 2026-05-18: spec_81230d1a hit "Build failed
            # before push: no .git" because boot recovery fired
            # finalize mid-task, nuked the workspace, then real
            # finalize saw no commits and reported failure. Three
            # times. Reverted same-day.
            cur.execute("""
                SELECT id, phone, state, project_id, channel, chat_id, context_summary,
                       tenant_id, updated_at, parent_session_id, data
                FROM v2_sessions
                WHERE state IN (
                        'analyzing', 'executing', 'waiting_for_handler',
                        'sprint_executing', 'sprint_breaking_down'
                      )
                  AND updated_at < NOW() - INTERVAL '2 minutes'
            """)
            stuck = [dict(r) for r in cur.fetchall()]

        if not stuck:
            print("[recovery] No stuck v2 sessions found", flush=True)
            return

        print(f"[recovery] Found {len(stuck)} stuck v2 sessions — recovering", flush=True)

        for s in stuck:
            sid = s["id"]
            phone = s["phone"]
            state = s["state"]
            channel = s.get("channel", "web")
            chat_id = s.get("chat_id", phone)
            has_analysis = bool(s.get("context_summary"))
            is_child = bool(s.get("parent_session_id"))

            # Child session (sprint story etc.): fail silently. The
            # parent sprint executor polls child state and will mark
            # the matching story failed + skip dependents. A direct
            # user message here would be misleading — the user's
            # actual interaction surface is the sprint's progress
            # messages, not this child.
            if is_child:
                with _rdb.get_cursor() as cur:
                    cur.execute(
                        "UPDATE v2_sessions SET state = 'failed' WHERE id = %s",
                        (sid,),
                    )
                # Bug #21: pre-fix this only updated the session row. If
                # the child had a linked milestone, the milestone could
                # still be in 'executing' — which messes with the parent
                # spec's roll-up. Mirror the child's failure to its
                # milestone (if any) so downstream queries are coherent.
                try:
                    from v2.spec import update_milestone_status as _ums
                    with _rdb.get_cursor() as _mcur:
                        _mcur.execute(
                            "SELECT id FROM milestones WHERE session_id = %s",
                            (sid,),
                        )
                        for _mr in _mcur.fetchall():
                            try:
                                _ums(_mr["id"], status="failed",
                                     error="parent session orphaned and recovered as failed")
                            except Exception:
                                pass
                except Exception:
                    pass
                print(
                    f"[recovery] Child session {sid[:8]} "
                    f"(parent={s.get('parent_session_id', '')[:8]}, {state} → failed, "
                    f"silent — parent sprint will surface)",
                    flush=True,
                )
                continue

            if state in ("sprint_executing", "sprint_breaking_down"):
                # Orphaned sprint — the executor task died with the
                # container. Park it in `sprint_retry_prompt` so the
                # user's ✅ resumes failed/pending stories via the
                # existing retry handler. Any in-flight children were
                # already handled above (silent-failed for the sprint
                # to pick up on resume).
                with _rdb.get_cursor() as cur:
                    cur.execute(
                        "UPDATE v2_sessions SET state = 'sprint_retry_prompt' WHERE id = %s",
                        (sid,),
                    )
                await wa_send(
                    phone,
                    "Server restarted mid-sprint. The completed stories are kept.\n\n"
                    "✅ Resume remaining stories  |  ❌ Cancel sprint",
                    channel=channel, chat_id=chat_id,
                )
                print(
                    f"[recovery] Sprint {sid[:8]} ({state} → sprint_retry_prompt, "
                    "user prompted to resume)",
                    flush=True,
                )

            elif state == "executing" and has_analysis:
                # Was executing — set back to pending approval so user can retry
                with _rdb.get_cursor() as cur:
                    cur.execute(
                        "UPDATE v2_sessions SET state = 'pending_analysis_approval' WHERE id = %s",
                        (sid,),
                    )
                await wa_send(
                    phone,
                    "Server restarted during execution. Your analysis is saved.\n\n"
                    "✅ Approve to retry execution  |  ❌ Cancel",
                    channel=channel, chat_id=chat_id,
                )
                print(f"[recovery] Session {sid[:8]} (executing → pending_analysis_approval)", flush=True)

            elif state == "analyzing":
                # Was analyzing — close and ask user to resend
                with _rdb.get_cursor() as cur:
                    cur.execute(
                        "UPDATE v2_sessions SET state = 'failed' WHERE id = %s",
                        (sid,),
                    )
                await wa_send(
                    phone,
                    "Server restarted during analysis. Please resend your task and I'll start fresh.",
                    channel=channel, chat_id=chat_id,
                )
                print(f"[recovery] Session {sid[:8]} (analyzing → failed, notified user)", flush=True)

            else:
                # Other transient states — just close
                with _rdb.get_cursor() as cur:
                    cur.execute(
                        "UPDATE v2_sessions SET state = 'failed' WHERE id = %s",
                        (sid,),
                    )
                print(f"[recovery] Session {sid[:8]} ({state} → failed)", flush=True)

    except Exception as e:
        print(f"[recovery] v2 session recovery error: {e}", flush=True)


async def _replay_inbound_wal():
    """Replay inbound messages that were persisted to the WAL but never
    finished processing (container crash / restart). Re-posts each to
    /message via loopback so the normal pipeline handles them.

    Replay is safe because:
      1. create_v2_session is atomic per-phone — if the crashed first
         attempt already created a session, we attach to it instead of
         duplicating.
      2. Entity wiring fails loud now (option A) — a session with no
         bug/milestone is marked failed, so replay creates fresh rows.
      3. attempts cap in wal_fetch_unprocessed prevents loops.
    """
    await asyncio.sleep(12)  # Let WhatsApp/Slack connect + health checks settle
    try:
        import db as _wdb
        # First: auto-mark stale rows (>10 min old, never processed)
        # so a poisoned row from a code regression doesn't keep cloning
        # sessions for hours. This is the corrective sweep that runs
        # before each replay cycle. Tunable via WAL_STALE_AFTER_S.
        # Bug #17: enforce a 5-minute floor regardless of env var. An
        # operator typo like WAL_STALE_AFTER_S=30 would auto-mark live
        # in-flight messages as processed-stale, dropping them.
        _stale_after = max(int(os.getenv("WAL_STALE_AFTER_S", "600")), 300)
        _stale_count = _wdb.wal_mark_stale_rows(stale_after_seconds=_stale_after)
        if _stale_count:
            print(
                f"[wal] auto-marked {_stale_count} stale row(s) as processed "
                f"(threshold={_stale_after}s)",
                flush=True,
            )
        rows = _wdb.wal_fetch_unprocessed(
            max_age_seconds=120, max_attempts=5, limit=50,
            stale_after_seconds=_stale_after,
        )
        if not rows:
            print("[wal] replay: no unprocessed inbound messages", flush=True)
            return
        print(f"[wal] replay: found {len(rows)} unprocessed message(s)", flush=True)

        secret = os.getenv("INTERNAL_WA_SECRET", "")
        port = os.getenv("PORT", "8000")
        for row in rows:
            wid = row.get("id")
            phone = row.get("phone", "")
            text = row.get("text", "")
            channel = row.get("channel", "web") or "web"
            chat_id = row.get("chat_id") or phone
            print(
                f"[wal] replaying #{wid}: phone={phone} channel={channel} "
                f"{text_tag(text)} (attempt {row.get('attempts', 0) + 1})",
                flush=True,
            )
            # Pre-declare diagnostics so the except branch can read
            # them even when the exception fires before `client.post()`.
            _target_url = f"http://127.0.0.1:{port}/message"
            _http_status: int | None = None
            _http_body: str = ""
            try:
                # Bug #6: include action + session_id from the WAL row so a
                # replayed button click is re-dispatched via action_dispatch
                # rather than falling back to emoji heuristics.
                _replay_payload = {
                    "phone": phone, "text": text,
                    "channel": channel, "chat_id": chat_id,
                }
                _replay_action = row.get("action") or ""
                _replay_session = row.get("session_id") or ""
                if _replay_action:
                    _replay_payload["action"] = _replay_action
                if _replay_session:
                    _replay_payload["session_id"] = _replay_session
                # 2026-06-07 H8 fix — capture response details for log.
                # Pre-fix `[wal] replay #N http failed:` printed only the
                # raw exception (e.g. ReadTimeout) with no URL, status,
                # or body, so operators couldn't tell whether the
                # /message endpoint was down, slow, or returning 4xx/5xx.
                # `_target_url` / `_http_status` / `_http_body` are
                # declared above the try so they remain readable even
                # when the exception fires before client.post().
                async with httpx.AsyncClient(timeout=60) as client:
                    _resp = await client.post(
                        _target_url,
                        json=_replay_payload,
                        headers={"x-wa-secret": secret} if secret else {},
                    )
                    _http_status = _resp.status_code
                    if _resp.status_code >= 400:
                        try:
                            _http_body = _resp.text[:300]
                        except Exception:
                            _http_body = "<unreadable response body>"
                        # Raise so the except below logs the 4xx/5xx
                        # as a failure (httpx by default doesn't raise
                        # on non-2xx; we want WAL to treat it as such).
                        raise RuntimeError(
                            f"HTTP {_resp.status_code} from {_target_url}: "
                            f"{_http_body[:200]}"
                        )
            except Exception as e:
                # Bump attempts so a permanently broken message isn't
                # retried forever. mark_error leaves processed_at NULL
                # so the next sweep can still try.
                _wdb.wal_mark_error(wid, f"replay http failed: {e}"[:500])
                _status_str = (
                    f" status={_http_status}"
                    if _http_status is not None else " status=?"
                )
                _body_str = (
                    f" body={_http_body[:200]!r}"
                    if _http_body else ""
                )
                print(
                    f"[wal] replay #{wid} http failed: "
                    f"{type(e).__name__}: {e} "
                    f"target={_target_url}{_status_str}{_body_str}",
                    flush=True,
                )
    except Exception as e:
        print(f"[wal] replay error (non-fatal): {e}", flush=True)


async def _notify_interrupted_tasks():
    """Searches for tasks that were running during crash and notifies their owners."""
    await asyncio.sleep(3)  # Wait for WhatsApp to connect
    try:
        interrupted = get_interrupted()
        for task in interrupted:
            phone   = task["phone"]
            proj    = task.get("project_name") or task.get("project_id", "")
            text    = task.get("task_text", "")[:100]
            channel = task.get("channel", "web")
            chat_id = task.get("chat_id", phone)
            lang    = task.get("lang", "en")

            msg = (
                f"*Task interrupted due to server restart*\n\n"
                f"Project: {proj}\n"
                f"Request: _{text}..._\n\n"
                f"Resend the request and I'll start from the beginning"
            )
            await wa_send(phone, msg, channel=channel, chat_id=chat_id)
            mark_interrupted(task["id"])
            print(f"[task_queue] notified {phone} about interrupted task {task['id']}")
    except Exception as e:
        print(f"[task_queue] startup notify error: {e}")

# ── Static files ──────────────────────────────────────────────────────
app.mount("/static", StaticFiles(directory="admin/static"), name="static")

# ── Public Pages ─────────────────────────────────────────────────────
@app.get("/health", include_in_schema=False)
def health():
    """Liveness probe — returns 200 if the process is running.

    2026-05-16: changed from `async def` to `def`. FastAPI runs sync
    routes in a worker thread; that decouples the healthcheck from
    the main asyncio loop. A blocked loop (LLM sync call mid-flight)
    no longer makes /health time out, so the ALB stops false-positive
    rotating the instance every 1-3 minutes mid-customer-task.
    Body must stay cheap — NO DB, no async I/O, no circuit_status
    (which crosses processes). `/ready` keeps the DB probe.
    """
    import time
    return {
        "status": "ok",
        "ts": int(time.time()),
        "in_flight": _in_flight_tasks,
    }


@app.get("/health/live-specs", include_in_schema=False)
def health_live_specs():
    """Live-spec probe — returns the COUNT of customer specs that are
    actively running (non-terminal state). Used by the pre-push git
    hook to refuse a deploy that would kill in-flight work.

    No auth: returns just a count + sample state breakdown, no PII,
    no spec ids, no customer data. Cheap (one COUNT query).

    2026-06-07: shipped after the second deploy-during-live-spec
    incident in 24h. The first ate Acme's Magic Block spec
    (mid-spec_gen); the second killed the same tenant's executor
    mid-flight (recovered via heal an hour later). Both violated
    the founder rule [[feedback_no_deploy_during_live_spec]] —
    automating the guard so the rule is enforced, not aspirational.
    """
    import time
    try:
        import db as _db
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT state, COUNT(*) AS n
                FROM specs
                WHERE state NOT IN (
                    'completed', 'failed', 'partial_success',
                    'cancelled', 'rejected', 'expired'
                )
                GROUP BY state
                """
            )
            by_state = {r["state"]: int(r["n"]) for r in cur.fetchall()}
        total = sum(by_state.values())
        # In-flight session counter (anything past intake, not parked).
        # Mirrors the recovery agent's "active" view.
        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS n FROM v2_sessions
                WHERE state IN (
                    'spec_generating', 'spec_executing_parallel',
                    'spec_analyzing_todos', 'spec_planning_milestones',
                    'analyzing', 'planning', 'executing',
                    'discovery_in_flight'
                )
                """
            )
            active_sessions = int(cur.fetchone()["n"] or 0)
    except Exception as e:  # noqa: BLE001
        return {
            "ok": False,
            "ts": int(time.time()),
            "error": f"{type(e).__name__}: {str(e)[:200]}",
        }
    return {
        "ok": True,
        "ts": int(time.time()),
        "live_specs": total,
        "active_sessions": active_sessions,
        "by_state": by_state,
    }


@app.get("/ready", include_in_schema=False)
async def ready():
    """Readiness probe — returns 200 only if the DB is reachable."""
    import time
    try:
        import db as _db
        with _db.get_cursor() as cur:
            cur.execute("SELECT 1")
        return {"status": "ready", "db": "ok", "ts": int(time.time())}
    except Exception as e:
        from fastapi.responses import JSONResponse
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "db": "error", "detail": str(e)[:100]},
        )


# PORTAL_URL — when set, the agent stops serving the legacy FastAPI HTML
# dashboard and bounces customer-facing routes to the Next.js portal
# (apps/customer). Decoupled from APP_URL because in environments where the
# agent and the portal share a host (or where APP_URL is the agent itself,
# e.g. behind ngrok), conflating them traps users on the dead FastAPI UI.
_PORTAL_URL = (os.getenv("PORTAL_URL", "") or "").rstrip("/")


def _portal_redirect(path: str, request: Request) -> RedirectResponse:
    qs = request.url.query
    target = f"{_PORTAL_URL}{path}"
    if qs:
        target = f"{target}?{qs}"
    return RedirectResponse(url=target, status_code=302)


@app.get("/")
async def root(request: Request):
    if _PORTAL_URL:
        return _portal_redirect("/", request)
    return RedirectResponse(url="/app")

@app.get("/login")
async def login_page(request: Request):
    if _PORTAL_URL:
        return _portal_redirect("/login", request)
    return FileResponse("admin/static/login.html")

@app.get("/onboarding")
async def onboarding_page(request: Request):
    if _PORTAL_URL:
        return _portal_redirect("/onboarding", request)
    return FileResponse("admin/static/onboarding.html")

@app.get("/app")
@app.get("/app/{rest:path}")
async def app_main(request: Request, rest: str = ""):
    """Modern React dashboard — requires auth"""
    if _PORTAL_URL:
        suffix = f"/{rest}" if rest else "/"
        return _portal_redirect(suffix, request)

    # Check session cookie
    session_token = request.cookies.get("session")
    if session_token:
        try:
            from api.auth import get_session
            session = get_session(session_token)
            if session:
                return FileResponse("admin/static/dashboard/index.html")
        except Exception:
            pass

    # W1 security (2026-10-20): the ?token=<ADMIN_WEB_TOKEN> direct-link login
    # was removed — a raw god token in a URL leaks into nginx/ALB logs, browser
    # history and Referer headers. Sign in via POST /auth/admin-login, which
    # sets an HttpOnly admin_token cookie (short-lived JWT).

    # Check admin_token cookie (set by POST /auth/admin-login)
    _admin_cookie = request.cookies.get("admin_token", "")
    if _admin_cookie:
        try:
            from security.admin_jwt import verify_admin_jwt
            _payload = verify_admin_jwt(_admin_cookie)
            if _payload and _payload.get("role") == "admin":
                return FileResponse("admin/static/dashboard/index.html")
        except Exception:
            pass
        from security.admin_credentials import static_token_ok
        if static_token_ok(_admin_cookie, request, where="dashboard_cookie"):
            return FileResponse("admin/static/dashboard/index.html")

    # No auth — redirect to login
    return RedirectResponse(url="/login")

# ── Deprecated agent-served admin UI REMOVED (2026-07-01, separation step 1b) ──
# The old admin panel (/admin, /admin/{rest} → admin/static/admin/index.html)
# and the old DB console (/admin/db, /db-console → db.html) are superseded by
# the standalone ops app (squad.example.com/ops); its DB console is now a native
# ops page (apps/admin /ops/db → /api/admin/db/*), so nothing loads these routes
# anymore. The agent no longer serves ANY admin UI. Auth API (/auth/*,
# /api/auth/admin-login) and data APIs (/api/admin/*, now super-admin gated) stay.

# ── Auth API Router ──────────────────────────────────────────────────
# ── HTTP routers: core list + plugins (router_registry.py) ─────────────────
from api.admin import verify_admin_token, verify_workspace_token  # noqa: E402,F401
from api.ops import install_log_capture  # noqa: E402
from router_registry import load_routers  # noqa: E402
from routers.auth import _require_admin, verify_admin_token, verify_workspace_token  # noqa: E402,F401,F811

install_log_capture()
ROUTER_REPORT = load_routers(app)

from api.versioning import mount_versioned_api

mount_versioned_api(app)

# ── v2 Message Handler ────────────────────────────────────────────────
# P0.3 (2026-07-03): the V1/V2 session orchestrators were deleted — the
# dispatch below had ZERO call sites and the modules were frozen since
# 2026-04-28. Only the spec-first orchestrator remains.
_spec_orchestrator = None

# Bug #51 + #59: per-phone caches now bounded with TTL via cachetools.
# Pre-fix: dict[str,str] grew forever; multi-worker drift on lang cache
# caused user lang to flip between Arabic and English depending on which
# worker handled the message. We can't fully fix the multi-worker drift
# without a shared store; the source-of-truth for lang is users.lang in
# the DB, used by get_user_lang(). The caches here are best-effort hints
# only — bounded so they don't leak.
try:
    from cachetools import TTLCache as _TTLCache  # type: ignore
    _PHONE_CACHE_MAX = int(os.getenv("PHONE_CACHE_MAX", "10000"))
    _PHONE_CACHE_TTL_S = int(os.getenv("PHONE_CACHE_TTL_S", "3600"))
    _phone_lang_cache: dict[str, str] = _TTLCache(maxsize=_PHONE_CACHE_MAX, ttl=_PHONE_CACHE_TTL_S)
except Exception:
    # cachetools missing in some envs — fall back to plain dict (the
    # original behavior). Memory is not actually unbounded in the wild
    # because phone counts plateau quickly; the TTLCache is belt+braces.
    _phone_lang_cache = {}


def _get_spec_orchestrator():
    """Lazy-init the spec-first orchestrator. Returns None if the
    module fails to import (the caller then falls through to legacy)
    — keeps a bad deploy from taking the whole /message endpoint down.
    """
    global _spec_orchestrator
    if _spec_orchestrator is not None:
        return _spec_orchestrator
    try:
        from v2.orchestration.spec_orchestrator import SpecOrchestrator
        _spec_orchestrator = SpecOrchestrator(wa_send_func=wa_send)
    except Exception as _err:
        print(f"[spec] orchestrator init failed: {_err}", flush=True)
        _spec_orchestrator = None
    return _spec_orchestrator


from contracts.webhook_contract import v2_result_to_reply as _v2_result_to_reply

# Bug #125: hoist action_dispatch import out of the per-message hot path.
# Keep a fallback so a failed import doesn't take ingress down — but the
# common case is import-once.
try:
    from v2.orchestration.action_dispatch import (
        bind_click_context as _bind_click_context,
    )
    _ACTION_DISPATCH_OK = True
except Exception as _ad_imp_err:
    print(f"[main] action_dispatch import failed at startup: {_ad_imp_err}", flush=True)
    _ACTION_DISPATCH_OK = False
    def _bind_click_context(_a, _s, _t=None):
        return ""


async def _handle_v2_message(phone: str, text: str, channel: str, chat_id: str,
                              explicit_tenant_id: str | None = None) -> str | None:
    """
    Handle message via v2 session-first architecture.
    Returns response text, or None to fall through to legacy.

    Three-way contract (see also `_v2_result_to_reply`):
        None  → v2 didn't claim this message, fall through to V1
        ""    → v2 handled it silently, don't reply and don't fall through
        str   → reply text to send

    `explicit_tenant_id`: when the caller (eg the Slack handler) already
    knows which tenant to use (looked up from the channel's team_id),
    pass it here. Avoids get_user_tenant_id(phone) returning the user's
    PRIMARY (WhatsApp) tenant for a message that's actually for a
    different Slack workspace.
    """
    # Resolve tenant (explicit channel tenant → user record → user's projects).
    # W1/S3: no tenant → fail closed: no v2 session is looked up or created.
    from security.v2_tenant_scope import resolve_inbound_tenant
    tenant_id = resolve_inbound_tenant(phone, explicit_tenant_id, where="main._handle_v2_message")
    if not tenant_id:
        return "Your account isn't linked to a workspace yet. Please ask your workspace admin to add you."

    workspace_id = ""
    all_proj = load_json("projects")
    user_pids = list(get_user_projects(phone).keys())
    for pid in user_pids:
        ws = all_proj.get(pid, {}).get("workspace_id", "")
        if ws:
            workspace_id = ws
            break

    # ── CHAT-UX P1: pending "✏️ Change" text + last-used channel ──
    # A Change / Answer / Add-a-note click on a decision card makes the
    # user's NEXT plain message (any channel) the text; 'cancel' or any
    # /command clears it. Tenants without cards (chat.cards.cards_enabled)
    # skip this entirely — no query, no write. Never raises.
    try:
        from chat.pending import maybe_consume as _chat_pending
        _pend_reply = await _chat_pending(phone=phone, text=text, channel=channel,
                                          chat_id=chat_id, tenant_id=tenant_id)
        if _pend_reply is not None:
            return _pend_reply
    except Exception as _pend_err:
        _log.warning("chat.pending_hook_failed", error=str(_pend_err)[:200])

    # ── /command pre-check (control-plane Slice 4) ──
    # If the user typed a registered slash command, route it through
    # the commands subsystem and return its reply directly. We do this
    # BEFORE language detection / orchestrator routing because:
    #   * commands like /status are read-only, deterministic, and
    #     cheap — they shouldn't burn LLM tokens for intent classification
    #   * the customer expects an immediate response, not a 30s pipeline
    #   * commands work in any language (the args ARE the meaning)
    # If maybe_handle_command returns None, the message wasn't a slash
    # command (or wasn't registered), and we fall through to the
    # existing flow.
    try:
        from commands.adapters.message import maybe_handle_command
        _cmd_reply = await maybe_handle_command(
            text=text, phone=phone, tenant_id=tenant_id,
            chat_id=chat_id, channel=channel, route_plain=True,  # CHAT-UX P3: + intent router
        )
        if _cmd_reply is not None:
            return _cmd_reply
    except Exception as _cmd_err:
        # Adapter swallows its own errors — anything reaching here is a
        # truly unexpected failure (import error etc). Don't break the
        # existing flow; just log and continue.
        print(f"[commands] adapter raised unexpectedly: {_cmd_err}", flush=True)

    # ── Language layer: DETECT only — no inbound translation. ──
    # Removed 2026-04-22 per user directive: Sonnet 4.5 (and Kimi K2)
    # handle Arabic/Turkish/etc. natively. Translating to English on
    # ingress added ~15-20s of latency per message, leaked
    # `__PROTECTED_N__` placeholders through URL protection bugs,
    # and destroyed nuance that multilingual models can reason
    # about directly. We still detect the language so downstream
    # (spec_generator, approval UI) can respond in the user's
    # language. The outbound translation for English UI wrapper
    # strings ("Acceptance criteria:", "Confidence:", etc.) stays
    # until those strings get internationalized properly.
    from v2.language_layer import detect_language, translate_from_english

    _detected_lang = detect_language(text)
    _original_text = text

    # ── 2026-05-16 language-cache stickiness fix ────────────────────
    # Pre-fix: the cache update + session.context_summary update were
    # GATED on `_detected_lang != "en"`. So once a phone sent any
    # Arabic/Turkish/etc message, the cache pinned to that language
    # FOREVER — sending an English message later kept reading "ar"
    # from the cache, and replies came back translated to Arabic.
    # Customer-visible report: "I sent a task fully in English, why
    # is the agent replying with Arabic translations? who hardcoded
    # the language?"
    # Fix: always write the detected language (including "en") so the
    # cache reflects the CURRENT message, not a stale prior message.
    # The session.context_summary `[lang:xx]` prefix is also updated
    # in both directions — when the user switches BACK to English we
    # strip any prior `[lang:ar]` (etc) tag so background tasks
    # localize replies to the current language.
    from v2.customer_outbound import bind_request as _co_bind
    from v2.customer_outbound import render_reply as _co_render
    from v2.customer_outbound import status_only as _co_status
    from v2.orchestration import session_manager
    _active_sess = session_manager.get_active_session(phone, tenant_id)
    if _active_sess:
        session_manager.update(_active_sess["id"], channel=channel, chat_id=chat_id)
        _ctx = _active_sess.get("context_summary") or ""
        import re as _re_lang

        # A neutral token ("✅"/"1"/👍 approval, no alphabetic word) carries no
        # language signal; keep the prior [lang:xx] so a mid-task reply doesn't
        # flip to English. See language_layer.resolve_message_lang.
        from v2.language_layer import resolve_message_lang as _resolve_lang
        _detected_lang = _co_bind(phone, tenant_id, _resolve_lang(text, _detected_lang, _ctx), _active_sess)
        # Strip any prior [lang:xx] prefix unconditionally so we don't
        # accumulate or carry stale tags forward.
        _ctx_clean = _re_lang.sub(r"^\[lang:[a-zA-Z-]+\]", "", _ctx)
        if _detected_lang != "en":
            _new_ctx = f"[lang:{_detected_lang}]{_ctx_clean}"
        else:
            # English: no prefix needed (downstream defaults to English).
            _new_ctx = _ctx_clean
        if _new_ctx != _ctx:
            session_manager.update(
                _active_sess["id"], context_summary=_new_ctx,
            )
    # Request language = the FIRST message's language once the request has
    # one (a later "ok go" must not flip it); binds audience + language.
    _detected_lang = _co_bind(phone, tenant_id, _detected_lang, _active_sess)
    # Per-phone cache ALWAYS reflects the current message's language.
    # Newly created sessions pick it up via `_phone_lang_cache.get(phone, "en")`.
    _phone_lang_cache[phone] = _detected_lang

    # ── Command parse — label only, no routing branch ──
    # /bug, /task, /user_story, /feature all enter the spec flow.
    # The command label is cached so spec_generator can use it as a
    # scope hint (e.g. /bug → minimal). NEVER drives table choice.
    from contracts.command_parser import parse_command
    _command, _task_text = parse_command(text)
    # NOTE: `/sq-epic` (and `/epic`) is a first-class registry command handled by
    # commands/handlers/epic.py via the WhatsApp+Slack command adapters (like
    # /sq-ask, /sq-feature) — NOT a bespoke branch here. Nothing to route for it.

    from v2.orchestration import session_manager as _sm_route
    _active = _sm_route.get_active_session(phone, tenant_id)

    # ── Spec-only routing (2026-04-28 mandate) ──
    # Only spec / todo / milestone are canonical. The legacy gate above
    # is hard-wired to False; every message routes through the spec
    # orchestrator regardless of which command (`!bug`, `!task`,
    # `!user_story`, `!feature`) the user typed. The spec generator
    # picks scope_hint (minimal/targeted/sprint) from the message
    # content — the command prefix is now metadata, not a router.
    _spec_orch = _get_spec_orchestrator()
    if _spec_orch is None:
        print("[main] spec orchestrator unavailable — service degraded", flush=True)
        return "Service temporarily unavailable. Please try again."

    _cmd_tag = f"!{_command}" if _command else "no-cmd"
    print(f"[spec] [{_cmd_tag}] handling: {text_tag(text)}", flush=True)
    _spec_text = text if _active else _task_text
    result = await _spec_orch.handle_message(
        phone, _spec_text, channel, chat_id,
        tenant_id, workspace_id,
    )
    if result is not None and _detected_lang != "en" and result and not _co_status(channel, result):
        result = await translate_from_english(result, _detected_lang)
    if result:  # plain-language pass for non-technical readers (WA/TG reply path)
        result = await _co_render(phone, tenant_id, channel, result, _detected_lang)
    return result


# ── Main message handler ──────────────────────────────────────────────
class IncomingMessage(BaseModel):
    phone:    str
    text:     str
    group_id: str | None = None   # WhatsApp group JID if group message
    channel:  str | None = None   # "whatsapp" | "telegram" | "slack"
    chat_id:  str | None = None   # Telegram chat_id or Slack channel_id
    image:    str | None = None   # base64 encoded image
    image_type: str | None = None # mime type e.g. image/jpeg
    # User-uploaded files (2026-10-29, v2/attachments.py): raw bytes from the
    # channel adapter — [{name, mime, size, data_b64}] or [{name, mime, size,
    # error}] when the adapter could not fetch it. Extracted / analysed /
    # saved AFTER the typed-text guards below, then appended to the request.
    files: list[dict] | None = None
    # ── Explicit tenant routing (Slack multi-workspace fix 2026-05-11) ─
    # The receive handler (eg slack_events.py) already resolved the
    # correct tenant from the channel's team_id; pass it through so
    # /message doesn't have to guess via get_user_tenant_id(phone),
    # which returns the user's PRIMARY (often WhatsApp) tenant — wrong
    # for users active on multiple Slack workspaces.
    tenant_id: str | None = None
    # ── Structured action event ────────────────────────────────────────
    # Populated by the Slack button dispatcher (and future WhatsApp
    # interactive-button dispatcher) to signal a button CLICK, not a
    # typed message. When set, handle_message dispatches the click
    # directly to the orchestrator's action handler and NEVER routes
    # through parse_approval's emoji-text inference. `text` may still
    # be supplied as a human-readable label for session audit but it
    # is not used for routing.
    #
    # Valid values (kept in sync with
    # v2/orchestration/action_dispatch.py::ACTION_IDS):
    #   approve_analysis | approve_plan
    #   revise_analysis  | revise_plan
    #   cancel_task
    #   sq_action       — generic button carrying its own payload
    action:   str | None = None
    # ── Structured session correlator ───────────────────────────────
    # When a button click is dispatched with session_id populated, the
    # orchestrator targets that specific session instead of looking up
    # "active session for this phone". Prevents user X's click on
    # user Y's task from approving X's own active task (2026-04-19
    # cross-session contamination bug). Only populated by interactive
    # dispatchers (Slack / WhatsApp buttons) — typed user messages
    # leave this None and fall back to phone-based lookup.
    session_id: str | None = None
    # Slack thread the user acted in: None unknown, "" top level, "<ts>".
    reply_thread_ts: str | None = None
    # ── Request anchor (2026-10-20) ─────────────────────────────────
    # Channel-native id of THIS customer message (Slack ts / WhatsApp
    # wamid / Telegram message_id) and, on Slack, its thread root. Every
    # bot reply about the request threads under the original message and
    # the status reaction lands on it (v2/request_anchor.py).
    message_id: str | None = None
    thread_ts:  str | None = None
    # Telegram: the message this one replies to (thread follow-up,
    # v2/thread_followup.py) — its id and (bot message) text.
    reply_to_message_id: str | None = None
    reply_to_text: str | None = None
    inbox_id: int | None = None     # durable inbox row (Slack) — done once the WAL row exists
    inbound_id: str | None = None   # sender's message id (whatsapp service): durable dedupe

import contextvars as _ctxv  # noqa: E402

_TRUSTED_INGRESS: _ctxv.ContextVar[bool] = _ctxv.ContextVar("sq_trusted_ingress", default=False)


class _InternalRequest:
    """What handle_message reads from a Request, for in-process ingress."""
    headers: dict = {}


async def _inbound_handler(*, sender: str, text: str, channel: str = "web", chat_id: str = "",
                           tenant_id: str = "", action: str = "", session_id: str = "", **_extra) -> dict:
    """channels.inbound.submit -> the same pipeline as POST /message, without the
    bridge secret (the caller already authenticated the sender)."""
    tok = _TRUSTED_INGRESS.set(True)
    try:
        msg = IncomingMessage(phone=sender, text=text, channel=channel, chat_id=chat_id or sender,
                              tenant_id=tenant_id or None, action=action or None, session_id=session_id or None)
        return await handle_message(msg, _InternalRequest())
    finally:
        _TRUSTED_INGRESS.reset(tok)


def _intake_infra_retry(exc: BaseException, phone: str, text: str, channel: str, chat_id: str,
                        tenant_id: "str | None", wal_id: object) -> bool:
    """The handler died on an INFRA error (DB restart, lost connection): tell the user once that the request is
    saved, retry it by itself with backoff, mark the WAL row processed when it went through. False = not an infra
    error (the old «something went wrong» path). Never raises."""
    try:
        from v2 import intake_recovery as _irec  # noqa: PLC0415
        if not _irec.is_infra_error(exc) or not _irec.retry_on():
            return False
        _irec.mark_failed(phone, text, f"{type(exc).__name__}: {exc}")
        _lang = _phone_lang_cache.get(phone, "en")
        asyncio.create_task(wa_send(phone, _irec.text_for(_irec.RETRYING_TEXT, _lang), channel, chat_id))

        async def _again() -> None:
            _irec.stamp_failed_sessions(phone, tenant_id or "")
            with _irec.live(phone, text):
                await _handle_v2_message(phone, text, channel, chat_id, explicit_tenant_id=tenant_id)

        def _ok() -> None:
            _irec.clear_failed(phone, text)
            import db as _wdb  # noqa: PLC0415
            _wdb.wal_mark_processed(wal_id)

        async def _give_up() -> None:
            await wa_send(phone, _irec.text_for(_irec.GAVE_UP_TEXT, _lang), channel, chat_id)

        _irec.schedule_retry(_irec.key_of(phone, text), _again, on_ok=_ok, on_give_up=_give_up)
        _log.warning("v2.intake_infra_retry_scheduled", phone=_hash6(phone), error=type(exc).__name__)
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("v2.intake_infra_retry_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return False


@app.post("/message")
@_inbox_track
async def handle_message(msg: IncomingMessage, request: Request):
    _log.info(
        "message.received",
        phone=_hash6(msg.phone or ""),
        **text_meta(msg.text or ""),
        channel=msg.channel or "web",
    )
    # ── Verify internal secret ──────────────────────────────
    # Only WhatsApp service knows this secret — prevents direct API calls.
    # squad-core: INTERNAL_WA_SECRET is optional (only channel-bridge plugins post
    # here). Unset = every call is refused (fail closed, never compare "" == "").
    expected_secret = os.getenv("INTERNAL_WA_SECRET", "")
    received_secret = request.headers.get("x-wa-secret", "")
    import hmac as _wa_hmac
    _trusted = _TRUSTED_INGRESS.get()   # channels.inbound.submit: an authenticated core channel
    if not _trusted and (not expected_secret or not _wa_hmac.compare_digest(received_secret, expected_secret)):
        _log.warning("message.rejected", reason="secret_mismatch", phone=_hash6(msg.phone or ""))
        return {"reply": None}  # silent — do not reveal reason

    phone   = msg.phone.strip()
    text    = msg.text.strip()
    channel = (msg.channel or "web").lower()
    chat_id = msg.chat_id or phone
    _bind_inbound_message(msg, channel, chat_id)  # request anchor (customer msg id)
    if msg.reply_to_message_id or msg.reply_to_text:  # Telegram reply → thread follow-up
        try:
            from v2.thread_followup import bind_reply_to as _bind_reply_to
            _bind_reply_to(msg.reply_to_message_id, msg.reply_to_text)
        except Exception as _rt_err:  # noqa: BLE001
            _log.debug("message.reply_to_bind_failed", error=str(_rt_err)[:120])

    # ── Button-click context for downstream approval handlers ─────────
    # When the Slack dispatcher (or any future interactive surface)
    # POSTs a structured `action` field, bind it on a contextvar so the
    # orchestrator's approval paths can skip parse_approval's emoji
    # heuristics and dispatch deterministically. ContextVars propagate
    # into asyncio.create_task spawns (the _safe_background analysis
    # paths) without threading it through every function signature.
    try:
        # Bug #125: was a lazy `from v2.orchestration.action_dispatch import`
        # inside this hot path, costing ~100µs per message. Hoisted to
        # module top-level above; we just use the cached references here.
        # 2026-10-20: sq_action buttons now carry their session too, and the
        # click's Slack thread is bound for the instant approve ack.
        _msg_session_id = (msg.session_id or "").strip()
        _bound = _bind_click_context(msg.action or "", _msg_session_id, msg.reply_thread_ts)
        if _bound:
            _log.info(
                "message.button_click",
                phone=_hash6(phone),
                action=_bound,
                session=_msg_session_id[:16] or "-",
            )
    except Exception as _act_err:
        _log.warning("message.action_dispatch_failed", error=str(_act_err))

    # ── Strip bot mention (@SquadCode) — Bug #32: require a word boundary
    # after the mention so `@squadcode-prod-eu.aws.com` URLs survive.
    import re as _mention_re
    text = _mention_re.sub(r'@[Ss]quad[Cc]ode\b\s*', '', text).strip()

    # ── Normalize Slack approval shortcodes to Unicode ─────────────────
    # Slack delivers ✅/❌ as `:white_check_mark:`/`:x:` in some channels,
    # which bypasses every `text.startswith("\u2705")` approval check and
    # gets mis-classified as a new task — closing the active session and
    # losing the user's saved analysis. Normalize at ingress so every
    # downstream handler sees the Unicode form it already compares to.
    try:
        from v2.emoji_normalize import normalize_approval_emojis
        text = normalize_approval_emojis(text)
    except Exception as _ne:
        # Non-critical — handlers see raw text; emoji parser still works.
        _log.debug("message.emoji_normalize_failed", error=str(_ne))

    # ── Attachments + images (v2/attachments.py, 2026-10-29): read AFTER the
    # typed-text guards below (glued in before them, every real document hit
    # "Message too long"). attachments off → the legacy single-image path.
    from v2 import attachments as _att_mod
    _att_on, text, _att_placeholder = _att_mod.pre_guard(msg.files, msg.image, text)
    if msg.image and not _att_on:
        text = await _att_mod.legacy_image(msg.image, msg.image_type, text, _hash6(phone))

    # ── Canonicalize phone — lid JIDs → base phone number ───────────
    # Ensures that 8392450031731 (@lid) and 905348707240 (phone) share the same session
    try:
        from identity.resolver import canonical_phone as _canon_phone
        _canon = _canon_phone(phone)
        if _canon != phone:
            _log.info("phone.canonicalized", from_=_hash6(phone), to=_hash6(_canon))
            phone = _canon
    except Exception as _ce:
        # Non-critical — phone is used as-is if resolver fails.
        _log.debug("phone.canonicalize_failed", error=str(_ce))

    if not text:
        return {"reply": None}

    # ── Operator velocity command (KILL <spec_id>) ────────────────────
    # The confirm half of the LLM-velocity monitor's alert + arm + kill.
    # Only acts on ops-phone; returns None for everyone else so normal
    # routing is untouched. Best-effort — never breaks message handling.
    try:
        from cost.velocity_wiring import handle_operator_command as _vel_cmd
        _vel_reply = _vel_cmd(phone, text)
        if _vel_reply is not None:
            return {"reply": _vel_reply}
    except Exception as _vc_err:
        _log.debug("velocity.operator_command_failed", error=str(_vc_err))

    # input length guard — reject oversized messages before any processing.
    # Tunable via MAX_MESSAGE_LENGTH (default 4000).
    _MSG_MAX = int(os.getenv("MAX_MESSAGE_LENGTH", "4000"))
    if len(text) > _MSG_MAX:
        lang = get_user_lang(phone) if is_known_user(phone) else "en"
        return {"reply": t("message_too_long", lang) if "message_too_long" in __import__("i18n.strings", fromlist=["STRINGS"]).STRINGS else
                f"Message too long (limit {_MSG_MAX} chars). Split it into smaller parts."}

    # ── Input sanitization ─────────────────────────────────────────────
    try:
        from security.sanitizer import sanitize_task_input
        text, _san_warnings = sanitize_task_input(text)
        if _san_warnings:
            _log.warning("security.sanitizer_warnings", phone=_hash6(phone), warnings=_san_warnings)
    except Exception as _se:
        # Sanitizer fail-open is intentional — bad rule shouldn't block ingress —
        # but it MUST be visible.
        _log.warning("security.sanitizer_failed", phone=_hash6(phone), error=str(_se))

    # rate limit — max RATE_LIMIT_PER_MIN msg/min per phone
    if _is_rate_limited(phone):
        _log.warning("message.rate_limited", phone=_hash6(phone))
        return {"reply": None}

    # dedup — same message within DEDUP_WINDOW_SECONDS = duplicate, ignore
    if _is_dup(phone, text, msg.tenant_id, (msg.channel or "web").lower(),
               extra=_att_mod.dedup_suffix(msg.files, msg.image, msg.message_id)):
        _log.info("message.deduplicated", phone=_hash6(phone), has_files=bool(msg.files or msg.image),
                  **text_meta(text))
        return {"reply": None}

    # Unknown user — try LID-to-phone matching before rejecting.
    # See _resolve_unknown_phone() for the resolution strategies.
    if not is_known_user(phone):
        _resolved = await _resolve_unknown_phone(phone)
        if not _resolved:
            _log.warning("message.rejected", reason="unknown_user", phone=_hash6(phone))
            return {"reply": None}
        phone = _resolved
    _log.info("message.user_verified", phone=_hash6(phone))

    _att_batch = None   # files: extract / vision / save + receipt, then appended
    if _att_on:
        async def _att_send(_t):
            async with asyncio.timeout(_ACK_SEND_TIMEOUT_S):
                await wa_send(phone, _t, channel, chat_id)
        text, _att_batch = await _att_mod.ingest(
            msg.files, msg.image, msg.image_type, text, _att_placeholder, send=_att_send,
            tenant_id=msg.tenant_id or _att_mod.tenant_of(phone), user_lang=get_user_lang(phone))
        if text is None:
            return {"reply": None}

    # ── Write-ahead log: persist BEFORE any processing ─────────────────
    # Closes the ingress black hole: if the handler crashes or the
    # container dies between here and "reply returned", the inbound row
    # stays with processed_at=NULL and the recovery sweep replays it.
    # Write failure is non-fatal — we still try to process the message
    # live; the tradeoff is that a subsequent crash can't be recovered.
    import db as _wal_db
    # Bug #6: persist action+session_id so replay can re-dispatch button
    # clicks deterministically instead of falling back to emoji parsing.
    _wal_id = _wal_db.wal_inbound(
        phone, text, channel, chat_id,
        action=(msg.action or "").strip() or None,
        session_id=(msg.session_id or "").strip() or None,
    )
    _inbox_wal_written(msg, _wal_id)  # the WAL owns the message from here (inbox/ingress.py)

    # Per-request model-plan canary was retired 2026-05-05 along with
    # MODEL_PLAN / SQ_MODEL_* / _MODEL_PLANS — every stage now resolves
    # through `stage_model_config` (see claude_runner._get_litellm_model
    # + migrations 030 / 037). Per-phone canaries are now configured in
    # the admin Models panel by adding a tenant-scoped row, not via a
    # contextvar at message entry.

    lang = get_user_lang(phone)

    # ── Language selection — must run BEFORE v2 routing ────────────────
    # Bare language codes ("en", "ar", "tr") are NOT task requests.
    _text_lower = text.strip().lower()
    if len(_text_lower) in (2, 3) and _text_lower in SUPPORTED_LANGS:
        set_user_lang(phone, _text_lower)
        return {"reply": t("lang_changed", _text_lower, lang_name=SUPPORTED_LANGS[_text_lower])}

    # ── v2 Architecture Handler ───────────────────────────────────────
    # v2 is DEFAULT — legacy only if SQUADCODE_LEGACY=1
    import sys
    print(f"[v2] check: _V2_AVAILABLE={_V2_AVAILABLE}, is_v2_enabled={is_v2_enabled(phone)}", flush=True)
    sys.stdout.flush()
    if _V2_AVAILABLE and is_v2_enabled(phone):
        # Let /mode and admin commands fall through to legacy
        if not text.lower().startswith("/mode") and not text.lower().startswith("/admin"):
            # ── Immediate acknowledgment ──
            # Fires BEFORE any LLM work so the user sees a response
            # within ~500ms instead of waiting 5-15s for language
            # detection + classifier + brain + session creation.
            # Slack has no typing indicator API (wa_typing is
            # WhatsApp-only) so this text ACK is the only option
            # for Slack UX. On WhatsApp it's redundant with the
            # typing indicator but still confirms receipt explicitly.
            #
            # Skipped for known-fast message shapes where the ACK
            # would arrive AFTER the real reply anyway:
            #   - Pure approval/rejection emojis (✅ ❌ 👍 👎)
            #   - Single-character or single-digit replies
            #   - System commands that return instantly
            #   - Short confirmation words
            # Decision logic + send live in _should_skip_ack and
            # _send_ack_async. The helper handles localization, an 8s
            # timeout, structured logging, and the ack_sent_total
            # counter for observability. Fire-and-forget so the real
            # processing doesn't wait on the ack HTTP roundtrip.
            if not (_att_batch is not None or _should_skip_ack(text) or _chat_pending.captures(phone, text, channel, msg.tenant_id)):
                # ── 2026-06-02 ──
                # When the customer re-sends while the session is
                # already busy (spec_generating / executing / etc),
                # suppress the plain 📥 ack. spec_orchestrator will
                # surface a SINGLE combined "still working — send ❌"
                # message gated by `_claim_busy_reply_slot`, or stay
                # silent if the window is still active. See helper
                # docstrings above.
                if not _is_session_busy(phone, msg.tenant_id):
                    _ack_lang = _phone_lang_cache.get(phone, "en")
                    asyncio.create_task(
                        _send_ack_async(phone, channel, chat_id, _ack_lang)
                    )
            try:
                _log.info("v2.routing", phone=_hash6(phone), **text_meta(text))
                # Dispatch deadline (R2): pre-2026-04-27 we capped this at
                # 50s and `asyncio.timeout` cancelled the orchestrator
                # coroutine on overrun, killing in-flight spec generation.
                # Founder rule (NO auto-kill): the dispatch handler must
                # NEVER cancel real work. We now run the orchestrator
                # without a timeout by default. The webhook may keep the
                # connection open longer, but the work is preserved. A
                # finite cap can be re-enabled by setting V2_DISPATCH_TIMEOUT
                # to a positive number (e.g. for testing); 0 / unset means
                # "no deadline".
                _dispatch_timeout = float(os.getenv("V2_DISPATCH_TIMEOUT", "0"))
                from v2 import intake_recovery as _irec  # pytest #14853 run 2: a dead intake is retried / restarted
                with _irec.live(phone, text):
                    if _dispatch_timeout > 0:
                        async with asyncio.timeout(_dispatch_timeout):
                            v2_result = await _handle_v2_message(phone, text, channel, chat_id,
                                                                  explicit_tenant_id=(msg.tenant_id or None))
                    else:
                        v2_result = await _handle_v2_message(phone, text, channel, chat_id,
                                                              explicit_tenant_id=(msg.tenant_id or None))
                _log.info(
                    "v2.handler_returned",
                    phone=_hash6(phone),
                    reply_len=len(str(v2_result)) if v2_result else 0,
                )
                # M3: three-way contract encoded in _v2_result_to_reply.
                # Do NOT collapse "" to None here — that would re-trigger
                # legacy V1 on every already-handled / stale-drop path.
                _v2_reply = _v2_result_to_reply(v2_result)
                if _v2_reply is not None:
                    _wal_db.wal_mark_processed(_wal_id)
                    return _v2_reply
                _log.info("v2.fallthrough_to_legacy", phone=_hash6(phone))
            except (asyncio.TimeoutError, TimeoutError) as _to:
                # Dispatch took too long — orchestrator is still running in
                # background (it owns its own state via DB + recovery sweep).
                # Tell the user explicitly so they're not left in the dark
                # then return clean null so the bridge doesn't show a 5xx.
                _log.warning(
                    "v2.dispatch_timeout",
                    phone=_hash6(phone),
                    wal_id=str(_wal_id) if _wal_id else "",
                    timeout=_dispatch_timeout,
                )
                try:
                    _to_lang = _phone_lang_cache.get(phone, "en")
                    from i18n.strings import STRINGS as _STRINGS
                    _to_msg = (_STRINGS.get("error_spec_timeout", {}) or {}).get(
                        _to_lang,
                        "⏱️ This is taking longer than usual. Still trying — "
                        "if no result in a minute, please send a shorter version.",
                    )
                    asyncio.create_task(wa_send(phone, _to_msg, channel, chat_id))
                except Exception as _to_send:
                    _log.warning("v2.dispatch_timeout_notify_failed", error=str(_to_send))
                _wal_db.wal_mark_processed(_wal_id)  # bridge already got OK
                return {"reply": None}
            except Exception as _v2_exc:
                import traceback
                _log.error("v2.error", error=str(_v2_exc), phone=_hash6(phone), trace=traceback.format_exc()[:1500])
                if _intake_infra_retry(_v2_exc, phone, text, channel, chat_id, msg.tenant_id or None, _wal_id):
                    return {"reply": None}   # saved + retried by itself with backoff (v2/intake_recovery.py)
                # Tell the user something went wrong, in their language.
                try:
                    _err_lang = _phone_lang_cache.get(phone, "en")
                    from i18n.strings import STRINGS as _STRINGS
                    _err_msg = (_STRINGS.get("error_spec_failed", {}) or {}).get(
                        _err_lang,
                        "⚠️ Something went wrong. Please try again.",
                    )
                    asyncio.create_task(wa_send(phone, _err_msg, channel, chat_id))
                except Exception as _err_send:
                    _log.warning("v2.error_notify_failed", error=str(_err_send))
                _wal_db.wal_mark_error(_wal_id, f"v2: {_v2_exc}")
                # Fall through to legacy on error

    # ── Global commands (no workspace needed) ────────────────────────
    if text.lower().startswith("/mode"):
        from settings.user_settings import get_mode, set_mode
        parts = text.strip().split()
        if len(parts) == 1:
            cur = get_mode(phone)
            return {"reply": (
                f"*Current mode:* `{cur}`\n\n"
                f"* `/mode autopilot` - Agent does everything and creates PR automatically\n"
                f"* `/mode collaborate` - Interact with agent step by step"
            )}
        mode = parts[1].lower()
        if set_mode(phone, mode):
            emoji = "🚀" if mode == "autopilot" else "🤝"
            desc  = ("Agent works automatically and creates PR - final confirmation only"
                     if mode == "autopilot" else
                     "Follow with agent step by step - analyze -> execute -> PR")
            return {"reply": f"{emoji} *Switched to `{mode}`*\n_{desc}_"}
        return {"reply": "Available modes: `autopilot` or `collaborate`"}

    # ── Pre-flight confirmation response ─────────────────────────────
    history   = sess.get_history(phone)   # needed early for preflight ✅ handler
    _pfid     = sess.get_meta(phone, "preflight_id")
    _pf_text  = sess.get_meta(phone, "preflight_text")
    _pf_proj  = sess.get_meta(phone, "preflight_project")

    # ── AWAITING_APPROVAL handler ──────────────────────────────────────
    _wf_approval = sess.get_meta(phone, "pending_wf_approval")
    if _wf_approval:
        _wfa_task_id  = _wf_approval.get("task_id", "")
        _wfa_risk     = _wf_approval.get("risk", "high")
        _wfa_badge    = _wf_approval.get("badge", "🔴 HIGH")
        _wfa_type     = _wf_approval.get("task_type", "")
        _wfa_proj     = _wf_approval.get("project_name", _wf_approval.get("project_id", ""))
        _wfa_summary  = _wf_approval.get("summary", "")   # human-readable 1-line summary
        _wfa_ctx      = _wf_approval.get("context", "")   # "single" or "cp"
        _wfa_cp_data  = _wf_approval.get("cp_data")       # pending_cp_execute snapshot

        if text.strip().startswith("✅"):
            sess.set_meta(phone, "pending_wf_approval", None)
            _wfa_machine = get_machine(phone)
            _wfa_machine.advance(_wfa_task_id, State.EXECUTION, reason="Approved by user")
            await wa_send(phone, t("executing_changes", get_user_lang(phone)), channel=channel, chat_id=chat_id or phone)
            # Notify original reporter if approval came from admin
            _wfa_reporter = _wf_approval.get("reporter_phone")
            if _wfa_reporter and _wfa_reporter != phone:
                await wa_send(_wfa_reporter,
                    t("executing_changes", get_user_lang(_wfa_reporter)),
                    channel=channel, chat_id=_wfa_reporter)
            # Route after approval based on context
            if _wfa_cp_data:
                # Cross-project → restore cp_execute and fall through
                sess.set_meta(phone, "pending_cp_execute", _wfa_cp_data)
                text = "✅"
            elif _wfa_ctx == "collab_execute":
                # Collaborate mode → collab_stage already "awaiting_execute", re-inject ✅
                # wf_needs_approval is already False, so next ✅ goes straight to execution
                text = "✅"
                # Fall through to collab_stage handler below
            elif _wfa_ctx == "single":
                # Single autopilot → restore preflight and fall through
                _pfid    = sess.get_meta(phone, "preflight_id")
                _pf_text = sess.get_meta(phone, "preflight_text")
                # Fall through naturally below
        elif text.strip().startswith("❌"):
            sess.set_meta(phone, "pending_wf_approval", None)
            _wfa_machine = get_machine(phone)
            _wfa_machine.advance(_wfa_task_id, State.BLOCKED,
                                 reason="Rejected by user",
                                 artifacts={"block_reason": "user_rejected"})
            # Notify reporter if rejection came from admin
            _wfa_reporter_rej = _wf_approval.get("reporter_phone")
            if _wfa_reporter_rej and _wfa_reporter_rej != phone:
                await wa_send(_wfa_reporter_rej,
                    f"Your request `{_wfa_task_id}` was rejected by admin.",
                    channel=channel, chat_id=_wfa_reporter_rej)
            return {"reply": "Request rejected and logged."}
        else:
            # Non-approval message while waiting → treat as additional context
            # Store the comment in the task, then remind about pending approval
            _wfa_machine2 = get_machine(phone)
            _wfa_task2    = _wfa_machine2.get_task(_wfa_task_id) if _wfa_task_id else None
            if _wfa_task2:
                # Append comment to task context/notes
                _existing_notes = (_wfa_task2.get("data") or {}).get("approver_notes", [])
                if isinstance(_existing_notes, list):
                    # Bug #37: utcnow() is naive + deprecated; use aware UTC.
                    from datetime import datetime as _dt_now
                    from datetime import timezone as _tz_now
                    _existing_notes.append({"ts": _dt_now.now(_tz_now.utc).isoformat(), "note": text})
                else:
                    _existing_notes = [{"note": text}]
                _wfa_machine2.patch(_wfa_task_id, {"approver_notes": _existing_notes})
                _wfa_proj_line = f"\n📁 {_wfa_proj}" if _wfa_proj else ""
                _wfa_sum_line  = f"\n📋 {_wfa_summary}" if _wfa_summary else ""
                return {"reply": (
                    f"Note added to request `{_wfa_task_id}`.\n\n"
                    f"Still awaiting your approval:\n"
                    f"{_wfa_badge}{_wfa_proj_line}{_wfa_sum_line}\n\n"
                    f"Y to approve | N to reject"
                )}
            else:
                return {"reply": (
                    f"Pending request awaiting your approval:\n\n"
                    f"{_wfa_badge}\n\n"
                    f"Y to approve | N to reject"
                )}

    # ── Cross-project plan confirmation ────────────────────────────────
    # ── Cross-project EXECUTE confirmation (after analysis shown) ─────
    _cp_execute = sess.get_meta(phone, "pending_cp_execute")
    if _cp_execute:
        _cpe_items = _cp_execute.get("items", [])
        _cpe_task  = _cp_execute.get("task", "")
        import re as _re_cpe

        # ── Cancel all ────────────────────────────────────────────────
        if text.strip().startswith("❌"):
            sess.set_meta(phone, "pending_cp_execute", None)
            return {"reply": "OK, cancelled execution. Send the task again if needed."}

        # ── Per-project approve: ok1 / ok2 / ok3 ─────────────────────
        _ok_match = _re_cpe.match(r'^ok(\d+)$', text.strip(), _re_cpe.IGNORECASE)
        if _ok_match:
            # ── CRITICAL: Verify workflow state allows execution ──
            _wf_ok_id = sess.get_meta(phone, "wf_task_id")
            if _wf_ok_id:
                _wf_ok = get_machine(phone)
                _wf_ok_state = _wf_ok.current_state(_wf_ok_id)
                if _wf_ok_state != State.AWAITING_APPROVAL:
                    return {"reply": f"❌ Cannot execute. Current state: {_wf_ok_state.value}. Approval required first."}
            # ────────────────────────────────────────────────────────

            _ok_idx = int(_ok_match.group(1)) - 1
            if 0 <= _ok_idx < len(_cpe_items):
                _target_item = _cpe_items[_ok_idx]
                # Block execution if analysis failed/timed out
                if _target_item.get("blocked"):
                    return {"reply": "❌ This project's analysis failed or timed out. Cannot execute without proper analysis."}
                if _target_item.get("status") in ("done", "running"):
                    return {"reply": f"This project is already {'done' if _target_item.get('status')=='done' else 'in progress'}."}
                _target_item["approved"] = True
                _target_item["status"] = "approved"
                sess.set_meta(phone, "pending_cp_execute", _cp_execute)

                all_proj_data_ok = load_json("projects")
                _ok_pid   = _target_item.get("project_id", "")
                _ok_pdata = all_proj_data_ok.get(_ok_pid, {})
                _ok_pname = _ok_pdata.get("name", _ok_pid)
                _ok_task  = _target_item.get("analysis", _target_item.get("description", _cpe_task))

                await wa_send(phone, t("executing_project", get_user_lang(phone), project=_ok_pname), channel=channel, chat_id=chat_id or phone)

                async def _exec_approved_item(_item=_target_item, _pid=_ok_pid, _pdata=_ok_pdata,
                                              _pname=_ok_pname, _itask=_ok_task):
                    import datetime as _dt3
                    from datetime import timezone as _tz3

                    from agent.collaborate import EXECUTE_SYSTEM_PROMPT
                    from agent.core import build_agent as _ba2
                    from agent.core import run_agent as _ra2
                    from agent.retry_policy import RetryPolicy as _RetryPolicy2
                    from agent.tools.github import get_gh as _get_gh2
                    _ts3 = _dt3.datetime.now(_tz3.utc).strftime("%Y%m%d-%H%M%S")  # bug #37
                    _branch3 = __import__("branding").branch(f"{_ts3}-cp{_item['id']}")
                    _combined3 = (
                        f"{EXECUTE_SYSTEM_PROMPT.replace('BRANCH_NAME', _branch3)}\n\n"
                        f"=== Phase 1 Analysis ===\n{_itask}\n"
                        f"=== Original Request ===\n{_cpe_task}"
                    )
                    async def _do_exec3():
                        _ao3, _tools3, _ = _ba2(project_id=_pid, project=_pdata, system_prompt_override=_combined3, no_pr=True)
                        await _ra2(_ao3, [], f"Execute fix on branch {_branch3}: {_item.get('description', _cpe_task)}",
                                   tools=_tools3, system_prompt=_combined3, recursion_limit=80)
                        _gh3 = _get_gh2()
                        for _, _full_repo3 in _pdata.get("repos", {}).items():
                            try:
                                _repo3 = _gh3.get_repo(_full_repo3)
                                _repo3.get_branch(_branch3)
                                _pr3 = _repo3.create_pull(
                                    title=f"fix: {_item.get('description', _cpe_task)[:72]}",
                                    body=f"## Cross-project fix\n\n**Task:** {_cpe_task[:200]}\n\n**Analysis:**\n{_itask[:500]}\n\nFixed by Squad 🤖",
                                    head=_branch3, base=_repo3.default_branch,
                                )
                                _item["pr_url"] = _pr3.html_url
                                break
                            except Exception as _pre3:
                                print(f"[cp_exec] PR error {_full_repo3}: {_pre3}")
                    try:
                        await _RetryPolicy2.run(_do_exec3, max_attempts=3, label=f"cp_exec_{_item['id']}")
                        _item["status"] = "done"
                        _pr_url3 = _item.get("pr_url", "")
                        await wa_send(phone,
                            f"✅ *{_pname}* — Done!\n" + (f"🔗 {_pr_url3}" if _pr_url3 else ""),
                            channel=channel, chat_id=chat_id or phone)
                    except Exception as _e3:
                        _item["status"] = "failed"
                        await wa_send(phone, f"❌ *{_pname}* — Execution failed: {str(_e3)[:80]}", channel=channel, chat_id=chat_id or phone)
                    # Check if all projects are done
                    _still_pending = [i for i in _cpe_items if i.get("status") not in ("done", "failed", "skipped")]
                    if not _still_pending:
                        sess.set_meta(phone, "pending_cp_execute", None)
                        from agent.cross_project import format_summary_msg as _fsm3
                        await wa_send(phone, _fsm3(_cpe_items, _cpe_task), channel=channel, chat_id=chat_id or phone)

                # Bug #57: pre-fix this used bare create_task and swallowed
                # any exception (e.g. GH auth fail). Now we wrap so any
                # error reaches the user via wa_send and the task is held
                # in _bg_tasks so it's not GC-collected.
                async def _exec_approved_with_notify():
                    try:
                        await _exec_approved_item()
                    except Exception as _ee:
                        try:
                            await wa_send(
                                phone,
                                f"❌ Execution error: {type(_ee).__name__}: {str(_ee)[:200]}",
                                channel=channel, chat_id=chat_id or phone,
                            )
                        except Exception:
                            pass
                        _log.error("exec.approved_item_failed", error=str(_ee))
                _t_exec = asyncio.create_task(_exec_approved_with_notify())
                _bg_tasks.add(_t_exec)
                _t_exec.add_done_callback(_bg_tasks.discard)
                # Show remaining pending projects
                _pending_items = [i for i in _cpe_items if i.get("status") not in ("done", "running", "approved", "failed", "skipped")]
                if _pending_items:
                    _remaining_lines = []
                    for i, it in enumerate(_cpe_items):
                        st = it.get("status", "pending")
                        icon = "✅" if st == "done" else ("⚙️" if st in ("running","approved") else ("❌" if st == "failed" else "⏳"))
                        _remaining_lines.append(f"{icon} ok{i+1} — {load_json('projects').get(it.get('project_id',''),{}).get('name', it.get('project_id',''))}")
                    return {"reply": "Remaining:\n" + "\n".join(_remaining_lines) + "\n\nor X to cancel rest"}
                return {"reply": None}
            return {"reply": f"❌ Invalid number. ok1–ok{len(_cpe_items)}"}

        # ── Approve all: ✅ ───────────────────────────────────────────
        if text.strip() == "✅" or text.strip().startswith("✅"):
            # ── CRITICAL: Verify workflow state allows execution ──
            _wf3_id = sess.get_meta(phone, "wf_task_id")
            if _wf3_id:
                _wf3 = get_machine(phone)
                _wf3_state = _wf3.current_state(_wf3_id)
                if _wf3_state != State.AWAITING_APPROVAL:
                    return {"reply": f"❌ Cannot execute. Current state: {_wf3_state.value}. Approval required first."}
                _wf3.advance(_wf3_id, State.EXECUTION, reason="User approved all execution")
            # ────────────────────────────────────────────────────────
            sess.set_meta(phone, "pending_cp_execute", None)
            # ──────────────────────────────────────────────────────────
            await wa_typing(phone, typing=True, channel=channel)

            from agent.cross_project import format_summary_msg
            all_proj_data = load_json("projects")

            async def _do_cp_execute():
                from agent.retry_policy import RetryPolicy as _RetryPolicy

                async def _exec_one_item(item):
                    item["status"] = "running"
                    proj_id   = item.get("project_id", "")
                    proj_data = all_proj_data.get(proj_id, {})
                    proj_name = proj_data.get("name", proj_id)
                    item_task = item.get("analysis", item.get("description", ""))

                    import uuid as _uuid
                    task_id = str(_uuid.uuid4())[:8]
                    save_task(task_id, phone, proj_id, proj_name,
                              item_task, lang, channel, chat_id or phone)

                    await wa_send(phone,
                        t("executing_project", lang, project=proj_name),
                        channel=channel, chat_id=chat_id or phone)

                    async def _do_one_exec_item(_pid=proj_id, _pdata=proj_data, _itask=item_task,
                                               _item=item, _desc=item.get("description", _cpe_task)):
                        import datetime as _dt2
                        from datetime import timezone as _tz2

                        from agent.collaborate import EXECUTE_SYSTEM_PROMPT
                        from agent.core import build_agent, run_agent
                        from agent.tools.github import get_gh as _get_gh
                        _ts2 = _dt2.datetime.now(_tz2.utc).strftime("%Y%m%d-%H%M%S")  # bug #37
                        _branch = __import__("branding").branch(f"{_ts2}-cp{_item['id']}")
                        _combined = (
                            f"{EXECUTE_SYSTEM_PROMPT.replace('BRANCH_NAME', _branch)}\n\n"
                            f"=== Phase 1 Analysis ===\n{_itask}\n"
                            f"=== Original Request ===\n{_cpe_task}"
                        )
                        agent_obj, tools, _ = build_agent(
                            project_id=_pid, project=_pdata,
                            system_prompt_override=_combined,
                            no_pr=True,
                        )
                        await run_agent(
                            agent_obj, [],
                            f"Execute fix on branch {_branch}: {_desc}",
                            tools=tools, system_prompt=_combined,
                            recursion_limit=80,
                        )
                        pr_url = None
                        _gh2 = _get_gh()
                        for _alias2, _full_repo2 in _pdata.get("repos", {}).items():
                            try:
                                _repo2 = _gh2.get_repo(_full_repo2)
                                _repo2.get_branch(_branch)
                                _new_pr = _repo2.create_pull(
                                    title=f"fix: {_desc[:72]}",
                                    body=(
                                        f"## Cross-project fix\n\n"
                                        f"**Task:** {_cpe_task[:200]}\n\n"
                                        f"**Analysis:**\n{_itask[:500]}\n\n"
                                        f"Fixed by Squad 🤖"
                                    ),
                                    head=_branch,
                                    base=_repo2.default_branch,
                                )
                                pr_url = _new_pr.html_url
                                break
                            except Exception as _pre:
                                print(f"[cross_project] PR create error {_full_repo2}: {_pre}")
                        _item["status"] = "done"
                        if pr_url:
                            _item["pr_url"] = pr_url
                        print(f"[cross_project] item {item['id']} done pr={pr_url}")

                    try:
                        await _RetryPolicy.run(
                            _do_one_exec_item,
                            max_attempts=3,
                            label=f"cp_exec_item_{item['id']}",
                        )
                    except Exception as _e:
                        import traceback
                        _err_msg = str(_e)[:100] if str(_e) else "Unknown error"
                        print(f"[cross_project] exec item {item['id']} all retries FAILED: {_e}")
                        print(traceback.format_exc())
                        item["status"] = "failed"
                        item["error"] = _err_msg
                        await wa_send(phone,
                            f"❌ *{proj_name}* — Execution failed\n_{_err_msg}_",
                            channel=channel, chat_id=chat_id or phone)

                # ── Sequential execution with progress after each project ──────────
                for item in _cpe_items:
                    await _exec_one_item(item)

                await wa_send(phone,
                    format_summary_msg(_cpe_items, _cpe_task),
                    channel=channel, chat_id=chat_id or phone)
                # ── Workflow: execution → pr_prepared → closed ────────
                _wf4_id = sess.get_meta(phone, "wf_task_id")
                if _wf4_id:
                    _wf4 = get_machine(phone)
                    all_done = all(i.get("status") == "done" for i in _cpe_items)
                    _wf4.advance(_wf4_id, State.POST_VERIFICATION,
                                 reason="Execution complete, PRs created",
                                 artifacts={"all_done": all_done})
                    _wf4.advance(_wf4_id, State.PR_PREPARED, reason="PRs ready for review")
                    _wf4.advance(_wf4_id, State.FEEDBACK, reason="Awaiting user feedback")
                    sess.set_meta(phone, "wf_task_id", None)
                # ─────────────────────────────────────────────────────

            asyncio.create_task(_do_cp_execute())
            return {"reply": None}

        elif text.strip().startswith("❌"):
            sess.set_meta(phone, "pending_cp_execute", None)
            return {"reply": "OK, cancelled execution. Send the task again if needed."}

    _cp_plan = sess.get_meta(phone, "pending_cp_plan")
    if _cp_plan:
        _cp_items = _cp_plan.get("items", [])
        _cp_task  = _cp_plan.get("task", "")
        _cp_ws    = _cp_plan.get("workspace_name", "")

        if text.strip() == "✅" or text.strip().startswith("✅"):
            sess.set_meta(phone, "pending_cp_plan", None)
            sess.set_meta(phone, "pending_cp_execute", None)  # clear any stale execute state
            # ── Workflow: register task + move to evidence_collection ──
            _wf = get_machine(phone, wa_send=wa_send, channel=channel, chat_id=chat_id or phone)
            _wf_task = _wf.start(_cp_task, project_id=sess.get_meta(phone, "workspace_id") or "")
            _wf_task_id = _wf_task["task_id"]
            _wf.advance(_wf_task_id, State.EVIDENCE_COLLECTION, reason="Cross-project plan confirmed by user")
            sess.set_meta(phone, "wf_task_id", _wf_task_id)
            # ──────────────────────────────────────────────────────────
            await wa_typing(phone, typing=True, channel=channel)

            from agent.collaborate import build_analysis_prompt
            all_proj_data = load_json("projects")

            async def _run_cp_analysis():
                """Phase 1: Analyze each project one by one with progress updates and timeout."""
                nonlocal _cp_items  # bug #112: comment used to reference a stale line number — removed
                from agent.task_classifier import classify_task as _classify_task

                analyses = []

                for item in _cp_items:
                    proj_id   = item.get("project_id", "")
                    proj_data = all_proj_data.get(proj_id, {})
                    proj_name = proj_data.get("name", proj_id)
                    item_text = f"{_cp_task}\n\nFocus on: {item.get('description', '')}"
                    _task_profile = _classify_task(item_text)
                    _other_projs = [
                        _cp_items[i].get("project_id", "")
                        for i in range(len(_cp_items))
                        if _cp_items[i].get("project_id") != proj_id
                    ]

                    await wa_send(phone,
                        f"🔍 Analyzing *{proj_name}*...",
                        channel=channel, chat_id=chat_id or phone)
                    await wa_typing(phone, typing=True, channel=channel)

                    async def _do_one_analysis(_pid=proj_id, _pdata=proj_data, _pname=proj_name,
                                               _itxt=item_text, _tp=_task_profile, _op=_other_projs):
                        from agent.core import build_agent, load_project_context, run_agent

                        # ── Load pre-loaded CLAUDE.md context for this project ──
                        _tenant_id = _pdata.get("tenant_id")
                        _preloaded_context = load_project_context(_pid, _pdata.get("repos", {}), tenant_id=_tenant_id)
                        _context_block = ""
                        if _preloaded_context:
                            _context_block = f"\n\n## 📚 Project Context (from CLAUDE.md)\n{_preloaded_context}\n"
                            print(f"[cross_project] {_pname}: Injected {len(_preloaded_context)} chars of CLAUDE.md context")
                        else:
                            print(f"[cross_project] {_pname}: No CLAUDE.md context found")

                        _analysis_prompt = build_analysis_prompt(
                            _pdata.get("repos", {}), lang,
                            task=_itxt,
                            forbidden_assumptions=_tp.forbidden_assumptions,
                            tool_budget=_tp.tool_budget,
                        )
                        _cp_context = (
                            f"{_context_block}"
                            f"\n\n## ⚠️ CROSS-PROJECT ANALYSIS RULES"
                            f"\n\n1. You are ONLY responsible for '{_pname}'. Other projects ({', '.join(_op)}) are analyzed separately."
                            f"\n2. **If this task does NOT affect your repo → respond 'NO CHANGES NEEDED' and explain why.**"
                            f"\n3. DO NOT invent backend changes for frontend tasks (or vice versa)."
                            f"\n4. URL/routing changes are FRONTEND only unless the API contract changes."
                            f"\n5. Cosmetic URL changes (removing ?id= from browser URL) do NOT require backend changes."
                            f"\n6. The frontend can use ID internally while showing a clean URL to users."
                            f"\n\nAsk yourself: Does this task ACTUALLY require changes in MY repo, or is it handled elsewhere?"
                        )
                        # Use Gemini for cross-project analysis — avoids Claude TPM rate limits
                        agent_obj, tools, _ = build_agent(
                            project_id=_pid, project=_pdata,
                            system_prompt_override=_analysis_prompt + _cp_context,
                            readonly=True,
                            force_provider="google" if os.getenv("GOOGLE_API_KEY") else None,
                        )
                        return await run_agent(
                            agent_obj, [], _itxt,
                            tools=tools,
                            system_prompt=_analysis_prompt + _cp_context,
                            recursion_limit=_tp.recursion_limit,
                        )

                    # ── Self-Evolving Analysis with Auto-Retry ──────────────
                    async def _do_evolving_analysis(_pid=proj_id, _pdata=proj_data, _pname=proj_name,
                                                     _itxt=item_text, _tp=_task_profile, _op=_other_projs):
                        from agent.core import build_agent, load_project_context, run_agent
                        from agent.self_evolve import SelfEvolvingAgent

                        # ── Load pre-loaded CLAUDE.md context for this project ──
                        _tenant_id = _pdata.get("tenant_id")
                        _preloaded_context = load_project_context(_pid, _pdata.get("repos", {}), tenant_id=_tenant_id)
                        _context_block = ""
                        if _preloaded_context:
                            _context_block = f"\n\n## 📚 Project Context (from CLAUDE.md)\n{_preloaded_context}\n"
                            print(f"[cross_project] {_pname}: Injected {len(_preloaded_context)} chars of CLAUDE.md context (evolving)")
                        else:
                            print(f"[cross_project] {_pname}: No CLAUDE.md context found (evolving)")

                        _analysis_prompt = build_analysis_prompt(
                            _pdata.get("repos", {}), lang,
                            task=_itxt,
                            forbidden_assumptions=_tp.forbidden_assumptions,
                            tool_budget=_tp.tool_budget,
                        )
                        _cp_context = (
                            f"{_context_block}"
                            f"\n\n## ⚠️ CROSS-PROJECT ANALYSIS RULES"
                            f"\n\n1. You are ONLY responsible for '{_pname}'. Other projects ({', '.join(_op)}) are analyzed separately."
                            f"\n2. **If this task does NOT affect your repo → respond 'NO CHANGES NEEDED' and explain why.**"
                            f"\n3. DO NOT invent backend changes for frontend tasks (or vice versa)."
                            f"\n4. URL/routing changes are FRONTEND only unless the API contract changes."
                            f"\n5. Cosmetic URL changes (removing ?id= from browser URL) do NOT require backend changes."
                            f"\n6. The frontend can use ID internally while showing a clean URL to users."
                            f"\n\nAsk yourself: Does this task ACTUALLY require changes in MY repo, or is it handled elsewhere?"
                        )

                        agent_obj, tools, _ = build_agent(
                            project_id=_pid, project=_pdata,
                            system_prompt_override=_analysis_prompt + _cp_context,
                            readonly=True,
                            force_provider="google" if os.getenv("GOOGLE_API_KEY") else None,
                        )

                        async def _inner_run(task, project, prompt, **kw):
                            return await run_agent(
                                agent_obj, [], task,
                                tools=tools,
                                system_prompt=prompt,
                                recursion_limit=_tp.recursion_limit,
                            )

                        async def _notify(msg):
                            await wa_send(phone, f"[{_pname}] {msg}", channel=channel, chat_id=chat_id or phone)

                        evolving = SelfEvolvingAgent(_inner_run, _notify)
                        success, result, meta = await evolving.execute(
                            task=_itxt,
                            project=_pdata,
                            prompt=_analysis_prompt + _cp_context,
                        )

                        if meta.get("iterations", 1) > 1:
                            print(f"[cross_project] {_pname}: Self-evolution succeeded after {meta['iterations']} iterations")

                        return result
                    # ─────────────────────────────────────────────────────────

                    try:
                        # Bug #58: pre-fix used asyncio.wait_for(timeout=300)
                        # which violates the founder rule (no auto-kill of
                        # pipeline work). A legitimate 5-minute analysis on
                        # a slow Bedrock day got cancelled mid-run. Now we
                        # run unbounded; stall_guard upstream catches truly
                        # hung calls. The except asyncio.TimeoutError below
                        # remains as dead code for back-compat (harmless).
                        try:
                            _result = await _do_evolving_analysis()
                        except ImportError:
                            _result = await _do_one_analysis()
                        analysis_text = _result if isinstance(_result, str) else str(_result)

                        # Strip EVIDENCE_JSON from user-facing output
                        try:
                            from agent.evidence import strip_evidence_json
                            clean_analysis = strip_evidence_json(analysis_text)
                        except Exception:
                            clean_analysis = analysis_text

                        if not analysis_text or not analysis_text.strip():
                            item["analysis"] = ""
                            item["blocked"] = True
                            analyses.append(f"*[{proj_name}]*\n❌ Analysis returned empty — BLOCKED (will not execute)")
                        else:
                            item["analysis"] = analysis_text  # Keep raw for execution
                            analyses.append(f"*[{proj_name}]*\n{clean_analysis}")  # Show clean to user
                    except asyncio.TimeoutError:
                        print(f"[cross_project] analysis {proj_id} timed out after 300s")
                        item["analysis"] = ""
                        item["blocked"] = True
                        analyses.append(f"*[{proj_name}]*\n❌ Analysis timed out — BLOCKED (will not execute)")
                    except Exception as _e:
                        print(f"[cross_project] analysis item {item['id']} failed: {_e}")
                        item["analysis"] = ""
                        item["blocked"] = True
                        analyses.append(f"*[{proj_name}]*\n❌ Analysis failed: {_e} — BLOCKED (will not execute)")
                    await wa_typing(phone, typing=False, channel=channel)
                    # Space requests to avoid Anthropic TPM rate limits
                    if item != _cp_items[-1]:
                        await asyncio.sleep(15)

                # Check for blocked items (timeout/empty/failed)
                _blocked_items = [item for item in _cp_items if item.get("blocked")]
                _ready_items = [item for item in _cp_items if not item.get("blocked")]

                if len(_blocked_items) == len(_cp_items):
                    # ALL blocked -> don't show execute option, show retry
                    sess.set_meta(phone, "pending_cp_plan", {
                        "task": _cp_task,
                        "items": _cp_items,
                        "workspace_name": _cp_ws,
                    })
                    await wa_send(phone,
                        "❌ All analyses failed or timed out.\n\n"
                        "Send Y to retry or N to cancel.",
                        channel=channel, chat_id=chat_id or phone)
                    return

                # Filter out blocked items from execution
                if _blocked_items:
                    _blocked_names = ", ".join(item.get("project_name", item["project_id"]) for item in _blocked_items)
                    print(f"[cross_project] Blocked items (will not execute): {_blocked_names}")
                    # Only keep ready items for execution
                    _cp_items = _ready_items

                # Show combined analysis and wait for confirmation
                combined = "\n\n━━━━━━━━━━━━━━━\n\n".join(analyses)
                sess.set_meta(phone, "pending_cp_execute", {
                    "task": _cp_task,
                    "items": _cp_items,
                })

                # ── CROSS-PROJECT ALWAYS REQUIRES APPROVAL ──
                # This is non-negotiable - bypassing this is a critical failure
                # Must happen BEFORE any workflow state updates
                _cp_needs_approval = True  # ALWAYS require approval for cross-project
                _cp_high_risk = False

                # ── Workflow: analysis → plan_built ───────────────────
                _wf2_id = sess.get_meta(phone, "wf_task_id")
                _wf2 = None  # Initialize before conditional block
                if _wf2_id:
                    _wf2 = get_machine(phone)
                    _wf2.patch(_wf2_id, {"evidence": [a[:200] for a in analyses]})
                    _wf2.advance(_wf2_id, State.ANALYSIS, reason="Evidence collected from all projects")
                    _wf2.advance(_wf2_id, State.PLAN_BUILT, reason="Analysis complete, plan ready")
                    _wf2.advance(_wf2_id, State.PLAN_VALIDATED, reason="Awaiting user confirmation")
                    _cp_high_risk = _wf2.needs_approval(_wf2_id)
                    _wf2.advance(_wf2_id, State.AWAITING_APPROVAL, reason="Cross-project task requires approval")

                # ── APPROVAL BLOCK (runs regardless of workflow ID) ──
                # Cross-project tasks MUST wait for explicit user approval
                _wf2_task = _wf2.get_task(_wf2_id) if (_wf2_id and _wf2) else None
                _wf2_badge = (_wf2.risk_badge(_wf2_id) if _wf2_task else "🟡 CROSS-PROJECT") if (_wf2_id and _wf2) else "🟡 CROSS-PROJECT"
                _wf2_type = _wf2_task.get("task_type", "") if _wf2_task else ""
                _cp_exec_snapshot = {"task": _cp_task, "items": _cp_items}

                # Build approval message based on risk
                if _cp_high_risk:
                    _approval_msg = (
                        f"⚠️ *High-risk cross-project request*\n\n"
                        f"{_wf2_badge}\n"
                        f"📋 _{_cp_task[:200]}_\n\n"
                        f"This request affects sensitive data.\n\n"
                    )
                else:
                    _proj_list = ", ".join([it.get("project_name", it.get("project_id", "")) for it in _cp_items])
                    _approval_msg = (
                        f"📋 *Cross-project changes ready*\n\n"
                        f"Projects: {_proj_list}\n"
                        f"Task: _{_cp_task[:150]}_\n\n"
                        f"Review the analysis above.\n\n"
                    )

                sess.set_meta(phone, "pending_wf_approval", {
                    "task_id":    _wf2_id or "",
                    "risk":       _wf2_task.get("risk_level", "medium") if _wf2_task else "medium",
                    "badge":      _wf2_badge,
                    "task_type":  _wf2_type,
                    "project_id": _wf2_task.get("project_id", "") if _wf2_task else "",
                    "project_name": load_json("projects").get(_wf2_task.get("project_id", "") if _wf2_task else "", {}).get("name", ""),
                    "summary":    (_cp_task or "")[:120],
                    "context":    "cp",
                    "cp_data":    _cp_exec_snapshot,
                })
                await wa_send(phone,
                    f"{_approval_msg}"
                    f"✅ to proceed with execution | ❌ to cancel",
                    channel=channel, chat_id=chat_id or phone)
                return  # Wait for approval — do NOT execute yet

            asyncio.create_task(_run_cp_analysis())
            return {"reply": None}

        elif text.strip().startswith("❌") or text.strip().startswith("✏️"):
            sess.set_meta(phone, "pending_cp_plan", None)
            feedback = text[1:].strip()
            return {"reply": f"OK, cancelled the plan. {'_' + feedback + '_' if feedback else 'Send the task again if needed.'}" }

    # ── Smart clarification response handler ───────────────────────────
    # Handles user's response to disambiguation questions (e.g., "change the price" → 1 or 2)
    _smart_clarify = sess.get_meta(phone, "smart_clarification_pending")
    if _smart_clarify:
        _sc_original = _smart_clarify.get("original_text", "")
        _sc_type = _smart_clarify.get("clarification_type", "")

        # Cancel request
        if text.strip().lower() in ("cancel", "❌", "nevermind"):
            sess.set_meta(phone, "smart_clarification_pending", None)
            return {"reply": "OK, cancelled. Send your request again when ready."}

        # User selected an option (1, 2, etc.) or provided more details
        _clarified_text = _sc_original
        if text.strip().isdigit():
            _choice = int(text.strip())
            if _choice == 1:
                # First option selected - usually the "value" interpretation
                _clarified_text = f"{_sc_original} (confirmed: actual value change)"
            elif _choice == 2:
                # Second option selected - usually the "display" interpretation
                _clarified_text = f"{_sc_original} (confirmed: display/style change only)"
            else:
                return {"reply": "Please select 1 or 2, or describe what you need in more detail."}
        else:
            # User provided more details - combine with original
            _clarified_text = f"{_sc_original}\n\nClarification: {text}"

        # Clear pending state and continue with clarified request
        sess.set_meta(phone, "smart_clarification_pending", None)

        # Replace text with clarified version and continue processing
        text = _clarified_text
        print(f"[smart_router] clarification received, continuing ({text_tag(text)})")

    # ── Intake picker handler ─────────────────────────────────────────
    # Handles w1/w2 (workspace change), p1/p2 (project change), ✅ confirm, ❌ cancel
    _intake_pick = sess.get_meta(phone, "pending_intake_pick")
    if _intake_pick:
        _ip_ws_list   = _intake_pick.get("ws_candidates", [])   # [{id,name}]
        _ip_proj_list = _intake_pick.get("proj_candidates", []) # [{id,name,confidence}]
        _ip_text      = _intake_pick.get("text", text)
        _ip_sel_ws    = _intake_pick.get("selected_ws", "")
        _ip_sel_proj  = _intake_pick.get("selected_proj", "")
        _ip_risk      = _intake_pick.get("risk", "")
        _ip_type      = _intake_pick.get("task_type", "")
        _pick_raw     = text.strip()

        def _rebuild_intake_msg(_sel_ws, _sel_proj):
            """Rebuild the intake confirm message with current selections."""
            _all_ws_b  = load_json("workspaces")
            _all_pr_b  = load_json("projects")
            _ws_lines  = "\n".join(
                f"  {'✓' if w['id']==_sel_ws else ' '} {i}. {w['name']}"
                for i, w in enumerate(_ip_ws_list, 1)
            )
            _pr_lines  = "\n".join(
                f"  {'✓' if p['id']==_sel_proj else ' '} {i}. {_all_pr_b.get(p['id'],{}).get('name',p['id'])}"
                for i, p in enumerate(_ip_proj_list, 1)
            )
            _risk_icons = {"low":"🟢","medium":"🟡","high":"🔴","critical":"🚨"}
            _risk_icon  = _risk_icons.get(_ip_risk, "⚪")
            return (
                f"📥 *New request*\n\n"
                f"📋 _{_ip_text[:300]}_\n\n"
                f"━━━━━━━━━━━━━━━\n"
                f"🗂️ *Workspace:*\n{_ws_lines}\n\n"
                f"📁 *Project:*\n{_pr_lines}\n\n"
                f"{_risk_icon} Risk: *{_ip_risk.upper()}* — {_ip_type}\n\n"
                f"w1/w2 to change workspace | p1/p2 to change project\n"
                f"✅ Confirm | ❌ Cancel"
            )

        # w+number -> change workspace
        import re as _re_ip
        _ws_match = _re_ip.match(r'^w(\d+)$', _pick_raw, _re_ip.IGNORECASE)
        if _ws_match:
            _wi = int(_ws_match.group(1)) - 1
            if 0 <= _wi < len(_ip_ws_list):
                _new_wid  = _ip_ws_list[_wi]["id"]
                sess.set_meta(phone, "workspace_id", _new_wid)
                _intake_pick["selected_ws"] = _new_wid
                # Re-compute project candidates for new workspace (no LLM)
                _all_projs_ws = load_json("projects")
                _user_pids    = set(get_user_projects(phone).keys() if isinstance(get_user_projects(phone), dict) else get_user_projects(phone))
                _new_cands = [
                    {"id": pid, "name": _all_projs_ws.get(pid, {}).get("name", pid)}
                    for pid, pdata in _all_projs_ws.items()
                    if pdata.get("workspace_id") == _new_wid and pid in _user_pids
                ]
                _intake_pick["proj_candidates"] = _new_cands
                _intake_pick["selected_proj"]   = _new_cands[0]["id"] if _new_cands else ""
                sess.set_meta(phone, "pending_intake_pick", _intake_pick)
                return {"reply": _rebuild_intake_msg(_new_wid, _intake_pick["selected_proj"])}
            return {"reply": f"❌ Invalid number. w1–w{len(_ip_ws_list)}"}

        # p+number or p1,p2,p3 or "all" -> change project or multi-select
        # Multi-select: p1,p2,p3 or p1 p2 p3 or "all" or "all"
        _multi_tokens = _re_ip.findall(r'p(\d+)', _pick_raw, _re_ip.IGNORECASE)
        _is_all = _pick_raw.lower().strip() in ("all", "all projects")
        if _is_all or len(_multi_tokens) > 1:
            # Multi-project selection → launch cross-project flow
            if _is_all:
                _selected_pids = [p["id"] for p in _ip_proj_list]
            else:
                _selected_pids = []
                for _ti in _multi_tokens:
                    _idx = int(_ti) - 1
                    if 0 <= _idx < len(_ip_proj_list):
                        _selected_pids.append(_ip_proj_list[_idx]["id"])
            if not _selected_pids:
                return {"reply": f"❌ Invalid numbers. p1–p{len(_ip_proj_list)}"}
            sess.set_meta(phone, "pending_intake_pick", None)
            sess.set_meta(phone, "workspace_id", _ip_sel_ws)
            # Launch cross-project analysis directly
            _all_proj_cp = load_json("projects")
            _ws_projects_cp = {pid: _all_proj_cp.get(pid, {}) for pid in _selected_pids}
            # Enrich projects with tenant_id for context loading
            from identity.resolver import get_user_tenant_id
            _user_tenant = get_user_tenant_id(phone)
            if _user_tenant:
                for _p in _ws_projects_cp.values():
                    if not _p.get("tenant_id"):
                        _p["tenant_id"] = _user_tenant
            await wa_send(phone, t("analysis_started_projects", get_user_lang(phone), count=len(_selected_pids)), channel=channel, chat_id=chat_id or phone)
            async def _do_cp_from_picker():
                try:
                    from agent.cross_project import format_checklist_msg, plan_cross_project
                    _cp_items = await plan_cross_project(
                        task=_ip_text, project_ids=_selected_pids, projects=_ws_projects_cp,
                    )
                    if _cp_items:
                        _ws_name_cp = load_json("workspaces").get(_ip_sel_ws, {}).get("name", _ip_sel_ws)
                        sess.set_meta(phone, "pending_cp_plan", {
                            "task": _ip_text, "items": _cp_items,
                            "workspace_name": _ws_name_cp, "project_ids": _selected_pids,
                        })
                        await wa_send(phone, format_checklist_msg(_cp_items, _ip_text, _ws_name_cp), channel=channel, chat_id=chat_id or phone)
                    else:
                        await wa_send(phone, "❌ Could not analyze the projects. Try again.", channel=channel, chat_id=chat_id or phone)
                except Exception as _cp_err:
                    print(f"[cp_from_picker] {_cp_err}")
                    await wa_send(phone, f"❌ Error in analysis: {str(_cp_err)[:100]}", channel=channel, chat_id=chat_id or phone)
            asyncio.create_task(_do_cp_from_picker())
            return {"reply": None}

        _pr_match = _re_ip.match(r'^p(\d+)$', _pick_raw, _re_ip.IGNORECASE)
        if _pr_match:
            _pi = int(_pr_match.group(1)) - 1
            if 0 <= _pi < len(_ip_proj_list):
                _new_pid = _ip_proj_list[_pi]["id"]
                _intake_pick["selected_proj"] = _new_pid
                sess.set_meta(phone, "pending_intake_pick", _intake_pick)
                return {"reply": _rebuild_intake_msg(_ip_sel_ws, _new_pid)}
            return {"reply": f"❌ Invalid number. p1–p{len(_ip_proj_list)}"}

        # ❌ → cancel
        if _pick_raw.startswith("❌") or _pick_raw.lower() in ("no", "cancel"):
            sess.set_meta(phone, "pending_intake_pick", None)
            return {"reply": "OK, cancelled. Resend the request if needed."}

        # ✅ → confirm: run process_scope_confirmation → decide next state
        if _pick_raw.startswith("✅"):
            sess.set_meta(phone, "pending_intake_pick", None)

            # ── AWAITING_SCOPE_CONFIRMATION → process_scope_confirmation ──
            _saved_ir = sess.get_meta(phone, "last_intake_result_obj")
            if _saved_ir is None:
                # Reconstruct minimal IntakeResult from session dict
                from workflow.intake_models import (
                    AdmissionStatus as _AS2,
                )
                from workflow.intake_models import (
                    IntakeResult as _IR2,
                )
                from workflow.intake_models import (
                    ProjectCandidate as _PC2,
                )
                from workflow.intake_models import (
                    ScopeResolution as _SR2,
                )
                from workflow.intake_models import (
                    WorkspaceCandidate as _WC2,
                )
                from workflow.states import RiskLevel as _RL2
                from workflow.states import TaskType as _TT2
                _idict = sess.get_meta(phone, "last_intake_dict") or {}
                _scope_r2 = _SR2(
                    project_id=_ip_sel_proj or None,
                    confidence=float(_idict.get("scope_confidence", 0.6)),
                    reason="picker_confirmed",
                )
                _ws_candidates2 = tuple(
                    _WC2(workspace_id=w["id"], name=w["name"], is_active=True)
                    for w in _ip_ws_list
                ) if _ip_ws_list else ()
                _all_proj_sc = load_json("projects")
                _pr_candidates2 = tuple(
                    _PC2(
                        project_id=p["id"],
                        name=_all_proj_sc.get(p["id"], {}).get("name", p["id"]),
                        workspace_id=_ip_sel_ws or "",
                        repo_candidates=tuple(_all_proj_sc.get(p["id"], {}).get("repos", {}).keys()),
                    )
                    for p in _ip_proj_list
                ) if _ip_proj_list else ()
                _saved_ir = _IR2(
                    admission_status=_AS2.ACCEPTED_WITH_UNCERTAINTY,
                    normalized_request=_ip_text,
                    task_type_candidate=_TT2(_idict.get("task_type", "unknown")) if _idict.get("task_type") else _TT2.UNKNOWN,
                    task_type_confidence=float(_idict.get("task_type_confidence", 0.5)),
                    risk_candidate=_RL2(_idict.get("risk_level", "medium")) if _idict.get("risk_level") else _RL2.MEDIUM,
                    risk_score=int(_idict.get("risk_score", 4)),
                    risk_reasons=tuple(_idict.get("risk_reasons", [])),
                    sensitive_areas=tuple(_idict.get("sensitive_areas", [])),
                    scope=_scope_r2,
                    needs_clarification=False,
                    block_reason=None,
                    workspace_candidates=_ws_candidates2,
                    project_candidates=_pr_candidates2,
                )

            from workflow.scope_confirmation import process_scope_confirmation as _psc
            from workflow.scope_confirmation_models import ScopeConfirmationInput as _SCI
            _sc_input = _SCI(
                intake_result=_saved_ir,
                selected_workspace_id=_ip_sel_ws or None,
                selected_project_id=_ip_sel_proj or None,
                actor_id=phone,
            )
            _sc_result = _psc(_sc_input)

            if _sc_result.is_blocked:
                return {"reply": f"⛔ Could not determine the project: {_sc_result.block_reason.value if _sc_result.block_reason else 'unknown'}"}

            if _sc_result.is_waiting:
                # Still needs selection — rebuild picker
                return {"reply": _rebuild_intake_msg(_ip_sel_ws, _ip_sel_proj)}

            # is_confirmed → TASK_REGISTERED → proceed to execution
            _confirmed_proj = _sc_result.confirmed_scope.project_id
            _confirmed_ws   = _sc_result.confirmed_scope.workspace_id or _ip_sel_ws

            sess.set_meta(phone, "workspace_id",      _confirmed_ws)
            sess.set_meta(phone, "preflight_project",  _confirmed_proj)
            import uuid as _uuid_ip
            _pfid_ip = str(_uuid_ip.uuid4())[:8]
            sess.set_meta(phone, "preflight_id",      _pfid_ip)
            sess.set_meta(phone, "preflight_text",    _ip_text)
            sess.set_meta(phone, "preflight_ws",      _confirmed_ws)
            # Fall through to preflight ✅ handler
            _pfid   = _pfid_ip
            _pf_text = _ip_text
            _pf_proj = _ip_sel_proj
            _pf_ws_id = _ip_sel_ws
            # fall through to _pfid and _pf_text handler below

    if _pfid and _pf_text:
        if text.strip() == "✅" or text.strip().startswith("✅"):
            # confirmed — intake = task_registered only, approval comes after plan_validated
            sess.set_meta(phone, "preflight_id", None)
            sess.set_meta(phone, "preflight_text", None)
            sess.set_meta(phone, "preflight_project", None)

            _pf_project_data = load_json("projects").get(_pf_proj, {})
            _pf_proj_name    = _pf_project_data.get("name", _pf_proj)

            # ── State: AWAITING_SCOPE_CONFIRMATION → TASK_REGISTERED ─
            # Pure domain logic → then persist to DB
            _reg_needs_approval = False
            try:
                from workflow.intake_models import ActorContext as _AC3
                from workflow.intake_models import (
                    AdmissionStatus as _AS2,
                )
                from workflow.intake_models import IntakeInput as _II3
                from workflow.intake_models import (
                    IntakeResult as _IR,
                )
                from workflow.intake_models import (
                    ScopeResolution as _SR,
                )
                from workflow.scope_confirmation_models import (
                    build_scope_confirmation_confirmed as _bscc,
                )
                from workflow.states import RiskLevel as _RL2
                from workflow.states import TaskType as _TT2
                from workflow.task_registration import register_task as _domain_reg
                from workflow.task_registration_models import TaskRegistrationInput as _TRI

                # 1) Rebuild IntakeInput
                _idict = sess.get_meta(phone, "last_intake_dict") or {}
                _ws_id_reg = sess.get_meta(phone, "workspace_id") or ""
                _ii = _II3(
                    company_id=_ws_id_reg,       # company_id = workspace for now
                    workspace_id=_ws_id_reg,
                    raw_request=_pf_text,
                    actor=_AC3(actor_id=phone, user_role=get_role(phone, _pf_proj) or "member"),
                    channel=channel or "web",
                    parent_task_id=None,
                )

                # 2) Rebuild IntakeResult
                _scope_r = _SR(
                    project_id=_pf_proj,
                    confidence=float(_idict.get("scope_confidence", 0.7)),
                    reason="confirmed_by_picker",
                )
                _try_type = _idict.get("task_type", "unknown")
                _try_risk = _idict.get("risk_level", "medium")
                _ir = _IR(
                    admission_status=_AS2.ACCEPTED,
                    normalized_request=_pf_text,
                    task_type_candidate=_TT2(_try_type) if _try_type in _TT2._value2member_map_ else _TT2.UNKNOWN,
                    task_type_confidence=float(_idict.get("task_type_confidence", 0.5)),
                    risk_candidate=_RL2(_try_risk) if _try_risk in _RL2._value2member_map_ else _RL2.MEDIUM,
                    risk_score=int(_idict.get("risk_score", 4)),
                    risk_reasons=tuple(_idict.get("risk_reasons", [])),
                    sensitive_areas=tuple(_idict.get("sensitive_areas", [])),
                    scope=_scope_r,
                    needs_clarification=False,
                    block_reason=None,
                )

                # 3) Build ScopeConfirmationResult (already confirmed by user)
                _pf_project_info = load_json("projects").get(_pf_proj, {})
                _sc_result_reg = _bscc(
                    workspace_id=_ws_id_reg,
                    project_id=_pf_proj,
                    repo_candidates=tuple(_pf_project_info.get("repos", {}).keys()),
                    confidence=float(_idict.get("scope_confidence", 0.9)),
                    reason="picker_confirmed",
                    intake_result=_ir,
                )

                # 4) Run pure domain register_task()
                _tri = _TRI(intake_input=_ii, intake_result=_ir, scope_confirmation_result=_sc_result_reg)
                _domain_result = _domain_reg(_tri)

                if not _domain_result.is_registered:
                    print(f"[task_registered] domain error: {_domain_result.error}")
                    raise Exception(_domain_result.error or "registration_failed")

                # 5) Persist to DB via task_registrar
                from workflow.task_registrar import (
                    format_registration_msg as _fmt_reg,
                )
                from workflow.task_registrar import (
                    register_task as _persist_fn,
                )
                _persisted = _persist_fn(
                    intake_input=_ii,
                    intake_result=_ir,
                    actor_phone=phone,
                    workspace_id=_ws_id_reg,
                    channel=channel or "web",
                )
                _canonical_task_id = _persisted.task_id
                sess.set_meta(phone, "wf_task_id", _canonical_task_id)

                _reg_needs_approval = _persisted.risk_level in ("high", "critical")
                sess.set_meta(phone, "wf_needs_approval", _reg_needs_approval)

                # 6) WA confirmation message
                await wa_send(phone, _fmt_reg(_persisted), channel=channel, chat_id=chat_id or phone)

            except Exception as _reg_err:
                print(f"[task_registered] error (non-blocking): {_reg_err}")
                import uuid as _uuid_fallback
                _canonical_task_id = f"tsk_{_uuid_fallback.uuid4().hex[:10]}"
                sess.set_meta(phone, "wf_task_id", _canonical_task_id)
                sess.set_meta(phone, "wf_needs_approval", False)
            # ──────────────────────────────────────────────────────────

            import uuid
            task_id = str(uuid.uuid4())[:8]

            from settings.user_settings import get_mode
            _user_mode = get_mode(phone)

            # ── ALL modes go through collaborate analysis first ───────
            # States: TASK_REGISTERED → EVIDENCE_COLLECTION → ANALYSIS → PLAN_BUILT
            # Autopilot: analysis runs, gates pass, plan shown, auto-confirms → EXECUTION
            # Collaborate: analysis runs, gates pass, plan shown, user confirms → EXECUTION
            # NO direct _run_agent_bg here — that skips all state gates.
            await wa_typing(phone, typing=True, channel=channel)
            save_task(task_id, phone, _pf_proj, _pf_proj_name, _pf_text, lang, channel, chat_id or phone)
            from agent.collaborate import run_collaborate_analysis
            asyncio.create_task(run_collaborate_analysis(
                phone=phone, text=_pf_text,
                project_id=_pf_proj, project=_pf_project_data,
                history=history, lang=lang,
                wa_send=wa_send, channel=channel,
                chat_id=chat_id or phone, task_id=task_id,
            ))
            return {"reply": None}

        elif text.strip().startswith("❌"):
            # reject — correct hierarchy: Workspace first <- Project second
            sess.set_meta(phone, "preflight_id", None)
            sess.set_meta(phone, "preflight_text", None)
            sess.set_meta(phone, "preflight_project", None)
            sess.set_meta(phone, "preflight_ws", None)

            feedback = text[1:].strip() if len(text) > 1 else ""

            # ── Phase 1: Show Workspace picker ──────────────────────
            _ws_data_rej  = load_json("workspaces")
            _all_proj_rej = load_json("projects")
            _u_projs_rej  = get_user_projects(phone)

            # Build list of workspaces that have projects for the user
            _user_ws_rej = {}
            for _pid_r in _u_projs_rej:
                _wid_r = _all_proj_rej.get(_pid_r, {}).get("workspace_id", "default")
                _user_ws_rej.setdefault(_wid_r, []).append(_pid_r)

            if len(_user_ws_rej) == 1:
                # Single workspace -> show project picker directly
                _only_ws   = next(iter(_user_ws_rej))
                _only_pids = _user_ws_rej[_only_ws]
                if len(_only_pids) == 1:
                    # Single project -> ask for more details
                    if feedback:
                        return {"reply": f"OK, tell me more:\n_{feedback}_\n\nWhat exactly is the problem?"}
                    return {"reply": "OK, tell me more — What exactly is the problem and where it is?"}
                else:
                    _proj_map_rej = {}
                    lines = ["📂 *Choose the correct project:*\n"]
                    for _i_r, _pid_r2 in enumerate(sorted(_only_pids), 1):
                        _pname_r = _all_proj_rej.get(_pid_r2, {}).get("name", _pid_r2)
                        lines.append(f"{_i_r}. *{_pname_r}*")
                        _proj_map_rej[str(_i_r)] = _pid_r2
                    if feedback: lines.append(f"\n_Your note: {feedback}_")
                    lines.append("\nChoose a number:")
                    sess.set_meta(phone, "pending_msg", _pf_text)
                    sess.set_meta(phone, "pending_proj_choice", json.dumps(_proj_map_rej))
                    return {"reply": "\n".join(lines)}
            else:
                # Multiple workspaces -> show Workspace picker first + "I don't know" option
                _ws_map_rej = {}
                lines = ["🗂️ *Choose the correct Workspace:*\n"]
                for _i_w, _wid_r2 in enumerate(sorted(_user_ws_rej.keys()), 1):
                    _ws_name_r = _ws_data_rej.get(_wid_r2, {}).get("name", _wid_r2)
                    _proj_count_r = len(_user_ws_rej[_wid_r2])
                    lines.append(f"{_i_w}. *{_ws_name_r}*  _({_proj_count_r} {'project' if _proj_count_r == 1 else 'projects'})_")
                    _ws_map_rej[str(_i_w)] = _wid_r2
                # "I don't know" option — always last
                _dont_know_num = str(len(_ws_map_rej) + 1)
                _ws_map_rej[_dont_know_num] = "__auto__"
                lines.append(f"{_dont_know_num}. *🤷 I don't know — Search automatically*")
                if feedback: lines.append(f"\n_Your note: {feedback}_")
                lines.append("\nChoose a number:")
                sess.set_meta(phone, "pending_msg", _pf_text)
                sess.set_meta(phone, "pending_ws_choice", json.dumps(_ws_map_rej))
                return {"reply": "\n".join(lines)}

    # ── Preview confirmation (✅ alone or ❌ with feedback) ───────────
    from approval.preview import get_pending_preview, handle_preview_confirmed, handle_preview_rejected
    _pending_preview = get_pending_preview(phone)

    if _pending_preview:
        # ✅ — confirm fix works → auto-merge
        if text.strip() == "✅" or text.strip().lower() in ("yes", "works", "ok", "good"):
            return await handle_preview_confirmed(phone)

        # ❌ {feedback} — fix didn't work
        if text.startswith("❌"):
            feedback = text[1:].strip()
            return await handle_preview_rejected(phone, feedback)

    # ── Done / Close task — developer signals fix is live ─────────────
    # Usage: "done {task_id}" or "close {task_id}"
    # Routes a plain-language "resolved" message to the original reporter
    # if they are a non-technical user (support / viewer).
    _text_lower = text.strip().lower()
    if _text_lower.startswith("done ") or _text_lower.startswith("close "):
        _cmd_parts = text.strip().split(None, 1)
        if len(_cmd_parts) == 2:
            _target_tid = _cmd_parts[1].strip()
            _task_rec   = get_task(_target_tid)
            if _task_rec:
                _task_proj  = _task_rec.get("project_id", "")
                _reporter   = _task_rec.get("phone", "")
                # Only allow technical members of the same project to close
                if can(phone, _task_proj, "push_code") or can(phone, _task_proj, "approve"):
                    from identity.permissions import NON_TECHNICAL_ROLES
                    from identity.permissions import get_role as _gr
                    _reporter_role = _gr(_reporter, _task_proj) or ""
                    if _reporter and _reporter != phone:
                        if _reporter_role in NON_TECHNICAL_ROLES:
                            _res_msg = (
                                "✅ Great news! The issue you reported has been resolved. "
                                "Everything should be back to normal. "
                                "Feel free to send a message if anything else comes up!"
                            )
                        else:
                            _res_msg = f"✅ Task `{_target_tid}` has been marked as resolved."
                        await wa_send(_reporter, _res_msg)
                    mark_done(_target_tid)
                    return {"reply": f"✅ Task `{_target_tid}` closed. Reporter notified."}
                else:
                    return {"reply": "⛔ You don't have permission to close tasks on this project."}
            else:
                return {"reply": f"⚠️ Task `{_target_tid}` not found."}

    # ── Approval / rejection of code changes ─────────────────────────
    # IMPORTANT: Skip approval handler if user is mid-collaborate session.
    # Collaborate ❌ feedback must reach the collab handler, not the approval handler.
    _active_collab = sess.get_meta(phone, "collab_stage")

    # ── Reviewer: can approve/reject even if not admin ───────────────
    if not is_admin(phone) and not _active_collab:
        if text.startswith("✅ ") or text.startswith("❌ "):
            rid = text[2:].strip()
            req = get_request(rid)
            if req and can(phone, req.get("project_id",""), "approve"):
                return await _handle_approval(phone, text)
            elif req:
                return {"reply": "⛔ You don't have permission to approve this request.\nYour role does not include `approve`."}

    if is_admin(phone):
        admin_reply = await handle_admin_command(phone, text)
        # After admin command — check if there are new users who need welcome
        for new_phone in pop_pending_welcomes():
            await wa_send(new_phone, WELCOME_MSG)
            await store_lid_mapping(new_phone)  # Auto-save @lid mapping
        if admin_reply:
            return {"reply": admin_reply}

        # ── /audit [n] — last n operations from audit log ────────────
        if text.lower().startswith("/audit"):
            from audit.logger import count as audit_count
            from audit.logger import query as audit_query
            parts   = text.split()
            proj_id = sess.get_project_id(phone) or None
            limit   = 10
            if len(parts) > 1 and parts[1].isdigit():
                limit = min(int(parts[1]), 25)

            rows = audit_query(project_id=proj_id, since_days=30, limit=limit)
            if not rows:
                return {"reply": "📭 No audit events yet."}

            action_icons = {
                "fix_requested": "📋", "fix_approved": "✅", "fix_rejected": "❌",
                "fix_executed": "⚙️", "fix_failed": "🔴", "pr_created": "🔀",
                "rollback": "↩️", "webhook_received": "🔔", "integration_added": "🔌",
                "user_message": "💬", "proactive_fix": "🤖",
            }

            lines = [f"🗒️ *Audit Log — last {len(rows)} events*\n"]
            for r in rows:
                icon   = action_icons.get(r["action"], "•")
                ts     = r["timestamp"][:16].replace("T", " ")
                actor  = r["actor"][-6:] if len(r["actor"]) > 8 else r["actor"]
                target = f" `{r['target'][:8]}`" if r["target"] else ""
                lines.append(f"{icon} *{r['action']}*{target}")
                lines.append(f"   {ts} | {actor} | {r.get('channel','wa')}")

            stats = audit_count(project_id=proj_id, since_days=30)
            fixes_ok  = stats.get("fix_executed",  {}).get("success", 0)
            fixes_fail = stats.get("fix_failed",   {}).get("failure", 0)
            lines += [
                "\n─────────────────",
                f"This month: {fixes_ok} success  •  {fixes_fail} failed",
                "Export CSV: /api/audit/export (admin panel)",
            ]
            return {"reply": "\n".join(lines)}

        # ── /discover-lid [phone] — discover WhatsApp LID mappings ────
        if text.lower().startswith("/discover-lid"):
            parts = text.split()
            if len(parts) > 1:
                # Discover for a specific phone
                target_phone = parts[1].replace("+", "")
                result = await store_lid_mapping(target_phone)
                if result:
                    return {"reply": f"✅ LID mapping discovered for `{target_phone}`"}
                else:
                    return {"reply": f"❌ Could not discover LID for `{target_phone}`\n(Phone may not be on WhatsApp or already mapped)"}
            else:
                # Discover for all users
                count = await discover_all_lid_mappings()
                return {"reply": f"✅ Discovered {count} new LID mappings"}

        # ── /role <phone> <role> [project_id] — assign role ──────────
        # example: /role 97312345678 reviewer my-project
        if text.lower().startswith("/role "):
            parts = text.split()
            if len(parts) < 3:
                roles_text = "\n".join(f"  `{r}` — {ROLE_DESCRIPTIONS[r]}" for r in VALID_ROLES)
                return {"reply": (
                    "❌ Usage: `/role <phone> <role> [project_id]`\n\n"
                    f"Available roles:\n{roles_text}"
                )}
            target_phone = parts[1].replace("+","")
            new_role     = parts[2].lower()
            proj_id      = parts[3] if len(parts) > 3 else (sess.get_project_id(phone) or "")

            if not proj_id:
                return {"reply": "❌ Usage: `/role <phone> <role> <project_id>`"}

            ok, msg = assign_role(target_phone, proj_id, new_role)
            if ok:
                audit_log(ADMIN_COMMAND, project_id=proj_id, actor=phone,
                          details={"cmd": "role", "target": target_phone, "role": new_role})
            return {"reply": msg}

        # ── /team admin view ──────────────────────────────────────
        if text.lower().startswith("/team "):
            proj_id = text.split()[1] if len(text.split()) > 1 else ""
            if proj_id:
                members = list_project_members(proj_id)
                if not members:
                    return {"reply": f"No members in project `{proj_id}`"}
                icons = {"owner":"👑","super_admin":"🔑","senior_reviewer":"✅","feature_enabler":"💻","tech_support":"🎧"}
                lines = [f"👥 *Team {proj_id}:*\n"]
                for m in members:
                    lines.append(f"{icons.get(m['role'],'👤')} {m['name']} ({m['phone'][-6:]}) — `{m['role']}`")
                return {"reply": "\n".join(lines)}

        # ── /integrate ────────────────────────────────────────────
        # /integrate sentry <ext-key> <project_id> [secret]
        # /integrate linear <ext-key> <project_id> [secret]
        # /integrate jira   <ext-key> <project_id> [secret]
        # /integrate remove <platform> <ext-key>
        # /integrate list
        if text.lower().startswith("/integrate"):
            parts = text.split()
            sub = parts[1].lower() if len(parts) > 1 else "list"

            if sub == "list":
                return {"reply": list_integrations()}

            if sub == "remove" and len(parts) >= 4:
                ok = remove_integration(parts[2].lower(), parts[3])
                return {"reply": "✅ Removed" if ok else "❌ Integration not found"}

            if sub in ("sentry", "linear", "jira") and len(parts) >= 4:
                ext_key  = parts[2]
                proj_id  = parts[3]
                secret   = parts[4] if len(parts) > 4 else ""
                set_integration(sub, ext_key, proj_id, secret)
                return {"reply": (
                    f"✅ Connected *{sub.capitalize()}* to project `{proj_id}`\n\n"
                    f"External key: `{ext_key}`\n"
                    f"Webhook URL: `http://<server>:8000/webhook/{sub}`\n"
                    f"{'Secret: configured ✅' if secret else '⚠️ no secret exists — recommended to add one'}"
                )}

            # ── /integrate vercel <token> <sq_project_id> ─────────────
            if sub == "vercel":
                if len(parts) < 4:
                    return {"reply": (
                        "🔗 *Connect Vercel*\n\n"
                        "1️⃣ Go to vercel.com/account/tokens\n"
                        "2️⃣ Create token with full permissions\n"
                        "3️⃣ Send:\n\n"
                        "`/integrate vercel <TOKEN> <project_id>`\n\n"
                        "Example:\n"
                        "`/integrate vercel eyJhbGc... frontend`"
                    )}
                vercel_token = parts[2]
                sq_proj_id   = parts[3]
                # Bug #47: pre-fix used sync httpx.get inside an async
                # handler, blocking the event loop up to 10s. Now async.
                # Bug #48: token is still stored in projects.json. The
                # right fix is AWS Secrets Manager (per memory
                # feedback_eb_env_budget_secrets_manager.md) — but that's
                # a separate plumbing change. As a minimum we record the
                # storage location in a dedicated `secret_ref` and keep a
                # masked preview only in the projects file. The full token
                # lives in db.set_project_secret which can be backed by
                # Secrets Manager later. Falls back to projects.json for
                # back-compat until the migration is complete.
                try:
                    import httpx as _hx
                    async with _hx.AsyncClient(timeout=10) as _vc:
                        _vr = await _vc.get(
                            "https://api.vercel.com/v2/user",
                            headers={"Authorization": f"Bearer {vercel_token}"},
                        )
                    if _vr.status_code != 200:
                        return {"reply": f"❌ Vercel invalid token (status {_vr.status_code})"}
                    _vu = _vr.json().get("user", {}).get("username", "?")
                except Exception as _ve:
                    return {"reply": f"❌ verification error: {_ve}"}
                # Save to project (token kept here for back-compat; mark
                # for Secrets Manager migration).
                _all_projs = load_json("projects")
                if sq_proj_id not in _all_projs:
                    return {"reply": f"❌ project `{sq_proj_id}` not found"}
                _masked_token = (
                    vercel_token[:4] + "…" + vercel_token[-4:]
                    if len(vercel_token) > 12 else "…"
                )
                _all_projs[sq_proj_id].setdefault("integrations", {})["vercel"] = {
                    "token": vercel_token,  # TODO Bug #48: move to Secrets Manager
                    "token_preview": _masked_token,
                    "username": _vu,
                    "stored_in": "projects_json_plaintext_DEPRECATED",
                }
                from identity.resolver import save_json
                save_json("projects", _all_projs)
                _proj_name = _all_projs[sq_proj_id].get("name", sq_proj_id)
                return {"reply": (
                    f"✅ *Vercel connected!*\n\n"
                    f"👤 Account: `{_vu}`\n"
                    f"📂 Squad Project: *{_proj_name}*\n\n"
                    f"all PR will now get preview URL automatically 🚀"
                )}

            return {"reply": (
                "❌ Incorrect usage\n\n"
                "Examples:\n"
                "`/integrate vercel <TOKEN> <project_id>`\n"
                "`/integrate sentry my-sentry-slug my-project my-secret`\n"
                "`/integrate linear PROJ my-project lin_secret`\n"
                "`/integrate jira PROJ my-project jira_secret`\n"
                "`/integrate list`\n"
                "`/integrate remove sentry my-sentry-slug`"
            )}

        # /index handled after selection gate (context-aware)

        # approval / rejection
        if text.startswith("✅ ") or text.startswith("❌ "):
            return await _handle_approval(phone, text)

    # ── Early commands: bypass workspace picker entirely ──────────────
    # These commands work without a specific workspace
    _early_cmds = ("/history", "/history-ar", "/ws", "/workspace", "/context",
                   "/lang", "/language", "/setting", "/help",
                   "/privacy", "/status", "/version")
    _text_stripped = text.strip().lower().split()[0] if text.strip() else ""
    if _text_stripped in _early_cmds:
        # Load dependencies and execute the command directly
        user_projects = get_user_projects(phone)
        current_ws  = sess.get_meta(phone, "workspace_id")
        current     = sess.get_project_id(phone)

        if _text_stripped in ("/history", "/history-ar"):
            from stats.tracker import get_monthly_stats, get_recent_fixes
            proj_id = current or None
            parts   = text.split()
            limit   = 10
            if len(parts) > 1 and parts[1].isdigit():
                limit = min(int(parts[1]), 30)

            fixes = get_recent_fixes(proj_id, limit=limit)

            if not fixes:
                return {"reply": "📭 No ticket history yet."}

            _hist_lines = [f"📋 *Last {len(fixes)} ticket(s):*\n"]
            for _hi, _hf in enumerate(fixes, 1):
                try:
                    from datetime import datetime as _dt2
                    _hdate = _dt2.fromisoformat(_hf["created_at"]).strftime("%d %b %Y %H:%M")
                except Exception:
                    _hdate = str(_hf.get("created_at",""))[:16]
                _hdesc = str(_hf.get("description",""))[:80]
                _hst   = {"done":"✅","pending":"⏳","failed":"❌"}.get(_hf.get("status",""), "📌")
                _hline = f"*{_hi}.* {_hst} {_hdesc}\n   📅 {_hdate}"
                if _hf.get("pr_url"):
                    _hline += f"\n   🔗 {_hf['pr_url']}"
                _hist_lines.append(_hline)
            return {"reply": "\n".join(_hist_lines)}

        if _text_stripped in ("/ws", "/workspace", "/context"):
            _ws_data_e = load_json("workspaces")
            _ws_name_e = _ws_data_e.get(current_ws, {}).get("name", current_ws or "—")
            _proj_data_e = load_json("projects")
            _proj_name_e = _proj_data_e.get(current, {}).get("name", current or "—")
            from settings.user_settings import get_workspace_mode as _gwm
            _wm_e = "per task" if _gwm(phone) == "per_task" else "manual"
            return {"reply": f"📍 *Current context*\n\nWorkspace: *{_ws_name_e}*\nProject: *{_proj_name_e}*\nWorkspace mode: `{_wm_e}`\n\n`/sw` to switch"}

        # ── /lang and /lang XX — handle here before workspace picker ──
        if _text_stripped in ("/lang", "/language"):
            _parts_e = text.strip().split()
            # /lang XX — direct change without menu
            if len(_parts_e) == 2:
                _lcode = _parts_e[1].lower()
                if _lcode in SUPPORTED_LANGS:
                    set_user_lang(phone, _lcode)
                    return {"reply": t("lang_changed", _lcode, lang_name=SUPPORTED_LANGS[_lcode])}
                else:
                    return {"reply": f"❌ Language `{_lcode}` not supported. Try: {', '.join(SUPPORTED_LANGS.keys())}"}
            # /lang — show menu
            _lang_items_e = list(SUPPORTED_LANGS.items())
            _lang_map_e   = {str(i+1): code for i, (code, _) in enumerate(_lang_items_e)}
            _lang_lines_e = [t("lang_menu", lang, list="").rstrip() + "\n"]
            for _i_e, (_c_e, _n_e) in enumerate(_lang_items_e, 1):
                _lang_lines_e.append(f"{_i_e}. {_n_e} ({_c_e})")
            _lang_lines_e.append(f"\n{t('send_lang_number', lang, default='Send the language number')}")
            sess.set_meta(phone, "pending_lang_choice", json.dumps(_lang_map_e))
            return {"reply": "\n".join(_lang_lines_e)}

        # Any other unhandled early command — give simple response instead of picker
        return {"reply": t("help_hint", lang, default="Send /help for available commands.")}

    # ── Message Classifier — classify before any workspace logic ────
    def _classify_message(msg: str) -> str:
        """
        Classifies the message into 3 types:
        - "code_request": fix or code analysis request (needs workspace)
        - "general_chat": general conversation or out of scope (no workspace needed)
        - "ambiguous": unclear (treat as general_chat without workspace)
        """
        msg_lower = msg.lower().strip()
        words = msg_lower.split()

        # Keywords indicating code/technical request
        _code_signals = {
            # English
            "fix", "bug", "error", "issue", "ticket", "broken", "failing",
            "crash", "exception", "null", "undefined", "wrong", "incorrect",
            "refactor", "add", "remove", "update", "implement", "create",
            "function", "method", "class", "api", "endpoint", "database",
            "deploy", "release", "build", "test", "pr", "merge", "branch", "commit",  # bug #121
            # pricing / UI tasks
            "price", "pricing", "discount", "plan", "monthly", "annual",
            "annually", "subscription", "tier", "cost", "fee",
            "change", "modify", "set", "replace", "rename", "component",
        }

        # Keywords indicating general conversation or out of scope
        _chat_signals = {
            # Greetings
            "hi", "hello", "hey", "morning", "evening", "bye", "thanks",
            # General questions
            "how are", "what can you", "who are you",
            # Out of scope
            "weather", "food", "news", "sports", "movie",
        }

        # Quick check with keywords
        for word in words:
            clean_word = word.rstrip("!?,.،")
            if clean_word in _code_signals:
                return "code_request"

        for word in words:
            clean_word = word.rstrip("!?,.،")
            if clean_word in _chat_signals:
                return "general_chat"

        # Very short message (<=5 words) without clear signals → general_chat
        if len(words) <= 5:
            return "general_chat"

        # Long message without signals → ambiguous → treat as code_request
        return "code_request"

    _is_cmd   = text.startswith("/")
    _is_digit = text.strip().isdigit() or (
        bool(__import__('re').match(r'^w\d+$', text.strip(), __import__('re').IGNORECASE))
        and bool(sess.get_meta(phone, "pending_intake_pick"))
    )
    # multi-select: "1,2,3" or "1 2 3" or "1, 2, 3"
    import re as _re_top
    _multi_nums = [x.strip() for x in _re_top.split(r'[,،\s]+', text.strip()) if x.strip().isdigit()]
    _is_multi_digit = len(_multi_nums) > 1

    # Don't classify if:
    # 1. There's active session history (user is in the middle of a conversation)
    # 2. Clear confirmation message (yes, proceed, confirm, etc.)
    _confirm_words = {"yes", "ok", "okay", "sure", "proceed", "go", "yep",
                      "✅", "❌", "👍", "no", "reject", "cancel", "confirm"}
    _has_history   = len(sess.get_history(phone)) > 0
    _is_confirm    = text.strip().lower().rstrip("!.،,") in _confirm_words

    # feedback/correction patterns → treat as code_request always
    _feedback_patterns = ["don't", "dont", "keep", "leave", "only", "just", "not",
                          "touch", "change only", "without"]
    _is_feedback = any(p in text.lower() for p in _feedback_patterns)
    _skip_classify = _has_history or _is_confirm or _is_feedback
    # multi-digit only counts as code_request if there's an active picker waiting
    _has_active_picker = bool(
        sess.get_meta(phone, "pending_proj_choice") or
        sess.get_meta(phone, "pending_ws_choice") or
        sess.get_meta(phone, "pending_ws_pick") or
        sess.get_meta(phone, "pending_intake_pick")  # intake: ws+project picker
    )
    _msg_type = "code_request" if (_is_cmd or _is_digit or (_is_multi_digit and _has_active_picker) or _skip_classify) else _classify_message(text)

    # ── Quality: log incoming message ─────────────────────────────
    log_message(phone, text, _msg_type)

    # ── General chat / out of scope → direct response without workspace ────────
    if _msg_type == "general_chat":
        # Simple response without agent
        _general_responses = {
            # Greetings
            "hi": "Hey! 🔵 Send me a bug or code issue to fix.",
            "hello": "Hello! 🔵 What can I fix for you?",
            "hey": "Hey! 🔵 How can I help you?",
        }
        _clean_text = text.strip().lower().rstrip("!?,.")
        if _clean_text in _general_responses:
            return {"reply": _general_responses[_clean_text]}

        # Questions about capabilities
        _capability_q = {"what can you do", "help me", "what do you do", "how can you help"}
        if _clean_text in _capability_q or any(q in text.lower() for q in ["what can you", "capabilities", "what do you do"]):
            _cap = (
                "I'm Squad — I fix bugs via WhatsApp 🔵\n\n"
                "*What I can do:*\n"
                "• Fix bugs and code issues\n"
                "• Open PRs automatically on GitHub\n"
                "• Watch CI and auto-fix failures\n\n"
                "Just send me the problem ⚡"
            )
            return {"reply": _cap}

        # Any other general conversation -> brief reply and redirect to work
        _redirect = "I'm specialized in code fixes 🔵 Send me the issue and I'll start right away ⚡"
        # Quality alert: is this routing correct? If the message looks like a code request -> alert
        if _QUALITY_ON:
            _suspicious = any(w in text.lower() for w in [
                "error", "bug", "fix", "failed",
                "null", "exception", "crash", "broken", "issue",
            ])
            if _suspicious:
                # Bug #122: also bump a metric so dashboards can see
                # quality-alert frequency without scraping logs.
                try:
                    from observability.metrics import quality_alerts_total
                    quality_alerts_total.labels(kind="wrong_routing").inc()
                except Exception:
                    pass
                asyncio.create_task(_q_alert_error(
                    "wrong_routing",
                    f"Classified as general_chat but looks like code request: '{text[:100]}'",
                    phone=phone,
                ))
        return {"reply": _redirect}

    # Selection Gate - must be the first thing before any command
    # During workspace or project selection: only numbers work, anything else returns the list
    user_projects = get_user_projects(phone)
    if not user_projects:
        return {"reply": t("no_projects", lang)}

    all_workspaces = load_json("workspaces")
    current_ws     = sess.get_meta(phone, "workspace_id")
    current        = sess.get_project_id(phone)

    # ── Smart routing: natural language messages skip all pickers entirely ──
    # (_is_cmd and _is_digit already defined above)

    if not _is_cmd and not _is_digit:
        _all_proj_data = load_json("projects")

        # Calculate the workspaces available to the user
        _user_workspaces = {}
        for pid in user_projects:
            wid = _all_proj_data.get(pid, {}).get("workspace_id", "default")
            _user_workspaces.setdefault(wid, []).append(pid)

        # Workspace is STICKY - set once and doesn't change automatically
        # The user doesn't need to mention the workspace in every message.
        # Change happens only if:
        #   1. No workspace saved yet (first time) -> ask
        #   2. Message mentions workspace or project from another workspace -> auto-switch
        # Any other case -> stay on the current workspace
        pass  # The sticky logic is integrated in the routing branches below

        # Bug #55: skip route_to_project's LLM call if the user's active V2 session (W1: tenant-scoped) pins a project.
        _v2_pinned_pid = None
        try:
            import db as _route_skip_db
            from security.v2_tenant_scope import resolve_inbound_tenant as _rit
            _active_v2 = _route_skip_db.get_active_v2_session(phone, _rit(phone, msg.tenant_id))
            if _active_v2 and _active_v2.get("project_id") in user_projects:
                _v2_pinned_pid = _active_v2["project_id"]
        except Exception as _route_skip_err:
            _log.debug("routing.skip_check_failed", error=str(_route_skip_err))

        # Case 1: only one workspace or pre-selected workspace
        if len(_user_workspaces) == 1:
            # Single workspace -> route between its projects
            _proj_map = {pid: _all_proj_data.get(pid, {}) for pid in user_projects}
            if _v2_pinned_pid and _v2_pinned_pid in _proj_map:
                _routed = _v2_pinned_pid  # bug #55 skip LLM call
            else:
                _routed = route_to_project(text, _proj_map) if len(_proj_map) > 1 else next(iter(_proj_map))
            # None = routing failed -> stay on current or take the first
            current   = _routed or current or next(iter(_proj_map))
            current_ws = _all_proj_data.get(current, {}).get("workspace_id", "default")
            sess.set_meta(phone, "workspace_id", current_ws)
            sess.set_project(phone, current)

        elif current_ws and current_ws in _user_workspaces:
            # ── Smart cross-workspace routing (with learning) ───────────────
            _all_user_proj_map = {pid: _all_proj_data.get(pid, {}) for pid in user_projects}

            _best_proj = None
            _best_ws   = current_ws

            if len(_all_user_proj_map) > 1:
                # 0. Pre-check: if message explicitly mentions projects from one workspace -> stay in it
                _msg_lower_r = text.lower()
                _ws_mention_count: dict = {}
                for _pid_m, _pd_m in _all_user_proj_map.items():
                    _pname_m = (_pd_m.get("name") or _pid_m).lower()
                    # Check for project name or alias in the message
                    _aliases_m = [_pname_m, _pid_m.lower()] + [
                        r.split("/")[-1].lower()
                        for r in (_pd_m.get("repos") or {}).values()
                    ]
                    if any(_a in _msg_lower_r for _a in _aliases_m):
                        _wid_m = _pd_m.get("workspace_id", "default")
                        _ws_mention_count[_wid_m] = _ws_mention_count.get(_wid_m, 0) + 1

                # If one workspace has 2+ projects mentioned -> route to it directly
                _explicit_ws = None
                for _wid_x, _cnt_x in _ws_mention_count.items():
                    if _cnt_x >= 2:
                        _explicit_ws = _wid_x
                        break

                if _explicit_ws and _explicit_ws != current_ws:
                    print(f"[routing] multi-project mention → forcing workspace {current_ws} → {_explicit_ws}")
                    current_ws = _explicit_ws
                    sess.set_meta(phone, "workspace_id", current_ws)
                    _best_ws = current_ws

                # WS is STICKY — only route within current workspace unless explicit switch
                _sticky_proj_map = {
                    pid: _all_user_proj_map[pid]
                    for pid in _user_workspaces.get(current_ws, [])
                    if pid in _all_user_proj_map
                } if not _explicit_ws else {
                    pid: _all_user_proj_map[pid]
                    for pid in _user_workspaces.get(current_ws, [])
                    if pid in _all_user_proj_map
                }

                # 1. Check learned preferences first (fast, no API)
                try:
                    from routing.learner import lookup as _route_lookup
                    _learned = _route_lookup(phone, text)
                    if _learned:
                        _lproj, _lws = _learned
                        # Before accepting: does the learned project belong to current WS?
                        if _lws == current_ws:
                            _best_proj, _best_ws = _lproj, _lws
                            print(f"[routing] using learned preference → {_best_proj}")
                        else:
                            print(f"[routing] learned {_lproj} is in {_lws} ≠ {current_ws} — staying sticky")
                except Exception:
                    pass

                # 2. Fallback: route only between projects of current WS (sticky)
                if _best_proj is None:
                    _best_proj = route_to_project(text, _sticky_proj_map) if len(_sticky_proj_map) > 1 else (next(iter(_sticky_proj_map)) if _sticky_proj_map else None)
                    if _best_proj:
                        _best_ws = current_ws  # sticky — stay in current WS
            else:
                _best_proj = next(iter(_all_user_proj_map))
                _best_ws   = _all_proj_data.get(_best_proj, {}).get("workspace_id", current_ws)

            # None = everything failed -> stay on current
            if _best_proj is None:
                print(f"[routing] all routing failed — keeping current: {current}")
            else:
                if _best_ws != current_ws:
                    print(f"[routing] switching workspace {current_ws} → {_best_ws} (project: {_best_proj})")
                    current_ws = _best_ws
                    sess.set_meta(phone, "workspace_id", current_ws)
                current = _best_proj
                sess.set_project(phone, current)

        else:
            # Multi-workspace without selection -> auto-select without picker
            _ws_data_auto = load_json("workspaces")
            _auto_ws = None
            if "default" in _user_workspaces:
                _auto_ws = "default"
            else:
                _auto_ws = max(_user_workspaces, key=lambda w: len(_user_workspaces[w]))
            current_ws = _auto_ws
            sess.set_meta(phone, "workspace_id", current_ws)
            _auto_pids = {pid: _all_proj_data.get(pid, {})
                          for pid in _user_workspaces.get(current_ws, [])}
            if len(_auto_pids) == 1:
                current = next(iter(_auto_pids))
            elif _auto_pids:
                _routed_auto = route_to_project(text, _auto_pids)
                current = _routed_auto or current or next(iter(_auto_pids))
            else:
                current = next(iter(user_projects))
            sess.set_project(phone, current)

    # ── Pending workspace choice gate ────────────────────────────────
    # This gate runs for ALL messages (digit OR text) when picker is active
    _pending_choice = sess.get_meta(phone, "pending_ws_choice")
    if _pending_choice and not _is_cmd:
        try:
            _wc_map = json.loads(_pending_choice)   # {"1": "default", "2": "acme_media", "3": "__auto__"}
            chosen_wid = None

            if _is_digit:
                chosen_wid = _wc_map.get(text.strip())
            else:
                # Accept workspace name as text (e.g. "Acme Media", "acme-org")
                _ws_all = load_json("workspaces")
                _q = text.strip().lower().replace(" ","").replace("-","").replace("_","")
                for _wid_c, _ws_c in _ws_all.items():
                    _wn = _ws_c.get("name","").lower().replace(" ","").replace("-","").replace("_","")
                    if _q == _wn or _q == _wid_c.replace("_","") or _q in _wn:
                        if _wid_c in _wc_map.values():
                            chosen_wid = _wid_c
                            break

            if not chosen_wid:
                # Re-show picker — don't let this message fall through
                _ws_all2 = load_json("workspaces")
                lines = [t("choose_workspace_q", lang) + "\n"]
                for _n, _w in sorted(_wc_map.items()):
                    _label = _ws_all2.get(_w, {}).get("name", _w) if _w != "__auto__" else "🤷 I don't know — Search automatically"
                    lines.append(f"{_n}. *{_label}*")
                return {"reply": "\n".join(lines)}

            # "I don't know" option - smart search across all projects
            if chosen_wid == "__auto__":
                sess.set_meta(phone, "pending_ws_choice", None)
                original_msg_auto = sess.get_meta(phone, "pending_msg") or text
                sess.set_meta(phone, "pending_msg", None)

                # Collect all workspace and project info to help the router
                _all_pd_auto  = load_json("projects")
                _all_ws_auto  = load_json("workspaces")
                _user_pids_auto = get_user_projects(phone)

                # Read CLAUDE.md for all workspaces to provide better context
                _ws_context = []
                # Bug #56: workspace files migrated to PostgreSQL per memory
                # project_workspace_store_migration.md (Phase 5 = DB only).
                # This branch still reads CLAUDE.md from the local FS, which
                # is stale post-migration AND can leak across tenants since
                # there's no tenant filter on the path. TODO: replace with
                # db.workspace_files lookup filtered by tenant_id; until then,
                # the read is best-effort (file usually missing) and is gated
                # by os.path.exists so it can't crash.
                _data_path_auto = os.getenv("DATA_PATH", os.path.expanduser("~/.squadcode/data"))
                for _wid_auto in set(_all_pd_auto.get(p, {}).get("workspace_id", "") for p in _user_pids_auto):
                    _claude_path = os.path.join(_data_path_auto, f"workspace_{_wid_auto}_claude.md")
                    if os.path.exists(_claude_path):
                        # Bug #36: use context manager so the FD closes
                        # promptly instead of waiting for GC.
                        try:
                            with open(_claude_path, "r", encoding="utf-8") as _ws_f:
                                _ws_context.append(_ws_f.read()[:800])
                        except Exception:
                            pass

                # Build a context-rich project map
                _auto_proj_map = {}
                for _pid_a in _user_pids_auto:
                    _pd_a = _all_pd_auto.get(_pid_a, {})
                    _wid_a = _pd_a.get("workspace_id", "")
                    _ws_name_a = _all_ws_auto.get(_wid_a, {}).get("name", _wid_a)
                    _auto_proj_map[_pid_a] = {
                        **_pd_a,
                        "description": f"[{_ws_name_a}] " + (_pd_a.get("description") or "")
                    }

                # route_to_project across all projects with context
                _chosen_auto = route_to_project(
                    original_msg_auto + "\n\nContext:\n" + "\n---\n".join(_ws_context),
                    _auto_proj_map
                )

                _chosen_ws_auto = _all_pd_auto.get(_chosen_auto, {}).get("workspace_id", "default")
                _chosen_name_auto = _all_pd_auto.get(_chosen_auto, {}).get("name", _chosen_auto)
                _chosen_ws_name_auto = _all_ws_auto.get(_chosen_ws_auto, {}).get("name", _chosen_ws_auto)

                sess.set_meta(phone, "workspace_id", _chosen_ws_auto)
                sess.set_project(phone, _chosen_auto)
                current_ws = _chosen_ws_auto
                current    = _chosen_auto

                await wa_send(phone,
                    f"🔍 Based on indexing, this issue is in:\n"
                    f"🗂️ *{_chosen_ws_name_auto}* → 📂 *{_chosen_name_auto}*\n\n"
                    f"_Send ❌ if incorrect_",
                    channel=channel, chat_id=chat_id or phone)

                if original_msg_auto:
                    text      = original_msg_auto
                    _is_digit = False
                    _is_cmd   = False
                else:
                    return {"reply": None}

            else:
                # Workspace chosen normally — set session and process original message
                sess.set_meta(phone, "workspace_id",      chosen_wid)
                sess.set_meta(phone, "pending_ws_choice", None)
                current_ws = chosen_wid

                original_msg = sess.get_meta(phone, "pending_msg") or ""
                sess.set_meta(phone, "pending_msg", None)

                _ws_data3    = load_json("workspaces")
                _ws_name3    = _ws_data3.get(chosen_wid, {}).get("name", chosen_wid)
                _ws_projs3   = get_workspace_projects(chosen_wid)
                _user_pids3  = [p for p in _ws_projs3 if p in user_projects]
                _all_pd3     = load_json("projects")

                if not _user_pids3:
                    sess.set_meta(phone, "workspace_id", None)
                    return {"reply": f"⚠️ No projects in *{_ws_name3}*"}

                # Route project within workspace + show project picker if multiple
                if len(_user_pids3) == 1:
                    chosen_pid = _user_pids3[0]
                    sess.set_project(phone, chosen_pid)
                    current = chosen_pid
                else:
                    # Show project picker within the selected workspace
                    _pmap3 = {p: _all_pd3.get(p, {}) for p in _user_pids3}
                    _proj_lines3 = [f"📂 *Choose the project in {_ws_name3}:*\n"]
                    _pmap3_idx = {}
                    for _i3, _pid3 in enumerate(sorted(_pmap3.keys()), 1):
                        _pname3 = _pmap3[_pid3].get("name", _pid3)
                        _proj_lines3.append(f"{_i3}. *{_pname3}*")
                        _pmap3_idx[str(_i3)] = _pid3
                    # "I don't know" option within the workspace
                    _dk3 = str(len(_pmap3_idx) + 1)
                    _pmap3_idx[_dk3] = "__auto_in_ws__" + chosen_wid
                    _proj_lines3.append(f"{_dk3}. *🤷 I don't know*")
                    _proj_lines3.append("\nChoose a number:")
                    sess.set_meta(phone, "pending_proj_choice", json.dumps(_pmap3_idx))
                    # always save pending_msg — if original_msg empty use current text as fallback
                    sess.set_meta(phone, "pending_msg", original_msg or text)
                    return {"reply": "\n".join(_proj_lines3)}

                if original_msg:
                    text      = original_msg
                    _is_digit = False
                    _is_cmd   = False
                else:
                    return {"reply": f"✅ *{_ws_name3}* — Ready!\nWhat's the issue?"}

        except Exception as _e:
            print(f"[ws_choice] error: {_e}")
            sess.set_meta(phone, "pending_ws_choice", None)
            sess.set_meta(phone, "pending_msg", None)

    # ── Pending project choice gate (after preflight ❌ rejection) ───
    _pending_proj_choice = sess.get_meta(phone, "pending_proj_choice")
    if _pending_proj_choice and not _is_cmd:
        try:
            _pc_map = json.loads(_pending_proj_choice)   # {"1": "frontend", "2": "backend", "3": "__auto__"}
            chosen_pid2 = None
            chosen_pids2 = []  # multi-select

            if _is_multi_digit:
                # Multi-selection: "1,2,3"
                for _mn in _multi_nums:
                    _pid_m2 = _pc_map.get(_mn)
                    if _pid_m2 and not _pid_m2.startswith("__"):
                        chosen_pids2.append(_pid_m2)
            elif _is_digit:
                chosen_pid2 = _pc_map.get(text.strip())
            else:
                # Accept project name as text
                _all_pd_pc = load_json("projects")
                _q_pc = text.strip().lower().replace(" ","").replace("-","").replace("_","")
                for _pid_pc, _pd_pc in _all_pd_pc.items():
                    _pn_pc = _pd_pc.get("name","").lower().replace(" ","").replace("-","").replace("_","")
                    if _q_pc in (_pid_pc.lower(), _pn_pc) or _q_pc in _pn_pc:
                        if _pid_pc in _pc_map.values():
                            chosen_pid2 = _pid_pc
                            break

            # Multi-project selection → cross-project flow
            if chosen_pids2:
                sess.set_meta(phone, "pending_proj_choice", None)
                _orig_msg_multi = sess.get_meta(phone, "pending_msg") or ""
                sess.set_meta(phone, "pending_msg", None)
                # If task was lost (pending_msg was None) -> ask to resend
                if not _orig_msg_multi or _orig_msg_multi.strip() == text.strip():
                    return {"reply": "⚠️ Original task was lost — please send the issue again and then select the projects."}
                _all_pd_multi = load_json("projects")
                _ws_multi = _all_pd_multi.get(chosen_pids2[0], {}).get("workspace_id", current_ws)
                sess.set_meta(phone, "workspace_id", _ws_multi)
                current_ws = _ws_multi

                # Run the cross-project flow directly
                _ws_projs_multi = {pid: _all_pd_multi.get(pid, {}) for pid in chosen_pids2}
                _all_ws_multi = load_json("workspaces")
                _ws_name_multi = _all_ws_multi.get(_ws_multi, {}).get("name", _ws_multi)

                from agent.cross_project import format_checklist_msg, plan_cross_project
                _cp_items_m = await plan_cross_project(
                    task=_orig_msg_multi,
                    project_ids=chosen_pids2,
                    projects=_ws_projs_multi,
                )
                if _cp_items_m:
                    sess.set_meta(phone, "pending_cp_plan", {
                        "task": _orig_msg_multi,
                        "items": _cp_items_m,
                        "workspace_name": _ws_name_multi,
                        "project_ids": chosen_pids2,
                    })
                    plan_msg = format_checklist_msg(_cp_items_m, _orig_msg_multi, _ws_name_multi)
                    return {"reply": plan_msg}
                else:
                    return {"reply": "⚠️ Could not build a plan for the selected projects. Please try again."}

            if not chosen_pid2:
                # Re-show picker
                _all_pd_pc2 = load_json("projects")
                lines = ["📂 *Choose a project number:*\n"]
                for _n_pc, _p_pc in sorted(_pc_map.items()):
                    _lbl = _all_pd_pc2.get(_p_pc,{}).get("name",_p_pc) if not _p_pc.startswith("__") else "🤷 I don't know"
                    lines.append(f"{_n_pc}. *{_lbl}*")
                return {"reply": "\n".join(lines)}

            # "I don't know" option within a specific workspace
            if chosen_pid2 == "__auto__" or (chosen_pid2 and chosen_pid2.startswith("__auto_in_ws__")):
                _target_ws_auto2 = chosen_pid2.replace("__auto_in_ws__","") if "__auto_in_ws__" in (chosen_pid2 or "") else None
                sess.set_meta(phone, "pending_proj_choice", None)
                _orig_msg_auto2  = sess.get_meta(phone, "pending_msg") or text
                sess.set_meta(phone, "pending_msg", None)
                _all_pd_a2       = load_json("projects")
                _all_ws_a2       = load_json("workspaces")
                # Available projects within the specified workspace (or all projects)
                _cands_a2 = [p for p in get_user_projects(phone)
                             if not _target_ws_auto2 or _all_pd_a2.get(p,{}).get("workspace_id")==_target_ws_auto2]
                # Read CLAUDE.md for context
                _dp_a2 = os.getenv("DATA_PATH", os.path.expanduser("~/.squadcode/data"))
                _ctx_a2 = []
                for _wid_a2 in set(_all_pd_a2.get(p,{}).get("workspace_id","") for p in _cands_a2):
                    _cp_a2 = os.path.join(_dp_a2, f"workspace_{_wid_a2}_claude.md")
                    if os.path.exists(_cp_a2): _ctx_a2.append(open(_cp_a2).read()[:800])
                _pmap_a2 = {p: {**_all_pd_a2.get(p,{}),
                    "description": f"[{_all_ws_a2.get(_all_pd_a2.get(p,{}).get('workspace_id',''),{}).get('name','')}] "
                                   + (_all_pd_a2.get(p,{}).get("description") or "")}
                    for p in _cands_a2}
                _chosen_a2 = route_to_project(
                    _orig_msg_auto2 + ("\n\nContext:\n" + "\n---\n".join(_ctx_a2) if _ctx_a2 else ""),
                    _pmap_a2) if len(_pmap_a2) > 1 else (next(iter(_pmap_a2)) if _pmap_a2 else None)
                if not _chosen_a2:
                    return {"reply": "⚠️ Could not determine the project. Please send the request again."}
                _pd_a2      = _all_pd_a2.get(_chosen_a2, {})
                _ws_id_a2   = _pd_a2.get("workspace_id","default")
                _pname_a2   = _pd_a2.get("name", _chosen_a2)
                _ws_name_a2 = _all_ws_a2.get(_ws_id_a2,{}).get("name", _ws_id_a2)
                sess.set_meta(phone, "workspace_id", _ws_id_a2)
                sess.set_project(phone, _chosen_a2)
                current_ws = _ws_id_a2
                current    = _chosen_a2
                # Learn from "I don't know" selection - system chose, user confirmed
                try:
                    from routing.learner import learn as _route_learn
                    if _orig_msg_auto2:
                        _route_learn(phone, _orig_msg_auto2, _chosen_a2, _ws_id_a2)
                except Exception: pass
                await wa_send(phone,
                    f"🔍 Based on indexing:\n🗂️ *{_ws_name_a2}* → 📂 *{_pname_a2}*\n\n_Send ❌ if incorrect_",
                    channel=channel, chat_id=chat_id or phone)
                if _orig_msg_auto2:
                    text = _orig_msg_auto2; _is_digit = False; _is_cmd = False
                else:
                    return {"reply": None}

            else:
                # Project chosen normally
                sess.set_project(phone, chosen_pid2)
                current = chosen_pid2
                _chosen_proj_data = load_json("projects").get(chosen_pid2, {})
                _chosen_ws = _chosen_proj_data.get("workspace_id", "default")
                sess.set_meta(phone, "workspace_id", _chosen_ws)
                sess.set_meta(phone, "pending_proj_choice", None)

                original_msg2 = sess.get_meta(phone, "pending_msg") or ""
                sess.set_meta(phone, "pending_msg", None)

                # Learn from manual correction
                _learn_text = original_msg2 or text
                if _learn_text:
                    try:
                        from routing.learner import learn as _route_learn
                        _route_learn(phone, _learn_text, chosen_pid2, _chosen_ws)
                    except Exception: pass

                if original_msg2:
                    text      = original_msg2
                    _is_digit = False
                    _is_cmd   = False
                else:
                    _pname_pc = _chosen_proj_data.get("name", chosen_pid2)
                    return {"reply": f"✅ *{_pname_pc}* — Ready!\nWhat's the issue?"}

        except Exception as _e:
            print(f"[proj_choice] error: {_e}")
            sess.set_meta(phone, "pending_proj_choice", None)
            sess.set_meta(phone, "pending_msg", None)

    if all_workspaces and (_is_cmd or _is_digit):
        accessible_ws = {}
        for wid, w in all_workspaces.items():
            ws_pids = set(get_workspace_projects(wid).keys())
            if any(pid in ws_pids for pid in user_projects):
                accessible_ws[wid] = w

        if not accessible_ws:
            return {"reply": t("no_projects", lang)}

        # Auto-select if there's only one workspace
        if not current_ws and len(accessible_ws) == 1:
            auto_wid = list(accessible_ws.keys())[0]
            sess.set_meta(phone, "workspace_id", auto_wid)
            current_ws = auto_wid

        # Validate the saved workspace
        if current_ws and current_ws not in all_workspaces:
            current_ws = None
            current    = None
            sess.set_project(phone, None)
            sess.set_meta(phone, "workspace_id", None)

        def _ws_list_msg(note: str = ""):
            lines = [t("choose_workspace", lang) + "\n"]
            for i, (wid, w) in enumerate(accessible_ws.items(), 1):
                count = sum(1 for pid in user_projects if get_workspace_projects(wid).get(pid))
                proj_label = t("projects_label", lang)
                if count:
                    # plural: English adds "s", other langs keep same label
                    pl = proj_label + ("s" if lang == "en" and count != 1 else "")
                    lines.append(f"{i}. *{w['name']}* — {count} {pl}")
                else:
                    lines.append(f"{i}. *{w['name']}*")
            if note:
                lines.append(f"\n_{note}_")
            return "\n".join(lines)

        if not current_ws:
            # /switch or /workspace(s) re-shows the list without error
            if text.lower() in ("/switch", "/workspace", "/workspaces"):
                sess.clear_session(phone)
                return {"reply": _ws_list_msg()}

            # Only numbers from the list - anything else returns the list
            if text.isdigit():
                idx  = int(text) - 1
                wids = list(accessible_ws.keys())
                if 0 <= idx < len(wids):
                    chosen_wid = wids[idx]
                    ws_name    = accessible_ws[chosen_wid]["name"]
                    ws_projs   = get_workspace_projects(chosen_wid)
                    # User's projects in this workspace only
                    user_ws_pids = [pid for pid in ws_projs if pid in user_projects]

                    if not user_ws_pids:
                        return {"reply": t("no_projects_in_ws", lang, ws_name=ws_name)}

                    # Save the workspace
                    sess.set_meta(phone, "workspace_id", chosen_wid)
                    current_ws = chosen_wid

                    if len(user_ws_pids) == 1:
                        # Single project - select it automatically without showing list
                        only_pid  = user_ws_pids[0]
                        proj_name = ws_projs[only_pid]["name"]
                        sess.set_project(phone, only_pid)
                        # auto-index if not indexed before
                        if not get_index_status(only_pid):
                            proj_full = load_json("projects").get(only_pid, ws_projs[only_pid])
                            asyncio.create_task(_index_and_notify(phone, only_pid, proj_full))
                            return {"reply": t("project_selected", lang, name=proj_name) + "\n\n🔍 _Indexing codebase in the background..._"}
                        return {"reply": t("project_selected", lang, name=proj_name)}
                    else:
                        # More than one project - show selection list
                        sess.set_project(phone, None)
                        current = None
                        projects_data = load_json("projects")
                        lines = [f"✅ *{ws_name}*\n", t("choose_project", lang) + "\n"]
                        for j, pid in enumerate(user_ws_pids, 1):
                            p = projects_data.get(pid, ws_projs.get(pid, {}))
                            repos_count = len(p.get("repos", {}))
                            lines.append(f"{j}. *{p.get('name', pid)}* — {repos_count} repo(s)")
                        return {"reply": "\n".join(lines)}

            return {"reply": _ws_list_msg(t("send_number_only", lang))}

        # Filter projects by workspace - exclusively
        ws_project_ids = set(get_workspace_projects(current_ws).keys())
        user_projects  = {pid: role for pid, role in user_projects.items() if pid in ws_project_ids}
        if not user_projects:
            ws_name = all_workspaces[current_ws]["name"]
            return {"reply": t("no_projects_in_ws", lang, ws_name=ws_name)}

    # Phase 2: digit-based project picker (only after /switch flow)
    if not current and _is_digit and current_ws:
        ws_project_ids = set(get_workspace_projects(current_ws).keys())
        pids           = [pid for pid in user_projects if pid in ws_project_ids]
        projects_data  = load_json("projects")
        idx            = int(text.strip()) - 1
        if 0 <= idx < len(pids):
            current = pids[idx]
            sess.set_project(phone, current)
            proj_name = projects_data.get(current, {}).get("name", current)
            # continue silently — fall through to agent
        else:
            lines = [t("choose_project", lang) + "\n"]
            for j, pid in enumerate(pids, 1):
                p = projects_data.get(pid, {})
                lines.append(f"{j}. *{p.get('name', pid)}* — {len(p.get('repos',{}))} repo(s)")
            return {"reply": "\n".join(lines)}

    # After workspace + project selection: all commands and messages work

    # Language commands
    if text.lower() in ("/lang", "/language", "/dil", "/langue", "/sprache", "/idioma"):
        # Build numbered list and store the map
        _lang_items = list(SUPPORTED_LANGS.items())  # [(code, name), ...]
        _lang_map   = {str(i+1): code for i, (code, _) in enumerate(_lang_items)}
        _lang_lines = [t("lang_menu", lang, list="").rstrip() + "\n"]
        for i, (code, name) in enumerate(_lang_items, 1):
            _lang_lines.append(f"{i}. {name} ({code})")
        _lang_lines.append(f"\n{t('send_lang_number', lang, default='Send the language number')}")
        sess.set_meta(phone, "pending_lang_choice", json.dumps(_lang_map))
        return {"reply": "\n".join(_lang_lines)}

    # Pending lang choice gate - before any routing
    _pending_lang = sess.get_meta(phone, "pending_lang_choice")
    if _pending_lang and _is_digit:
        try:
            _lc_map = json.loads(_pending_lang)
            chosen_lang_code = _lc_map.get(text.strip())
            if chosen_lang_code and chosen_lang_code in SUPPORTED_LANGS:
                set_user_lang(phone, chosen_lang_code)
                lang = chosen_lang_code
                sess.set_meta(phone, "pending_lang_choice", None)
                return {"reply": t("lang_changed", lang, lang_name=SUPPORTED_LANGS[chosen_lang_code])}
            else:
                # Invalid number - re-show list
                _lc_map2 = json.loads(_pending_lang)
                lines = [f"1-{len(_lc_map2)} :Choose a number\n"]
                for _n2, _c2 in sorted(_lc_map2.items()):
                    lines.append(f"{_n2}. {SUPPORTED_LANGS.get(_c2, _c2)} ({_c2})")
                return {"reply": "\n".join(lines)}
        except Exception:
            sess.set_meta(phone, "pending_lang_choice", None)

    if len(text.strip()) in (2, 3) and text.strip().lower() in SUPPORTED_LANGS:
        chosen = text.strip().lower()
        set_user_lang(phone, chosen)
        lang = chosen
        return {"reply": t("lang_changed", lang, lang_name=SUPPORTED_LANGS[chosen])}

    # Switch project / workspace
    if text.lower() in ("/switch", "/workspaces", "/sw"):
        sess.clear_session(phone)  # clears meta + project + history
        if all_workspaces:
            _all_user_projs = get_user_projects(phone)  # fresh unfiltered
            _wlines = [t("choose_workspace", lang) + "\n"]
            for _i, (_wid, _w) in enumerate(all_workspaces.items(), 1):
                _ws_pids = set(get_workspace_projects(_wid).keys())
                _cnt = sum(1 for p in _all_user_projs if p in _ws_pids)
                _pl = t("projects_label", lang) + ("s" if lang == "en" and _cnt != 1 else "")
                _wlines.append(f"{_i}. *{_w['name']}*" + (f" — {_cnt} {_pl}" if _cnt else ""))
            return {"reply": "\n".join(_wlines)}
        return {"reply": t("session_reset", lang)}

    # /index — reindex current project (no picker needed, context already set)
    if text.lower().strip() == "/index":
        projects = load_json("projects")
        project  = projects.get(current)
        if not project:
            return {"reply": "❌ Project not found"}
        asyncio.create_task(_index_and_notify(phone, current, project))
        return {"reply": f"🔍 Reindexing *{project['name']}*...\nYou'll get a message when it's done ✅"}

    # /status — show ALL projects in current workspace + their index status
    # /check — comprehensive health check with autofix hints
    # /jira — admin: manual poll + show recent tickets
    if text.lower().strip() in ("/jira", "/jira poll") and is_admin(phone):
        async def _do_jira_cmd():
            try:
                from proactive.jira_poller import POLL_INTERVAL_MINUTES, get_seen_tickets
                from proactive.jira_poller import poll_now as _poll_now
                from webhooks.integrations import _load as _int_load

                # Check if any Jira integrations configured
                cfg = _int_load()
                jira_cfgs = cfg.get("jira", {})

                if not jira_cfgs:
                    await wa_send(phone,
                        "⚠️ *No Jira integration connected*\n\n"
                        "Connect Jira from the admin panel:\n"
                        f"🌐 {(os.getenv('ADMIN_URL') or os.getenv('APP_URL') or 'http://localhost:8080').rstrip('/')}/integrations",
                        channel=channel, chat_id=chat_id or phone
                    )
                    return

                # Manual poll
                result = await _poll_now()
                recent = get_seen_tickets(10)

                lines = [
                    "🎫 *Jira Beat*",
                    f"📡 {len(jira_cfgs)} project connected — checks every {POLL_INTERVAL_MINUTES} minutes",
                    "",
                    "*Last 10 tickets:*",
                ]
                if not recent:
                    lines.append("_No tickets yet_")
                else:
                    status_emoji = {
                        "queued": "⏳", "analyzing": "🔍",
                        "fix_proposed": "✅", "analysis_sent": "💬",
                        "skipped": "⏭️", "error_no_project": "❌",
                    }
                    for _tkt in recent:
                        e = status_emoji.get(_tkt["status"], "•")
                        lines.append(f"{e} `{_tkt['ticket_id']}` — {_tkt['status']}")

                lines += ["", "💡 /jira poll for immediate manual check"]
                await wa_send(phone, "\n".join(lines), channel=channel, chat_id=chat_id or phone)
            except Exception as e:
                await wa_send(phone, f"❌ Error: {str(e)[:200]}", channel=channel, chat_id=chat_id or phone)

        asyncio.create_task(_do_jira_cmd())
        return {"reply": None}

    # ── /mode command ────────────────────────────────────────────────
    if text.lower().startswith("/mode"):
        from settings.user_settings import get_mode, set_mode
        parts = text.strip().split()
        if len(parts) == 1:
            cur = get_mode(phone)
            return {"reply": (
                f"*Current mode:* `{cur}`\n\n"
                f"* `/mode autopilot` - Agent does everything and creates PR automatically\n"
                f"* `/mode collaborate` - Interact with agent step by step"
            )}
        mode = parts[1].lower()
        if set_mode(phone, mode):
            emoji = "🚀" if mode == "autopilot" else "🤝"
            desc  = ("Agent works automatically and creates PR - final confirmation only"
                     if mode == "autopilot" else
                     "Follow with agent step by step - analyze -> execute -> PR")
            return {"reply": f"{emoji} *Switched to `{mode}`*\n_{desc}_"}
        return {"reply": "Available modes: `autopilot` or `collaborate`"}

    # ── /setting command ──────────────────────────────────────────────
    if text.lower().startswith("/setting"):
        from settings.user_settings import get_mode, get_workspace_mode, set_workspace_mode
        parts = text.strip().split()
        if len(parts) == 1:
            cur_ws_mode = get_workspace_mode(phone)
            cur_mode    = get_mode(phone)
            return {"reply": (
                f"⚙️ *Current Settings:*\n\n"
                f"• `workspace_mode`: `{cur_ws_mode}`\n"
                f"  - `per_task` — asks about workspace after each ticket\n"
                f"  - `manual` — workspace stays fixed until you change it with /sw\n\n"
                f"• `mode`: `{cur_mode}`\n"
                f"  - `autopilot` | `collaborate`\n\n"
                f"To change: `/setting workspace_mode per_task`"
            )}
        if len(parts) >= 3 and parts[1].lower() == "workspace_mode":
            new_wm = parts[2].lower()
            if set_workspace_mode(phone, new_wm):
                desc = ("asks about workspace after each ticket closes" if new_wm == "per_task"
                        else "workspace stays fixed until you change it with /sw")
                return {"reply": f"✅ *workspace_mode* → `{new_wm}`\n_{desc}_"}
            return {"reply": "❌ Available values: `per_task` or `manual`"}
        return {"reply": "❌ Example: `/setting workspace_mode per_task`"}

    # Pending PR merge check - moment you send a message after PR
    _pending_pr_url  = sess.get_meta(phone, "pending_pr_url")
    if _pending_pr_url and not _is_cmd:
        try:
            import httpx as _hx
            _gh_token = get_github_token()
            # Extract repo from URL: https://github.com/ORG/REPO/pull/N
            _pr_parts = _pending_pr_url.rstrip("/").split("/")
            _pr_num   = _pr_parts[-1]
            _pr_repo  = f"{_pr_parts[-4]}/{_pr_parts[-3]}"
            async with _hx.AsyncClient(timeout=8) as _ghc:
                _pr_resp = await _ghc.get(
                    f"https://api.github.com/repos/{_pr_repo}/pulls/{_pr_num}",
                    headers={"Authorization": f"token {_gh_token}"}
                )
            if _pr_resp.status_code == 200:
                _pr_data = _pr_resp.json()
                if _pr_data.get("merged"):
                    # Merged! Clear pending + request feedback
                    sess.set_meta(phone, "pending_pr_url", None)
                    sess.set_meta(phone, "pending_pr_repo", None)
                    sess.set_meta(phone, "pending_pr_text", None)
                    sess.set_meta(phone, "pending_pr_project", None)
                    _merged_by = _pr_data.get("merged_by", {}).get("login", "")
                    _pr_title  = _pr_data.get("title", "")
                    _merge_msg = (
                        f"✅ *Ticket Closed!*\n\n"
                        f"🔀 _{_pr_title}_\n"
                        f"Code merged to `main` successfully 🎉\n\n"
                        f"━━━━━━━━━━━━━━━\n"
                        f"⭐ *How was your experience?*\n"
                        f"Rate me from 1 to 5\n"
                        f"1️⃣ Bad  2️⃣ Fair  3️⃣ Good  4️⃣ Great  5️⃣ Excellent"
                    )
                    sess.set_meta(phone, "pending_rating_task", _pending_pr_url)
                    return {"reply": _merge_msg}
        except Exception as _pce:
            print(f"[pr_check] error: {_pce}")

    # ── Rating handler (post-merge feedback) ─────────────────────────
    _pending_rating = sess.get_meta(phone, "pending_rating_task")
    if _pending_rating:
        rating_val = text.strip()
        valid_ratings = {"1","2","3","4","5","⭐","⭐⭐","⭐⭐⭐","⭐⭐⭐⭐","⭐⭐⭐⭐⭐"}
        numeric = ''.join(c for c in rating_val if c.isdigit())
        if numeric and 1 <= int(numeric) <= 5:
            score = int(numeric)
        elif rating_val.count("⭐") in range(1,6):
            score = rating_val.count("⭐")
        else:
            score = None

        if score:
            sess.set_meta(phone, "pending_rating_task", None)
            sess.clear_session(phone)  # workspace_mode handled inside clear_session
            stars = "⭐" * score
            thank_key = "rating_thanks_great" if score >= 4 else "rating_thanks_ok" if score >= 3 else "rating_thanks_bad"
            return {"reply": f"{stars} {t(thank_key, lang)}\n\n{t('rating_session_closed', lang)}"}
        else:
            return {"reply": t("rating_prompt", lang)}

    # ── Collaborate stage handler ─────────────────────────────────────
    _collab_stage = sess.get_meta(phone, "collab_stage")
    if _collab_stage:
        _collab_proj  = sess.get_meta(phone, "collab_project")
        _collab_text  = sess.get_meta(phone, "collab_text")
        _collab_analysis = sess.get_meta(phone, "collab_analysis")
        _collab_task  = sess.get_meta(phone, "collab_task_id")
        _collab_proj_data = load_json("projects").get(_collab_proj, {})

        if _collab_stage == "executing":
            _exec_out_check   = sess.get_meta(phone, "collab_execute_out")
            _exec_started_at  = sess.get_meta(phone, "collab_exec_started_at") or 0

            if _exec_out_check:
                # Execute finished - race condition fix
                sess.set_meta(phone, "collab_stage", "awaiting_pr")
                _collab_stage = "awaiting_pr"
                # Continue to the awaiting_pr handler below

            elif _time.time() - float(_exec_started_at) > 600:
                # Timeout: more than 10 minutes - consider it failed and clear
                sess.set_meta(phone, "collab_stage",    None)
                sess.set_meta(phone, "collab_analysis", None)
                sess.set_meta(phone, "collab_text",     None)
                sess.set_meta(phone, "collab_exec_started_at", None)
                return {"reply": (
                    "⚠️ Execution timed out (10 minutes).\n"
                    "Session cleared — send the issue again and I'll start right away ⚡"
                )}
            else:
                # Still running - notify user
                _elapsed = int(_time.time() - float(_exec_started_at))
                return {"reply": f"⚙️ Working... ({_elapsed}s) — please wait ⏳"}

        if _collab_stage == "awaiting_execute":
            if text.strip().startswith("✅"):
                # plan_validated → check approval before execution
                _wf_approve_needed = sess.get_meta(phone, "wf_needs_approval")
                _wf_id_for_approve = sess.get_meta(phone, "wf_task_id")
                if _wf_approve_needed and _wf_id_for_approve:
                    # HIGH/CRITICAL risk — need explicit approval at plan_validated stage
                    # NOTE: collaborate.py already recorded EVIDENCE_COLLECTION → ANALYSIS → PLAN_BUILT
                    # We only need to add PLAN_VALIDATED → AWAITING_APPROVAL here
                    _wf_ap = get_machine(phone)
                    _wf_ap_cur = (_wf_ap.get_task(_wf_id_for_approve) or {}).get("state", "")
                    # Only advance from PLAN_BUILT; if already further, don't backtrack
                    if _wf_ap_cur == State.PLAN_BUILT.value:
                        _wf_ap.advance(_wf_id_for_approve, State.PLAN_VALIDATED, reason="User reviewed plan")
                        _wf_ap.advance(_wf_id_for_approve, State.AWAITING_APPROVAL, reason="High-risk: approval required before execution")
                    elif _wf_ap_cur not in (State.AWAITING_APPROVAL.value, State.EXECUTION.value):
                        # Fallback: force correct states if something unexpected
                        _wf_ap.advance(_wf_id_for_approve, State.PLAN_VALIDATED, reason="User reviewed plan (fallback)")
                        _wf_ap.advance(_wf_id_for_approve, State.AWAITING_APPROVAL, reason="High-risk: approval required")
                    _wf_ap_task  = _wf_ap.get_task(_wf_id_for_approve)
                    _wf_ap_badge = _wf_ap.risk_badge(_wf_id_for_approve)
                    _wf_ap_type  = _wf_ap_task.get("task_type", "") if _wf_ap_task else ""
                    _wf_ap_proj_id = _wf_ap_task.get("project_id", "") if _wf_ap_task else (_pf_proj or "")
                    _wf_ap_proj_name = load_json("projects").get(_wf_ap_proj_id, {}).get("name", _wf_ap_proj_id)
                    sess.set_meta(phone, "wf_needs_approval", False)  # consumed
                    sess.set_meta(phone, "pending_wf_approval", {
                        "task_id":      _wf_id_for_approve,
                        "risk":         _wf_ap_task.get("risk_level", "high") if _wf_ap_task else "high",
                        "badge":        _wf_ap_badge,
                        "task_type":    _wf_ap_type,
                        "project_id":   _wf_ap_proj_id,
                        "project_name": _wf_ap_proj_name,
                        "summary":      (_pf_text or "")[:120],
                        "context":      "collab_execute",
                        "cp_data":      None,
                    })
                    # Restore collab state so after approval ✅ it continues
                    sess.set_meta(phone, "collab_stage", "awaiting_execute")

                    # ── Approval routing: technical reporter → self, non-tech → admin ──
                    from workflow.approval_routing import format_approval_msg_for_target, get_approval_target
                    _reporter_role = get_role(phone, _pf_proj or "") or "feature_enabler"
                    _all_admins    = [p for p in load_json("users") if load_json("users").get(p, {}).get("role") in ("super_admin", "owner") and p != phone]
                    _ap_target     = get_approval_target(
                        reporter_phone=phone,
                        reporter_role=_reporter_role,
                        admin_phones=_all_admins,
                    )
                    _ap_msg = format_approval_msg_for_target(
                        target=_ap_target,
                        task_id=_wf_id_for_approve,
                        problem_summary=_pf_text or "Code change request",
                        reporter_phone=phone,
                        reporter_role=_reporter_role,
                        plan_summary=_wf_ap_badge,
                    )
                    sess.set_meta(phone, "wf_approval_target_phone", _ap_target.phone)

                    # If admin is approver → store pending_wf_approval in ADMIN's session
                    # so their ✅/❌ triggers the handler with the right context
                    _approval_payload = {
                        "task_id":        _wf_id_for_approve,
                        "risk":           _wf_ap_task.get("risk_level", "high") if _wf_ap_task else "high",
                        "badge":          _wf_ap_badge,
                        "task_type":      _wf_ap_type,
                        "project_id":     _wf_ap_proj_id,
                        "project_name":   _wf_ap_proj_name,
                        "summary":        (_pf_text or "")[:120],
                        "context":        "collab_execute",
                        "cp_data":        None,
                        "reporter_phone": phone,
                    }
                    if not _ap_target.is_reporter:
                        # Store in admin's session
                        sess.set_meta(_ap_target.phone, "pending_wf_approval", _approval_payload)
                        # Clear from reporter's session (they are NOT the approver)
                        sess.set_meta(phone, "pending_wf_approval", None)
                        await wa_send(phone,
                            "⏳ Plan ready — approval request sent to admin.",
                            channel=channel, chat_id=chat_id or phone)
                    # else: technical reporter → pending_wf_approval already set above for their session

                    await wa_send(_ap_target.phone, _ap_msg, channel=channel, chat_id=_ap_target.phone)
                    return {"reply": None}

                # LOW/MEDIUM or already approved → proceed to execution
                # State: PLAN_BUILT → PLAN_VALIDATED → EXECUTION
                _wf_exec_id = sess.get_meta(phone, "wf_task_id")
                if _wf_exec_id:
                    try:
                        _wf_exec_m = get_machine(phone)
                        _wf_exec_cur = (_wf_exec_m.get_task(_wf_exec_id) or {}).get("state", "")
                        if _wf_exec_cur == State.PLAN_BUILT.value:
                            _wf_exec_m.advance(_wf_exec_id, State.PLAN_VALIDATED,
                                               reason="User approved plan — starting execution")
                            _wf_exec_m.advance(_wf_exec_id, State.EXECUTION,
                                               reason="Execution started")
                        elif _wf_exec_cur == State.PLAN_VALIDATED.value:
                            _wf_exec_m.advance(_wf_exec_id, State.EXECUTION,
                                               reason="Execution started after approval")
                    except Exception as _wf_exec_err:
                        print(f"[collab_execute] state error (non-blocking): {_wf_exec_err}")
                sess.set_meta(phone, "collab_stage", "executing")
                sess.set_meta(phone, "collab_exec_started_at", str(_time.time()))
                await wa_send(phone, t("collab_executing", lang),
                              channel=channel, chat_id=chat_id or phone)
                from agent.collaborate import run_collaborate_execute
                asyncio.create_task(run_collaborate_execute(
                    phone=phone,
                    project_id=_collab_proj,
                    project=_collab_proj_data,
                    history=history,
                    lang=lang,
                    wa_send=wa_send,
                    channel=channel,
                    chat_id=chat_id or phone,
                    task_id=_collab_task or "",
                    analysis_text=_collab_analysis or "",
                    original_text=_collab_text or "",
                ))
                return {"reply": None}
            elif text.strip().startswith("❌"):
                feedback = text[1:].strip() or text[2:].strip() if len(text) > 1 else ""
                if feedback:
                    # With clarification - reanalyze with the correction
                    _updated_text = f"{_collab_text or ''}\n\n[User correction]: {feedback}"
                    sess.set_meta(phone, "collab_text", _updated_text)
                    sess.set_meta(phone, "collab_stage", "executing")
                    sess.set_meta(phone, "collab_exec_started_at", str(_time.time()))
                    await wa_typing(phone, typing=True, channel=channel)
                    from agent.collaborate import run_collaborate_analysis
                    asyncio.create_task(run_collaborate_analysis(
                        phone=phone, text=_updated_text,
                        project_id=_collab_proj, project=_collab_proj_data,
                        history=history, lang=lang,
                        wa_send=wa_send, channel=channel,
                        chat_id=chat_id or phone, task_id=_collab_task or "",
                    ))
                    return {"reply": None}
                # Without clarification - ask where the error is (don't clear session)
                sess.set_meta(phone, "collab_stage", "awaiting_feedback")
                return {"reply": (
                    "🤔 What exactly is wrong in the analysis?\n\n"
                    "Tell me:\n"
                    "• What was analyzed incorrectly\n"
                    "• What the correct requirement is\n\n"
                    "_Example: \"The price is not discounted, $49 is the original price\"_"
                )}
            else:
                # Normal message (clarification without ❌) - reanalyze with clarification
                _clarification = text.strip()
                _updated_text = f"{_collab_text or ''}\n\nClarification: {_clarification}"
                sess.set_meta(phone, "collab_text", _updated_text)
                sess.set_meta(phone, "collab_stage", "executing")
                sess.set_meta(phone, "collab_exec_started_at", str(_time.time()))
                await wa_typing(phone, typing=True, channel=channel)
                from agent.collaborate import run_collaborate_analysis
                asyncio.create_task(run_collaborate_analysis(
                    phone=phone, text=_updated_text,
                    project_id=_collab_proj, project=_collab_proj_data,
                    history=history, lang=lang,
                    wa_send=wa_send, channel=channel,
                    chat_id=chat_id or phone, task_id=_collab_task or "",
                ))
                return {"reply": None}

        elif _collab_stage == "awaiting_feedback":
            # User sent their correction - reanalyze with full context
            _feedback_text = text.strip()
            if _feedback_text.startswith("❌"):
                _feedback_text = _feedback_text[1:].strip()
            if not _feedback_text:
                return {"reply": "Tell me exactly what's wrong so I can reanalyze correctly 🎯"}

            _corrected_text = (
                f"{_collab_text or ''}\n\n"
                f"[Previous analysis was wrong - user correction]: {_feedback_text}\n"
                f"Reanalyze considering this correction."
            )
            sess.set_meta(phone, "collab_text", _corrected_text)
            sess.set_meta(phone, "collab_stage", "executing")
            sess.set_meta(phone, "collab_exec_started_at", str(_time.time()))
            await wa_typing(phone, typing=True, channel=channel)
            await wa_send(phone, t("reanalyzing_correction", lang), channel=channel, chat_id=chat_id or phone)
            from agent.collaborate import run_collaborate_analysis
            asyncio.create_task(run_collaborate_analysis(
                phone=phone, text=_corrected_text,
                project_id=_collab_proj, project=_collab_proj_data,
                history=history, lang=lang,
                wa_send=wa_send, channel=channel,
                chat_id=chat_id or phone, task_id=_collab_task or "",
            ))
            return {"reply": None}

        elif _collab_stage == "awaiting_diff_confirm":
            if text.strip().startswith("✅"):
                # User confirmed — run deterministic executor
                sess.set_meta(phone, "collab_stage", "executing")
                sess.set_meta(phone, "collab_exec_started_at", str(_time.time()))
                await wa_send(phone, t("executing_changes", lang),
                              channel=channel, chat_id=chat_id or phone)

                async def _run_det_confirm():
                    try:
                        import asyncio as _aio
                        import datetime as _dt
                        import json as _json
                        from datetime import timezone as _tz

                        from agent.deterministic_executor import run_deterministic_fix

                        _diff_edits = _json.loads(
                            sess.get_meta(phone, "collab_diff_edits") or "[]"
                        )
                        _branch = (
                            sess.get_meta(phone, "collab_branch")
                            or __import__("branding").branch(f"{_dt.datetime.now(_tz.utc).strftime('%Y%m%d-%H%M%S')}-det")
                        )

                        det_result = await _aio.get_event_loop().run_in_executor(
                            None,
                            lambda: run_deterministic_fix(
                                project=_collab_proj_data,
                                proposed_edits=_diff_edits,
                                branch_name=_branch,
                                pr_title=f"fix: {(_collab_text or 'pricing fix')[:72]}",
                                pr_body=(
                                    f"## Task\n{_collab_text or ''}\n\n"
                                    f"## Analysis\n{(_collab_analysis or '')[:500]}"
                                ),
                            ),
                        )

                        sess.set_meta(phone, "collab_stage", None)
                        sess.set_meta(phone, "collab_diff_edits", None)

                        if det_result["ok"] and det_result.get("pr_url"):
                            pr_links = "\n".join(det_result["pr_url"])
                            _msg = (
                                f"✅ Done!\n\n🔗 PR:\n{pr_links}\n\n"
                                f"📝 *Changes:*\n"
                                + "\n".join(f"  {a}" for a in det_result["applied"][:8])
                            )
                            await wa_send(phone, _msg, channel=channel, chat_id=chat_id or phone)
                            try:
                                from agent.task_queue import mark_done as _mdn
                                if _collab_task: _mdn(_collab_task)
                            except Exception: pass
                        else:
                            _errs = "\n".join(det_result.get("errors", ["unknown error"]))
                            await wa_send(
                                phone,
                                f"❌ Execution failed:\n{_errs}\n\nNothing was pushed — it's logged for review.",
                                channel=channel,
                                chat_id=chat_id or phone,
                            )
                            try:
                                from agent.task_queue import mark_failed as _mdf
                                if _collab_task: _mdf(_collab_task, _errs)
                            except Exception: pass

                    except Exception as _de:
                        print(f"[collab] det confirm error: {_de}")
                        sess.set_meta(phone, "collab_stage", None)
                        await wa_send(
                            phone,
                            f"❌ Execution error: {_de}",
                            channel=channel,
                            chat_id=chat_id or phone,
                        )

                asyncio.create_task(_run_det_confirm())
                return {"reply": None}
            else:
                # ❌ or any clarification text → cancel diff, ask user to re-send
                sess.set_meta(phone, "collab_stage", None)
                sess.set_meta(phone, "collab_diff_edits", None)
                sess.set_meta(phone, "collab_analysis", None)
                return {"reply": (
                    "OK, cancelled ❌\n\n"
                    "Send the issue again with clarification of the required changes 🎯"
                )}

        elif _collab_stage == "awaiting_pr":
            _files    = json.loads(sess.get_meta(phone, "collab_files") or "[]")
            _exec_out = sess.get_meta(phone, "collab_execute_out") or ""
            if text.strip().startswith("✅"):
                # Open PR
                sess.set_meta(phone, "collab_stage", None)
                sess.set_meta(phone, "collab_analysis", None)
                sess.set_meta(phone, "collab_files", None)
                await wa_send(phone, t("collab_opening_pr", lang),
                              channel=channel, chat_id=chat_id or phone)
                # re-run agent with PR-only task
                async def _open_pr_only():
                    try:
                        import json as _json

                        from agent.tools.github import get_gh
                        # Use the branch name stored during execute stage
                        _branch_name = sess.get_meta(phone, "collab_branch") or __import__("branding").branch(f"fix-{_collab_task or 'collab'}")
                        _proj_repos  = _collab_proj_data.get("repos", {})
                        _found_pr_url = None

                        # ── Direct GitHub API: check/create PR (no agent needed) ──
                        for _alias, _full_repo in _proj_repos.items():
                            try:
                                _gh_repo = get_gh().get_repo(_full_repo)

                                # 0. Skip repos where branch doesn't exist
                                try:
                                    _gh_repo.get_branch(_branch_name)
                                except Exception:
                                    continue  # branch not on this repo, skip

                                # 1. Check open PRs on this branch
                                for _pr in _gh_repo.get_pulls(state="open"):
                                    if _pr.head.ref == _branch_name:
                                        _found_pr_url = _pr.html_url
                                        break

                                # 2. Check closed/merged PRs too
                                if not _found_pr_url:
                                    for _pr in _gh_repo.get_pulls(state="closed")[:10]:
                                        if _pr.head.ref == _branch_name:
                                            _found_pr_url = _pr.html_url
                                            break

                                # 3. Branch exists but no PR → create one
                                if not _found_pr_url:
                                    _task_title = (_collab_text or "Squad fix")[:72]
                                    # Use execute output as PR body (contains Release Notes)
                                    _pr_body = (
                                        f"{_exec_out}\n\n"
                                        f"---\n"
                                        f"*Committed by Squad 🤖 | Task: {(_collab_text or '')[:100]}*"
                                    ) if _exec_out else (
                                        f"## 📋 Summary\n{_task_title}\n\n"
                                        f"**Files changed:** {', '.join(_files[:10])}\n\n"
                                        f"---\n*Committed by Squad 🤖*"
                                    )
                                    _new_pr = _gh_repo.create_pull(
                                        title=f"fix: {_task_title}",
                                        body=_pr_body,
                                        head=_branch_name,
                                        base=_gh_repo.default_branch or "main",
                                    )
                                    _found_pr_url = _new_pr.html_url

                                if _found_pr_url:
                                    break
                            except Exception as _repo_err:
                                print(f"[collab] PR check/create error for {_full_repo}: {_repo_err}")
                                continue

                        if _found_pr_url:
                            # Register in approval queue for merge webhook
                            try:
                                from approval.queue import create_request, update_status
                                _action_text = _collab_text or "collaborate fix"
                                _new_rid = create_request(
                                    requester=phone,
                                    project_id=_collab_proj,
                                    action=_action_text,
                                    description=_action_text,
                                    payload={
                                        "changes_json": _json.dumps({"branch_name": _branch_name}),
                                        "pr_url": _found_pr_url,
                                        "source": "collaborate",
                                    },
                                )
                                update_status(_new_rid, "approved", approver="agent",
                                              result={"pr_url": _found_pr_url})
                            except Exception as _qe:
                                print(f"[collab] queue register error: {_qe}")

                            # Store PR for merge tracking
                            sess.set_meta(phone, "pending_pr_url", _found_pr_url)

                            # Check Vercel integration - if present, don't request manual merge
                            _fresh_proj_data = load_json("projects").get(_collab_proj, {})
                            _vercel_integ = _fresh_proj_data.get("integrations", {}).get("vercel", {})

                            from approval.legacy_ready import gate_notice as _lr_notice
                            if _vercel_integ:
                                await wa_send(phone, await _lr_notice(_found_pr_url,
                                    f"✅ *Fix is ready!*\n\n"
                                    f"🔗 PR: {_found_pr_url}\n\n"
                                    f"⏳ *Waiting for Vercel to publish the preview...*\n"
                                    f"You'll get the link in seconds to test directly 🚀", lang=lang),
                                    channel=channel, chat_id=chat_id or phone)
                                # Start polling in background
                                from approval.preview import poll_vercel_for_branch as _poll_vercel
                                asyncio.create_task(_poll_vercel(
                                    token    = _vercel_integ["token"],
                                    branch   = _branch_name,
                                    rid      = _new_rid,
                                    phone    = phone,
                                    action   = _action_text,
                                    proj_id  = _collab_proj,
                                    wa_send_fn = wa_send,
                                    channel  = channel,
                                    chat_id  = chat_id or phone,
                                ))
                            else:
                                await wa_send(phone, await _lr_notice(_found_pr_url,
                                    f"✅ *Fix is ready for review!*\n\n"
                                    f"🔗 {_found_pr_url}\n\n"
                                    f"━━━━━━━━━━━━━━━\n"
                                    f"📋 Review the changes and merge the PR\n"
                                    f"After merge, it will be verified automatically ✅", lang=lang),
                                    channel=channel, chat_id=chat_id or phone)
                            try:
                                from agent.task_queue import mark_done as _mdn
                                if _collab_task: _mdn(_collab_task)
                            except Exception: pass
                        else:
                            await wa_send(phone,
                                "❌ Could not create PR — check GitHub token permissions.",
                                channel=channel, chat_id=chat_id or phone)
                            try:
                                from agent.task_queue import mark_failed as _mdf
                                if _collab_task: _mdf(_collab_task, "PR creation failed")
                            except Exception: pass

                    except Exception as _e:
                        print(f"[collab] _open_pr_only error: {_e}")
                        await wa_send(phone, f"❌ Failed to open PR: {_e}",
                                      channel=channel, chat_id=chat_id or phone)
                        try:
                            from agent.task_queue import mark_failed as _mfpr
                            if _collab_task: _mfpr(_collab_task, str(_e))
                        except Exception: pass
                asyncio.create_task(_open_pr_only())
                return {"reply": None}
            elif text.strip().startswith("❌"):
                sess.set_meta(phone, "collab_stage", "awaiting_execute")
                feedback = text[1:].strip()
                return {"reply": f"OK, where would you like me to edit?\n{'_' + feedback + '_' if feedback else ''}"}

    if text.lower().strip() in ("/check", "/health"):
        async def _do_health_check():
            try:
                from proactive.health_checks import run_health_check
                report = await run_health_check()
                score  = report.score
                # Score indicator
                if score == 100:
                    bar = "🟢🟢🟢🟢🟢"
                    status_line = "✅ *All systems go!*"
                elif score >= 80:
                    filled = int(score / 20)
                    bar    = "🟢" * filled + "🟡" * (5 - filled)
                    status_line = f"🟡 *Almost there — {report.critical} error(s), {report.total - report.passed - report.critical} warning(s)*"
                else:
                    filled = int(score / 20)
                    bar    = "🟢" * filled + "🔴" * (5 - filled)
                    status_line = f"🔴 *Needs attention — {report.critical} critical issue(s)*"

                lines = [
                    "🛡️ *Squad Health*",
                    f"{bar} {score}%",
                    f"{status_line}",
                    "",
                ]
                # Group by category
                cat_order = ["ai", "integration", "setup", "ci", "search"]
                cat_labels = {"ai": "AI", "integration": "Integrations", "setup": "Setup", "ci": "CI", "search": "Index"}
                cats = {}
                for item in report.items:
                    c = item.category or "general"
                    if c not in cats:
                        cats[c] = []
                    cats[c].append(item)

                for cat in cat_order + [k for k in cats if k not in cat_order]:
                    if cat not in cats:
                        continue
                    items_in_cat = cats[cat]
                    emoji = {"ai": "🤖", "integration": "🔗", "setup": "⚙️", "ci": "🧪", "search": "🔍"}.get(cat, "📋")
                    lines.append(f"*{emoji} {cat_labels.get(cat, cat.title())}*")
                    for item in items_in_cat:
                        icon = {"ok": "✅", "warning": "⚠️", "error": "❌"}.get(item.status, "⏳")
                        lines.append(f"  {icon} {item.label}")
                        if item.status != "ok":
                            lines.append(f"     _{item.detail}_")
                            if item.fix_action == "command" and item.fix_value:
                                lines.append(f"     Fix: `{item.fix_value}`")
                            elif item.fix_action == "api" and item.fix_label:
                                lines.append("     → Visit /status for auto-fix")
                    lines.append("")

                lines.append("🌐 Full dashboard: /status")
                await wa_send(phone, "\n".join(lines), channel=channel, chat_id=chat_id or phone)
            except Exception as e:
                await wa_send(phone, f"❌ Health check failed: {str(e)[:200]}", channel=channel, chat_id=chat_id or phone)

        asyncio.create_task(_do_health_check())
        return {"reply": None}

    if text.lower().strip() == "/status":
        projects   = load_json("projects")
        ws_name    = all_workspaces.get(current_ws, {}).get("name", current_ws) if all_workspaces else "—"
        # All projects in current workspace
        ws_proj_ids = list(get_workspace_projects(current_ws).keys()) if current_ws else [current]
        all_indexed = True
        lines = [f"🗂️ *{ws_name}*\n"]
        for pid in ws_proj_ids:
            proj      = projects.get(pid, {})
            proj_name = proj.get("name", pid)
            idx       = get_index_status(pid)
            active    = "▶️ " if pid == current else "   "
            if idx:
                total_files = sum(r.get("files", 0) for r in idx)
                when        = min((r.get("indexed_at","") for r in idx if r.get("indexed_at")), default="?")[:10]
                lines.append(f"{active}📁 *{proj_name}* ✅")
                for r in idx:
                    lines.append(f"     • `{r['repo']}` — {r.get('files',0)} files")
                lines.append(f"     _last indexed: {when}_")
            else:
                all_indexed = False
                lines.append(f"{active}📁 *{proj_name}* ⚠️ _not indexed_")
        lines.append("")
        if all_indexed:
            lines.append("✅ *Workspace ready for vibe coding!*")
        else:
            lines.append("⚠️ _Some projects not indexed_")
            lines.append("Type `/index` to index current · `/index-all` to index everything")
        return {"reply": "\n".join(lines)}

    # /index-all — index ALL projects, ONE summary message at the end
    if text.lower().strip() == "/index-all":
        projects = load_json("projects")
        to_index = [(pid, proj) for pid, proj in projects.items() if proj.get("repos")]
        if not to_index:
            return {"reply": "❌ No projects with repos found"}

        async def _index_all_sequential():
            summary = []
            async with _get_index_lock():
                for pid, proj in to_index:
                    try:
                        loop = asyncio.get_event_loop()
                        results = await loop.run_in_executor(None, index_project, pid, proj)
                        proj_lines = [f"📁 *{proj['name']}*"]
                        for res in results:
                            repo_name = res.get("repo", "repo")
                            if res.get("ok"):
                                proj_lines.append(f"  • {repo_name}: {res.get('files_indexed', 0)} files 📂")
                            else:
                                proj_lines.append(f"  • {repo_name}: ❌ {res.get('message', 'error')}")
                        summary.append("\n".join(proj_lines))
                    except Exception as e:
                        summary.append(f"📁 *{proj.get('name', pid)}*\n  ❌ {str(e)}")

            # After all projects are indexed - regenerate all workspace files
            try:
                from identity.resolver import get_user_tenant_id as _get_t
                from workspace.workspace_updater import regenerate_workspace_files
                ws_id = current_ws or "default"
                _t_id = _get_t(phone)
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(None, regenerate_workspace_files, ws_id, _t_id)
                summary.append("🗂️ *Workspace knowledge updated*")
            except Exception as we:
                print(f"[workspace_updater] generation error: {we}")

            # Single message with all results
            msg = "✅ *Indexing complete!*\n\n" + "\n\n".join(summary)
            await wa_send(phone, msg)

        asyncio.create_task(_index_all_sequential())
        names = "\n".join(f"  • {proj.get('name', pid)}" for pid, proj in to_index)
        return {"reply": f"🔍 *Indexing all projects...*\n{names}\n\n_You'll get one summary when done ✅_"}

    # Help command
    if text.lower() in ("/help", "?", "/ayuda", "/aide", "/hilfe", "/yardim"):
        return {"reply": t("help", lang)}

    # /rollback <rid>
    if text.lower().startswith("/rollback ") or text.startswith("↩️ "):
        if not is_admin(phone):
            return {"reply": t("rollback_admin_only", lang)}
        rid = text.split(" ", 1)[-1].strip()
        result = rollback_request(rid)
        if result["ok"]:
            proj_id = sess.get_project_id(phone) or "unknown"
            track(proj_id, phone, "rollback", rid)
            audit_log(ROLLBACK, project_id=proj_id, actor=phone, target=rid,
                      details={"result": result.get("message","")[:200]})
        return {"reply": result["message"]}

    # /usage [today|week|month|all] - token usage and cost report
    if text.lower().startswith("/usage"):
        parts  = text.strip().split()
        period = parts[1].lower() if len(parts) > 1 else "month"
        if period not in ("today", "week", "month", "all"):
            period = "month"
        return {"reply": format_usage_report(proj_id, period)}

    # /report - monthly ROI report
    if text.lower() == "/report":
        proj_id = sess.get_project_id(phone)
        return {"reply": format_monthly_report(proj_id)}

    # /stats
    if text.lower() == "/stats":
        proj_id = sess.get_project_id(phone)
        s = get_all_time_stats(proj_id)
        return {"reply": (
            f"📈 *Squad Statistics*\n"
            f"Total fixes: {s['total_fixes']}\n"
            f"Hours saved: {s['hours_saved']}h\n\n"
            f"For monthly report: /report"
        )}

    # /history [n] - last n fixes with details and PR links
    if text.lower().startswith("/history") or text.lower().startswith("/history-ar"):
        proj_id = sess.get_project_id(phone) or None
        parts   = text.split()
        limit   = 10
        if len(parts) > 1 and parts[1].isdigit():
            limit = min(int(parts[1]), 30)

        fixes = get_recent_fixes(proj_id, limit=limit)

        if not fixes:
            return {"reply": "📭 No ticket history yet.\nSend a fix request to start tracking."}

        lines = [f"📋 *Last {len(fixes)} ticket(s):*\n"]
        for i, f in enumerate(fixes, 1):
            # Date
            try:
                from datetime import datetime
                dt   = datetime.fromisoformat(f["created_at"])
                date = dt.strftime("%d %b %Y %H:%M")
            except Exception:
                date = str(f.get("created_at",""))[:16]

            desc   = str(f.get("description",""))[:80] + ("…" if len(str(f.get("description",""))) > 80 else "")
            files  = f.get("files") or []
            n_file = len(files)
            pr     = f.get("pr_url")
            status = f.get("status","")
            status_icon = {"done":"✅","pending":"⏳","failed":"❌"}.get(status, "📌")

            line = f"*{i}.* {status_icon} {desc}\n"
            line += f"   📅 {date}"
            if n_file:
                line += f"  •  📄 {n_file} file(s)"
            if pr:
                line += f"\n   🔗 {pr}"
            lines.append(line)

        # Brief statistics at the bottom
        if proj_id:
            s = get_monthly_stats(proj_id)
            lines.append("\n─────────────────")
            lines.append(f"This month: {s['fixes']+s['proactive']} fixes  •  {s['hours_saved']}h saved  •  ${s['money_saved']:,}")
            lines.append("For full report: /report")

        return {"reply": "\n".join(lines)}

    # /memory — SquadCode Memory summary
    if text.lower() in ("/memory", "/brain", "/learned"):
        from memory.knowledge import get_memory_summary
        return {"reply": get_memory_summary(current)}

    # /privacy
    if text.lower() in ("/privacy", "/datenschutz", "/confidentialite", "/privacidad", "/gizlilik"):
        return {"reply": t("privacy", lang)}

    # /ws — show current workspace + project (quick status, no agent)
    if text.lower() in ("/ws", "/workspace", "/context"):
        _all_projs_ws = load_json("projects")
        _ws_data_ws   = load_json("workspaces")
        _ws_name_ws   = _ws_data_ws.get(current_ws, {}).get("name", current_ws or "—")
        _proj_name_ws = _all_projs_ws.get(current, {}).get("name", current or "—")
        _ws_mode      = __import__("settings.user_settings", fromlist=["get_workspace_mode"]).get_workspace_mode(phone)
        _mode_label   = "per task" if _ws_mode == "per_task" else "manual"
        return {"reply": (
            f"📍 *Current context*\n\n"
            f"Workspace: *{_ws_name_ws}*\n"
            f"Project: *{_proj_name_ws}*\n"
            f"Workspace mode: `{_mode_label}`\n\n"
            f"Change: `/sw` to switch workspace"
        )}

    # /status
    if text.lower() == "/status-project":
        projects = load_json("projects")
        proj  = projects.get(current, {})
        repos = ", ".join(proj.get("repos", {}).keys())
        role_card = format_role_card(phone, current)
        return {"reply": (
            f"📊 *Current project:* {proj.get('name', current)}\n"
            f"Repos: {repos}\n\n"
            f"{role_card}"
        )}

    # /team - list project members and their roles
    if text.lower() in ("/team", "/Team", "/members"):
        members = list_project_members(current)
        if not members:
            return {"reply": "No members registered in this project."}
        projects = load_json("projects")
        proj_name = projects.get(current, {}).get("name", current)
        lines = [f"👥 *Team {proj_name}:*\n"]
        icons = {"owner":"👑","super_admin":"🔑","senior_reviewer":"✅","feature_enabler":"💻","tech_support":"🎧"}
        for m in members:
            icon = icons.get(m["role"], "👤")
            lines.append(f"{icon} *{m['name']}* — {m['role']}")
            lines.append(f"   _{m['desc']}_")
        return {"reply": "\n".join(lines)}

    # /my-role - show current user's role
    if text.lower() in ("/my-role", "/role"):
        return {"reply": format_role_card(phone, current)}

    # /specs - show project specs
    if text.lower() in ("/specs", "/tasks", "/gorevler", "/tareas"):
        return {"reply": format_specs_summary(current)}

    # /pending (for admins)
    if text.lower() in ("/pending", "/pendiente", "/attente"):
        if not is_admin(phone) and not can(phone, current or "", "approve"):
            return {"reply": t("pending_admin_only", lang)}
        pending = get_pending()
        if not pending:
            return {"reply": t("no_pending", lang)}
        lines = ["⏳ *Requests awaiting approval:*\n"]
        for r in pending:
            lines.append(f"• `{r['id']}` — {r['action']}: {r['description'][:80]}")
            lines.append(f"  Requester: {r['requester']} | Project: {r['project_id']}")
        lines.append("\n✅ <id> to approve | ❌ <id> to reject")
        return {"reply": "\n".join(lines)}

    # Run the Agent
    projects = load_json("projects")
    project  = projects.get(current)
    if not project:
        sess.clear_session(phone)
        return {"reply": t("project_not_found", lang)}

    # Verify request_fix permission for messages that look like fix requests
    user_role = user_projects.get(current, "tech_support")
    if not can(phone, current, "request_fix") and not text.startswith("/"):
        role_desc = ROLE_DESCRIPTIONS.get(user_role, user_role)
        return {"reply": (
            f"⛔ Your current role (`{user_role}`) doesn't allow fix requests.\n"
            f"_{role_desc}_\n\n"
            f"You can use:\n"
            f"• /history — fix history\n"
            f"• /status — project status\n"
            f"• /team — team and roles"
        )}

    # history already loaded above (line ~702)

    # Create automatic Spec at the start of a new task
    is_new_task = len(history) == 0  # First message in session
    if is_new_task:
        track(current, phone, "issue_reported")
        # If message looks like a task request (more than 10 chars and not a command)
        if len(text) > 10 and not text.startswith("/"):
            try:
                # Extract name of first repo for project
                repos = project.get("repos", {})
                repo_name = list(repos.values())[0] if repos else ""
                # Shorten title from message
                title = text[:60].strip().replace("\n", " ")
                spec_info = create_spec(
                    pid=current,
                    title=title,
                    request_text=text,
                    repo=repo_name,
                    requester=phone,
                )
                # Save spec_id in session for later update
                sess.set_meta(phone, "active_spec_id", spec_info["spec_id"])
            except Exception as e:
                print(f"[specs] failed to create spec: {e}")

    # Pre-flight confirmation
    # If message is confirm/reject without active preflight - ignore (nothing pending)
    _stripped = text.strip()
    if _stripped in ("✅", "❌") or _stripped.startswith("✅ ") or (
        _stripped.startswith("❌") and len(_stripped) <= 3
    ):
        return {"reply": "⚠️ No pending request to confirm.\nSend /pending to see pending requests."}

    # Before running the agent, do quick analysis and request confirmation
    proj_name = project.get("name", current)
    repos     = project.get("repos", {})
    repo_list = ", ".join(f"`{r}`" for r in repos.keys()) or "—"

    # Save the workspace that will be worked on
    _pf_ws_id   = current_ws or "default"
    _all_ws     = load_json("workspaces")
    _pf_ws_name = _all_ws.get(_pf_ws_id, {}).get("name", _pf_ws_id)

    # ── Greetings & small talk — never go to agent ────────────────────
    _greet_words = {
        "hi", "hey", "hello", "good morning", "good evening", "sup", "yo",
    }
    _msg_clean = text.strip().lower().rstrip("!??.")
    if _msg_clean in _greet_words or any(_msg_clean == g for g in _greet_words):
        _ws_data_gr  = load_json("workspaces")
        _ws_name_gr  = _ws_data_gr.get(current_ws, {}).get("name", "")
        _ctx_hint    = f"\n_Workspace: {_ws_name_gr}_" if _ws_name_gr else ""
        return {"reply": f"Hey! 👋{_ctx_hint}\n\nWhat can I help you with?"}

    # Context queries: intercept BEFORE preflight
    # If message is a context question (not a task) - respond immediately without agent
    _q_lower = text.strip().lower()
    _is_context_query = False
    # Words indicating a question about the current context
    _context_triggers = [
        "current workspace", "which workspace", "what workspace", "which project",
        "/ws", "context", "where am i", "where are we",
    ]
    if any(t_q in _q_lower for t_q in _context_triggers):
        _is_context_query = True

    if _is_context_query:
        _ws_data_cq = load_json("workspaces")
        _ws_name_cq = _ws_data_cq.get(current_ws, {}).get("name", current_ws or "—")
        _proj_data_cq = load_json("projects")
        _proj_name_cq = _proj_data_cq.get(current, {}).get("name", current or "—")
        return {"reply": f"📍 Workspace: *{_ws_name_cq}*\nProject: *{_proj_name_cq}*\n\n_`/ws` for full details · `/sw` to switch_"}

    # Scope classifier: task or out-of-scope?
    # Words indicating a task: action verbs and explicit technical terms only
    _task_action_verbs = [
        # Technical terms
        "pr", "pull request", "endpoint",
        "i18n", "api", "css", "html", "sql", "migration", "bug", "error",
        # English - verbs
        "fix", "update", "add", "remove", "delete", "change", "modify",
        "create", "build", "implement", "refactor", "optimize", "debug",
        "merge", "deploy", "migrate", "revert", "rollback", "undo", "reverse",
        "restore", "reset", "broken", "wrong", "issue", "problem",
    ]
    _msg_lower = text.strip().lower()

    # Questions (ending with ?) - don't consider as task based on keywords
    _is_question = _msg_lower.rstrip() .endswith("?") or _msg_lower.rstrip().endswith("?")

    _has_task_signal = (
        not _is_question and
        any(sig in _msg_lower for sig in _task_action_verbs)
    )

    # If no task signal - use LLM for quick classification
    if not _has_task_signal and len(text.strip()) > 3:
        try:
            from claude_runner import _get_litellm_model as _scope_gm
            from claude_runner import model_out_limit as _scope_mol
            from v2.api_client import call_llm as _scope_call_llm

            _ws_proj_list = ", ".join(
                load_json("projects").get(p, {}).get("name", p)
                for p in user_projects
            )
            _scope_model, _ = _scope_gm("classification")
            _scope_prompt = (
                f"Squad is a coding assistant for software projects: [{_ws_proj_list}].\n"
                f"User message: \"{text}\"\n\n"
                f"Classify this message:\n"
                f"- TASK: clear software request (bug fix, feature, code change, review, undo/revert code, deployment issue)\n"
                f"- AMBIGUOUS: could be code-related but unclear (e.g. 'fix my list', 'undo this', 'reverse it' without context)\n"
                f"- OUT_OF_SCOPE: clearly not code-related (general chat, personal questions, non-technical topics)\n\n"
                f"When in doubt between TASK and AMBIGUOUS, choose AMBIGUOUS.\n"
                f"Reply with ONLY one word: TASK, AMBIGUOUS, or OUT_OF_SCOPE"
            )
            _scope_result = _scope_call_llm(
                task_type="classification",
                system="",
                user_message=_scope_prompt,
                max_tokens=_scope_mol(_scope_model),
            ).strip().upper()
            if "CLARIFY" in _scope_result or "AMBIGUOUS" in _scope_result:
                # Request clarification - message is ambiguous
                return {"reply": f"🤔 Not sure what you mean — can you clarify?\n\n_{text[:200]}_\n\nWhat exactly is the issue and where is it in the code?"}
            if "OUT" in _scope_result:
                _ws_data_sc = load_json("workspaces")
                _ws_name_sc = _ws_data_sc.get(current_ws, {}).get("name", "")
                return {"reply": (
                    f"I'm focused on code tasks{' for *' + _ws_name_sc + '*' if _ws_name_sc else ''} 🎯\n\n"
                    f"I can help with:\n"
                    f"• 🐛 Bug fixes\n"
                    f"• ✨ New features\n"
                    f"• 🔍 Code reviews\n"
                    f"• 📋 PRs & merges\n\n"
                    f"What needs fixing?"
                )}
        except Exception as _se:
            print(f"[scope] classifier error: {_se}")
            # On error → let through to agent (don't block valid tasks)

    # Does the user have more than one workspace?
    _all_ws_global   = load_json("workspaces")
    _all_proj_global = load_json("projects")
    _user_ws_ids_all = list(dict.fromkeys(
        _all_proj_global.get(pid, {}).get("workspace_id", "default")
        for pid in get_user_projects(phone)
    ))
    _user_ws_count = len(_user_ws_ids_all)

    async def _do_preflight():
        from workflow.intake_models import (
            ActorContext as _AC,
        )
        from workflow.intake_models import (
            IntakeInput as _II,
        )
        from workflow.intake_models import (
            ProjectCandidate as _PC,
        )
        from workflow.intake_models import (
            WorkspaceCandidate as _WC,
        )
        from workflow.intake_processor import process_intake
        from workflow.states import AdmissionStatus as _AS
        from workflow.states import IntakeBlockReason as _IBR

        _all_proj_pf = load_json("projects")
        _all_ws_pf   = load_json("workspaces")
        _user_projs_raw = get_user_projects(phone)
        _user_proj_ids  = tuple(_user_projs_raw.keys() if isinstance(_user_projs_raw, dict) else _user_projs_raw)

        # Build typed input for intake processor
        _ws_candidates_typed = tuple(
            _WC(workspace_id=wid, name=wdata.get("name", wid), is_active=True)
            for wid, wdata in _all_ws_pf.items()
        )
        _proj_candidates_typed = tuple(
            _PC(
                project_id=pid,
                workspace_id=pdata.get("workspace_id", "default"),
                name=pdata.get("name", pid),
                repo_candidates=tuple(pdata.get("repos", {}).keys()),
                keywords=tuple(pdata.get("keywords", [])),
            )
            for pid, pdata in _all_proj_pf.items()
            if pid in _user_proj_ids
        )

        _intake_input = _II(
            company_id="default",
            workspace_id=_pf_ws_id,
            raw_request=text,
            actor=_AC(actor_id=phone, user_role=user_role or "member"),
            user_project_ids=_user_proj_ids,
            all_projects=_proj_candidates_typed,
            all_workspaces=_ws_candidates_typed,
            channel=channel or "web",
        )

        # ── SMART ROUTER: LLM-powered understanding + disambiguation ─
        # This catches dangerous ambiguities like "change the price" before any execution
        _smart_result = None
        if not should_skip_smart_routing(text):
            try:
                # Build project dict for smart router
                _proj_dict = {
                    pid: {
                        "name": pdata.get("name", pid),
                        "repos": pdata.get("repos", {}),
                        "workspace_id": pdata.get("workspace_id", "default"),
                    }
                    for pid, pdata in _all_proj_pf.items()
                    if pid in _user_proj_ids
                }
                _workspace_ctx = ""
                # Try to get workspace CLAUDE.md for context
                try:
                    from identity.resolver import get_user_tenant_id as _get_tenant_ctx
                    from workspace.workspace_updater import get_workspace_path
                    _ctx_tenant = _get_tenant_ctx(phone)
                    _ws_claude = get_workspace_path(_pf_ws_id, _ctx_tenant) / "CLAUDE.md"
                    if _ws_claude.exists():
                        _workspace_ctx = _ws_claude.read_text(encoding="utf-8")
                except Exception:
                    pass

                _smart_result = await smart_route_message(
                    phone=phone,
                    message=text,
                    projects=_proj_dict,
                    workspace_context=_workspace_ctx[:500],
                    user_role=user_role or "member",
                )

                # If ambiguous → ask for clarification BEFORE any execution
                if _smart_result.needs_clarification and _smart_result.clarification_message:
                    print(f"[smart_router] ambiguity detected: {_smart_result.clarification_type.value}")
                    await wa_send(phone, _smart_result.clarification_message, channel=channel, chat_id=chat_id or phone)
                    # Store that we're waiting for clarification
                    sess.set_meta(phone, "smart_clarification_pending", {
                        "original_text": text,
                        "clarification_type": _smart_result.clarification_type.value,
                        "understood_intent": _smart_result.understood_intent,
                    })
                    return

                # Log smart routing result
                print(f"[smart_router] intent='{_smart_result.understood_intent}' "
                      f"flow={_smart_result.task_flow.value} "
                      f"project_order={_smart_result.project_order} "
                      f"confidence={_smart_result.confidence:.2f}")

                # Store smart result for use in routing
                sess.set_meta(phone, "last_smart_route", {
                    "understood_intent": _smart_result.understood_intent,
                    "task_flow": _smart_result.task_flow.value,
                    "project_order": _smart_result.project_order,
                    "primary_project": _smart_result.primary_project,
                    "task_type": _smart_result.task_type.value,
                    "risk_level": _smart_result.risk_level.value,
                    "user_expertise": _smart_result.user_expertise.value,
                    "confidence": _smart_result.confidence,
                })
            except Exception as _sre:
                print(f"[smart_router] error: {_sre}")
                # Continue with regex-based intake on error

        # ── Run intake processor (7 sub-steps, regex-based fallback) ──
        _intake_result = process_intake(_intake_input)

        # ── Route based on state machine: get_post_intake_state ───────
        from workflow.intake_processor import get_post_intake_state as _gps
        _post_intake_state = _gps(_intake_result)
        # → State.TASK_REGISTERED | State.AWAITING_SCOPE_CONFIRMATION | State.BLOCKED

        # ── BLOCKED ───────────────────────────────────────────────────
        if _post_intake_state == State.BLOCKED or _intake_result.admission_status == _AS.BLOCKED:
            _reason = _intake_result.block_reason
            _block_msgs = {
                _IBR.MISSING_REQUEST:      "❓ I didn't understand the request. Can you clarify what you want to fix?",
                _IBR.ACTOR_NOT_AUTHORIZED: "🔒 You don't have permission to access this project. Contact the admin.",
                _IBR.WORKSPACE_INACTIVE:   "⏸ This workspace is currently inactive. Contact the admin.",
                _IBR.PROJECT_NOT_FOUND:    "🔍 No projects found linked to your account. Make sure you're added to the correct project.",
                _IBR.UNSUPPORTED_REQUEST:  (
                    "🙅 This type of request is currently outside Squad's scope.\n\n"
                    "Squad supports: bug fixes, code modifications, adding features, refactoring.\n\n"
                    "Send a description of the technical issue and Squad will take a look."
                ),
                _IBR.AMBIGUOUS_REQUEST:    "🤔 The request is unclear. Can you give me more details?",
                _IBR.RATE_LIMITED:         "⏳ The request limit has been reached. Please try again shortly.",
                _IBR.NO_WORKSPACE_ACCESS:  "🔒 You don't have access to any workspace. Contact the admin.",
                _IBR.WORKSPACE_SUSPENDED:  "🚫 This workspace is suspended. Contact the admin.",
            }
            msg = _block_msgs.get(
                _reason,
                f"❌ Could not complete the request: {_reason.value if _reason else 'unknown'}\n\nSend the request again or contact the admin."
            )
            await wa_send(phone, msg, channel=channel, chat_id=chat_id or phone)
            return

        # ── NEEDS CLARIFICATION → show picker ──────────────────────────
        # Also show picker for accepted_with_uncertainty or multi-ws users
        _scope    = _intake_result.scope
        # Convert typed candidates → dicts for downstream handlers
        _ws_cands = [{"id": w.workspace_id, "name": w.name} for w in _intake_result.workspace_candidates]
        _pr_cands = [{"id": p.project_id,   "name": p.name} for p in _intake_result.project_candidates]
        _risk_val = _intake_result.risk_candidate.value if _intake_result.risk_candidate else "low"
        _type_val = _intake_result.task_type_candidate.value if _intake_result.task_type_candidate else "unknown"

        _sel_ws   = _scope.project_id and _all_proj_pf.get(_scope.project_id, {}).get("workspace_id", _pf_ws_id) or _pf_ws_id
        _sel_proj = _scope.project_id if _scope.project_id else (_pr_cands[0]["id"] if _pr_cands else "")

        # ── Single-project fast path: skip picker entirely ─────────────
        # If user has exactly 1 project AND it's not ambiguous → go directly
        _accessible_projs = [
            pid for pid in _user_proj_ids
            if _all_proj_pf.get(pid, {}).get("workspace_id") == _pf_ws_id
        ]
        _is_single_proj = (
            len(_accessible_projs) == 1
            and _intake_result.admission_status not in (_AS.NEEDS_CLARIFICATION,)
            and _post_intake_state != State.TASK_REGISTERED  # not already on direct path
        )
        if _is_single_proj:
            _auto_proj = _accessible_projs[0]
            _auto_ws   = _pf_ws_id
            sess.set_meta(phone, "workspace_id",     _auto_ws)
            sess.set_meta(phone, "preflight_project", _auto_proj)
            sess.set_meta(phone, "last_intake_dict", {
                "task_type":            _type_val,
                "task_type_confidence": _intake_result.task_type_confidence,
                "risk_level":           _risk_val,
                "risk_score":           _intake_result.risk_score,
                "risk_reasons":         list(_intake_result.risk_reasons or []),
                "sensitive_areas":      [a.value if hasattr(a, "value") else a for a in (_intake_result.sensitive_areas or [])],
                "scope_confidence":     _intake_result.scope.confidence,
            })
            # ── Auto-confirm scope only — states still followed from here ──
            # Scope is auto-selected (no picker shown) but the full state flow
            # TASK_REGISTERED → EVIDENCE_COLLECTION → ANALYSIS → PLAN_BUILT
            # → PLAN_VALIDATED → (AWAITING_APPROVAL?) → EXECUTION is preserved.
            sess.set_meta(phone, "last_intake_dict", {
                "task_type":            _type_val,
                "task_type_confidence": _intake_result.task_type_confidence,
                "risk_level":           _risk_val,
                "risk_score":           _intake_result.risk_score,
                "risk_reasons":         list(_intake_result.risk_reasons or []),
                "sensitive_areas":      [a.value if hasattr(a, "value") else a for a in (_intake_result.sensitive_areas or [])],
                "scope_confidence":     0.95,
            })
            # Put into pending_intake_pick with pre-selected values
            # so the existing picker ✅ handler auto-confirms immediately
            sess.set_meta(phone, "pending_intake_pick", {
                "text":             text,
                "ws_candidates":    [{"id": _auto_ws, "name": _all_ws_pf.get(_auto_ws, {}).get("name", _auto_ws)}],
                "proj_candidates":  [{"id": _auto_proj, "name": load_json("projects").get(_auto_proj, {}).get("name", _auto_proj)}],
                "selected_ws":      _auto_ws,
                "selected_proj":    _auto_proj,
                "risk":             _risk_val,
                "task_type":        _type_val,
                "auto_confirm":     True,   # ← signal for picker handler to skip user prompt
            })
            # Auto-send ✅ signal into the picker handler directly
            # by setting the text to ✅ and re-entering the message flow
            import uuid as _uuid_sp
            _pfid_sp = str(_uuid_sp.uuid4())[:8]
            sess.set_meta(phone, "preflight_id",      _pfid_sp)
            sess.set_meta(phone, "preflight_text",     text)
            sess.set_meta(phone, "preflight_ws",       _auto_ws)
            sess.set_meta(phone, "preflight_project",  _auto_proj)
            sess.set_meta(phone, "workspace_id",       _auto_ws)
            # Trigger confirmation: inject ✅ to picker confirm path
            _sp_pick_raw = "✅"
            _ip_text     = text
            _ip_sel_ws   = _auto_ws
            _ip_sel_proj = _auto_proj
            _ip_ws_list  = [{"id": _auto_ws, "name": _all_ws_pf.get(_auto_ws, {}).get("name", _auto_ws)}]
            _ip_proj_list = [{"id": _auto_proj}]
            # Fall through to picker ✅ handler below
            # (do NOT return here — let execution continue to confirm block)
        # ──────────────────────────────────────────────────────────────

        # ── Multi-project detection (after intake) ────────────────────
        _ws_projects = {
            pid: _all_proj_pf.get(pid, {})
            for pid in _user_proj_ids
            if _all_proj_pf.get(pid, {}).get("workspace_id") == _pf_ws_id
        }
        # Enrich projects with tenant_id for context loading
        from identity.resolver import get_user_tenant_id as _get_tenant_pf
        _user_tenant_pf = _get_tenant_pf(phone)
        if _user_tenant_pf:
            for _p in _ws_projects.values():
                if not _p.get("tenant_id"):
                    _p["tenant_id"] = _user_tenant_pf
        if len(_pr_cands) > 1 and _intake_result.admission_status != _AS.NEEDS_CLARIFICATION:
            try:
                from agent.cross_project import route_multi_project
                _routed = await route_multi_project(text, _ws_projects)
                if len(_routed) > 1:
                    from agent.cross_project import format_checklist_msg, plan_cross_project
                    _cp_items = await plan_cross_project(
                        task=text, project_ids=_routed, projects=_ws_projects,
                    )
                    if _cp_items:
                        sess.set_meta(phone, "pending_cp_plan", {
                            "task": text, "items": _cp_items,
                            "workspace_name": _pf_ws_name, "project_ids": _routed,
                        })
                        await wa_send(phone,
                            format_checklist_msg(_cp_items, text, _pf_ws_name),
                            channel=channel, chat_id=chat_id or phone)
                        return
            except Exception as _cp_e:
                print(f"[cross_project] {_cp_e}")

        # ── Show intake confirm message ───────────────────────────────
        _risk_icons = {"low": "🟢", "medium": "🟡", "high": "🔴", "critical": "🚨"}
        _risk_icon  = _risk_icons.get(_risk_val, "⚪")

        _ws_lines = "\n".join(
            f"  {'✓' if w['id'] == _sel_ws else ' '} w{i}. {w['name']}"
            for i, w in enumerate(_ws_cands, 1)
        ) if len(_ws_cands) > 1 else f"  ✓ {_all_ws_pf.get(_pf_ws_id, {}).get('name', _pf_ws_id)}"

        _pr_lines = "\n".join(
            f"  {'✓' if p['id'] == _sel_proj else ' '} p{i}. {_all_proj_pf.get(p['id'], {}).get('name', p['id'])}"
            for i, p in enumerate(_pr_cands, 1)
        ) if _pr_cands else f"  ✓ {_all_proj_pf.get(_sel_proj, {}).get('name', _sel_proj)}"

        _clarify_note = "\n⚠️ _Could not determine project precisely — choose from the list_\n" \
            if _intake_result.admission_status == _AS.NEEDS_CLARIFICATION else ""

        confirm_msg = (
            f"📥 *New request*\n\n"
            f"📋 _{text[:250]}_\n\n"
            f"━━━━━━━━━━━━━━━\n"
            f"🗂️ *Workspace:*\n{_ws_lines}\n\n"
            f"📁 *Project:*\n{_pr_lines}\n"
            f"{_clarify_note}\n"
            f"{_risk_icon} Risk: *{_risk_val.upper()}* — {_type_val}\n\n"
            + ("w1/w2 to change workspace | " if len(_ws_cands) > 1 else "") +
            "p+number to change project | p1,p2,p3 for multiple projects | all for all projects\n"
            "✅ Confirm | ❌ Cancel"
        )

        # ── State: INTAKE → AWAITING_SCOPE_CONFIRMATION ──────────────
        # Task is not yet official — user must confirm scope via picker
        # (Option B: task_registered happens AFTER confirmation)
        _scope_conf_val = _intake_result.scope.confidence
        # Direct register only if state machine says TASK_REGISTERED (no picker needed)
        _direct_register = (_post_intake_state == State.TASK_REGISTERED)
        # Store AWAITING_SCOPE_CONFIRMATION draft (lightweight session, not persisted yet)
        sess.set_meta(phone, "intake_draft", {
            "text":              text,
            "scope_confidence":  _scope_conf_val,
            "direct_register":   _direct_register,
            "task_type":         _type_val,
            "risk_level":        _risk_val,
        })
        # ──────────────────────────────────────────────────────────────

        # Store for intake picker handler
        sess.set_meta(phone, "pending_intake_pick", {
            "text":           text,
            "ws_candidates":  _ws_cands,
            "proj_candidates": _pr_cands,
            "selected_ws":    _sel_ws,
            "selected_proj":  _sel_proj,
            "risk":           _risk_val,
            "task_type":      _type_val,
        })
        # Save intake dict for task_registrar (used when user confirms ✅)
        sess.set_meta(phone, "last_intake_dict", {
            "task_type":            _type_val,
            "task_type_confidence": _intake_result.task_type_confidence,
            "risk_level":           _risk_val,
            "risk_score":           _intake_result.risk_score,
            "risk_reasons":         list(_intake_result.risk_reasons or []),
            "sensitive_areas":      [
                a.value if hasattr(a, "value") else a
                for a in (_intake_result.sensitive_areas or [])
            ],
            "scope_confidence":     _intake_result.scope.confidence,
        })

        await wa_send(phone, confirm_msg, channel=channel, chat_id=chat_id or phone)

    asyncio.create_task(_do_preflight())
    _wal_db.wal_mark_processed(_wal_id)
    return {"reply": None}


# ── Background agent runner (Claude Code powered) ─────────────────────


# ── Approval / Rejection handler ─────────────────────────────────────
async def _handle_approval(phone: str, text: str) -> dict:
    approved = text.startswith("✅")
    rid = text[2:].strip()

    if not rid:
        return {"reply": "❌ Send: ✅ <request-id> or ❌ <request-id>"}

    request = get_request(rid)
    if not request:
        # Fallback: try to find by PR number or PR URL
        from approval.queue import _load as _q_load
        _all = _q_load()
        for _r in _all.values():
            _pr = _r.get("pr_url", "") or _r.get("payload", {}).get("pr_url", "")
            if _pr and (_pr.split("/")[-1] == rid or _pr == rid):
                request = _r
                rid = _r["id"]
                break
        if not request:
            return {"reply": f"❌ Request `{rid}` not found.\n\nSend /pending to see pending requests with correct IDs."}
    if request["status"] != "pending":
        return {"reply": f"⚠️ This request was already processed: {request['status']}"}

    status = "approved" if approved else "rejected"
    update_status(rid, status, phone)
    track(request.get("project_id",""), phone, status, rid)
    audit_log(
        FIX_APPROVED if approved else FIX_REJECTED,
        project_id=request.get("project_id",""),
        actor=phone, target=rid,
        details={"description": request.get("description","")[:200]},
    )

    if approved:
        # Execute changes directly from executor (don't run agent again)
        await wa_send(phone, t("executing_changes", get_user_lang(phone)))

        requester_phone = request.get("requester", phone)
        lang_exec = get_user_lang(requester_phone)

        async def _do_execute():
            try:
                from approval.executor import execute_approved_action
                result = execute_approved_action(request)
                update_status(rid, "approved", phone, result=result)

                proj_id = request.get("project_id","")
                if result.get("ok"):
                    msg = f"✅ Executed successfully!\n{result.get('message', '')}"
                    if result.get("pr_url"):
                        msg += f"\n\n🔗 PR: {result['pr_url']}"
                        msg += "\n\n⏳ *Waiting for CI results...*\nYou'll get the test report automatically when it's done."
                    audit_log(FIX_EXECUTED, project_id=proj_id, actor=phone, target=rid,
                              details={"pr_url": result.get("pr_url",""), "files": result.get("files_changed",[])})
                    if result.get("pr_url"):
                        audit_log(PR_CREATED, project_id=proj_id, actor="system", target=result["pr_url"],
                                  details={"request_id": rid})
                        # CI Watcher: watch CI and notify user of results
                        try:
                            from approval.ci_watcher import watch_and_fix
                            # Extract branch + full_repo from request
                            _changes_raw = request.get("payload", {}).get("changes_json", "{}")
                            if isinstance(_changes_raw, str):
                                import json as _json
                                _changes = _json.loads(_changes_raw) if _changes_raw.strip().startswith("{") else {}
                            else:
                                _changes = _changes_raw or {}
                            _branch    = _changes.get("branch_name", "")
                            _repo_name = _changes.get("repo", "")
                            _proj      = load_json("projects").get(proj_id, {})
                            _full_repo = _proj.get("repos", {}).get(_repo_name, _repo_name)
                            _req_lang  = get_user_lang(requester_phone)
                            _orig_task = request.get("description", "")

                            if _branch and _full_repo:
                                asyncio.create_task(watch_and_fix(
                                    pr_url      = result["pr_url"],
                                    branch      = _branch,
                                    full_repo   = _full_repo,
                                    phone       = requester_phone,
                                    project_id  = proj_id,
                                    project     = _proj,
                                    lang        = _req_lang,
                                    channel     = channel,  # noqa: F821 — TODO channel/chat_id not in scope; CI watcher path
                                    chat_id     = chat_id or requester_phone,  # noqa: F821 — TODO same scope bug
                                    original_task = _orig_task,
                                    send_fn     = wa_send,
                                ))
                                print(f"[ci_watcher] started for branch={_branch} repo={_full_repo}")
                        except Exception as _ci_e:
                            print(f"[ci_watcher] setup error: {_ci_e}")

                        # Vercel Preview Poll: if integration exists
                        try:
                            if not isinstance(_proj, dict):
                                _proj = load_json("projects").get(proj_id, {})
                            _vercel = _proj.get("integrations", {}).get("vercel", {})
                            if _vercel and _branch:
                                from approval.preview import poll_vercel_for_branch as _poll_vrc
                                asyncio.create_task(_poll_vrc(
                                    token    = _vercel["token"],
                                    branch   = _branch,
                                    rid      = rid,
                                    phone    = requester_phone,
                                    action   = request.get("action", ""),
                                    proj_id  = proj_id,
                                    wa_send_fn = wa_send,
                                    channel  = channel,  # noqa: F821 — TODO same scope bug, vercel poll path
                                    chat_id  = chat_id or requester_phone,  # noqa: F821 — TODO same
                                ))
                                print(f"[vercel_poll] started for branch={_branch}")
                        except Exception as _vp_e:
                            print(f"[vercel_poll] setup error: {_vp_e}")
                else:
                    msg = f"❌ Execution failed:\n{result.get('message', 'Unknown error')}"
                    audit_log(FIX_FAILED, project_id=proj_id, actor=phone, target=rid,
                              details={"error": result.get("message","")[:200]}, status="failure")

                await wa_send(requester_phone, msg)
                if requester_phone != phone:
                    await wa_send(phone, msg)

            except Exception as e:
                err_msg = f"❌ Execution error: {str(e)[:200]}"
                print(f"[executor error] {e}")
                await wa_send(requester_phone, err_msg)

        asyncio.create_task(_do_execute())
        return {"reply": t("executing_changes", get_user_lang(phone))}

    else:
        # reject - extract reason if admin sent it: ❌ <rid> <reason>
        reason = ""
        raw_parts = text[2:].strip().split(" ", 1)
        if len(raw_parts) > 1:
            reason = raw_parts[1].strip()
        await notify_requester(request["requester"], request, False, reason=reason)
        reason_note = f"\nReason: {reason}" if reason else ""
        return {"reply": f"❌ Request `{rid}` rejected.{reason_note}\nRequester has been notified."}


# ── core ingress seam (channels/inbound.py): web/CLI + chat add-ons ──────────
from channels import inbound as _channels_inbound  # noqa: E402

_channels_inbound.set_handler(_inbound_handler)
