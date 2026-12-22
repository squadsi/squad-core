"""
services/builder/runner.py — production-grade HTTP shim for sandboxed shell execution.

Squad builder runner responsibilities:
  - Execute agent-requested commands inside a clamped workspace.
  - Build preview Docker images from local checkouts.
  - Push preview images to ECR for Coolify/preview deployment.
  - Protect the host, customer repos, logs, credentials, and disk from dumb failures.

Hardening highlights vs the legacy version:
  - Optional internal bearer-token auth (SQ_BUILDER_TOKEN, opt-in).
  - Workspace path clamping AND Dockerfile path clamping.
  - Process-group kill on timeout (start_new_session + os.killpg) — the
    legacy `proc.kill()` left nixpacks/docker children running.
  - Stdout/stderr byte caps with redaction of common secret shapes.
  - Concurrency limits for /run and /build-preview.
  - Structured request IDs in every response.
  - Sanitized-clone for nixpacks UTF-8 issues, with binary-file
    blacklist (no PNG corruption) and streaming UTF-8 validation
    (no false positives on multi-byte chars at chunk boundaries).
  - Original customer working tree is NEVER mutated by preview build.

Endpoints:
  POST /run             — run a shell command, return completed result.
  POST /build-preview   — build + push a Docker image to ECR.
  GET  /healthz         — health.
  GET  /which           — report installed CLIs + versions.

Auth:
  Every endpoint except /healthz requires:
    Authorization: Bearer <SQ_BUILDER_TOKEN>
  When SQ_BUILDER_TOKEN is unset the builder FAILS CLOSED (401) unless
  SQ_ALLOW_UNSAFE_BUILDER=true (local testing only).

/run isolation (W1 security):
  /run children get an ALLOWLISTED env (no SQ_BUILDER_TOKEN / AWS_*) and, when
  the server is root, run as a non-root uid with no supplementary groups (no
  docker.sock). /healthz reports run_as_root so agents can refuse old images.

Compatibility:
  /run and /build-preview JSON payloads are SUPERSETS of the legacy
  shape — every field the agent's builder_client.py reads still exists
  with the same name and semantics. New fields are additive and ignored
  by older callers.
"""
from __future__ import annotations

import asyncio
import codecs
import os
import re
import secrets
import shlex
import shutil
import signal
import sys as _sys
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

if os.path.dirname(os.path.abspath(__file__)) not in _sys.path:   # tests load this file by path
    _sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sa_bedrock as _sa  # noqa: E402

# ═════════════════════════════════════════════════════════════════════
# Configuration
# ═════════════════════════════════════════════════════════════════════

WORKSPACES_ROOT = Path(os.getenv("WORKSPACES_ROOT", "/workspaces")).resolve()

# Default per-/run-call timeout (1800s = 30 min). Bumped from the
# legacy 900s on 2026-04-22 after a real .NET + Angular cold build
# took ≥905s. Hard cap is 2h to catch genuinely hung processes
# without bounding legitimate big builds.
DEFAULT_TIMEOUT_S = int(os.getenv("SQ_RUN_TIMEOUT_S", "1800"))
HARD_CAP_TIMEOUT_S = int(os.getenv("SQ_RUN_HARD_CAP_TIMEOUT_S", "7200"))

# Build-step deadline.
PREVIEW_BUILD_TIMEOUT_S = int(os.getenv("SQ_PREVIEW_BUILD_TIMEOUT", "1800"))

# Push-step deadline. SPLIT FROM BUILD on 2026-05-06 — reusing the
# build timeout for the push step caused tight builds to fail on
# slow upstream networks (a 2 GB Angular image at 5 MB/s pushes in
# ~7 min, but a 600s build timeout only allowed 600s for push too).
# Default 1800s gives push its own generous budget.
PREVIEW_PUSH_TIMEOUT_S = int(os.getenv("SQ_PREVIEW_PUSH_TIMEOUT", "1800"))

# Output bounds. The agent's response handler reads stdout/stderr
# fields; a 50 MB build log dropping into a Slack message would be
# bad UX. Truncate to 2 MB and signal via stdout_truncated flag.
MAX_STDOUT_BYTES = int(os.getenv("SQ_MAX_STDOUT_BYTES", str(2 * 1024 * 1024)))
MAX_STDERR_BYTES = int(os.getenv("SQ_MAX_STDERR_BYTES", str(2 * 1024 * 1024)))
TAIL_BYTES = int(os.getenv("SQ_TAIL_BYTES", "4000"))

# Concurrency. Without these, a runaway agent could fan out 50
# parallel builds and OOM the host. RUN is more permissive (cheap
# shell commands); BUILD is tighter (each one occupies docker daemon).
RUN_CONCURRENCY = int(os.getenv("SQ_RUN_CONCURRENCY", "8"))
BUILD_CONCURRENCY = int(os.getenv("SQ_BUILD_CONCURRENCY", "2"))

# Optional auth — opt-in. Empty = no auth (legacy behavior).
INTERNAL_AUTH_TOKEN = os.getenv("SQ_BUILDER_TOKEN", "").strip()

# ECR target. Image URIs are <PREVIEW_ECR_URI>:<sanitized_tag>.
PREVIEW_ECR_URI = os.getenv("PREVIEW_ECR_URI", "").strip()  # squad-core: no default registry
PREVIEW_AWS_REGION = os.getenv("AWS_REGION", "us-east-1").strip()
# W1 final: container IMDS is blocked by the host guard, so the builder can no
# longer mint an ECR token from the instance role itself. The EB host hook
# (.platform/hooks/prebuild/00-sq-host-guard.sh + 5-min cron) writes a fresh
# `aws ecr get-login-password` token (12 h validity, refreshed every 4 h) to
# this root-only file, mounted read-only. Absent ⇒ legacy instance-role login.
PREVIEW_ECR_PASSWORD_FILE = os.getenv(
    "SQ_PREVIEW_ECR_PASSWORD_FILE", "/run/sq-builder-secrets/ecr-password",
).strip()

# Builder-owned env vars. Callers cannot overwrite these via /run's
# `env` param. LD_PRELOAD / LD_LIBRARY_PATH are critical hardening:
# without them, a malicious caller could load a shared object that
# steals credentials from inside the runner process.
RESERVED_ENV_KEYS = frozenset({
    "HOME",
    "NUGET_PACKAGES",
    "DOTNET_CLI_HOME",
    "NPM_CONFIG_CACHE",
    "PATH",
    "PYTHONPATH",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
})

# Redact common secret shapes from /run + /build-preview output.
# Not exhaustive — covers the most catastrophic leaks (AWS, GitHub,
# Slack, generic key=value patterns). Add GCP/Azure when those
# providers are served. Each pattern with >=2 groups uses a
# backreference substitute (\1[REDACTED]) — safer than a closure
# that could late-bind to the wrong `pattern` if anyone refactors
# the loop to be lazy.
SECRET_VALUE_PATTERNS: list[re.Pattern] = [
    re.compile(r"(?i)(aws_access_key_id\s*=\s*)([^\s]+)"),
    re.compile(r"(?i)(aws_secret_access_key\s*=\s*)([^\s]+)"),
    re.compile(r"(?i)(aws_session_token\s*=\s*)([^\s]+)"),
    re.compile(r"(?i)((?:token|secret|password|passwd|pwd|api[_-]?key)\s*[=:]\s*)([^\s'\"]+)"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"ASIA[0-9A-Z]{16}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{20,}"),
]

run_sem = asyncio.Semaphore(RUN_CONCURRENCY)
build_sem = asyncio.Semaphore(BUILD_CONCURRENCY)


# ═════════════════════════════════════════════════════════════════════
# App + auth
# ═════════════════════════════════════════════════════════════════════

app = FastAPI(title="Squad Builder Runner", version="2.0.0")


