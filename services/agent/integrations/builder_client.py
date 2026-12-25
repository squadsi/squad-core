"""
integrations/builder_client.py — the ONE client for the builder sandbox.

The builder container:
  - lives on the internal Docker network at BUILDER_URL (http://builder:8500)
  - has the SDK toolchains (dotnet / node / ng / pnpm / ...), plus docker +
    nixpacks + aws CLIs for /build-preview
  - requires `Authorization: Bearer <SQ_BUILDER_TOKEN>` on every endpoint but
    /healthz (services/builder/runner.py:require_internal_auth, fail-closed)

W1 security (audit infra B-2 / S-1): every caller used to POST WITHOUT the
Authorization header, so the builder answered 401 and each caller silently
fell back to running the command LOCALLY — inside the agent/worker container
that holds every production secret. Now:
  * every request carries the bearer token (auth_headers());
  * transport / auth / HTTP / parse failures raise BuilderUnavailable — a
    failure of the SANDBOX, distinct from the command's own exit code;
  * run_routed() returns None ("run it locally") ONLY when the operator set
    SQ_BUILDER_LOCAL_FALLBACK=true (incident escape hatch; default OFF since
    W1 final); otherwise it raises, after a structured log line + the
    squadcode_builder_unavailable_total metric;
  * the builder must advertise a non-root /run (healthz run_as_root=false,
    shipped with this change) before we send it commands — an old root
    builder with docker.sock is refused unless SQ_BUILDER_ALLOW_ROOT_RUN=true.
"""

from __future__ import annotations

import logging
import os
import secrets
import string
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

_log = logging.getLogger(__name__)

_TRUE = {"1", "true", "yes", "on"}


def _builder_url() -> str:
    return os.getenv("BUILDER_URL", "").strip().rstrip("/")

_DEFAULT_TIMEOUT = float(os.getenv("SQ_BUILDER_HTTP_TIMEOUT", "1900"))


class BuilderError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, body: str | None = None):
        super().__init__(message)
        self.status = status
        self.body = body


class BuilderUnavailable(BuilderError):
    """The sandbox itself failed (unreachable, unauthorized, HTTP error,
    malformed reply, or refused by the root interlock). NOT a command failure."""

    def __init__(self, message: str, *, reason: str, status: int | None = None,
                 body: str | None = None):
        super().__init__(message, status=status, body=body)
        self.reason = reason


@dataclass
class BuilderRunResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    duration_s: float = 0.0
    # builder /run's process-tree snapshot on a slow / timed-out call (2026-11-02)
    proc_snapshot: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


