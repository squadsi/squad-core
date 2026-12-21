"""squad-core: OFF by default (build-oom-offload off); needs a cloud build service you configure.

integrations/build_offload.py — run ONLY out-of-memory builds once on AWS CodeBuild
(owner approved 2026-11-16 15:29, fix #8 option B, about $2/month).

When the builder sandbox (5 GiB) kills a build/test command for memory AND the one
low-memory retry of build_memory.retry_if_oom also runs out of memory, the command runs
ONCE on the dedicated CodeBuild project "squadcode-oom-offload" (BUILD_GENERAL1_LARGE,
15 GB / 8 vCPU, 20-min timeout, no env vars, no cache shared between tenants):

  1. the builder workspace (cwd) is zipped WITHOUT .git, dependency/build output dirs
     (node_modules, bin, obj, dist, ...) and secret-looking files (.env*, *.pem, *.key,
     .npmrc, .git-credentials, ...) and uploaded to
     s3://squadcode-build-sources-prod/oom-offload/<tenant>/<id>.zip (24h lifecycle; the
     object is deleted when the build ends);
  2. an inline buildspec runs .sq-offload/run.sh = re-install the Node dependencies the
     workspace had (they are not shipped), then the SAME command, then print the exit
     code + the cgroup memory peak;
  3. the exit code and the head + tail of the log (fix #6 clipping, utils.tool_output)
     come back as a normal BuilderRunResult whose output starts with OFFLOAD_NOTE.

If CodeBuild is unavailable / fails to start / faults, or the tenant used its monthly
minutes (SQ_BUILD_OOM_OFFLOAD_CAP_MIN, default 300, per tenant), the caller keeps the
honest "build could not run: memory" result, with one plain extra line saying why.

(default on; "off" in the flag store = rollback = exactly the
fix #8 behaviour). Never raises.
"""
from __future__ import annotations

import math
import os
import re
import shlex
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.build_offload")

CAP_FLAG = "SQ_BUILD_OOM_OFFLOAD_CAP_MIN"
DEFAULT_CAP_MIN = 300
PROJECT = "squadcode-oom-offload"
PREFIX = "oom-offload"
COMPUTE_LABEL = "15 GB"
PRICE_PER_MIN_USD = 0.02          # BUILD_GENERAL1_LARGE, Linux on-demand, us-east-1
MAX_WAIT_S = 26 * 60              # 20-min build timeout + queue/provisioning
MAX_ZIP_BYTES = 400 * 1024 * 1024
NODE_HEAP_MB = 12288              # 15 GB box - 3 GB headroom
OFFLOAD_NOTE = "[builder] the build needed more memory, so it ran on an external build server"
CAP_LINE = ("[builder] external build server not used: this workspace used its {cap} external build "
            "minutes for this month")
UNAVAILABLE_LINE = "[builder] external build server not available either ({why})"
_OFF = ("off", "0", "false", "no")
DOTNET_EF_VERSION = "8.0.*"
_EF_READONLY = re.compile(r"(?:^|[;&|]\s*)dotnet\s+ef\s+(?:migrations\s+(?:has-pending-model-changes|list)|dbcontext\s+list)\b")
EF_TIMEOUT_NOTE = "[builder] the database-change check took too long in the sandbox, so it ran on an external build server"

_SKIP_DIRS = frozenset({".git", "node_modules", "bin", "obj", "dist", ".angular", ".nx", ".next", ".nuxt",
                        "__pycache__", ".venv", "venv", ".gradle", ".terraform", ".cache", ".sq-offload",
                        ".vs", ".idea", "TestResults", "coverage"})
_SECRET_FILE = re.compile(
    r"^(?:\.env(?:\..+)?|\.npmrc|\.yarnrc(?:\.yml)?|\.git-credentials|\.netrc|\.pgpass|id_rsa.*|id_ed25519.*|"
    r".*\.(?:pem|key|pfx|p12|jks|keystore)|credentials(?:\.json)?|secrets?\.(?:json|ya?ml)|"
    r"appsettings\.(?:Local|Secrets?)\.json)$", re.I)