async def require_internal_auth(authorization: Optional[str] = Header(default=None)) -> None:
    """Optional auth gate.

    In local/internal-only deployments, SQ_BUILDER_TOKEN may be empty.
    In production, set SQ_BUILDER_TOKEN and send:
        Authorization: Bearer <token>
    `secrets.compare_digest` prevents timing-attack-based token recovery.
    """
    if not INTERNAL_AUTH_TOKEN:
        # Secure default: refuse unauthenticated requests (fail closed).
        # The builder mounts the host docker socket, so an open /run is
        # effectively host root. Set SQ_BUILDER_TOKEN in every real
        # deployment. SQ_ALLOW_UNSAFE_BUILDER=true restores the old open
        # behavior for local-only testing.
        if os.getenv("SQ_ALLOW_UNSAFE_BUILDER", "").lower() in ("1", "true", "yes"):
            return
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="builder auth not configured (set SQ_BUILDER_TOKEN)",
        )
    expected = f"Bearer {INTERNAL_AUTH_TOKEN}"
    if not authorization or not secrets.compare_digest(authorization, expected):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="unauthorized")


# ── /run memory admission (2026-11-10 same-repo parallel) ────────────────
# Several tasks — also on the SAME repo — now run at once, each in its own
# workspace, all sharing this container's cgroup (mem_limit). A second heavy
# command (a real .NET solution build is ~3 GB) started while another is live
# would hit memory.max → Roslyn crash / OOM kill. Before a /run child starts
# while OTHER runs are live, wait (bounded, out of the call's own timeout)
# until the cgroup has SQ_BUILDER_RUN_MIN_HEADROOM_MB free (memory.max −
# (memory.current − inactive_file)). A lone run never waits; unreadable cgroup
# files or no memory.max → no wait (fail open). Off: SQ_BUILDER_RUN_MEM_GATE=off.
_runs_live = 0


def _mem_gate_enabled() -> bool:
    return (os.getenv("SQ_BUILDER_RUN_MEM_GATE", "on") or "on").strip().lower() not in (
        "0", "off", "false", "no")


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def _cgroup_headroom_mb(root: Path = Path("/sys/fs/cgroup")) -> Optional[float]:
    """Free memory of this container's cgroup v2 in MB (reclaimable page cache
    counted as free), or None when unknown / unlimited."""
    try:
        mx = (root / "memory.max").read_text().strip()
        if not mx or mx == "max":
            return None
        cur = int((root / "memory.current").read_text().strip())
        inactive = 0
        for line in (root / "memory.stat").read_text().splitlines():
            k, _, v = line.partition(" ")
            if k == "inactive_file":
                inactive = int(v.strip() or 0)
                break
        return (int(mx) - max(0, cur - inactive)) / (1024 * 1024)
    except (OSError, ValueError):
        return None


async def _await_mem_headroom(timeout: int, *, headroom=_cgroup_headroom_mb,
                              sleep=asyncio.sleep) -> float:
    """Seconds waited before a /run child may start (0 = admitted at once)."""
    if not _mem_gate_enabled() or _runs_live <= 0:
        return 0.0
    need = _env_num("SQ_BUILDER_RUN_MIN_HEADROOM_MB", 1536)
    budget = min(_env_num("SQ_BUILDER_RUN_MEM_WAIT_S", 600), max(0.0, timeout / 3))
    step = max(0.05, _env_num("SQ_BUILDER_RUN_MEM_POLL_S", 2))
    waited = 0.0
    while waited < budget:
        free = headroom()
        if free is None or free >= need or _runs_live <= 0:
            break
        await sleep(step)
        waited += step
    if waited:
        print(f"[builder] run_mem_admission waited={waited:.0f}s live={_runs_live} "
              f"headroom_mb={headroom()} need_mb={need:.0f}", flush=True)
    return waited


@asynccontextmanager
async def _limited(sem: asyncio.Semaphore):
    await sem.acquire()
    try:
        yield
    finally:
        sem.release()


# ═════════════════════════════════════════════════════════════════════
# Models
# ═════════════════════════════════════════════════════════════════════

class RunRequest(BaseModel):
    command: str = Field(..., min_length=1, max_length=100_000)
    cwd: str = Field(..., min_length=1)
    timeout: Optional[int] = Field(default=None, ge=1)
    env: Optional[dict[str, str]] = Field(default=None)

    @field_validator("env")
    @classmethod
    def _env_size_guard(cls, v: Optional[dict[str, str]]) -> Optional[dict[str, str]]:
        if not v:
            return v
        if len(v) > 128:
            raise ValueError("env may contain at most 128 keys")
        for k, value in v.items():
            if len(str(k)) > 128 or len(str(value)) > 8192:
                raise ValueError("env key/value too large")
        return v


class RunResult(BaseModel):
    """Response shape for /run.

    Fields the legacy agent caller expects (preserved verbatim):
      ok, returncode, stdout, stderr, duration_s, timed_out, cwd_resolved.
    Additive fields (legacy callers ignore these via .get):
      request_id, stdout_truncated, stderr_truncated.
    """
    ok: bool
    request_id: str
    returncode: int
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool
    duration_s: float
    timed_out: bool
    cwd_resolved: str
    # 2026-11-02 additive: {slow_mark_s, at_slow: [...], at_kill: [...]} — the
    # command's process tree on a slow / timed-out call (empty otherwise).
    proc_snapshot: dict[str, Any] = Field(default_factory=dict)


class BuildPreviewRequest(BaseModel):
    cwd: str = Field(..., description="Absolute or relative path under /workspaces containing checkout")
    build_pack: str = Field(default="nixpacks", description="dockerfile | nixpacks")
    dockerfile: Optional[str] = Field(default=None, description="Relative Dockerfile path (cwd-clamped)")
    build_args: Optional[dict[str, str]] = Field(default=None)
    tag: str = Field(..., min_length=1, max_length=256)
    timeout_s: Optional[int] = Field(default=None, ge=1)

    @field_validator("build_pack")
    @classmethod
    def _normalize_build_pack(cls, v: str) -> str:
        value = (v or "nixpacks").strip().lower()
        if value not in {"dockerfile", "nixpacks"}:
            raise ValueError("build_pack must be dockerfile or nixpacks")
        return value


class BuildPreviewResult(BaseModel):
    """Response shape for /build-preview.

    Legacy agent caller (services/agent/integrations/builder_client.py)
    reads: ok, image_uri, duration_s, returncode, timed_out, stdout_tail,
    stderr_tail, error. All preserved verbatim.

    Additive fields (legacy ignores these):
      request_id, build_pack_used, sanitized_files_count, sanitized_files_sample.
    """
    ok: bool
    request_id: str
    image_uri: str
    duration_s: float
    stdout_tail: str
    stderr_tail: str
    returncode: int
    timed_out: bool
    build_pack_used: str
    sanitized_files_count: int = 0
    sanitized_files_sample: list[str] = Field(default_factory=list)
    error: Optional[str] = None


# ═════════════════════════════════════════════════════════════════════
# Safety helpers
# ═════════════════════════════════════════════════════════════════════

def _new_request_id() -> str:
    return uuid.uuid4().hex[:12]


def _safe_cwd(raw_cwd: str) -> Path:
    """Resolve + clamp `cwd` to under WORKSPACES_ROOT."""
    p = Path(raw_cwd)
    if not p.is_absolute():
        p = WORKSPACES_ROOT / p
    p = p.resolve()
    try:
        p.relative_to(WORKSPACES_ROOT)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"cwd {raw_cwd!r} is not under {WORKSPACES_ROOT}",
        )
    if not p.exists():
        raise HTTPException(
            status_code=404,
            detail=f"cwd {p} does not exist — agent must clone here first",
        )
    if not p.is_dir():
        raise HTTPException(status_code=400, detail=f"cwd {p} is not a directory")
    return p


def _safe_child_path(root: Path, raw_path: str, *, must_exist: bool = False) -> Path:
    """Resolve a child path under root. Used for Dockerfile paths to
    block traversal attacks like dockerfile=../../etc/passwd."""
    candidate = (root / raw_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"path {raw_path!r} escapes workspace")
    if must_exist and not candidate.exists():
        raise HTTPException(status_code=404, detail=f"path {raw_path!r} does not exist")
    return candidate


def _bounded_timeout(value: Optional[int], default: int) -> int:
    return max(1, min(int(value or default), HARD_CAP_TIMEOUT_S))


def _sanitize_tag(tag: str) -> str:
    """Docker image tags: [A-Za-z0-9_.-]{1,128}, can't start with '.' or '-'."""
    t = re.sub(r"[^A-Za-z0-9_.-]", "-", tag or "preview")
    t = t.lstrip(".-") or "preview"
    return t[:128]


