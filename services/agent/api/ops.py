"""
api/ops.py — Operations center endpoints.

- Live log streaming via WebSocket
- Recent log buffer via REST
- EB instance status and controls
- Container health
"""

import asyncio
import collections
import os
import sys
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Body, Depends, Header, Query, WebSocket, WebSocketDisconnect

from api.ops_audit import audited
from observability.logging import get_logger
from routers.auth import verify_super_admin

_ops_log = get_logger(__name__)

router = APIRouter()

# ═══════════════════════════════════════════════════════════════════════
# Log Ring Buffer — captures all stdout/stderr
# ═══════════════════════════════════════════════════════════════════════

_LOG_BUFFER: collections.deque[dict] = collections.deque(maxlen=2000)
_LOG_SUBSCRIBERS: set[asyncio.Queue] = set()
_ORIGINAL_STDOUT = None
_ORIGINAL_STDERR = None
_INSTALLED = False


class _LogCapture:
    """Tee stdout/stderr to both original stream and ring buffer."""

    def __init__(self, original, stream_name: str):
        self.original = original
        self.stream_name = stream_name

    def write(self, text: str):
        self.original.write(text)
        if text.strip():
            entry = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "stream": self.stream_name,
                "line": text.rstrip("\n"),
            }
            _LOG_BUFFER.append(entry)
            # Notify all WebSocket subscribers
            for q in list(_LOG_SUBSCRIBERS):
                try:
                    q.put_nowait(entry)
                except asyncio.QueueFull:
                    pass

    def flush(self):
        self.original.flush()

    def fileno(self):
        return self.original.fileno()

    def isatty(self):
        return False


def install_log_capture():
    """Install log capture on stdout/stderr. Call once at startup."""
    global _ORIGINAL_STDOUT, _ORIGINAL_STDERR, _INSTALLED
    if _INSTALLED:
        return
    _ORIGINAL_STDOUT = sys.stdout
    _ORIGINAL_STDERR = sys.stderr
    sys.stdout = _LogCapture(_ORIGINAL_STDOUT, "stdout")
    sys.stderr = _LogCapture(_ORIGINAL_STDERR, "stderr")
    _INSTALLED = True
    print("[ops] Log capture installed", flush=True)


# ═══════════════════════════════════════════════════════════════════════
# REST Endpoints
# ═══════════════════════════════════════════════════════════════════════

@router.get("/api/ops/logs", dependencies=[Depends(verify_super_admin)])
def api_recent_logs(
    limit: int = Query(default=200, le=2000),
    search: str = Query(default=""),
    stream: str = Query(default=""),
):
    """Returns recent log lines from the ring buffer."""
    logs = list(_LOG_BUFFER)
    if search:
        q = search.lower()
        logs = [l for l in logs if q in l["line"].lower()]
    if stream:
        logs = [l for l in logs if l["stream"] == stream]
    return {"logs": logs[-limit:], "total": len(_LOG_BUFFER)}