_SECRET_OK = re.compile(r"^\.env\.(?:example|sample|template|dist)$", re.I)
_RC_RE = re.compile(r"SQ_OFFLOAD_RC=(-?\d+)")
_PEAK_RE = re.compile(r"SQ_OFFLOAD_PEAK_BYTES=(\d+)")


# -- switches ---------------------------------------------------------------

def enabled(tenant_id: Optional[str] = None) -> bool:
    try:
        return False
    except Exception as e:  # noqa: BLE001 — flag store unreadable → env / default on
        _log.debug("build_offload.flag_read_failed", error=type(e).__name__)
        return False


def ef_timeout_on(tenant_id: Optional[str] = None) -> bool:
    try:
        return False
    except Exception as e:  # noqa: BLE001 — flag store unreadable → env / default on
        _log.debug("build_offload.ef_flag_read_failed", error=type(e).__name__)
        return False


def ef_readonly(command: str) -> bool:
    """PURE. A dotnet-ef command whose result is its exit code / output only (nothing written to the workspace)."""
    c = str(command or "")
    return bool(_EF_READONLY.search(c)) and " -o " not in c and "--output" not in c


def ef_timed_out(command: str, res: Any) -> bool:
    """PURE. The builder stopped a read-only dotnet-ef command for time."""
    return res is not None and bool(getattr(res, "timed_out", False)) and ef_readonly(command)


def cap_minutes(tenant_id: Optional[str] = None) -> int:
    try:
        from flags.service import env_or_flag  # noqa: PLC0415
        raw = env_or_flag(CAP_FLAG, str(DEFAULT_CAP_MIN), tenant_id=tenant_id)
    except Exception as e:  # noqa: BLE001
        _log.debug("build_offload.cap_read_failed", error=type(e).__name__)
        raw = os.getenv(CAP_FLAG, str(DEFAULT_CAP_MIN))
    try:
        return max(0, int(float(raw)))
    except (TypeError, ValueError):
        _log.debug("build_offload.cap_not_int", raw=str(raw)[:20])
        return DEFAULT_CAP_MIN


def configured() -> bool:
    """The agent/worker env names the CodeBuild source bucket (prod: docker-compose.eb.yml).
    Unset (dev / tests) → never reach AWS; the honest OOM result stays."""
    return False


def project_name() -> str:
    return PROJECT


def bucket() -> str:
    return "squadcode-build-sources-prod"


# -- per-tenant monthly minutes (Redis, in-process fallback) -----------------

_mem_minutes: dict = {}
_lock = threading.Lock()
_rclient: Any = None


def _redis():
    global _rclient
    if _rclient is False:
        return None
    if _rclient is not None:
        return _rclient
    try:
        import redis as _r  # noqa: PLC0415
        c = _r.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"),
                        socket_connect_timeout=1, socket_timeout=1, decode_responses=True)
        c.ping()
        _rclient = c
    except Exception as e:  # noqa: BLE001
        _log.info("build_offload.redis_unavailable_using_memory", error=str(e)[:120])
        _rclient = False
        return None
    return _rclient