# Env names a /run child (UNTRUSTED customer/agent command) may inherit from
# the builder process. Everything else — SQ_BUILDER_TOKEN, AWS_*, ECR config —
# stays in the server. (W1 security, audit S-2: the old _merge_env passed the
# builder's whole env, including the bearer token, to every command.)
_RUN_ENV_ALLOWLIST = frozenset({
    "PATH", "HOME", "LANG", "LANGUAGE", "TZ", "TERM",
    "NUGET_PACKAGES", "DOTNET_CLI_HOME", "NPM_CONFIG_CACHE", "GOCACHE", "GOPATH",
    "CARGO_HOME", "RUSTUP_HOME", "GRADLE_USER_HOME", "MAVEN_USER_HOME", "JAVA_HOME",
    "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE",
    # uv (repos whose hooks / tests run through «uv run»): cache + managed Pythons in the cache volume
    "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "UV_NO_PROGRESS", "UV_LINK_MODE",
})
_RUN_ENV_PREFIXES = ("LC_", "DOTNET_")
_SECRETISH_ENV_RE = re.compile(
    r"(SECRET|TOKEN|PASSW|API_?KEY|_KEY$|PRIVATE|CREDENTIAL|AUTH|SESSION|DSN|^AWS_|^ECS_)",
    re.IGNORECASE,
)


def _untrusted_base_env() -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if (k in _RUN_ENV_ALLOWLIST or k.startswith(_RUN_ENV_PREFIXES))
        and not _SECRETISH_ENV_RE.search(k)
    }
    env.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    # AWS SDK/CLI in the child must never ask IMDS for the instance role.
    env["AWS_EC2_METADATA_DISABLED"] = "true"
    # No long-lived MSBuild reuse nodes / build server outliving a /run call
    # (2026-11-01: an idle reuse node held the /run output open → the call
    # hung to its timeout). Callers may still override via req.env.
    env.setdefault("MSBUILDDISABLENODEREUSE", "1")
    env.setdefault("DOTNET_CLI_USE_MSBUILD_SERVER", "0")
    return env


def _merge_env(extra: Optional[dict[str, str]], *, untrusted: bool = False) -> dict[str, str]:
    """Build the subprocess env.

    untrusted=True (/run): ALLOWLISTED builder env + caller extras.
    untrusted=False (server-side aws/docker/nixpacks for /build-preview):
    builder env minus the bearer token. Reserved keys are never overridable."""
    if untrusted:
        env = _untrusted_base_env()
    else:
        env = {k: v for k, v in os.environ.items() if k != "SQ_BUILDER_TOKEN"}
    if extra:
        for k, v in extra.items():
            key = str(k)
            if key in RESERVED_ENV_KEYS or key == "SQ_BUILDER_TOKEN":
                continue
            env[key] = str(v)
    return env


# ── Privilege drop for /run (W1 security, audit S-2) ───────────────────
# The server runs as root because /build-preview needs the host docker socket.
# /run executes UNTRUSTED commands, so its children are demoted to a non-root
# uid with NO supplementary groups (no docker group → no docker.sock → no host
# root) and cannot read the root server's /proc/<pid>/environ.
# Target uid = owner of the workspace dir (the agent's uid, so builds can write
# the tree), falling back to the image's "runner" user; never 0.
# SQ_BUILDER_RUN_AS=root disables the drop (incident escape hatch only).
def _privilege_drop_enabled() -> bool:
    return os.geteuid() == 0 and os.getenv("SQ_BUILDER_RUN_AS", "").strip().lower() != "root"


def _runner_ids() -> Optional[tuple[int, int, str]]:
    try:
        import pwd
        pw = pwd.getpwnam(os.getenv("SQ_BUILDER_RUN_USER", "runner") or "runner")
        return pw.pw_uid, pw.pw_gid, pw.pw_dir
    except Exception:  # noqa: BLE001
        return None


def _run_identity(cwd: Optional[Path]) -> Optional[tuple[int, int, dict[str, str]]]:
    """(uid, gid, env overrides) for an untrusted /run child, or None when no
    drop applies (not root / explicitly disabled). Raises 500 when root but no
    non-root identity can be resolved — fail closed, never run as root."""
    if not _privilege_drop_enabled():
        return None
    runner = _runner_ids()
    uid = gid = -1
    if cwd is not None:
        try:
            st = cwd.stat()
            if st.st_uid != 0:
                uid, gid = st.st_uid, st.st_gid
        except OSError:
            pass
    if uid <= 0:
        if runner is None or runner[0] == 0:
            raise HTTPException(status_code=500, detail="builder: no non-root identity for /run")
        uid, gid = runner[0], runner[1]
    overrides: dict[str, str] = {}
    if runner is None or uid != runner[0]:
        # Workspace owner != runner: give the child a private writable HOME +
        # caches (the shared cache volume belongs to runner).
        # Parent is root-owned (children cannot plant symlinks in it); only the
        # leaf is chowned, never following links. Tools create cache subdirs.
        parent = Path(os.getenv("SQ_BUILDER_RUN_HOMES", "/var/lib/sq-run-homes"))
        parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        home = parent / str(uid)
        if home.is_symlink():
            raise HTTPException(status_code=500, detail="builder: run home is a symlink")
        home.mkdir(mode=0o700, exist_ok=True)
        os.chown(home, uid, gid, follow_symlinks=False)
        overrides = {
            "HOME": str(home),
            "NPM_CONFIG_CACHE": str(home / ".caches/npm"),
            "NUGET_PACKAGES": str(home / ".caches/nuget"),
            "DOTNET_CLI_HOME": str(home / ".caches/dotnet"),
            "GOCACHE": str(home / ".caches/go-build"),
            "UV_CACHE_DIR": str(home / ".caches/uv"),
            "UV_PYTHON_INSTALL_DIR": str(home / ".caches/uv/python"),
        }
    return uid, gid, overrides


def run_as_root() -> bool:
    """What /healthz reports: would a /run child execute as root?"""
    if os.geteuid() != 0:
        return False
    if not _privilege_drop_enabled():
        return True
    r = _runner_ids()
    return r is None or r[0] == 0


def _redact(text: str) -> str:
    """Replace common secret shapes with [REDACTED]. Safe to call on
    empty/None-ish strings.

    For multi-group patterns (`(prefix=)(value)`), substitute the
    value (group 2) only, preserving the prefix so log readers can
    see the key name. The substitution uses regex backreferences
    (`\\1[REDACTED]`) — NOT a closure — so the redaction is safe
    against any future refactor that makes the loop lazy/async.
    """
    if not text:
        return text
    redacted = text
    for pattern in SECRET_VALUE_PATTERNS:
        if pattern.groups >= 2:
            redacted = pattern.sub(r"\1[REDACTED]", redacted)
        else:
            redacted = pattern.sub("[REDACTED]", redacted)
    return redacted


def _decode_and_limit(data: bytes, limit: int) -> tuple[str, bool]:
    """Decode bytes, cap to `limit` bytes (taking the TAIL — most
    relevant for diagnosing failures), and redact secrets.
    Returns (text, was_truncated)."""
    truncated = len(data) > limit
    if truncated:
        data = data[-limit:]
    return _redact(data.decode(errors="replace")), truncated


def _tail(text: str, limit: int = TAIL_BYTES) -> str:
    return _redact((text or "")[-limit:])


PIPE_GRACE_S = float(os.getenv("SQ_RUN_PIPE_GRACE_S", "5"))


def _session_pids(sid: int) -> list[int]:
    """PIDs whose session id is `sid` (the /run child we started with
    start_new_session=True). Catches helpers that moved to their own
    process group (`timeout` does), which os.killpg(sid) would miss."""
    pids: list[int] = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return pids
    for e in entries:
        if not e.isdigit():
            continue
        try:
            with open(f"/proc/{e}/stat") as f:
                stat = f.read()
            # fields after the "(comm)" — comm may contain spaces/parens
            rest = stat[stat.rindex(")") + 2:].split()
            # rest[0]=state rest[1]=ppid rest[2]=pgrp rest[3]=session
            if int(rest[3]) == sid and rest[0] != "Z":
                pids.append(int(e))
        except (OSError, ValueError, IndexError):
            continue
    return pids