@router.get("/api/ops/infrastructure", dependencies=[Depends(verify_super_admin)])
def api_infrastructure():
    """Returns infrastructure info: EB environment, containers, instance."""
    import platform
    import shutil

    # Memory
    try:
        with open("/proc/meminfo") as f:
            mem = {}
            for line in f:
                parts = line.split()
                if parts[0] in ("MemTotal:", "MemAvailable:", "MemFree:"):
                    mem[parts[0].rstrip(":")] = int(parts[1]) // 1024  # MB
    except Exception:
        mem = {}

    # Disk
    try:
        disk = shutil.disk_usage("/")
        disk_info = {
            "total_gb": round(disk.total / (1024**3), 1),
            "used_gb": round(disk.used / (1024**3), 1),
            "free_gb": round(disk.free / (1024**3), 1),
            "used_pct": round(disk.used / disk.total * 100, 1),
        }
    except Exception:
        disk_info = {}

    # CPU load
    try:
        with open("/proc/loadavg") as f:
            parts = f.read().split()
            load = {"1m": float(parts[0]), "5m": float(parts[1]), "15m": float(parts[2])}
    except Exception:
        load = {}

    # Process info
    import psutil
    process = psutil.Process()
    workers = len(process.children(recursive=False))

    return {
        "instance": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "hostname": platform.node(),
            "pid": os.getpid(),
            "workers": workers,
            "uptime_s": round(time.time() - process.create_time()),
        },
        "memory": {
            "total_mb": mem.get("MemTotal", 0),
            "available_mb": mem.get("MemAvailable", 0),
            "process_mb": round(process.memory_info().rss / (1024**2)),
        },
        "disk": disk_info,
        "cpu_load": load,
        "environment": {
            "model_resolver": "stage_model_config",
            "CORS_ORIGINS": os.getenv("CORS_ORIGINS", "?"),
            "REDIS_URL": "configured" if os.getenv("REDIS_URL") else "not set",
            "DATABASE_URL": "configured" if os.getenv("DATABASE_URL") else "not set",
            "GITHUB_APP_ID": os.getenv("GITHUB_APP_ID", "not set"),
            "GLM_API_KEY": "set" if os.getenv("GLM_API_KEY") else "not set",  # pragma: allowlist secret
            "SLACK_APP_TOKEN": "set" if os.getenv("SLACK_APP_TOKEN") else "not set",  # pragma: allowlist secret
        },
        "services": _get_service_health(),
    }


def _get_service_health() -> dict:
    """Quick health check of all services."""
    services = {}

    # Redis
    try:
        import redis
        r = redis.from_url(os.getenv("REDIS_URL", ""), socket_timeout=1)
        r.ping()
        services["redis"] = "healthy"
    except Exception:
        services["redis"] = "down"

    # PostgreSQL
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("SELECT 1")
        services["postgresql"] = "healthy"
    except Exception:
        services["postgresql"] = "down"


    return services


@router.post("/api/ops/restart-worker", dependencies=[Depends(verify_super_admin), Depends(audited("infra.restart_worker"))])
def api_restart_worker():
    """Gracefully restart uvicorn workers by sending SIGHUP to parent."""
    import signal
    parent_pid = os.getppid()
    try:
        os.kill(parent_pid, signal.SIGHUP)
        return {"ok": True, "message": f"SIGHUP sent to parent PID {parent_pid}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ═══════════════════════════════════════════════════════════════════════
# Feature flags — operator-only control (canary enablement)
# ═══════════════════════════════════════════════════════════════════════

@router.get("/api/ops/flags", dependencies=[Depends(verify_super_admin)])
def api_ops_list_flags(scope: str = Query(default="")):
    """List currently-active feature flags (optionally filtered by scope).

    Operator-only. Used to verify canary flag state (e.g. a per-tenant
    contract_enforce_mode override). Never exposed in the customer panel.
    """
    from flags import service as fs
    try:
        rows = fs.list_active(scope=scope or None)  # type: ignore[arg-type]
        return {"ok": True, "flags": rows, "count": len(rows)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}


@router.post("/api/ops/flags/set", dependencies=[Depends(verify_super_admin), Depends(audited("flags.set"))])
def api_ops_set_flag(body: dict = Body(...)):
    """Operator-only feature-flag setter — writes feature_flags via
    flags.service.set_flag (upsert, optional TTL for canary windows).

    Body: {key, value, scope?=global|tenant|user, scope_id?='', ttl_seconds?}
    `value=null` deletes the flag at that scope. This is an OPS control
    (super-admin only); it is never surfaced in the customer admin panel.
    """
    b = body or {}
    key = b.get("key")
    if not key or not isinstance(key, str):
        return {"ok": False, "error": "key (str) required"}
    scope = b.get("scope", "global")
    if scope not in ("global", "tenant", "user"):
        return {"ok": False, "error": "scope must be global|tenant|user"}
    scope_id = str(b.get("scope_id", "") or "")
    if scope in ("tenant", "user") and not scope_id:
        return {"ok": False, "error": f"scope_id required for scope={scope}"}
    ttl = b.get("ttl_seconds")
    value = b.get("value")
    from flags import service as fs
    try:
        fs.set_flag(
            key, value=value, scope=scope, scope_id=scope_id,
            ttl_seconds=int(ttl) if ttl else None,
        )
        # Read back the resolved value at that scope for confirmation.
        try:
            resolved = fs.get(
                key,
                tenant_id=scope_id if scope == "tenant" else None,
                user_id=scope_id if scope == "user" else None,
            )
        except Exception:
            resolved = None
        print(
            f"[ops] flag set: {scope}:{scope_id}:{key}={value} "
            f"ttl={ttl} resolved={resolved}",
            flush=True,
        )
        return {
            "ok": True, "key": key, "scope": scope, "scope_id": scope_id,
            "value": value, "ttl_seconds": ttl, "resolved": resolved,
        }
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}