def _month(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y%m")


def _key(tenant_id: str, month: str) -> str:
    return f"sq:oomoff:min:{tenant_id or '_none'}:{month}"


def used_minutes(tenant_id: str, month: Optional[str] = None) -> int:
    k = _key(tenant_id, month or _month())
    r = _redis()
    if r is not None:
        try:
            return int(r.get(k) or 0)
        except Exception as e:  # noqa: BLE001
            _log.debug("build_offload.redis_get_failed", error=type(e).__name__)
    with _lock:
        return int(_mem_minutes.get(k, 0))


def add_minutes(tenant_id: str, minutes: int, month: Optional[str] = None) -> None:
    k = _key(tenant_id, month or _month())
    r = _redis()
    if r is not None:
        try:
            r.incrby(k, int(minutes))
            r.expire(k, 40 * 86400)
            return
        except Exception as e:  # noqa: BLE001
            _log.debug("build_offload.redis_incr_failed", error=type(e).__name__)
    with _lock:
        _mem_minutes[k] = int(_mem_minutes.get(k, 0)) + int(minutes)


def billed_minutes(seconds: float) -> int:
    """CodeBuild bills per started minute."""
    return max(1, int(math.ceil(max(0.0, float(seconds or 0)) / 60.0)))


# -- card notes: finalize reads what happened for its workspace --------------

_notes: dict = {}


def _note(cwd: str, status: str, **extra: Any) -> None:
    with _lock:
        _notes[os.path.realpath(cwd or ".")] = {"status": status, "at": time.time(), **extra}


def pop_note(ws_path: str) -> Optional[dict]:
    """The offload outcome ('ran' | 'cap' | 'unavailable') of the latest OOM in ws_path or
    a directory under it (preflight may run in a sub-project); None = no offload."""
    if not ws_path:
        return None
    root = os.path.realpath(ws_path)
    best = None
    with _lock:
        for k in [k for k in _notes if k == root or k.startswith(root.rstrip(os.sep) + os.sep)]:
            n = _notes.pop(k)
            if best is None or n.get("at", 0) >= best.get("at", 0):
                best = n
    return best


# -- source zip ---------------------------------------------------------------

def _skip_file(name: str) -> bool:
    return bool(_SECRET_FILE.match(name)) and not _SECRET_OK.match(name)


def node_install_dirs(cwd: str, max_depth: int = 4) -> list:
    """Relative dirs that had a package.json AND a node_modules in the workspace (the
    deps are not shipped; run.sh re-installs them there)."""
    out = []
    base = os.path.realpath(cwd)
    for root, dirs, files in os.walk(base):
        rel = os.path.relpath(root, base)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if "package.json" in files and "node_modules" in dirs:
            out.append(rel)
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS] if depth < max_depth else []
    return sorted(out)


def _install_cmd(cwd: str, rel: str) -> str:
    d = os.path.join(cwd, rel)
    q = shlex.quote(rel)
    if os.path.isfile(os.path.join(d, "pnpm-lock.yaml")):
        inst = "corepack enable >/dev/null 2>&1; pnpm install --frozen-lockfile || pnpm install"
    elif os.path.isfile(os.path.join(d, "yarn.lock")):
        inst = "yarn install --frozen-lockfile || yarn install"
    elif os.path.isfile(os.path.join(d, "package-lock.json")):
        inst = "npm ci --no-audit --no-fund || npm install --no-audit --no-fund --legacy-peer-deps"
    else:
        inst = "npm install --no-audit --no-fund --legacy-peer-deps"
    return (f'echo "[offload] installing node dependencies in {rel}"; '
            f"(cd {q} && ({inst})) > /tmp/sq-deps.log 2>&1 || tail -n 40 /tmp/sq-deps.log")