# 2026-11-02: what a slow /run call is actually running. At the slow mark and
# right before a timeout kill, /run snapshots the command's session (pid,
# elapsed, CPU, masked cmdline) and returns it as `proc_snapshot`; the agent
# logs it on exec_build_budget.slow_call. 0 = off (rollback).
SNAPSHOT_AT_S = float(os.getenv("SQ_RUN_PROC_SNAPSHOT_S", "120") or 0)
SNAPSHOT_MAX_PROCS = 25


def _snapshot_session(sid: int) -> list[dict[str, Any]]:
    """[{pid, ppid, el_s, cpu_s, cmd}] of the live processes in session `sid`,
    oldest first, cmdline redacted + capped. Never raises."""
    rows: list[dict[str, Any]] = []
    try:
        hz = float(os.sysconf("SC_CLK_TCK") or 100)
        with open("/proc/uptime") as f:
            up = float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return rows
    for pid in _session_pids(sid):
        try:
            with open(f"/proc/{pid}/stat") as f:
                stat = f.read()
            rest = stat[stat.rindex(")") + 2:].split()
            comm = stat[stat.index("(") + 1:stat.rindex(")")]
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                raw = f.read().replace(b"\0", b" ").decode(errors="replace").strip()
            rows.append({
                "pid": pid, "ppid": int(rest[1]),
                "el_s": int(up - int(rest[19]) / hz),
                "cpu_s": round((int(rest[11]) + int(rest[12])) / hz, 1),
                "cmd": _redact(raw or f"[{comm}]")[:400],
            })
        except (OSError, ValueError, IndexError):
            continue
    rows.sort(key=lambda r: -r["el_s"])
    return rows[:SNAPSHOT_MAX_PROCS]


def _signal_session(sid: int, sig: int) -> None:
    try:
        os.killpg(sid, sig)
    except Exception:
        pass
    for pid in _session_pids(sid):
        try:
            os.kill(pid, sig)
        except Exception:
            pass


async def _exited_within(proc, seconds: float) -> bool:
    """True once the process itself exited. Polls returncode on purpose:
    asyncio's Process.wait() also waits for the pipe transports to close,
    which is exactly the hang being avoided."""
    deadline = time.monotonic() + max(0.0, float(seconds))
    while proc.returncode is None:
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.2)
    return True


async def _collect_pipes(sid: int, out_task, err_task) -> tuple[bytes, bytes]:
    tasks = [t for t in (out_task, err_task) if t is not None]
    if tasks:
        _done, pending = await asyncio.wait(tasks, timeout=PIPE_GRACE_S)
        if pending:
            # Descendants still hold our pipes (MSBuild reuse nodes, daemons
            # started by the command). The command itself is done — reap.
            _signal_session(sid, signal.SIGKILL)
            _done, pending = await asyncio.wait(pending, timeout=5)
            for t in pending:
                t.cancel()

    def _res(t) -> bytes:
        if t is None or not t.done() or t.cancelled() or t.exception() is not None:
            return b""
        return t.result() or b""
    return _res(out_task), _res(err_task)


async def _run_shell(
    cmd: list[str] | str,
    *,
    cwd: Optional[Path] = None,
    timeout: int,
    env: Optional[dict[str, str]] = None,
    stdout_limit: int = MAX_STDOUT_BYTES,
    stderr_limit: int = MAX_STDERR_BYTES,
    untrusted: bool = False,
    probe: Optional[dict] = None,
) -> tuple[int, str, str, bool, bool, bool]:
    """Run a command in a NEW PROCESS GROUP, kill the entire group on
    timeout (SIGTERM, then SIGKILL after 10s), and cap returned logs.

    The new-process-group dance matters: a shell pipeline like
    `aws ecr get-login-password | docker login` spawns 2+ subprocesses,
    and `proc.kill()` only kills the shell — the children stay running
    and consume CPU/memory. `os.killpg` propagates the signal to the
    whole group.

    Returns: (returncode, stdout, stderr, timed_out, stdout_truncated,
              stderr_truncated). `probe` (a dict, /run only) receives the
    process-tree snapshots: at_slow (SNAPSHOT_AT_S) / at_kill (before SIGTERM).
    """
    timed_out = False

    kwargs: dict[str, Any] = {
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "cwd": str(cwd) if cwd else None,
        "env": _merge_env(env, untrusted=untrusted),
        "start_new_session": True,  # required for os.killpg below
    }
    demote: Optional[list[str]] = None
    if untrusted:
        ident = _run_identity(cwd)
        if ident is not None:
            uid, gid, overrides = ident
            kwargs["env"].update(overrides)
            # uvicorn runs on uvloop, whose subprocess API rejects the
            # user=/group=/extra_groups= kwargs (ValueError: unexpected
            # kwargs). Drop privileges with util-linux setpriv instead —
            # loop-agnostic and also clears supplementary groups.
            demote = [
                "setpriv", f"--reuid={uid}", f"--regid={gid}",
                "--clear-groups", "--",
            ]

    if demote is not None:
        argv = ["/bin/sh", "-c", cmd] if isinstance(cmd, str) else list(cmd)
        proc = await asyncio.create_subprocess_exec(*demote, *argv, **kwargs)
    elif isinstance(cmd, str):
        proc = await asyncio.create_subprocess_shell(cmd, **kwargs)
    else:
        proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)

    # Read the pipes and wait for the COMMAND to exit — not for pipe EOF.
    # 2026-11-01: `dotnet build` leaves an MSBuild reuse node
    # (/nodeReuse:true) that inherits our stdout/stderr; communicate() then
    # never saw EOF and every build call hung to its full timeout (20 min
    # per todo) although the build had finished. Once the command exits,
    # descendants get PIPE_GRACE_S to flush, then the whole session is
    # killed and whatever was captured is returned.
    out_task = asyncio.ensure_future(proc.stdout.read()) if proc.stdout else None
    err_task = asyncio.ensure_future(proc.stderr.read()) if proc.stderr else None
    mark = SNAPSHOT_AT_S if probe is not None else 0.0
    if 0 < mark < timeout:
        exited = await _exited_within(proc, mark)
        if not exited:
            probe.update(slow_mark_s=int(mark), at_slow=_snapshot_session(proc.pid))
            exited = await _exited_within(proc, timeout - mark)
    else:
        exited = await _exited_within(proc, timeout)
    if not exited:
        timed_out = True
        if probe is not None and SNAPSHOT_AT_S > 0:
            probe["at_kill"] = _snapshot_session(proc.pid)
        # SIGTERM the whole session, give it 10s, then SIGKILL.
        _signal_session(proc.pid, signal.SIGTERM)
        if not await _exited_within(proc, 10):
            _signal_session(proc.pid, signal.SIGKILL)
            await _exited_within(proc, 5)
    stdout_bytes, stderr_bytes = await _collect_pipes(proc.pid, out_task, err_task)

    rc = proc.returncode if proc.returncode is not None else -1
    stdout, stdout_trunc = _decode_and_limit(stdout_bytes or b"", stdout_limit)
    stderr, stderr_trunc = _decode_and_limit(stderr_bytes or b"", stderr_limit)
    return rc, stdout, stderr, timed_out, stdout_trunc, stderr_trunc


# ═════════════════════════════════════════════════════════════════════
# Health / tooling
# ═════════════════════════════════════════════════════════════════════

@app.get("/healthz")
def healthz() -> dict[str, Any]:
    """Open endpoint — no auth required so docker compose health checks
    work without sharing the bearer token."""
    return {
        "ok": True,
        "version": app.version,
        "workspaces_root": str(WORKSPACES_ROOT),
        "workspaces_exists": WORKSPACES_ROOT.exists(),
        "auth_enabled": bool(INTERNAL_AUTH_TOKEN),
        # Agents refuse to send /run commands unless this is False (W1).
        "run_as_root": run_as_root(),
        "run_concurrency": RUN_CONCURRENCY,
        "build_concurrency": BUILD_CONCURRENCY,
        # 2026-11-01: the worker's project capacity valve drops parallel steps
        # 2 → 1 when these cgroup counters rise (agent initiatives/capacity_valve.py).
        "memory_events": _memory_events(),
        # 2026-11-10 same-repo parallel: /run memory admission (see _await_mem_headroom)
        "runs_live": _runs_live,
        "mem_headroom_mb": _cgroup_headroom_mb(),
    }