def auth_headers() -> dict[str, str]:
    """Bearer header the builder's require_internal_auth expects."""
    token = os.getenv("SQ_BUILDER_TOKEN", "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


# W1 final: the builder image is a toolchain superset of the agent image
# (dotnet 6-10, node 20, go 1.22, python 3.11 + pytest) and verified in prod,
# so an UNSET flag now means fallback OFF — a builder failure FAILS the step
# with a clear message instead of running untrusted repo commands inside the
# secrets-holding agent/worker container. SQ_BUILDER_LOCAL_FALLBACK=true stays
# as the incident escape hatch (child env is still allowlisted there).
_FALLBACK_DEFAULT = False


def local_fallback_enabled() -> bool:
    """SQ_BUILDER_LOCAL_FALLBACK — when true, a builder failure falls back to
    running the command inside the agent/worker container (pre-W1 behaviour,
    now with a scrubbed child env). Unset ⇒ _FALLBACK_DEFAULT (False):
    builder-only execution. Incident escape hatch: set it to true."""
    raw = os.getenv("SQ_BUILDER_LOCAL_FALLBACK", "").strip().lower()
    if not raw:
        return _FALLBACK_DEFAULT
    return raw in _TRUE


def _allow_root_run() -> bool:
    return os.getenv("SQ_BUILDER_ALLOW_ROOT_RUN", "").strip().lower() in _TRUE


def should_use_builder(cwd: str) -> bool:
    """True iff BUILDER_URL is set and cwd is on the shared workspaces volume
    (the only paths the builder can see)."""
    if not _builder_url() or not cwd:
        return False
    root = os.path.realpath(os.getenv("WORKSPACES_ROOT", "/workspaces").strip() or "/workspaces")
    real = os.path.realpath(cwd)
    return real == root or real.startswith(root.rstrip(os.sep) + os.sep)


def _reason_for_status(status: int) -> str:
    if status in (401, 403):
        return "unauthorized"
    return f"http_{status}"


# ── root interlock ────────────────────────────────────────────────────────
_HEALTH_TTL_S = 60.0
_health_cache: dict[str, Any] = {"url": None, "at": 0.0, "root": None}


def _builder_runs_as_root(url: str) -> Optional[bool]:
    """Read /healthz (open endpoint) once a minute. True = the builder would
    run /run commands as root (pre-W1 image), False = privilege drop shipped,
    None = could not tell (treated as unavailable by the caller)."""
    now = time.monotonic()
    if _health_cache["url"] == url and now - _health_cache["at"] < _HEALTH_TTL_S:
        return _health_cache["root"]
    try:
        r = httpx.get(f"{url}/healthz", timeout=10)
        data = r.json() if r.status_code == 200 else {}
    except Exception as e:  # noqa: BLE001
        _log.warning("builder healthz failed: %s: %s", type(e).__name__, str(e)[:160])
        return None
    root = data.get("run_as_root")
    # Old images do not report the field at all → they DO run as root.
    is_root = True if root is None else bool(root)
    _health_cache.update(url=url, at=now, root=is_root)
    return is_root


def run_sync(command: str, cwd: str, timeout: int, *, env: Optional[dict[str, str]] = None) -> BuilderRunResult:
    """POST /run. Raises BuilderUnavailable on any sandbox-level failure; a
    non-zero exit of the COMMAND is returned, not raised."""
    url = _builder_url()
    if not url:
        raise BuilderUnavailable("BUILDER_URL not set", reason="not_configured")
    if not auth_headers():
        raise BuilderUnavailable(
            "SQ_BUILDER_TOKEN not set in the agent environment — the builder "
            "rejects unauthenticated calls", reason="no_token",
        )
    if not _allow_root_run():
        root = _builder_runs_as_root(url)
        if root is None:
            raise BuilderUnavailable("builder /healthz unreachable", reason="unreachable")
        if root:
            raise BuilderUnavailable(
                "builder image runs commands as root (pre-hardening image); "
                "refusing to send untrusted commands — deploy the current "
                "squadcode-builder image or set SQ_BUILDER_ALLOW_ROOT_RUN=true",
                reason="root_builder",
            )
    deadline = int(timeout) if timeout else 600
    body: dict[str, Any] = {"command": command, "cwd": cwd, "timeout": deadline}
    if env:
        body["env"] = env
    t0 = time.perf_counter()
    try:
        r = httpx.post(f"{url}/run", json=body, headers=auth_headers(), timeout=deadline + 30)
    except Exception as e:  # noqa: BLE001
        raise BuilderUnavailable(
            f"builder unreachable: {type(e).__name__}: {str(e)[:200]}", reason="unreachable",
        ) from e
    if r.status_code != 200:
        raise BuilderUnavailable(
            f"builder /run HTTP {r.status_code}: {r.text[:200]}",
            reason=_reason_for_status(r.status_code), status=r.status_code, body=r.text[:800],
        )
    try:
        data = r.json()
        rc_raw = data.get("returncode")
        rc = -1 if rc_raw is None else int(rc_raw)  # NB: 0 is a valid (success) code
    except Exception as e:  # noqa: BLE001
        raise BuilderUnavailable(
            f"builder /run returned a malformed reply: {r.text[:200]}", reason="bad_reply",
        ) from e
    return BuilderRunResult(
        returncode=rc,
        stdout=str(data.get("stdout") or ""),
        stderr=str(data.get("stderr") or ""),
        timed_out=bool(data.get("timed_out") or False),
        duration_s=float(data.get("duration_s") or (time.perf_counter() - t0)),
        proc_snapshot=data.get("proc_snapshot") if isinstance(data.get("proc_snapshot"), dict) else {},
    )


def report_unavailable(caller: str, exc: BuilderUnavailable, *, fallback: bool) -> None:
    """Structured log + metric for a sandbox failure. Never raises."""
    action = "local_fallback" if fallback else "failed"
    _log.error(
        "builder_unavailable caller=%s reason=%s status=%s action=%s detail=%s",
        caller, exc.reason, exc.status, action, str(exc)[:300],
        extra={"event": "builder_unavailable", "caller": caller, "reason": exc.reason,
               "status": exc.status, "action": action},
    )
    try:
        from observability.metrics import builder_unavailable_total
        builder_unavailable_total.labels(caller=caller, reason=exc.reason, action=action).inc()
    except Exception as e:  # noqa: BLE001
        _log.debug("builder_unavailable metric skipped: %s", e)


def run_routed(command: str, cwd: str, timeout: int, *, caller: str) -> Optional[BuilderRunResult]:
    """Run `command` in the builder sandbox.

    Returns the result, or None when the builder failed AND the operator
    enabled SQ_BUILDER_LOCAL_FALLBACK (caller then runs locally, as before W1).
    Raises BuilderUnavailable when the builder failed and fallback is off
    (the default) — the step must fail with that error, never run locally."""
    # NB: BUILDER_URL unset (dev / single-container) never reaches here —
    # callers gate on should_use_builder() and run locally in that case.
    try:
        from integrations import build_memory as _bm  # noqa: PLC0415 — build-oom-retry (fix #8b)
        if not _bm.enabled():
            return run_sync(command, cwd, timeout)
        _env = _bm.profile_env(command)   # per-stack profile (Node heap sized to the builder cap)
        res = run_sync(command, cwd, timeout, env=_env) if _env else run_sync(command, cwd, timeout)
        res = _bm.retry_if_oom(command, cwd, timeout, res, run_sync)   # OOM → 1 low-memory retry
        from integrations import build_offload as _bo  # noqa: PLC0415 — build-oom-offload (owner 11-16 15:29)
        return _bo.maybe_offload(command, cwd, res, env=_env)   # still OOM → once on CodeBuild (15 GB)
    except BuilderUnavailable as e:
        fallback = local_fallback_enabled()
        report_unavailable(caller, e, fallback=fallback)
        if fallback:
            return None
        raise


UNAVAILABLE_MARKER = "[builder sandbox unavailable"
# preflight's missing_tool value for "the sandbox itself is down".
SANDBOX_UNAVAILABLE_TOOL = "builder-sandbox"

# Shown to the CUSTOMER (task status / PR evidence / chat) whenever a step
# failed because the sandbox was down — plain language, no internals.
CUSTOMER_UNAVAILABLE_TEXT = (
    "Squad's isolated build sandbox is temporarily unavailable, so this "
    "build/test step could not run. For security Squad never runs your code "
    "outside that sandbox. This is an infrastructure problem on Squad's side, not "
    "a problem in your code — nothing was pushed. Please retry in a few minutes."
)


def unavailable_message(exc: BuilderUnavailable) -> str:
    """Operator/LLM/customer-facing message for a failed step. Starts with
    UNAVAILABLE_MARKER so preflight classifies it as a setup failure (not a
    code error the model should try to 'fix'); the bracket holds the operator
    detail, the rest is safe to show the customer verbatim."""
    return (
        f"{UNAVAILABLE_MARKER}: {exc}] The command was NOT run. "
        f"{CUSTOMER_UNAVAILABLE_TEXT}"
    )


def setup_failure_text(missing_tool: str) -> str:
    """Customer-facing reason for a preflight setup failure."""
    if missing_tool == SANDBOX_UNAVAILABLE_TOOL:
        return CUSTOMER_UNAVAILABLE_TEXT
    if missing_tool == "memory":   # integrations/build_memory.py (fix #8b)
        return ("Build could not run: memory — Squad's build sandbox ran out of memory building "
                "this project, also after a retry with low-memory settings. This is a capacity "
                "limit on Squad's side, not a problem in your code; the build was NOT verified.")
    return (
        f"The build sandbox doesn't have `{missing_tool}` installed, so the build "
        f"could not be verified and nothing was pushed. This is an infrastructure "
        f"problem on Squad's side, not a problem in your code."
    )


def run_or_refuse(
    command: str, cwd: str, timeout: int, *, caller: str,
) -> tuple[Optional[BuilderRunResult], Optional[str]]:
    """Non-raising form of run_routed for callers that return a failure value:
      (result, None) — ran in the builder;
      (None, None)   — builder failed, SQ_BUILDER_LOCAL_FALLBACK=true → run locally;
      (None, msg)    — builder failed → FAIL the step with msg (never local)."""
    try:
        return run_routed(command, cwd, timeout, caller=caller), None
    except BuilderUnavailable as e:
        _log.warning("builder step refused caller=%s reason=%s", caller, e.reason)
        return None, unavailable_message(e)


def enabled() -> bool:
    return bool(_builder_url())


@dataclass
class BuildPreviewResult:
    ok: bool
    image_uri: str
    duration_s: float
    returncode: int
    timed_out: bool
    stdout_tail: str = ""
    stderr_tail: str = ""
    error: str | None = None


def make_preview_tag(prefix: str = "preview") -> str:
    """Docker-safe unique tag: prefix-<8 hex>. Avoids collisions between
    concurrent previews for the same repo + caches nothing."""
    suffix = "".join(secrets.choice(string.hexdigits.lower()) for _ in range(8))
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in (prefix or "preview"))
    return f"{safe[:48]}-{suffix}"