def run_script(command: str, env: Optional[dict], install_dirs: list, cwd: str) -> str:
    """The script CodeBuild runs from the zip root (reads lockfile presence only)."""
    lines = ["#!/bin/bash",
             "export CI=true DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_NOLOGO=1 NG_CLI_ANALYTICS=false "
             "NPM_CONFIG_FUND=false NPM_CONFIG_AUDIT=false NPM_CONFIG_UPDATE_NOTIFIER=false",
             'cd "$CODEBUILD_SRC_DIR"']
    e = dict(env or {})
    from integrations import build_memory as _bm  # noqa: PLC0415
    if _bm.stack_of(command) == "node" and "max-old-space-size" not in (command or ""):
        e["NODE_OPTIONS"] = f"--max-old-space-size={NODE_HEAP_MB}"   # the bigger box's heap
    for k, v in sorted(e.items()):
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k)):
            lines.append(f"export {k}={shlex.quote(str(v))}")
    for rel in install_dirs:
        lines.append(_install_cmd(cwd, rel))
    if re.search(r"\bdotnet\s+ef\b", command or ""):   # the CodeBuild image has the SDK, not the EF CLI
        lines.append(f"dotnet tool install --global dotnet-ef --version {shlex.quote(DOTNET_EF_VERSION)} "
                     "> /tmp/sq-ef.log 2>&1 || tail -n 20 /tmp/sq-ef.log")
        lines.append('export PATH="$PATH:$HOME/.dotnet/tools"')
    lines += ["set +e", f"bash -c {shlex.quote(command)}", "rc=$?",
              'echo "SQ_OFFLOAD_RC=$rc"',
              "peak=$(cat /sys/fs/cgroup/memory.peak 2>/dev/null || "
              "cat /sys/fs/cgroup/memory/memory.max_usage_in_bytes 2>/dev/null || echo 0)",
              'echo "SQ_OFFLOAD_PEAK_BYTES=$peak"', "exit $rc"]
    return "\n".join(lines) + "\n"


def buildspec() -> str:
    return ("version: 0.2\nphases:\n  install:\n    runtime-versions:\n      dotnet: 8.0\n      nodejs: 20\n"
            "  build:\n    commands:\n      - bash .sq-offload/run.sh\n")


def zip_workspace(cwd: str, script: str, dest: str) -> tuple:
    """Zip cwd (no .git, no deps/build output, no secret-looking files, no symlinks) +
    .sq-offload/run.sh into dest. Returns (files, bytes, skipped_secret_files)."""
    base = os.path.realpath(cwd)
    n = total = skipped = 0
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=5) as z:
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not os.path.islink(os.path.join(root, d))]
            for f in files:
                p = os.path.join(root, f)
                if os.path.islink(p):
                    continue
                if _skip_file(f):
                    skipped += 1
                    continue
                try:
                    sz = os.path.getsize(p)
                except OSError as e:
                    _log.debug("build_offload.zip_skip_unreadable", error=type(e).__name__)
                    continue
                total += sz
                if total > MAX_ZIP_BYTES:
                    raise ValueError(f"workspace larger than {MAX_ZIP_BYTES // 1048576} MiB without dependencies")
                z.write(p, os.path.relpath(p, base))
                n += 1
        zi = zipfile.ZipInfo(".sq-offload/run.sh")
        zi.external_attr = 0o755 << 16
        z.writestr(zi, script)
    return n, os.path.getsize(dest), skipped


# -- CodeBuild ----------------------------------------------------------------

def _clients() -> tuple:
    from integrations.aws_eb_account import client as _eb_client  # noqa: PLC0415
    return _eb_client("s3"), _eb_client("codebuild"), _eb_client("logs")


def _read_log(logs: Any, group: str, stream: str, max_pages: int = 60) -> str:
    if not group or not stream:
        return ""
    out, token = [], None
    for _ in range(max_pages):
        kw = {"logGroupName": group, "logStreamName": stream, "startFromHead": True}
        if token:
            kw["nextToken"] = token
        r = logs.get_log_events(**kw)
        out += [e.get("message", "") for e in r.get("events") or []]
        nt = r.get("nextForwardToken")
        if not r.get("events") or nt == token:
            break
        token = nt
    return "".join(m if m.endswith("\n") else m + "\n" for m in out)


def _clip(text: str, limit: int = 12000) -> str:
    try:
        from utils import tool_output as _toc  # noqa: PLC0415 — fix #6 head + tail + outcome lines
        return _toc.clip(text, limit, force=True)
    except Exception as e:  # noqa: BLE001
        _log.debug("build_offload.clip_failed", error=type(e).__name__)
        return text[-limit:]


def _phases(b: dict) -> list:
    return [p for p in b.get("phases") or [] if isinstance(p, dict)]