def _memory_events() -> dict[str, int] | None:
    """This container's cgroup v2 memory.events (max/oom/oom_kill/high), or None."""
    try:
        out: dict[str, int] = {}
        for line in Path("/sys/fs/cgroup/memory.events").read_text().splitlines():
            k, _, v = line.partition(" ")
            if k in ("max", "oom", "oom_kill", "high"):
                out[k] = int(v.strip() or 0)
        return out
    except (OSError, ValueError):
        return None


@app.get("/which", dependencies=[Depends(require_internal_auth)])
async def which() -> dict[str, Any]:
    """Report the tools this builder has so the agent can feed the
    list back into the model's system prompt."""
    probes = {
        "dotnet": ["dotnet", "--list-sdks"],
        "node": ["node", "--version"],
        "npm": ["npm", "--version"],
        "npx": ["npx", "--version"],
        "ng": ["ng", "version"],
        "pnpm": ["pnpm", "--version"],
        "yarn": ["yarn", "--version"],
        "go": ["go", "version"],
        "git": ["git", "--version"],
        "tsc": ["tsc", "--version"],
        "docker": ["docker", "--version"],
        "nixpacks": ["nixpacks", "--version"],
        "aws": ["aws", "--version"],
        "python": ["python", "--version"],
        "pytest": ["pytest", "--version"],
    }
    found: dict[str, str] = {}
    missing: list[str] = []
    for tool, cmd in probes.items():
        if shutil.which(cmd[0]) is None:
            missing.append(tool)
            continue
        try:
            rc, out, err, timed_out, _, _ = await _run_shell(cmd, timeout=15)
            if timed_out:
                found[tool] = "timeout"
                continue
            first = (out or err or f"exit={rc}").strip().splitlines()
            found[tool] = (first[0] if first else "ok")[:300]
        except Exception as exc:
            found[tool] = f"error: {type(exc).__name__}"
    return {"found": found, "missing": missing}


# ═════════════════════════════════════════════════════════════════════
# /run
# ═════════════════════════════════════════════════════════════════════

@app.post("/run", response_model=RunResult, dependencies=[Depends(require_internal_auth)])
async def run(req: RunRequest, request: Request) -> RunResult:
    request_id = request.headers.get("x-request-id") or _new_request_id()
    started = time.time()
    cwd = _safe_cwd(req.cwd)
    timeout = _bounded_timeout(req.timeout, DEFAULT_TIMEOUT_S)

    probe: dict[str, Any] = {}
    global _runs_live
    async with _limited(run_sem):
        waited = await _await_mem_headroom(timeout)
        _runs_live += 1
        try:
            rc, out, err, timed_out, out_trunc, err_trunc = await _run_shell(
                req.command,
                cwd=cwd,
                timeout=max(30, int(timeout - waited)),
                env=req.env,
                untrusted=True,
                probe=probe,
            )
        finally:
            _runs_live -= 1
    if waited:
        probe["mem_admission_wait_s"] = round(waited, 1)

    return RunResult(
        ok=(rc == 0 and not timed_out),
        request_id=request_id,
        returncode=rc,
        stdout=out,
        stderr=err,
        stdout_truncated=out_trunc,
        stderr_truncated=err_trunc,
        duration_s=round(time.time() - started, 2),
        timed_out=timed_out,
        cwd_resolved=str(cwd),
        proc_snapshot=probe,
    )


# ═════════════════════════════════════════════════════════════════════
# /agent-session + /sa-bedrock — single-agent CLI sessions (sa_bedrock.py)
# ═════════════════════════════════════════════════════════════════════
# The Claude Code CLI runs as an untrusted /run child (demoted uid, no groups,
# allowlisted env) and gets NO AWS credentials: its Bedrock calls come back to
# this server on loopback, which signs them with the session's short-lived
# sq-single-agent-bedrock role credentials. See sa_bedrock.py for the why.
BUILDER_PORT = int(os.getenv("SQ_BUILDER_PORT", "8500"))


class AgentSessionRequest(BaseModel):
    argv: list[str] = Field(..., min_length=1, max_length=200)
    cwd: str = Field(..., min_length=1)
    timeout: Optional[int] = Field(default=None, ge=30)
    env: Optional[dict[str, str]] = Field(default=None)
    bedrock: dict[str, str] = Field(...)
    models: Optional[list[str]] = Field(default=None, max_length=8)

    @field_validator("argv")
    @classmethod
    def _argv_guard(cls, v: list[str]) -> list[str]:
        if os.path.basename(v[0]) != "claude":
            raise ValueError("argv[0] must be the claude CLI")
        if sum(len(a) for a in v) > 400_000:
            raise ValueError("argv too large")
        return v

    @field_validator("env")
    @classmethod
    def _env_guard(cls, v: Optional[dict[str, str]]) -> Optional[dict[str, str]]:
        if v and (len(v) > 64 or any(len(str(k)) > 128 or len(str(x)) > 8192 for k, x in v.items())):
            raise ValueError("env too large")
        return v


class AgentSessionResult(RunResult):
    bedrock_calls: int = 0
    bedrock_denied: int = 0


@app.post("/agent-session", response_model=AgentSessionResult, dependencies=[Depends(require_internal_auth)])
async def agent_session(req: AgentSessionRequest, request: Request) -> AgentSessionResult:
    request_id = request.headers.get("x-request-id") or _new_request_id()
    started = time.time()
    cwd = _safe_cwd(req.cwd)
    exe = shutil.which("claude")
    if not exe:
        raise HTTPException(status_code=503, detail="claude CLI not installed in the builder")
    timeout = _bounded_timeout(req.timeout, DEFAULT_TIMEOUT_S)
    region = (req.bedrock.get("AWS_REGION") or "us-east-1").strip()
    try:
        gid = _sa.open_grant(req.bedrock, region=region, models=tuple(req.models or ()), ttl_s=timeout + 300)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"bedrock grant: {e}") from None
    env = _sa.caller_env(req.env)
    env.update(_sa.session_env(gid, region=region, port=BUILDER_PORT))
    probe: dict[str, Any] = {}
    global _runs_live
    try:
        async with _limited(run_sem):
            waited = await _await_mem_headroom(timeout)
            _runs_live += 1
            try:
                rc, out, err, timed_out, out_trunc, err_trunc = await _run_shell(
                    [exe, *req.argv[1:]], cwd=cwd, timeout=max(30, int(timeout - waited)),
                    env=env, untrusted=True, probe=probe,
                )
            finally:
                _runs_live -= 1
    finally:
        g = _sa.close_grant(gid)
    return AgentSessionResult(
        ok=(rc == 0 and not timed_out), request_id=request_id, returncode=rc,
        stdout=out, stderr=err, stdout_truncated=out_trunc, stderr_truncated=err_trunc,
        duration_s=round(time.time() - started, 2), timed_out=timed_out,
        cwd_resolved=str(cwd), proc_snapshot=probe,
        bedrock_calls=g.calls if g else 0, bedrock_denied=g.denied if g else 0,
    )


@app.post("/sa-bedrock/{gid}/{path:path}", include_in_schema=False)
async def sa_bedrock_proxy(gid: str, path: str, request: Request):
    g, model, op = _sa.check(gid, path, request.client.host if request.client else "")
    if g is None:
        return JSONResponse({"message": f"forbidden: {model}"}, status_code=403)
    body = await request.body()
    if len(body) > _sa.MAX_BODY:
        return JSONResponse({"message": "request too large"}, status_code=413)
    code, ctype, chunks = await asyncio.to_thread(_sa.forward, g, model, op, body, dict(request.headers))
    return StreamingResponse(chunks, status_code=code, media_type=ctype)


# ═════════════════════════════════════════════════════════════════════
# Nixpacks workspace preparation
# ═════════════════════════════════════════════════════════════════════

