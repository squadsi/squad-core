"""squadcode CLI — local-dev orchestrator.

One command. Brings up EVERYTHING needed to run Squad locally
against the production DB:

    sq up         # tunnel + redis + agent + dashboard + trace tail
                  # multiplexes all stdouts into ONE terminal, Ctrl-C
                  # shuts everything down cleanly
    sq down       # kill anything left over
    sq status     # what's running
    sq logs SVC   # tail just one service's log (agent|dashboard|trace)
    sq            # shorthand for `sq up`

Run via: `python -m tools.sq` from inside services/agent.
Or alias: `alias sq='cd ~/Downloads/squadcode/Squadcode/services/agent && python -m tools.sq'`

Each child writes to a dedicated log file under /tmp/sq-local/ so you
can `tail -F` any of them independently from another pane.

Pieces:
  - SSH tunnel localhost:5433 → squadcode-prod RDS
  - Local Redis container (sq-local-redis on :6380)
  - uvicorn agent on :8001 with --reload
  - Next.js customer dashboard on :3001 (API_URL → localhost:8001)
  - tenant_trace --tail on Acme by default

Skip any piece via flags: --no-dashboard --no-trace --no-redis.
"""
from __future__ import annotations

import argparse
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from queue import Empty, Queue

# ── Config ──────────────────────────────────────────────────────────
RDS_HOST = "squadcode-prod.c09quy64yyvr.us-east-1.rds.amazonaws.com"
RDS_PORT = 5432
LOCAL_DB_PORT = 5433
LOCAL_REDIS_PORT = 6380
REDIS_CONTAINER = "sq-local-redis"
AGENT_PORT = 8001  # match your original .env.local PORT setting
DASHBOARD_PORT = 3001
DEFAULT_TENANT = "tenant_aa43b315816d96fe"  # Acme
EB_ENV = "SquadcodeAI"
EB_INSTANCE_INDEX = 1
SSH_KEY = Path.home() / ".ssh" / "acme-orgaws.pem"

_STATE = Path(os.environ.get("SQ_STATE_DIR", "/tmp/sq-local"))
_STATE.mkdir(parents=True, exist_ok=True)
TUNNEL_PID    = _STATE / "tunnel.pid"
AGENT_PID     = _STATE / "agent.pid"
AGENT_LOG     = _STATE / "agent.log"
DASHBOARD_PID = _STATE / "dashboard.pid"
DASHBOARD_LOG = _STATE / "dashboard.log"
TRACE_PID     = _STATE / "trace.pid"
TRACE_LOG     = _STATE / "trace.log"

AGENT_DIR = Path(__file__).resolve().parent.parent      # services/agent
REPO_ROOT = AGENT_DIR.parent.parent                     # repo root
DASHBOARD_DIR = REPO_ROOT / "apps" / "customer"