def _failed_phase(b: dict) -> str:
    for p in _phases(b):
        if p.get("phaseStatus") not in (None, "SUCCEEDED"):
            return str(p.get("phaseType") or "")
    return ""


def _failed_before_build(b: dict) -> bool:
    return _failed_phase(b) in ("SUBMITTED", "QUEUED", "PROVISIONING", "DOWNLOAD_SOURCE", "INSTALL", "PRE_BUILD")


def _seconds(b: dict, t0: float) -> float:
    start, end = b.get("startTime"), b.get("endTime")
    if hasattr(start, "timestamp") and hasattr(end, "timestamp"):
        return max(0.0, (end - start).total_seconds())
    return time.time() - t0


def run_on_codebuild(command: str, cwd: str, *, tenant_id: str, env: Optional[dict] = None,
                     clients: Optional[tuple] = None, sleep: Callable = time.sleep,
                     max_wait_s: int = MAX_WAIT_S) -> dict:
    """Run once. Returns {ok, returncode, log, seconds, status, peak_mb, build_id} or
    {ok: False, error} when CodeBuild could not run it. Never raises."""
    t0 = time.time()
    key, s3 = "", None
    try:
        s3, cb, logs = clients or _clients()
        tdir = tempfile.mkdtemp(prefix="sq-offload-")
        zpath = os.path.join(tdir, "src.zip")
        script = run_script(command, env, node_install_dirs(cwd), cwd)
        files, zbytes, skipped = zip_workspace(cwd, script, zpath)
        safe_tid = re.sub(r"[^A-Za-z0-9_-]", "_", tenant_id or "_none")[:64]
        key = f"{PREFIX}/{safe_tid}/{uuid.uuid4().hex}.zip"
        with open(zpath, "rb") as fh:
            s3.put_object(Bucket="squadcode-build-sources-prod", Key=key, Body=fh, ServerSideEncryption="AES256")
        try:
            os.remove(zpath)
            os.rmdir(tdir)
        except OSError:
            _log.debug("build_offload.tmp_cleanup_failed")
        b = cb.start_build(projectName=project_name(), sourceTypeOverride="S3",
                           sourceLocationOverride=f"squadcode-build-sources-prod/{key}", buildspecOverride=buildspec(),
                           timeoutInMinutesOverride=20)["build"]
        bid = b["id"]
        _log.info("build_offload.started", build_id=bid, files=files, zip_bytes=zbytes,
                  skipped_secret_files=skipped, command=(command or "")[:160])
        status = b.get("buildStatus") or "IN_PROGRESS"
        while status == "IN_PROGRESS" and time.time() - t0 < max_wait_s:
            sleep(10)
            b = cb.batch_get_builds(ids=[bid])["builds"][0]
            status = b.get("buildStatus") or "IN_PROGRESS"
        if status == "IN_PROGRESS":
            try:
                cb.stop_build(id=bid)
            except Exception as e:  # noqa: BLE001
                _log.debug("build_offload.stop_failed", error=type(e).__name__)
            status = "TIMED_OUT"
        lg = b.get("logs") or {}
        text = _read_log(logs, lg.get("groupName", ""), lg.get("streamName", ""))
        m, peak, secs = _RC_RE.findall(text), _PEAK_RE.findall(text), _seconds(b, t0)
        if status in ("FAULT", "STOPPED") or (status == "FAILED" and not m and _failed_before_build(b)):
            return {"ok": False, "error": f"CodeBuild {status} in {_failed_phase(b) or 'setup'}",
                    "seconds": secs, "build_id": bid}
        rc = int(m[-1]) if m else (0 if status == "SUCCEEDED" else 1)
        return {"ok": True, "returncode": rc, "status": status, "log": text, "seconds": secs,
                "timed_out": status == "TIMED_OUT", "build_id": bid,
                "peak_mb": int(int(peak[-1]) / 1048576) if peak else 0}
    except Exception as e:  # noqa: BLE001 — unavailable: caller keeps the honest blocker
        _log.warning("build_offload.unavailable", error=f"{type(e).__name__}: {str(e)[:200]}")
        return {"ok": False, "error": type(e).__name__, "seconds": time.time() - t0}
    finally:
        if key and s3 is not None:
            try:
                s3.delete_object(Bucket="squadcode-build-sources-prod", Key=key)
            except Exception as e:  # noqa: BLE001 — the 24h lifecycle is the safety net
                _log.debug("build_offload.s3_delete_failed", error=type(e).__name__)