# Pass-through dirs that no language/framework detector ever needs to
# read (build outputs, vendored libs, build caches). Listed in the
# `.nixpacksignore` we drop into the build path AND in the sanitize
# scan's skip set so we don't waste cycles inspecting them.
_NIXPACKS_DEFAULT_IGNORES: tuple[str, ...] = (
    "node_modules/", "dist/", "build/", "out/", "target/", ".next/", ".angular/",
    ".nuxt/", ".cache/", ".turbo/", ".parcel-cache/", "coverage/", ".pytest_cache/",
    ".mypy_cache/", ".ruff_cache/", ".tox/", "__pycache__/", ".git/", "*.log",
    ".DS_Store", "src/assets/", "src/static/", "src/public/", "public/", "static/",
    "wwwroot/", "ClientApp/dist/", "vendor/", "third_party/", "vendored/",
)

# Binary file extensions that must NEVER be re-encoded as UTF-8.
# Latin-1 → UTF-8 maps every 0x80+ byte to a multi-byte sequence,
# DOUBLING file size for binary content and producing a corrupted
# asset that the browser can't parse.
#
# 2026-05-06 incident: my earlier sanitize re-encoded 1436 files
# including PNGs (`logo-dark.png`, `example.png`) — preview shipped
# with broken images. This blacklist is the fix.
_BINARY_EXTENSIONS: frozenset[str] = frozenset({
    # Images
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tif", ".tiff",
    ".avif", ".heic", ".heif",
    # Fonts
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    # Video / audio
    ".mp4", ".webm", ".mov", ".avi", ".mkv", ".mp3", ".wav", ".flac", ".ogg",
    ".m4a", ".m4v",
    # Archives & build artifacts
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".jar", ".war", ".class", ".pyc", ".pyo", ".o", ".so", ".a", ".lib",
    ".dll", ".exe", ".dylib",
    # Documents (binary)
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    # Misc
    ".db", ".sqlite", ".sqlite3", ".bin", ".dat", ".dump", ".wasm",
})

_SKIP_DIRS_FOR_SANITIZE: frozenset[str] = frozenset({
    "node_modules", "dist", "build", ".angular", ".next", ".cache", ".git",
    "coverage", ".turbo", ".parcel-cache", ".nuxt", "target", "out",
})


def _is_likely_binary(path: Path, head: bytes) -> bool:
    """Heuristic: extension blacklist OR a NUL byte in the first 8KB.
    The NUL-byte test is the same one `file(1)` and git use — text
    files essentially never contain 0x00."""
    return path.suffix.lower() in _BINARY_EXTENSIONS or b"\x00" in head


def _is_valid_utf8(path: Path, max_bytes: int = 5 * 1024 * 1024) -> bool:
    """Streaming UTF-8 validation. Reads the file in chunks through an
    incremental decoder so a multi-byte character spanning a chunk
    boundary doesn't trigger a false positive (the bug that made my
    earlier sanitize re-encode `src/styles.scss` and a thousand other
    perfectly-valid files on 2026-05-06).

    Returns True for valid UTF-8 (or files larger than `max_bytes` —
    we conservatively accept those rather than spend the I/O)."""
    try:
        size = path.stat().st_size
    except OSError:
        return True
    if size > max_bytes:
        return True

    decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
    try:
        with open(path, "rb") as f:
            while chunk := f.read(64 * 1024):
                try:
                    decoder.decode(chunk, final=False)
                except UnicodeDecodeError:
                    return False
            try:
                decoder.decode(b"", final=True)
            except UnicodeDecodeError:
                return False
    except OSError:
        return True
    return True


def _is_in_skipped_dir(rel: Path) -> bool:
    """True iff ANY component of `rel` is in the skip set. Catches
    nested skip dirs (e.g. `vendored/repo/.git/foo`) that a top-level
    prefix match would miss."""
    return any(part in _SKIP_DIRS_FOR_SANITIZE for part in rel.parts)


# Build-output directories that are ONLY safe to strip — they're
# fully regenerable and never imported by source code. Keep
# `src/assets/`, `public/`, etc. INTACT — components import fonts,
# icons, images from those paths and the build will fail if they're
# missing.
#
# 2026-05-08 incident: an earlier version of this list included
# `src/assets`, `public`, `wwwroot`, etc. — that broke every Angular
# component that imports a font file via `./assets/icons/fonts/...`
# Customer saw `Could not resolve "./assets/icons/fonts/..."` and
# the preview failed at build time. Lesson: nixpacks's UTF-8
# choking is a UTF-8 problem, not an "asset directory" problem.
# Fix the UTF-8 specifically; leave assets in place.
_DELETE_FROM_SANITIZED: tuple[str, ...] = (
    # Build outputs only — regenerated by `npm run build`, never
    # imported as source.
    "node_modules", "dist", "build", "out", "target",
    ".next", ".angular", ".nuxt", ".cache", ".turbo", ".parcel-cache",
    "coverage", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
)


def _strip_vendored_dirs_from_sanitized(sanitized: Path) -> list[str]:
    """Delete build-output directories from the sanitized copy.

    Returns list of removed directory paths (relative). Only strips
    directories that are NEVER imported by source code. Asset dirs
    (`src/assets/`, `public/`, etc.) are NOT in this list — they
    contain fonts/icons/images that components reference at build
    time, and removing them breaks the build.
    """
    removed: list[str] = []
    for rel in _DELETE_FROM_SANITIZED:
        target = sanitized / rel
        if target.exists() and target.is_dir():
            try:
                shutil.rmtree(target)
                removed.append(rel)
            except Exception as exc:
                print(
                    f"[builder] failed to strip vendored dir {rel}: "
                    f"{type(exc).__name__}: {exc}",
                    flush=True,
                )
    return removed


def _write_npmrc_legacy_peer_deps(build_path: Path) -> None:
    """Drop a `.npmrc` with `legacy-peer-deps=true` so the npm install
    inside the auto-generated nixpacks Dockerfile honors it.

    The `--env NPM_CONFIG_LEGACY_PEER_DEPS=true` flag we pass to
    nixpacks build only sets the env at runtime in the resulting image
    — npm reads peer-dep config from `.npmrc` at install time. Both
    paths together cover npm 7+ ERESOLVE failures on Studyportal-style
    package.json conflicts.
    """
    npmrc = build_path / ".npmrc"
    try:
        existing = npmrc.read_text(encoding="utf-8") if npmrc.exists() else ""
    except Exception:
        existing = ""
    if "legacy-peer-deps" in existing:
        return
    new_content = (existing.rstrip() + "\n" if existing else "") + (
        "# Auto-added by Squad builder for nixpacks preview build.\n"
        "legacy-peer-deps=true\n"
    )
    try:
        npmrc.write_text(new_content, encoding="utf-8")
    except Exception as exc:
        print(
            f"[builder] .npmrc write failed at {npmrc}: "
            f"{type(exc).__name__}: {exc}",
            flush=True,
        )