# ═══════════════════════════════════════════════════════════════════════
# Per-stage agentic round caps — operator-only LIVE tuning
# ═══════════════════════════════════════════════════════════════════════
#
# Every pipeline stage bounds its agentic loop by a max-round cap. These
# used to be import-time env constants (needed a redeploy to change); they
# now resolve at call time from the flag store (see v2/stage_rounds), so an
# operator can retune ANY stage live here and watch cost/quality move.
#   - GET    lists every stage with its default + current effective cap.
#   - PUT     {value} overrides one stage (writes flag max_rounds:<stage>).
#   - DELETE  resets a stage back to its code/env default.
# Defaults equal the historical constants, so an untouched deploy is a
# behavioural no-op.

@router.get("/api/ops/stage-rounds", dependencies=[Depends(verify_super_admin)])
def api_ops_list_stage_rounds(tenant_id: str = Query(default="")):
    """List every stage's round cap: default, current effective value,
    whether an override is active, and the flag key that changes it.
    Optional tenant_id resolves per-tenant overrides."""
    try:
        from v2 import stage_rounds
        return {"ok": True, "stages": stage_rounds.describe(tenant_id=tenant_id or None)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}


@router.put("/api/ops/stage-rounds/{stage}", dependencies=[Depends(verify_super_admin), Depends(audited("engine.stage_rounds_set"))])
def api_ops_set_stage_rounds(stage: str, body: dict = Body(...)):
    """Override one stage's round cap. Body: {value:int, scope?=global|tenant,
    scope_id?}. Value is clamped to the stage's [min,max] on read. Takes
    effect within the flag cache TTL (≈60s) across all instances."""
    from v2 import stage_rounds
    if stage not in stage_rounds.DEFAULTS:
        return {"ok": False, "error": f"unknown stage {stage!r}. Known: {sorted(stage_rounds.DEFAULTS)}"}
    b = body or {}
    try:
        value = int(b.get("value"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "value (int) required"}
    lo, hi = stage_rounds.BOUNDS.get(stage, (1, 400))
    if not lo <= value <= hi:
        return {"ok": False, "error": f"value for {stage} must be in [{lo},{hi}]"}
    scope = b.get("scope", "global")
    if scope not in ("global", "tenant"):
        return {"ok": False, "error": "scope must be global|tenant"}
    scope_id = str(b.get("scope_id", "") or "")
    if scope == "tenant" and not scope_id:
        return {"ok": False, "error": "scope_id required for scope=tenant"}
    from flags import service as fs
    try:
        fs.set_flag(stage_rounds.flag_key(stage), value=value, scope=scope, scope_id=scope_id)
        eff = stage_rounds.get(stage, tenant_id=scope_id if scope == "tenant" else None)
        print(f"[ops] stage-rounds set: {scope}:{scope_id}:{stage}={value} effective={eff}", flush=True)
        return {"ok": True, "stage": stage, "value": value, "effective": eff,
                "scope": scope, "scope_id": scope_id}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}


@router.delete("/api/ops/stage-rounds/{stage}", dependencies=[Depends(verify_super_admin), Depends(audited("engine.stage_rounds_reset"))])
def api_ops_reset_stage_rounds(stage: str, scope: str = Query(default="global"),
                               scope_id: str = Query(default="")):
    """Reset a stage back to its code/env default (deletes the override flag)."""
    from v2 import stage_rounds
    if stage not in stage_rounds.DEFAULTS:
        return {"ok": False, "error": f"unknown stage {stage!r}"}
    if scope not in ("global", "tenant"):
        return {"ok": False, "error": "scope must be global|tenant"}
    from flags import service as fs
    try:
        fs.set_flag(stage_rounds.flag_key(stage), value=None, scope=scope, scope_id=scope_id)
        eff = stage_rounds.get(stage, tenant_id=scope_id if scope == "tenant" else None)
        return {"ok": True, "stage": stage, "reset_to_default": eff}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}