# ── Color (stdout TTY only) ─────────────────────────────────────────
_TTY = sys.stdout.isatty()
def _c(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _TTY else text
def green(s):  return _c(s, "32")
def red(s):    return _c(s, "31")
def yellow(s): return _c(s, "33")
def dim(s):    return _c(s, "2")
def cyan(s):   return _c(s, "36")
def magenta(s):return _c(s, "35")
def blue(s):   return _c(s, "34")

# Stable color per service so `[agent]` is always green, etc.
_SVC_COLOR = {
    "tunnel":    yellow,
    "redis":     magenta,
    "agent":     green,
    "ui":        cyan,
    "trace":     blue,
    "sq":        dim,
}

def log(svc: str, msg: str) -> None:
    color = _SVC_COLOR.get(svc, dim)
    print(f"{color(f'[{svc}]'):<22} {msg}", flush=True)


# ── Process helpers ─────────────────────────────────────────────────

def port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def evict_port(port: int) -> int:
    """Kill whatever process is holding `port`. Returns the killed PID
    (or 0 if nothing was bound). macOS/Linux only — uses `lsof`.

    Used at orchestrator start to prevent EADDRINUSE from a stale
    `next dev` / uvicorn left over from a previous run that didn't
    clean up its pidfile."""
    if not port_open("127.0.0.1", port):
        return 0
    try:
        r = subprocess.run(
            ["lsof", "-tiTCP:" + str(port), "-sTCP:LISTEN"],
            capture_output=True, text=True, timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return 0
    pids = [int(x) for x in r.stdout.split() if x.strip().isdigit()]
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            continue
    # Wait up to 3s for the port to free
    for _ in range(15):
        if not port_open("127.0.0.1", port):
            break
        time.sleep(0.2)
    # Force-kill anything still hanging
    for pid in pids:
        try:
            os.kill(pid, 0)   # still alive?
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            continue
    return pids[0] if pids else 0


def pid_alive(pidfile: Path) -> int:
    if not pidfile.exists():
        return 0
    try:
        pid = int(pidfile.read_text().strip())
        os.kill(pid, 0)
        return pid
    except (ValueError, ProcessLookupError, PermissionError):
        try:
            pidfile.unlink()
        except FileNotFoundError:
            pass
        return 0


def kill_pid(pid: int, name: str) -> None:
    try:
        # Kill the whole process group so children (e.g. uvicorn → workers)
        # don't get orphaned.
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGTERM)
        for _ in range(30):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                log("sq", f"{name} (pid {pid}) {green('stopped')}")
                return
            time.sleep(0.1)
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except Exception:
            os.kill(pid, signal.SIGKILL)
        log("sq", f"{name} (pid {pid}) {yellow('killed (SIGKILL)')}")
    except ProcessLookupError:
        pass


# ── EB instance lookup ──────────────────────────────────────────────

_eb_ip_cache: str | None = None

def get_eb_instance_ip() -> str:
    global _eb_ip_cache
    if _eb_ip_cache:
        return _eb_ip_cache
    log("sq", f"resolving EB instance #{EB_INSTANCE_INDEX} IP for env {EB_ENV}…")
    try:
        r = subprocess.run(
            ["eb", "ssh", EB_ENV, "-n", str(EB_INSTANCE_INDEX), "-c", "true"],
            capture_output=True, text=True, timeout=30,
        )
    except FileNotFoundError:
        sys.exit(red("`eb` CLI not found. Install with `pip install awsebcli`."))
    except subprocess.TimeoutExpired:
        sys.exit(red("`eb ssh` timed out resolving the instance IP."))
    text = r.stdout + r.stderr
    import re
    m = re.search(r"ec2-user@([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)", text)
    if not m:
        sys.exit(red(f"couldn't parse EB instance IP from `eb ssh`:\n{text}"))
    _eb_ip_cache = m.group(1)
    log("sq", f"EB instance #{EB_INSTANCE_INDEX} = {_eb_ip_cache}")
    return _eb_ip_cache


# ── Tunnel ──────────────────────────────────────────────────────────

def tunnel_up() -> None:
    if pid_alive(TUNNEL_PID) and port_open("127.0.0.1", LOCAL_DB_PORT):
        log("tunnel", f"{green('already up')} on localhost:{LOCAL_DB_PORT}")
        return
    ip = get_eb_instance_ip()
    cmd = [
        "ssh", "-i", str(SSH_KEY), "-N",
        "-o", "StrictHostKeyChecking=no",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-L", f"{LOCAL_DB_PORT}:{RDS_HOST}:{RDS_PORT}",
        f"ec2-user@{ip}",
    ]
    log("tunnel", f"opening localhost:{LOCAL_DB_PORT} → {RDS_HOST}:{RDS_PORT}")
    proc = subprocess.Popen(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    TUNNEL_PID.write_text(str(proc.pid))
    for _ in range(50):
        if port_open("127.0.0.1", LOCAL_DB_PORT):
            log("tunnel", f"{green('up')} (pid {proc.pid})")
            return
        if proc.poll() is not None:
            sys.exit(red(f"tunnel exited immediately (code {proc.returncode}). "
                         "Check SSH key + EB instance reachability."))
        time.sleep(0.2)
    sys.exit(red("tunnel didn't open within 10s — kill and retry"))


def tunnel_down() -> None:
    pid = pid_alive(TUNNEL_PID)
    if not pid:
        log("tunnel", dim("not running"))
        return
    kill_pid(pid, "tunnel")
    try:
        TUNNEL_PID.unlink()
    except FileNotFoundError:
        pass


# ── Redis ───────────────────────────────────────────────────────────

def redis_up() -> bool:
    """Returns True if redis is now up, False if skipped (no docker).

    Idempotent + defensive: handles already-running, stopped, dead,
    and name-conflict cases without manual intervention. The previous
    version assumed clean state; in practice the container ends up in
    weird states (kernel killed, docker daemon restarted mid-create,
    name claimed but container removed) and `docker run` returned 125.
    """
    if not shutil.which("docker"):
        log("redis", yellow("docker not installed — skipping"))
        return False

    # Already running and healthy?
    if port_open("127.0.0.1", LOCAL_REDIS_PORT):
        r = subprocess.run(
            ["docker", "ps", "-q", "-f", f"name={REDIS_CONTAINER}"],
            capture_output=True, text=True,
        )
        if r.stdout.strip():
            log("redis", f"{green('already running')} ({REDIS_CONTAINER})")
            return True
        # Port is held by something else — let the user know.
        log("redis", yellow(
            f"port {LOCAL_REDIS_PORT} is held by a NON-{REDIS_CONTAINER} "
            f"process — falling back; check `lsof -i:{LOCAL_REDIS_PORT}`"))
        return False

    # Force-remove any prior container by name (covers stopped, dead,
    # half-created, exited(125) etc.). `-f` is safe — never our running
    # one because the port-open check above caught that.
    subprocess.run(
        ["docker", "rm", "-f", REDIS_CONTAINER],
        capture_output=True, text=True,
    )

    log("redis", f"starting {REDIS_CONTAINER} on localhost:{LOCAL_REDIS_PORT}")
    r = subprocess.run([
        "docker", "run", "-d",
        "--name", REDIS_CONTAINER,
        "-p", f"{LOCAL_REDIS_PORT}:6379",
        "redis:7-alpine",
    ], capture_output=True, text=True)
    if r.returncode != 0:
        log("redis", red(f"docker run failed (exit {r.returncode}):\n{r.stderr.strip()}"))
        log("redis", yellow("agent will run with the in-process cache fallback"))
        return False

    # Wait up to 5s for redis to actually accept connections.
    for _ in range(25):
        if port_open("127.0.0.1", LOCAL_REDIS_PORT):
            log("redis", green("up"))
            return True
        time.sleep(0.2)
    log("redis", yellow(
        f"container started but port {LOCAL_REDIS_PORT} didn't open in 5s — "
        "agent will use in-process cache"))
    return False


def redis_down() -> None:
    if not shutil.which("docker"):
        return
    r = subprocess.run(
        ["docker", "ps", "-q", "-f", f"name={REDIS_CONTAINER}"],
        capture_output=True, text=True,
    )
    if not r.stdout.strip():
        log("redis", dim("not running"))
        return
    subprocess.run(["docker", "stop", REDIS_CONTAINER], capture_output=True)
    log("redis", green("stopped"))


# ── Multi-process stdout multiplexer ────────────────────────────────

class _Service:
    """A long-running child process whose stdout is streamed line-by-line
    into the orchestrator with a colored `[name]` prefix."""

    def __init__(self, name: str, cmd: list[str], cwd: Path,
                 env: dict[str, str], pidfile: Path, logfile: Path):
        self.name = name
        self.cmd = cmd
        self.cwd = cwd
        self.env = env
        self.pidfile = pidfile
        self.logfile = logfile
        self.proc: subprocess.Popen | None = None
        self.reader: threading.Thread | None = None

    def start(self, queue: Queue) -> None:
        # Truncate log
        self.logfile.write_text("")
        self.proc = subprocess.Popen(
            self.cmd, cwd=str(self.cwd), env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, start_new_session=True,
        )
        self.pidfile.write_text(str(self.proc.pid))
        log("sq", f"{self.name} {green('started')} (pid {self.proc.pid}, log {self.logfile})")
        self.reader = threading.Thread(
            target=self._pump, args=(queue,), daemon=True,
        )
        self.reader.start()

    def _pump(self, queue: Queue) -> None:
        assert self.proc and self.proc.stdout
        try:
            with self.logfile.open("a") as fh:
                for line in self.proc.stdout:
                    line = line.rstrip("\n")
                    if not line:
                        continue
                    fh.write(line + "\n")
                    fh.flush()
                    queue.put((self.name, line))
        except Exception as e:
            queue.put((self.name, f"<reader error: {e}>"))
        finally:
            rc = self.proc.wait() if self.proc else -1
            queue.put((self.name, f"<exited code={rc}>"))

    def stop(self) -> None:
        if not self.proc:
            return
        pid = self.proc.pid
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            try:
                self.proc.terminate()
            except Exception:
                pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except Exception:
                self.proc.kill()
        try:
            self.pidfile.unlink()
        except FileNotFoundError:
            pass


def _local_env() -> dict[str, str]:
    """Build the env for child processes. Load services/agent/.env.local
    with override=True so its values WIN over both shell env and the
    repo-root .env (which may carry stale DigitalOcean DATABASE_URL
    etc. from before the AWS migration). main.py loads .env.local with
    override=False, so without this pre-injection the stale root .env
    silently wins on collisions like DATABASE_URL → wrong DB, no
    pgvector, init_schema fails."""
    env = os.environ.copy()
    try:
        from dotenv import dotenv_values  # noqa: PLC0415
    except Exception:
        return env
    env_local = AGENT_DIR / ".env.local"
    if not env_local.exists():
        return env
    for k, v in dotenv_values(env_local).items():
        if v is not None:
            env[k] = v
    return env


def _build_agent_service() -> _Service:
    venv_python = AGENT_DIR / ".venv" / "bin" / "python"
    python_bin = str(venv_python) if venv_python.exists() else sys.executable
    # Original local-dev shape: 1 worker + --reload. Multi-worker
    # deadlocks on init_schema's CREATE/ALTER races (4 workers each
    # try to ALTER TABLE in parallel → AccessExclusiveLock conflicts).
    # Keep it simple.
    cmd = [
        python_bin, "-m", "uvicorn", "main:app",
        "--reload",
        "--host", "0.0.0.0",
        "--port", str(AGENT_PORT),
        "--log-level", "info",
    ]
    return _Service("agent", cmd, AGENT_DIR, _local_env(),
                    AGENT_PID, AGENT_LOG)


def _ensure_dashboard_deps() -> bool:
    """Install dashboard node_modules on first run."""
    if (DASHBOARD_DIR / "node_modules").exists():
        return True
    if not shutil.which("npm"):
        log("ui", red("npm not installed — skipping dashboard. brew install node?"))
        return False
    log("ui", "first run — installing dashboard deps (npm install, ~1 min)…")
    r = subprocess.run(["npm", "install"], cwd=str(DASHBOARD_DIR))
    return r.returncode == 0


def _build_dashboard_service() -> _Service | None:
    if not DASHBOARD_DIR.exists():
        log("ui", yellow(f"dashboard dir not found: {DASHBOARD_DIR}"))
        return None
    if not _ensure_dashboard_deps():
        return None
    env = _local_env()
    # Use 127.0.0.1 explicitly — Node resolves `localhost` to both
    # 127.0.0.1 and ::1 and tries IPv6 first on macOS. Uvicorn defaults
    # to IPv4-only binding (127.0.0.1), so ::1 attempts get ECONNRESET.
    env["API_URL"] = f"http://127.0.0.1:{AGENT_PORT}"
    cmd = ["npm", "run", "dev"]
    return _Service("ui", cmd, DASHBOARD_DIR, env, DASHBOARD_PID, DASHBOARD_LOG)


def _build_trace_service(tenant: str, spec: str | None) -> _Service:
    cmd = [sys.executable, "-m", "tools.tenant_trace",
           "--tail", "--tenant", tenant]
    if spec:
        cmd += ["--spec", spec]
    return _Service("trace", cmd, AGENT_DIR, _local_env(),
                    TRACE_PID, TRACE_LOG)


# ── Commands ────────────────────────────────────────────────────────

def cmd_up(args) -> int:
    log("sq", f"bringing up local Squad (state dir: {_STATE})")

    # 1. Tunnel (synchronous — must exist before agent connects)
    tunnel_up()

    # 2. Redis
    if not args.no_redis:
        redis_up()

    # 3. Build the multiplexed services. Kill any prior instances so
    # `sq up` always reattaches a fresh stdout — otherwise a port-in-use
    # error or an orphaned background process leaks across runs.
    for name, pidfile in (("agent", AGENT_PID), ("dashboard", DASHBOARD_PID),
                          ("trace", TRACE_PID)):
        existing = pid_alive(pidfile)
        if existing:
            log("sq", f"{name} from prior run (pid {existing}) — killing for fresh attach")
            kill_pid(existing, name)
            try:
                pidfile.unlink()
            except FileNotFoundError:
                pass

    # Also evict anything ELSE that's bound to our ports (e.g. a stale
    # `next dev` from a manual run, an orphaned uvicorn whose pidfile
    # we lost track of). EADDRINUSE on dashboard startup is the most
    # common confusing failure here.
    for name, port in (("agent", AGENT_PORT), ("dashboard", DASHBOARD_PORT)):
        evicted = evict_port(port)
        if evicted:
            log("sq", f"evicted stale process (pid {evicted}) holding port {port} for {name}")

    services: list[_Service] = []
    if not args.no_agent:
        services.append(_build_agent_service())
    if not args.no_dashboard:
        s = _build_dashboard_service()
        if s:
            services.append(s)
    if not args.no_trace:
        services.append(_build_trace_service(
            tenant=args.tenant or DEFAULT_TENANT,
            spec=args.spec,
        ))

    if not services:
        log("sq", yellow("nothing to start (all services skipped)"))
        return 0

    # 4. Start them + pump stdout to one queue
    queue: Queue = Queue()
    for svc in services:
        svc.start(queue)

    # Quick liveness reminder
    log("sq", f"agent: http://localhost:{AGENT_PORT}    dashboard: http://localhost:{DASHBOARD_PORT}")
    log("sq", dim("Ctrl-C to stop everything"))

    # 5. Main loop — drain queue, print prefixed lines
    try:
        while any((s.proc and s.proc.poll() is None) for s in services):
            try:
                name, line = queue.get(timeout=0.5)
            except Empty:
                continue
            color = _SVC_COLOR.get(name, dim)
            print(f"{color(f'[{name}]'):<22} {line}", flush=True)
    except KeyboardInterrupt:
        print()
        log("sq", "Ctrl-C received — shutting down…")
    finally:
        for svc in services:
            svc.stop()
        # Drain remaining queue messages so exit codes are visible.
        while True:
            try:
                name, line = queue.get_nowait()
            except Empty:
                break
            color = _SVC_COLOR.get(name, dim)
            print(f"{color(f'[{name}]'):<22} {line}", flush=True)
        log("sq", green("all child services stopped"))
        # Leave tunnel + redis up so `sq up` is fast on next run.
        # Use `sq down` to fully clean up.
    return 0


def cmd_down(args) -> int:
    # Stop all foreground-style services first
    for name, pidfile in (("agent", AGENT_PID), ("dashboard", DASHBOARD_PID),
                          ("trace", TRACE_PID)):
        pid = pid_alive(pidfile)
        if pid:
            kill_pid(pid, name)
            try:
                pidfile.unlink()
            except FileNotFoundError:
                pass
        else:
            log("sq", f"{name} {dim('not running')}")
    redis_down()
    tunnel_down()
    log("sq", green("everything stopped"))
    return 0


def cmd_status(args) -> int:
    t_pid = pid_alive(TUNNEL_PID)
    t_port = port_open("127.0.0.1", LOCAL_DB_PORT)
    a_pid = pid_alive(AGENT_PID)
    a_port = port_open("127.0.0.1", AGENT_PORT)
    d_pid = pid_alive(DASHBOARD_PID)
    d_port = port_open("127.0.0.1", DASHBOARD_PORT)
    tr_pid = pid_alive(TRACE_PID)
    r_running = False
    if shutil.which("docker"):
        r = subprocess.run(
            ["docker", "ps", "-q", "-f", f"name={REDIS_CONTAINER}"],
            capture_output=True, text=True,
        )
        r_running = bool(r.stdout.strip())
    def mark(ok): return green("UP") if ok else red("DOWN")
    print(f"  tunnel    (pid {t_pid or '-':>6}, port {LOCAL_DB_PORT}):  {mark(t_pid and t_port)}")
    print(f"  redis     ({REDIS_CONTAINER}, port {LOCAL_REDIS_PORT}): {mark(r_running)}")
    print(f"  agent     (pid {a_pid or '-':>6}, port {AGENT_PORT}):  {mark(a_pid and a_port)}")
    print(f"  dashboard (pid {d_pid or '-':>6}, port {DASHBOARD_PORT}):  {mark(d_pid and d_port)}")
    print(f"  trace     (pid {tr_pid or '-':>6}):                  {mark(tr_pid)}")
    return 0


def cmd_logs(args) -> int:
    """Tail one specific service's log file."""
    paths = {
        "agent":     AGENT_LOG,
        "dashboard": DASHBOARD_LOG,
        "ui":        DASHBOARD_LOG,
        "trace":     TRACE_LOG,
    }
    svc = args.service or "agent"
    if svc not in paths:
        sys.exit(red(f"unknown service '{svc}'. choices: {list(paths)}"))
    p = paths[svc]
    if not p.exists():
        sys.exit(red(f"no log at {p} — start the service first (`sq up`)"))
    try:
        subprocess.run(["tail", "-F", str(p)])
    except KeyboardInterrupt:
        print()
    return 0


# ── sync-env ────────────────────────────────────────────────────────

_ENV_LOCAL = AGENT_DIR / ".env.local"

# Keys we NEVER overwrite from EB — local-only overrides + local-dev knobs.
_PROTECTED_LOCAL = {
    # ── Local infrastructure overrides ─────────────────────────────────
    "DATABASE_URL",      # localhost:5433 (SSH tunnel target)
    "REDIS_URL",         # localhost:6380 (local container)
    # AWS creds: prod uses IMDS; local laptop has no IMDS so it needs the
    # actual access key in env. `eb printenv` masks AWS_ACCESS_KEY_ID as
    # `*****` — writing that to .env.local would break Bedrock. Protect both.
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_REGION",
    "PORT",              # 8001 (prod is 8000)
    "BASE_URL",
    "APP_URL",
    "PORTAL_URL",        # Next.js customer portal target (localhost:3001 in dev)
    "GOOGLE_REDIRECT_URI",  # Google OAuth doesn't need ngrok; use localhost in dev
    "CORS_ORIGINS",
    "SQ_AWS_LOGS_PROFILE",
    "SQUADCODE_ENV",
    # ── Test Slack app (NOT the live prod tokens) ──────────────────────
    "SLACK_APP_TOKEN",
    "SLACK_BOT_TOKEN",
    "SLACK_SIGNING_SECRET",
    "SLACK_CLIENT_ID",        # DEV app's OAuth client id
    "SLACK_CLIENT_SECRET",    # DEV app's OAuth client secret
    "SLACK_REDIRECT_URI",     # ngrok URL — Slack requires HTTPS for OAuth
    "SLACK_WEBHOOK_URL",
    # ── Local-dev knobs (intentionally NOT in EB) ──────────────────────
    "SQ_VERBOSE_LLM",
    "LOCAL_SHADOW_MODE",
    "BUILDER_URL",            # local dev may point at a local builder service
    # ── Things we DON'T want firing from local against prod services ───
    "SENTRY_DSN",             # set empty locally — don't pollute prod issue stream
    "SENTRY_ENVIRONMENT",
    "STRIPE_SECRET_KEY",      # set empty locally — never invoice from local agent
    "STRIPE_WEBHOOK_SECRET",
                                  # tenant_ids/team_ids; without it, local fights
                                  # prod for the live workspace's WS connection
    # ── DISABLE_* family — turn off prod-only background workers locally ──
    "DISABLE_BACKGROUND_WORKERS",
    "DISABLE_BUSINESS_TASK_LOOP",
    "DISABLE_FEEDBACK_WINDOW_SWEEP",
    "DISABLE_JIRA_POLL",
    "DISABLE_MERGE_RECONCILER",
    "DISABLE_PUSH_REPLAYER",
    "DISABLE_RECOVERY_AGENT",
}


def _parse_env_lines(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip():
            out[k.strip()] = v.strip()
    return out


def cmd_sync_env(args) -> int:
    """Pull current EB env vars and rewrite .env.local. EB is the
    source of truth: vars in local but NOT in EB are DROPPED as
    deprecated, except for the PROTECTED list (local-only overrides
    by design: DB tunnel URL, ports, test Slack tokens, CORS,
    SQ_AWS_LOGS_PROFILE).

    Use --keep-extras to preserve every local-only var (the old
    permissive behavior, in case you have a custom var you actually
    want to keep).

    Always backs up the existing file before overwriting."""
    from datetime import datetime

    if not _ENV_LOCAL.exists():
        sys.exit(red(f"missing: {_ENV_LOCAL}"))

    # Backup
    backup = _ENV_LOCAL.with_suffix(
        f".local.bak.{datetime.now():%Y%m%d_%H%M%S}",
    )
    shutil.copy(_ENV_LOCAL, backup)
    log("sq", f"backup: {backup}")

    # Read current local
    current_local = _parse_env_lines(_ENV_LOCAL.read_text())
    log("sq", f"current .env.local: {len(current_local)} vars")

    # Pull from EB
    log("sq", f"pulling eb printenv {EB_ENV}…")
    try:
        r = subprocess.run(
            ["eb", "printenv", EB_ENV],
            capture_output=True, text=True, timeout=60,
        )
    except FileNotFoundError:
        sys.exit(red("`eb` CLI not found. Install with `pip install awsebcli`."))
    if r.returncode != 0:
        sys.exit(red(f"eb printenv failed:\n{r.stderr}"))
    prod_env = _parse_env_lines(r.stdout)
    log("sq", f"prod EB: {len(prod_env)} vars")

    keep_extras = bool(getattr(args, "keep_extras", False))

    # Build result fresh — EB is the source of truth.
    merged: dict[str, str] = {}

    # 1. Protected local-only overrides (only if they exist in current).
    preserved: list[str] = []
    for k in _PROTECTED_LOCAL:
        if k in current_local:
            merged[k] = current_local[k]
            preserved.append(k)

    # 2. Everything from EB (except keys that should be local-only).
    added, updated = [], []
    for k, v in prod_env.items():
        if k in _PROTECTED_LOCAL:
            continue  # protected local value wins
        merged[k] = v
        if k not in current_local:
            added.append(k)
        elif current_local[k] != v:
            updated.append(k)

    # 3. Local-only vars that aren't in EB are DEPRECATED — drop unless
    # --keep-extras was passed.
    deprecated = [
        k for k in current_local
        if k not in prod_env and k not in _PROTECTED_LOCAL
    ]
    kept_extras: list[str] = []
    if keep_extras:
        for k in deprecated:
            merged[k] = current_local[k]
            kept_extras.append(k)
        deprecated = []

    # Re-render
    lines = [
        f"# .env.local — auto-synced from EB {EB_ENV} on "
        f"{datetime.now():%Y-%m-%d %H:%M:%S}.",
        "# DO NOT COMMIT. Local-only overrides preserved across syncs.",
        "# Vars not in EB are dropped as deprecated; pass --keep-extras to keep them.",
        "",
        "# ── Local overrides (NEVER pulled from EB) ──────────────",
    ]
    for k in sorted(_PROTECTED_LOCAL):
        if k in merged:
            lines.append(f"{k}={merged[k]}")
    if kept_extras:
        lines += ["", "# ── Local-only extras (kept via --keep-extras) ──────────"]
        for k in sorted(kept_extras):
            lines.append(f"{k}={merged[k]}")
    lines += ["", "# ── Synced from EB ──────────────────────────────────────"]
    for k in sorted(prod_env):
        if k in _PROTECTED_LOCAL:
            continue
        lines.append(f"{k}={merged[k]}")

    _ENV_LOCAL.write_text("\n".join(lines) + "\n")

    # Report
    log("sq", f"{green('synced')}: {len(added)} added, {len(updated)} updated, "
              f"{len(preserved)} protected, {len(deprecated)} dropped")
    if added:
        log("sq", f"  added (first 10):       {added[:10]}")
    if updated:
        log("sq", f"  updated (first 10):     {updated[:10]}")
    if preserved:
        log("sq", f"  protected (local):      {preserved}")
    if deprecated:
        log("sq", f"  dropped (deprecated):   {deprecated}")
        log("sq", dim("  → recover from backup if any were intentional, "
                      "or pass --keep-extras next run"))
    if kept_extras:
        log("sq", f"  kept-extras:            {kept_extras}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sq",
                                description="Squad local-dev orchestrator.")
    sub = p.add_subparsers(dest="cmd")

    up = sub.add_parser("up", help="bring up tunnel + redis + agent + dashboard + trace tail")
    up.add_argument("--no-redis",     action="store_true", help="skip redis container")
    up.add_argument("--no-agent",     action="store_true", help="skip the agent")
    up.add_argument("--no-dashboard", action="store_true", help="skip the customer dashboard")
    up.add_argument("--no-trace",     action="store_true", help="skip the trace tail")
    up.add_argument("--tenant", help=f"tenant for trace tail (default Acme: {DEFAULT_TENANT})")
    up.add_argument("--spec",   help="narrow trace tail to one spec_id")

    sub.add_parser("down",   help="stop everything")
    sub.add_parser("status", help="what's running")

    logs = sub.add_parser("logs", help="tail one service's local log")
    logs.add_argument("service", nargs="?", default="agent",
                      help="agent | dashboard | trace (default: agent)")

    se = sub.add_parser("sync-env",
        help="rewrite .env.local from EB env vars (deprecated locals dropped)")
    se.add_argument("--keep-extras", action="store_true",
        help="keep local-only vars that aren't in EB (default: drop as deprecated)")

    return p


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    cmd = args.cmd or "up"
    if cmd == "up":
        # Argparse default values for the up-specific flags must exist
        # when invoked via the implicit shorthand.
        for flag in ("no_redis", "no_agent", "no_dashboard", "no_trace",
                     "tenant", "spec"):
            if not hasattr(args, flag):
                setattr(args, flag, False if flag.startswith("no_") else None)
    return {
        "up":       cmd_up,
        "down":     cmd_down,
        "status":   cmd_status,
        "logs":     cmd_logs,
        "sync-env": cmd_sync_env,
    }[cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