async def build_preview(
    *,
    cwd: str,
    tag: str,
    build_pack: str = "nixpacks",
    dockerfile: str | None = None,
    build_args: dict[str, str] | None = None,
    timeout_s: int | None = None,
) -> BuildPreviewResult:
    _url = _builder_url()
    if not _url:
        raise BuilderError("BUILDER_URL not set")
    body: dict[str, Any] = {
        "cwd": cwd,
        "tag": tag,
        "build_pack": build_pack,
    }
    if dockerfile:
        body["dockerfile"] = dockerfile
    if build_args:
        body["build_args"] = build_args
    if timeout_s:
        body["timeout_s"] = int(timeout_s)

    try:
        async with httpx.AsyncClient(timeout=timeout_s or _DEFAULT_TIMEOUT) as client:
            resp = await client.post(f"{_url}/build-preview", json=body, headers=auth_headers())
    except httpx.RequestError as e:
        raise BuilderError(f"builder unreachable: {type(e).__name__}: {e}") from e
    if resp.status_code >= 400:
        raise BuilderError(
            f"builder /build-preview HTTP {resp.status_code}",
            status=resp.status_code,
            body=resp.text[:800],
        )
    try:
        data = resp.json()
    except ValueError as e:
        raise BuilderError(f"builder /build-preview returned non-JSON: {resp.text[:200]}") from e

    return BuildPreviewResult(
        ok=bool(data.get("ok")),
        image_uri=str(data.get("image_uri") or ""),
        duration_s=float(data.get("duration_s") or 0.0),
        returncode=-1 if data.get("returncode") is None else int(data.get("returncode")),
        timed_out=bool(data.get("timed_out") or False),
        stdout_tail=str(data.get("stdout_tail") or ""),
        stderr_tail=str(data.get("stderr_tail") or ""),
        error=data.get("error"),
    )