def _prepare_nixpacks_workspace(cwd: Path) -> tuple[Path, list[str], Optional[Path]]:
    """Return a workspace path safe to hand to nixpacks 1.41.

    nixpacks 1.41 walks the source tree calling `read_to_string()`
    (strict UTF-8) for framework detection and does NOT honor
    `.nixpacksignore` or `.dockerignore` during that scan (verified
    on prod 2026-05-06: vendored ISO-8859 files crashed every build
    with "stream did not contain valid UTF-8" regardless of which
    ignore file was present).

    The fix:
      1. ALWAYS sanitize-copy the workspace (no early exit). nixpacks
         reading vendored assets is the dominant failure class — only
         a sanitized copy keeps it honest.
      2. Delete `_DELETE_FROM_SANITIZED` directories from the copy.
         This is the primary protection: nixpacks can't fail on a
         file that doesn't exist.
      3. Walk the SANITIZED copy. Find any remaining text files that
         fail strict UTF-8 validation, re-encode them via Latin-1.
      4. Hand nixpacks the sanitized path. The original `cwd` is
         never modified.

    Why always-copy (changed 2026-05-08):
      - Previous behavior: skip the copy when no UTF-8 offenders found.
        That meant `_DELETE_FROM_SANITIZED` was never applied to the
        clean-looking workspace, and `_is_likely_binary` (NUL byte
        check) caused vendored files to be silently skipped from the
        offender list — leaving the ORIGINAL non-UTF-8 files visible
        to nixpacks via `cwd`.
      - New behavior: always work in a sanitized copy. The cost is
        one `shutil.copytree` per build; the benefit is reliable
        builds. Storage is ephemeral (temp dir cleaned up after build).

    Returns: (build_path, sanitized_files, temp_dir_to_cleanup).
    Caller MUST `shutil.rmtree(temp_dir_to_cleanup)` in a finally
    block when it isn't None.
    """
    scan_file_cap = int(os.getenv("SQ_NIXPACKS_SCAN_FILE_CAP", "20000"))
    scan_size_cap = int(os.getenv("SQ_NIXPACKS_SCAN_SIZE_CAP", str(5 * 1024 * 1024)))

    # Always sanitize-copy. The asset-dir strip below is the primary
    # protection; the UTF-8 re-encode is the secondary guard.
    temp_root = Path(tempfile.mkdtemp(prefix="sq-nixpacks-"))
    sanitized = temp_root / "ws"
    shutil.copytree(
        cwd,
        sanitized,
        symlinks=False,
        ignore=shutil.ignore_patterns(*_SKIP_DIRS_FOR_SANITIZE),
    )

    # Strip vendored asset dirs. nixpacks doesn't need them for
    # framework detection.
    stripped = _strip_vendored_dirs_from_sanitized(sanitized)
    if stripped:
        print(
            f"[builder] sanitize: stripped {len(stripped)} vendored dir(s) "
            f"from copy: {', '.join(stripped[:6])}"
            + (f" (+{len(stripped) - 6} more)" if len(stripped) > 6 else ""),
            flush=True,
        )

    # UTF-8 secondary pass on what's LEFT after the strip. Most non-UTF-8
    # files were under `src/assets/` which is now gone; this pass catches
    # anything else (e.g. a non-UTF-8 .scss file in src/styles).
    offenders: list[Path] = []
    inspected = 0
    for p in sanitized.rglob("*"):
        if inspected >= scan_file_cap:
            break
        if not p.is_file() or p.is_symlink():
            continue
        try:
            rel = p.relative_to(sanitized)
        except ValueError:
            continue
        if _is_in_skipped_dir(rel):
            continue
        try:
            size = p.stat().st_size
        except OSError:
            continue
        if size == 0 or size > scan_size_cap:
            continue
        try:
            with open(p, "rb") as f:
                head = f.read(8192)
        except OSError:
            continue
        if not head:
            continue
        inspected += 1
        # Three buckets:
        #   1. True binaries by extension (.png, .woff, .jpg, etc.) —
        #      KEEP. Source code imports these by path; deleting them
        #      breaks the build (`Could not resolve "./assets/icons/
        #      fonts/Untitled.woff"`). nixpacks may still choke when
        #      it tries to read them as UTF-8, but that's a nixpacks
        #      bug we can't paper over by deleting the customer's
        #      assets.
        #   2. Code-ish files (.js / .css / .html / .scss / .ts / .json)
        #      with NUL bytes — vendored minified bundles like
        #      select2.min.js. These are loaded at runtime via
        #      `<script>` or `url()` references, never imported at
        #      build time. DELETE — nixpacks doesn't need them and
        #      they break its UTF-8 reader.
        #   3. Other non-UTF-8 text — re-encode via Latin-1.
        ext = p.suffix.lower()
        is_real_binary = ext in _BINARY_EXTENSIONS
        if is_real_binary:
            # Bucket 1: keep, don't even check UTF-8 (would always
            # fail on a true binary).
            continue
        has_nul = b"\x00" in head
        if has_nul:
            # Bucket 2: code-ish file with NUL bytes — vendored
            # minified bundle. Delete from sanitized copy.
            try:
                p.unlink()
                rel_s = str(p.relative_to(sanitized)).replace("\\", "/")
                print(
                    f"[builder] sanitize: deleted vendored bundle "
                    f"(NUL bytes in code-ish file): {rel_s}",
                    flush=True,
                )
            except Exception:
                pass
            continue
        # Bucket 3: regular text file. Validate UTF-8.
        if not _is_valid_utf8(p, max_bytes=scan_size_cap):
            offenders.append(p)

    relpaths: list[str] = []
    for offender in offenders:
        try:
            rel = offender.relative_to(sanitized)
        except ValueError:
            continue
        rel_s = str(rel).replace("\\", "/")
        relpaths.append(rel_s)
        try:
            raw = offender.read_bytes()
            # Latin-1 decode never fails (single-byte mapping covers
            # 0x00-0xFF), so this is a safe lossless conversion. The
            # re-encoded UTF-8 bytes preserve all content; only the
            # multi-byte representation of non-ASCII characters changes.
            offender.write_text(raw.decode("latin-1"), encoding="utf-8")
        except Exception as exc:
            print(
                f"[builder] sanitize re-encode failed for {rel_s}: "
                f"{type(exc).__name__}: {exc}",
                flush=True,
            )

    return sanitized, relpaths, temp_root


def _ecr_login_cmd(registry: str) -> tuple[str, str]:
    """Shell command that logs the host docker daemon's client into ECR, and
    which credential source it uses: "file" (host-provided token — works with
    container IMDS blocked) or "instance_role" (legacy; needs IMDS)."""
    pw = Path(PREVIEW_ECR_PASSWORD_FILE) if PREVIEW_ECR_PASSWORD_FILE else None
    try:
        has_file = bool(pw and pw.is_file() and pw.stat().st_size > 0)
    except OSError:
        has_file = False
    if has_file:
        return (
            f"docker login --username AWS --password-stdin {shlex.quote(registry)} "
            f"< {shlex.quote(str(pw))}",
            "file",
        )
    return (
        f"aws ecr get-login-password --region {shlex.quote(PREVIEW_AWS_REGION)} "
        f"| docker login --username AWS --password-stdin {shlex.quote(registry)}",
        "instance_role",
    )


def _ecr_login_error(source: str) -> str:
    if source == "file":
        return (
            f"ECR login failed with the host-provided token ({PREVIEW_ECR_PASSWORD_FILE}) — "
            "the token may be expired: check /var/log/sq-host-guard.log and the "
            "sq-host-guard cron on the EB host, region, and docker socket access"
        )
    return (
        "ECR login failed via the EC2 instance role — container IMDS is blocked by the "
        "host guard, so the host must provide SQ_PREVIEW_ECR_PASSWORD_FILE "
        f"({PREVIEW_ECR_PASSWORD_FILE} missing); also check role policy "
        "SquadcodePreviewsEcrRW and docker socket access"
    )


def _write_nixpacks_ignore(cwd: Path) -> None:
    """Drop a `.nixpacksignore` into the build path. nixpacks 1.41
    doesn't honor this for its initial source scan (the sanitize-clone
    above is the actual fix), but newer versions might, and the file
    helps anyone reading the build path understand the build context."""
    target = cwd / ".nixpacksignore"
    lines = [
        "# Auto-generated by Squad builder. Do not commit.",
        "# Informational guard. The sanitized-copy is the real protection.",
        *_NIXPACKS_DEFAULT_IGNORES,
    ]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ═════════════════════════════════════════════════════════════════════
# /build-preview
# ═════════════════════════════════════════════════════════════════════