@router.get("/api/ops/jobs", dependencies=[Depends(verify_super_admin)])
async def api_job_status():
    """Returns ARQ worker job queue status."""
    try:
        from arq import create_pool  # noqa: I001
        from job_queue.worker import WorkerSettings
        pool = await create_pool(WorkerSettings.get_redis_settings())
        # Get all jobs
        jobs = await pool.queued_jobs()
        running = [{"id": j.job_id, "function": j.function, "enqueue_time": str(j.enqueue_time)} for j in jobs]
        # Get queue info
        info = await pool.info()
        return {"ok": True, "queued": len(running), "jobs": running, "info": info}
    except Exception as e:
        return {"ok": False, "error": str(e), "queued": 0, "jobs": []}


@router.get("/api/ops/errors", dependencies=[Depends(verify_super_admin)])
def api_recent_errors(limit: int = Query(default=50)):
    """Returns recent error log lines."""
    errors = [l for l in _LOG_BUFFER if any(
        s in l["line"].lower() for s in ["error", "exception", "traceback", "failed", "crash"]
    )]
    return {"errors": errors[-limit:], "total": len(errors)}


# ═══════════════════════════════════════════════════════════════════════
# WebSocket — Live Log Stream
# ═══════════════════════════════════════════════════════════════════════

def ws_is_super_admin(websocket: WebSocket) -> bool:
    """Cookie auth for operator websockets (never a ?token= in the URL).

    Browsers attach cookies to cross-site websocket handshakes, so a present
    Origin must be our own (same host or CORS allowlist), which blocks
    cross-site websocket hijacking. Then super-admin by: an OAuth session
    whose email is in SQ_SUPER_ADMIN_EMAILS, the admin_token cookie (admin
    JWT from /auth/admin-login, or the static master token unless
    SQ_DISABLE_STATIC_ADMIN_TOKEN), or an x-admin-token header (CLI)."""
    import hmac

    from fastapi import HTTPException

    from security.csrf import _is_trusted_origin

    origin = websocket.headers.get("origin", "")
    if origin and not _is_trusted_origin(origin, websocket):
        return False
    try:
        verify_super_admin(websocket, websocket.headers.get("x-admin-token"))
        return True
    except HTTPException as e:
        _ops_log.debug("ws_logs.not_super_admin_session", status=e.status_code)
    cookie = websocket.cookies.get("admin_token", "")
    if not cookie:
        return False
    try:
        from security.admin_jwt import verify_admin_jwt
        payload = verify_admin_jwt(cookie)
        if payload and payload.get("role") in ("admin", "super_admin"):
            return True
    except Exception as e:  # noqa: BLE001 - invalid JWT -> try the static token
        _ops_log.debug("ws_logs.admin_jwt_rejected", error=type(e).__name__)
    from security.admin_credentials import static_token_ok
    return static_token_ok(cookie, websocket, where="ws_cookie")


@router.websocket("/ws/logs")
async def ws_logs(websocket: WebSocket):
    """Live log stream via WebSocket: super-admin cookie auth (ws_is_super_admin)."""
    if not ws_is_super_admin(websocket):
        await websocket.close(code=4001, reason="Unauthorized")
        return

    await websocket.accept()
    queue: asyncio.Queue = asyncio.Queue(maxsize=500)
    _LOG_SUBSCRIBERS.add(queue)

    try:
        # Send last 50 lines as initial burst
        recent = list(_LOG_BUFFER)[-50:]
        for entry in recent:
            await websocket.send_json(entry)

        # Stream new lines
        while True:
            entry = await queue.get()
            await websocket.send_json(entry)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        _LOG_SUBSCRIBERS.discard(queue)