# -- the hook (builder_client.run_routed) -------------------------------------

def _tenant() -> str:
    try:
        from db_rls import current_tenant  # noqa: PLC0415
        return current_tenant() or ""
    except Exception as e:  # noqa: BLE001
        _log.debug("build_offload.tenant_unknown", error=type(e).__name__)
        return ""


def _append(res: Any, line: str) -> Any:
    try:
        res.stderr = (res.stderr or "") + "\n" + line
    except AttributeError:
        _log.debug("build_offload.append_skipped")
    return res


def maybe_offload(command: str, cwd: str, res: Any, *, env: Optional[dict] = None,
                  tenant_id: Optional[str] = None, runner: Optional[Callable] = None,
                  result_cls: Any = None) -> Any:
    """res = the result after the low-memory retry. Still OOM-marked → run once on
    CodeBuild (within the tenant's monthly minutes). Anything else → res unchanged.
    Never raises (an unexpected error keeps the honest OOM result)."""
    try:
        return _maybe_offload(command, cwd, res, env=env, tenant_id=tenant_id, runner=runner,
                              result_cls=result_cls)
    except Exception as e:  # noqa: BLE001
        _log.warning("build_offload.hook_failed", error=f"{type(e).__name__}: {str(e)[:200]}")
        return res


def _maybe_offload(command: str, cwd: str, res: Any, *, env: Optional[dict], tenant_id: Optional[str],
                   runner: Optional[Callable], result_cls: Any) -> Any:
    from integrations import build_memory as _bm  # noqa: PLC0415
    text = f"{getattr(res, 'stdout', '') or ''}\n{getattr(res, 'stderr', '') or ''}"
    if res is None:
        return res
    tid = tenant_id if tenant_id is not None else _tenant()
    ef_slow = not _bm.is_oom_marked(text) and ef_timed_out(command, res)
    if ef_slow and not ef_timeout_on(tid or None):
        return res
    if not ef_slow and not _bm.is_oom_marked(text):
        return res
    return res


# -- card lines (result card) ---------------------------------------------------

def card_line(status: str, lang: str = "en", cap: Optional[int] = None) -> str:
    ar = str(lang or "").lower().startswith("ar")
    if status == "ran":
        return ("البناء احتاج ذاكرة أكبر فمشي على سيرفر بناء خارجي." if ar else
                "The build needed more memory, so it ran on an external build server.")
    if status == "cap":
        c = cap or DEFAULT_CAP_MIN
        return (f"البناء احتاج ذاكرة أكبر، بس دقائق سيرفر البناء الخارجي لهالشهر خلصت ({c} دقيقة)، فما انبنى هناك."
                if ar else f"The build needed more memory, but this workspace used its {c} external build "
                "minutes for this month, so it was not run there.")
    if status == "unavailable":
        return ("البناء احتاج ذاكرة أكبر، وسيرفر البناء الخارجي ما كان متاح، فما انبنى." if ar else
                "The build needed more memory and the external build server was not available, so it "
                "was not built.")
    return ""


__all__ = ["enabled", "cap_minutes", "maybe_offload", "run_on_codebuild", "pop_note", "card_line",
           "zip_workspace", "run_script", "buildspec", "node_install_dirs", "used_minutes", "add_minutes",
           "billed_minutes", "OFFLOAD_NOTE", "CAP_FLAG"]