@app.post(
    "/build-preview",
    response_model=BuildPreviewResult,
    dependencies=[Depends(require_internal_auth)],
)
async def build_preview(req: BuildPreviewRequest, request: Request) -> BuildPreviewResult:
    request_id = request.headers.get("x-request-id") or _new_request_id()
    started = time.time()
    cwd = _safe_cwd(req.cwd)

    tag = _sanitize_tag(req.tag)
    image_uri = f"{PREVIEW_ECR_URI}:{tag}"
    build_timeout = _bounded_timeout(req.timeout_s, PREVIEW_BUILD_TIMEOUT_S)
    push_timeout = _bounded_timeout(req.timeout_s, PREVIEW_PUSH_TIMEOUT_S)
    build_pack = req.build_pack

    build_path = cwd
    temp_root: Optional[Path] = None
    nixpacks_ignore_path: Optional[Path] = None
    sanitized_files: list[str] = []

    async with _limited(build_sem):
        # 1. ECR login first. Fail early and clearly.
        registry = PREVIEW_ECR_URI.split("/", 1)[0]
        login_cmd, login_source = _ecr_login_cmd(registry)
        rc, lout, lerr, timed_out, _, _ = await _run_shell(login_cmd, timeout=120)
        if rc != 0 or timed_out:
            return BuildPreviewResult(
                ok=False,
                request_id=request_id,
                image_uri=image_uri,
                duration_s=round(time.time() - started, 2),
                stdout_tail=_tail(lout),
                stderr_tail=_tail(lerr),
                returncode=rc,
                timed_out=timed_out,
                build_pack_used=build_pack,
                error=_ecr_login_error(login_source),
            )

        try:
            # 2. CodeBuild parity: if the customer's repo carries a
            # Dockerfile, that's the source of truth — don't second-guess
            # it with nixpacks's auto-detector. Only fall back to nixpacks
            # when no Dockerfile exists.
            if build_pack == "nixpacks" and (cwd / "Dockerfile").exists():
                print(
                    f"[builder] cwd={cwd} has Dockerfile — using docker build "
                    "(CodeBuild parity) instead of nixpacks auto-detect",
                    flush=True,
                )
                build_pack = "dockerfile"

            # 3. Build.
            if build_pack == "nixpacks":
                build_path, sanitized_files, temp_root = _prepare_nixpacks_workspace(cwd)
                if sanitized_files:
                    print(
                        f"[builder] sanitized workspace at {temp_root} — "
                        f"re-encoded {len(sanitized_files)} non-UTF-8 file(s): "
                        f"{', '.join(sanitized_files[:5])}"
                        + (
                            f" (+{len(sanitized_files) - 5} more)"
                            if len(sanitized_files) > 5
                            else ""
                        ),
                        flush=True,
                    )
                else:
                    print(
                        f"[builder] workspace clean — no non-UTF-8 files, "
                        f"running nixpacks against original {cwd}",
                        flush=True,
                    )
                try:
                    _write_nixpacks_ignore(build_path)
                    nixpacks_ignore_path = build_path / ".nixpacksignore"
                except Exception as exc:
                    print(
                        f"[builder] .nixpacksignore write failed: "
                        f"{type(exc).__name__}: {exc}",
                        flush=True,
                    )

                # Drop a `.npmrc` with `legacy-peer-deps=true` so the
                # auto-generated nixpacks Dockerfile's `npm install`
                # honors it at install time (not just runtime).
                # Studyportal-specific failure mode 2026-05-06: ERESOLVE
                # peer-dep conflicts kill the build before any code runs.
                try:
                    _write_npmrc_legacy_peer_deps(build_path)
                except Exception as exc:
                    print(
                        f"[builder] .npmrc write failed: "
                        f"{type(exc).__name__}: {exc}",
                        flush=True,
                    )

                # Pass env vars to nixpacks so its auto-generated
                # Dockerfile inherits them at every RUN step. The
                # default-on flags below paper over CodeBuild ↔ nixpacks
                # config gaps that the customer already accepted in
                # their CodeBuild buildspec but nixpacks doesn't honor:
                #
                #   NPM_CONFIG_LEGACY_PEER_DEPS=true
                #     2026-05-06 customer incident: Studyportal's
                #     package.json has a peer-dep conflict that npm 7+
                #     rejects with ERESOLVE in 2.8s. CodeBuild passes
                #     because the customer's pipeline runs with
                #     legacy-peer-deps semantics. nixpacks's
                #     auto-generated `npm install` doesn't, so the
                #     preview build crashed every time. The npm error
                #     itself suggests this exact flag as the fix.
                #
                #   CI=true
                #     Tells some toolchains (Angular CLI, etc.) we're
                #     running in CI mode — disables interactive prompts
                #     that would hang the build.
                #
                # Operators can override or add more via the
                # SQ_NIXPACKS_EXTRA_ENV env var (comma-separated KEY=VAL).
                _nixpacks_env_pairs = [
                    "NPM_CONFIG_LEGACY_PEER_DEPS=true",
                    "CI=true",
                ]
                _extra = os.getenv("SQ_NIXPACKS_EXTRA_ENV", "").strip()
                if _extra:
                    _nixpacks_env_pairs.extend(
                        s.strip() for s in _extra.split(",") if s.strip()
                    )
                cmd: list[str] | str = [
                    "nixpacks", "build", str(build_path),
                    "--name", image_uri, "--no-cache",
                ]
                for _pair in _nixpacks_env_pairs:
                    cmd.extend(["--env", _pair])
                cmd_cwd = build_path
            else:
                dockerfile_rel = req.dockerfile or "Dockerfile"
                dockerfile_abs = _safe_child_path(cwd, dockerfile_rel, must_exist=True)
                cmd = ["docker", "build", "-f", str(dockerfile_abs), "-t", image_uri]
                for k, v in (req.build_args or {}).items():
                    # Docker build args can leak into image history.
                    # Callers wanting real secrets should use BuildKit
                    # `--secret` instead. We accept build_args for API
                    # compat and document the trade-off here.
                    cmd.extend(["--build-arg", f"{k}={v}"])
                cmd.append(str(cwd))
                cmd_cwd = cwd

            rc, bout, berr, timed_out, _, _ = await _run_shell(
                cmd, cwd=cmd_cwd, timeout=build_timeout,
            )
            if rc != 0 or timed_out:
                return BuildPreviewResult(
                    ok=False,
                    request_id=request_id,
                    image_uri=image_uri,
                    duration_s=round(time.time() - started, 2),
                    stdout_tail=_tail(bout),
                    stderr_tail=_tail(berr),
                    returncode=rc,
                    timed_out=timed_out,
                    build_pack_used=build_pack,
                    sanitized_files_count=len(sanitized_files),
                    sanitized_files_sample=sanitized_files[:20],
                    error=(
                        "build failed"
                        if not timed_out
                        else f"build timed out after {build_timeout}s"
                    ),
                )

            # 4. Push. Has its OWN timeout — splitting from build was
            # the 2026-05-06 fix for a 2 GB Angular image stalling on
            # a tight build budget that left no headroom for upload.
            push_rc, pout, perr, push_timed_out, _, _ = await _run_shell(
                ["docker", "push", image_uri],
                timeout=push_timeout,
            )
            if push_rc != 0 or push_timed_out:
                return BuildPreviewResult(
                    ok=False,
                    request_id=request_id,
                    image_uri=image_uri,
                    duration_s=round(time.time() - started, 2),
                    stdout_tail=_tail(bout + "\n---push---\n" + pout),
                    stderr_tail=_tail(berr + "\n---push---\n" + perr),
                    returncode=push_rc,
                    timed_out=push_timed_out,
                    build_pack_used=build_pack,
                    sanitized_files_count=len(sanitized_files),
                    sanitized_files_sample=sanitized_files[:20],
                    error=(
                        "ECR push failed"
                        if not push_timed_out
                        else f"ECR push timed out after {push_timeout}s"
                    ),
                )

            return BuildPreviewResult(
                ok=True,
                request_id=request_id,
                image_uri=image_uri,
                duration_s=round(time.time() - started, 2),
                stdout_tail=_tail(bout + "\n---push---\n" + pout, 2000),
                stderr_tail=_tail(berr + "\n---push---\n" + perr, 2000),
                returncode=0,
                timed_out=False,
                build_pack_used=build_pack,
                sanitized_files_count=len(sanitized_files),
                sanitized_files_sample=sanitized_files[:20],
            )
        finally:
            # Never leak builder-generated files into the customer
            # repo or into the temp dir's parent.
            if nixpacks_ignore_path is not None:
                try:
                    nixpacks_ignore_path.unlink(missing_ok=True)
                except Exception as exc:
                    print(
                        f"[builder] .nixpacksignore cleanup failed: "
                        f"{type(exc).__name__}: {exc}",
                        flush=True,
                    )
            if temp_root is not None:
                try:
                    shutil.rmtree(temp_root, ignore_errors=True)
                except Exception as exc:
                    print(
                        f"[builder] temp cleanup failed: "
                        f"{type(exc).__name__}: {exc}",
                        flush=True,
                    )
