#!/usr/bin/env python3
"""v2/journey/stack_journey.py — builds and holds ONE project's throwaway local full
stack for the journey walk (stdlib only; copied into the run dir with seed.py and
executed by the builder sandbox, or locally for offline replays).

  plan.json -> resources check -> database (docker sibling container sharing the
  builder's network namespace, or an external local server for replays) -> build the
  back -> schema from the project's own ORM (migrations, else the current model) ->
  introspect -> synthetic domain-shaped seed (seed.py) -> start helper services and the
  back with the scrubbed config (secrets dummy, outbound = dead proxy, local JWT
  secret) -> build the front pointed at a same-origin proxy -> serve it -> ready.json
  -> hold until <run_dir>/done (or hold_s) -> stop everything, remove the DB container.

ready.json: {"ok": true, ports…, "seed": {…}, "schema": "migrations|model"} or
{"ok": false, "phase": …, "error": …, "log_tail": …}. Never leaves children behind.
"""
import http.client
import http.server
import json
import os
import re
import shlex
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time

RUN = os.path.abspath(sys.argv[2] if len(sys.argv) > 2 else os.getcwd())
LOG = os.path.join(RUN, "stack.log")
PROCS = []
CONTAINERS = []
THROWAWAY = {"on": True, "filled": [], "parsed": False}   # sq-journey-complete: required config → throwaway values
sys.path.insert(0, RUN)


def log(msg):
    with open(LOG, "a") as f:
        f.write(time.strftime("%H:%M:%S ") + str(msg) + "\n")


def debug(msg):
    """Poll-loop noise (connection refused while a service starts) — kept out of
    stack.log so its tail (shown in "journey not run: …") stays the real error."""
    with open(os.path.join(RUN, "debug.log"), "a") as f:
        f.write(time.strftime("%H:%M:%S ") + str(msg) + "\n")


def tail(path, n=2500):
    try:
        with open(path, errors="replace") as f:
            return f.read()[-n:]
    except OSError as e:
        log("ignored %s (stack_journey.py:47)" % type(e).__name__)
        return "(no log: %s)" % e


def write_state(obj):
    p = os.path.join(RUN, "ready.json")
    with open(p + ".tmp", "w") as f:
        json.dump(obj, f)
    os.replace(p + ".tmp", p)


def phase(name):
    log("PHASE " + name)
    try:
        with open(os.path.join(RUN, "phase.txt"), "w") as f:
            f.write(name)
    except OSError:
        log("ignored %s (stack_journey.py:63)" % sys.exc_info()[0].__name__)
        pass


def stop_all():
    for p in PROCS:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except OSError:
            log("ignored %s (stack_journey.py:71)" % sys.exc_info()[0].__name__)
            pass
    time.sleep(2)
    for p in PROCS:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            log("ignored %s (stack_journey.py:77)" % sys.exc_info()[0].__name__)
            pass
    for c in CONTAINERS:
        subprocess.run(["docker", "rm", "-f", c], capture_output=True, timeout=120)
        log("removed container %s" % c)


def error_lines(path, n=8):
    """The first exception / error lines of a log (a .NET stack trace's message is at its
    top, so the plain tail alone only shows "at ..." frames)."""
    try:
        with open(path, errors="replace") as f:
            lines = f.readlines()
    except OSError as e:
        log("ignored %s (stack_journey.py:error_lines)" % type(e).__name__)
        return ""
    hits = [ln.strip()[:300] for ln in lines if re.search(r"(?i)exception:|error[: ]|failed|fatal", ln)
            and not ln.lstrip().startswith("at ")]
    # sq-draft: the app's own frames of the first exception (the BCL / DI frames above them were all
    # the 4000-char record kept, so "Value cannot be null (Parameter 'origin')" never said where)
    first = next((i for i, ln in enumerate(lines) if re.search(r"Exception:", ln)), -1)
    own = [ln.strip()[:240] for ln in lines[first + 1: first + 80] if ln.lstrip().startswith("at ")
           and not re.match(r"\s*at (System|Microsoft)\.", ln)][:6] if first >= 0 else []
    return "\n".join(hits[:n] + own)


_DUMP_NOISE = re.compile(r"Capturing|Permission denied|journalctl|dmesg|/proc/|upgrade step|^\s*$|^\s+\S+$")


def container_tail(n=400, keep=30):
    """The DB container's own last words (a crash dump's capture chatter filtered out)."""
    out = []
    for c in CONTAINERS:
        r = subprocess.run(["docker", "logs", "--tail", str(n), c], capture_output=True, text=True, timeout=60)
        lines = [ln.strip()[:240] for ln in ((r.stdout or "") + (r.stderr or "")).splitlines()
                 if not _DUMP_NOISE.search(ln)]
        st = subprocess.run(["docker", "inspect", "-f", "{{.State.Status}} exit={{.State.ExitCode}}", c],
                            capture_output=True, text=True, timeout=60).stdout.strip()
        out.append("[db container %s: %s]\n%s" % (c, st, "\n".join(lines[-keep:])))
    return "\n".join(out)


def fail(ph, error, logfile=None):
    log("FAIL %s: %s" % (ph, error))
    lt = tail(logfile) if logfile else tail(LOG)
    first = error_lines(logfile) if logfile else ""
    db = container_tail() if ph in ("db", "schema", "seed") and CONTAINERS else ""
    write_state({"ok": False, "phase": ph, "error": str(error)[:600],
                 "log_tail": ((first + "\n...\n") if first else "") + lt + (("\n" + db) if db else ""),
                 "throwaway_config": THROWAWAY["filled"][:40]})
    stop_all()
    sys.exit(0)


# one MSBuild node, no resident compiler server: the sandbox shares memory with live work
# (a 4.6 GB VBCSCompiler was OOM-killed on a busy 8 GB host; it also lingers 10 min after)
LOWMEM = "-m:1 -p:UseSharedCompilation=false -nodeReuse:false"
BUILD_FLAGS = {"dotnet": LOWMEM}     # plan "fast_build" (a dedicated CodeBuild box): default parallel MSBuild


def sh(cmd, cwd, env=None, logname="build", timeout=2400):
    lf = os.path.join(RUN, logname + ".log")
    log("$ (%s) %s" % (os.path.relpath(cwd, RUN), cmd if "PASSWORD" not in cmd else "<db cmd>"))
    with open(lf, "a") as out:
        out.write("\n$ " + cmd.split(" -e ")[0] + "\n")
        out.flush()
        try:
            r = subprocess.run(cmd, shell=True, cwd=cwd, env={**os.environ, **(env or {})}, stdin=subprocess.DEVNULL,
                               stdout=out, stderr=subprocess.STDOUT, timeout=timeout)
        except subprocess.TimeoutExpired:
            log("timeout after %ss" % timeout)
            return False, lf
    return r.returncode == 0, lf


def start(cmd, cwd, env, logname):
    lf = os.path.join(RUN, logname + ".log")
    log("start (%s) %s" % (os.path.relpath(cwd, RUN), cmd))
    out = open(lf, "a")
    p = subprocess.Popen(cmd, shell=True, cwd=cwd, env={**os.environ, **(env or {})},
                         stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    PROCS.append(p)
    return p, lf


def wait_port(port, proc, secs, host="127.0.0.1"):
    end = time.time() + secs
    while time.time() < end:
        if proc is not None and proc.poll() is not None:
            return False
        try:
            with socket.create_connection((host, port), timeout=1):
                return True
        except OSError:
            debug("ignored %s (stack_journey.py:130)" % sys.exc_info()[0].__name__)
            time.sleep(1)
    return False


def wait_http(port, path, proc, secs):
    """Up = any HTTP answer (even 404) on the port."""
    end = time.time() + secs
    while time.time() < end:
        if proc is not None and proc.poll() is not None:
            return False
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", path or "/")
            c.getresponse().read()
            return True
        except OSError:
            debug("ignored %s (stack_journey.py:146)" % sys.exc_info()[0].__name__)
            time.sleep(2)
        except http.client.HTTPException:
            debug("ignored %s (stack_journey.py:148)" % sys.exc_info()[0].__name__)
            return True
    return False


# ── resources ────────────────────────────────────────────────────────────────
def mem_available_mb():
    try:
        with open("/proc/meminfo") as f:
            for ln in f:
                if ln.startswith("MemAvailable:"):
                    return int(ln.split()[1]) // 1024
    except OSError:
        log("ignored %s (stack_journey.py:160)" % sys.exc_info()[0].__name__)
        pass
    return 0


def cgroup_free_mb():
    try:
        mx = open("/sys/fs/cgroup/memory.max").read().strip()
        cur = int(open("/sys/fs/cgroup/memory.current").read().strip())
        if mx == "max":
            return None
        return (int(mx) - cur) // (1024 * 1024)
    except (OSError, ValueError):
        log("ignored %s (stack_journey.py:172)" % sys.exc_info()[0].__name__)
        return None


def check_resources(res):
    run = int(res.get("db_mb", 0)) + int(res.get("back_mb", 0)) + int(res.get("svc_mb", 0)) + int(res.get("browser_mb", 0))
    need_host = max(int(res.get("front_build_mb", 0)), run) + 256 + int(res.get("reserve_mb", 0))
    need_build = max(int(res.get("front_build_mb", 0)), int(res.get("back_mb", 0)))
    have = mem_available_mb()
    cg = cgroup_free_mb()
    log("resources: host available %s MB (need %s), sandbox free %s MB (need %s for the biggest build)"
        % (have, need_host, cg, need_build))
    if have and have < need_host:
        return ("the sandbox host has %d MB free memory; this stack needs about %d MB at its peak (database %s MB + "
                "back %s MB + browser %s MB, or the front build %s MB) incl. %s MB kept for Squad" % (
                    have, need_host, res.get("db_mb"), res.get("back_mb"), res.get("browser_mb"),
                    res.get("front_build_mb"), res.get("reserve_mb", 0)))
    if cg is not None and cg < need_build:
        return ("the build sandbox has %d MB left under its memory cap; the biggest build of this stack needs about "
                "%d MB" % (cg, need_build))
    return ""


# ── database ─────────────────────────────────────────────────────────────────
def start_db(db, rid):
    eng = db["engine"]
    if db.get("mode") == "external":
        if not wait_port(int(db["port"]), None, 60, db.get("host", "127.0.0.1")):
            fail("db", "the local database server on %s:%s is not reachable" % (db.get("host"), db["port"]))
        return db
    if not shutil.which("docker"):
        fail("db", "no container runtime in the sandbox (docker CLI missing)")
    me = socket.gethostname()
    name = "sqj-" + rid[-40:]
    # reap our own stale DB containers (> 3 h) — a crashed run must not hold 2 GB
    r = subprocess.run(["docker", "ps", "-a", "--filter", "label=squad.journey=1",
                        "--format", "{{.Names}} {{.RunningFor}}"], capture_output=True, text=True, timeout=60)
    for ln in (r.stdout or "").splitlines():
        parts = ln.split(" ", 1)
        if len(parts) == 2 and re.search(r"(\d+) hours|days|weeks", parts[1]) and \
                (not re.search(r"^([0-2]) hours", parts[1])):
            subprocess.run(["docker", "rm", "-f", parts[0]], capture_output=True, timeout=60)
            log("reaped stale %s (%s)" % parts)
    pw = db["password"]
    mem = int(db.get("mem_mb") or 2048)
    if eng == "sqlserver":
        env = ["-e", "ACCEPT_EULA=Y", "-e", "MSSQL_SA_PASSWORD=" + pw, "-e", "MSSQL_PID=Developer",
               "-e", "MSSQL_MEMORY_LIMIT_MB=%d" % mem]
        port = 1433
    elif eng == "postgres":
        env = ["-e", "POSTGRES_PASSWORD=" + pw, "-e", "POSTGRES_DB=" + db["name"]]
        port = 5432
    else:
        fail("db", "database engine %s is not supported yet" % eng)
    # builder sandbox: share the builder container's network namespace; CodeBuild (remote.py):
    # Docker-in-Docker on a dedicated box -> the box's own network ("host")
    net = db.get("network") or ("container:" + me)
    # no --rm: a DB that dies keeps its log until stop_all() removes it (fail() shows its tail)
    vol = []
    if db.get("data_on_disk"):      # CodeBuild: DB files on the box's own disk, not on Docker-in-Docker overlay
        dd = os.path.join(RUN, ".sqjdb")
        os.makedirs(dd, exist_ok=True)
        os.chmod(dd, 0o777)
        vol = ["-v", "%s:%s" % (dd, "/var/opt/mssql" if eng == "sqlserver" else "/var/lib/postgresql/data")]
    if net == "bridge":             # CodeBuild: own bridge, the port published on the box's loopback only
        netargs = ["-p", "127.0.0.1:%d:%d" % (port, port)]
    else:
        netargs = ["--network", net] + ([] if net == "host" else ["--memory", "%dm" % (mem + 512)])
    cmd = (["docker", "run", "-d", "--name", name, "--label", "squad.journey=1"] + netargs + vol + env
           + [db["image"]])
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    if r.returncode:
        fail("db", "could not start the %s container: %s" % (eng, (r.stderr or "")[-300:]))
    CONTAINERS.append(name)
    log("db container %s started (%s, %d MB)" % (name, eng, mem))
    if not wait_port(port, None, 240):
        fail("db", "the %s container did not open port %d in 4 min" % (eng, port))
    wait_db_login(name, eng, pw)
    return {**db, "host": "127.0.0.1", "port": port}


def wait_db_login(name, eng, pw, secs=240):
    """The port opens before the server accepts logins (SQL Server runs its upgrade
    scripts first: "Login failed … script upgrade mode"). Poll a real login."""
    if eng == "sqlserver":
        probe = ["docker", "exec", name, "sh", "-c",
                 "for t in /opt/mssql-tools18/bin/sqlcmd /opt/mssql-tools/bin/sqlcmd; do [ -x $t ] && exec $t -C -S "
                 "localhost -U sa -P \"$SA\" -Q 'SELECT 1' -b -l 5; done; exit 127"]
        probe[2:2] = ["-e", "SA=" + pw]
    else:
        probe = ["docker", "exec", name, "pg_isready", "-U", "postgres"]
    end = time.time() + secs
    while time.time() < end:
        r = subprocess.run(probe, capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            log("db accepts logins")
            return
        if r.returncode == 127:
            log("no login probe in the db image; waiting 20 s")
            time.sleep(20)
            return
        debug("db not accepting logins yet: %s" % ((r.stdout or "") + (r.stderr or ""))[-200:])
        time.sleep(3)
    fail("db", "the %s container did not accept logins in %d min" % (eng, secs // 60))


def conn_string(db, for_tool=False):
    if db["engine"] == "sqlserver":
        return ("Server=%s,%s;Database=%s;User Id=sa;Password=%s;TrustServerCertificate=True;Encrypt=False;"
                "MultipleActiveResultSets=true" % (db.get("host", "127.0.0.1"), db["port"], db["name"], db["password"]))
    return "Host=%s;Port=%s;Database=%s;Username=%s;Password=%s" % (
        db.get("host", "127.0.0.1"), db["port"], db["name"], db.get("user", "postgres"), db["password"])


def db_url(db):
    return "postgresql://%s:%s@%s:%s/%s" % (db.get("user", "postgres"), db["password"], db.get("host", "127.0.0.1"),
                                             db["port"], db["name"])


# ── .NET back + schema tool ─────────────────────────────────────────────────
def dotnet():
    return os.environ.get("SQJ_DOTNET") or shutil.which("dotnet") or os.path.expanduser("~/.dotnet/dotnet")


def build_dotnet(svc, logname):
    d = os.path.join(RUN, svc["dir"])
    if svc.get("prebuilt") and out_dir(svc):
        log("%s: prebuilt %s in %s" % (logname, svc["dll"], out_dir(svc)))
        return
    ok, lf = sh("%s build %s -v q --nologo -p:TreatWarningsAsErrors=false %s" % (dotnet(), svc["project"], BUILD_FLAGS["dotnet"]), d,
                {"DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1"}, logname, timeout=2400)
    if not ok:
        fail(logname, "dotnet build failed (%s)" % svc["project"], lf)


def out_dir(svc):
    """bin/Debug/<tfm>/ of the built web project (the dll + where appsettings are read from)."""
    d = os.path.join(RUN, svc["dir"], os.path.dirname(svc["project"]), "bin", "Debug")
    for dp, _dns, fns in os.walk(d):
        if svc["dll"] in fns:
            return dp
    return ""


def write_settings(svc, od):
    for name, content in (svc.get("settings_files") or {}).items():
        with open(os.path.join(od, name), "w") as f:
            json.dump(content, f, indent=1)
    # an appsettings.<Env>.json from the repo must never load (Production/Development secrets)
    log("scrubbed settings written: %s" % sorted((svc.get("settings_files") or {}).keys()))


def schema_and_seed(plan, db):
    import seed as sd  # noqa: E402 — copied next to this file
    t = plan["tool"]
    td = os.path.join(RUN, t["dir"])
    os.makedirs(td, exist_ok=True)
    for name, content in t["files"].items():
        with open(os.path.join(td, name), "w") as f:
            f.write(content)
    env = {"SQJ_CONN": conn_string(db), "DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1"}
    phase("schema")
    ok, lf = sh("%s build -v q --nologo %s -p:BuildProjectReferences=false" % (dotnet(), BUILD_FLAGS["dotnet"]), td, env, "schema",
                timeout=1800)   # the back build (or the prebuilt binaries) already compiled the DbContext project
    if not ok:
        fail("schema", "the schema tool did not build against the project's DbContext", lf)
    ok, lf = sh("%s run --no-build -- create %s" % (dotnet(), t.get("mode", "migrate")), td, env, "schema", timeout=2400)
    out = tail(lf, 20000)
    if not ok or "SQJ schema=" not in out:
        fail("schema", "could not create the schema from the ORM", lf)
    schema = "migrations" if "SQJ schema=migrations" in out else "model"
    mig_err = ""
    m = re.search(r"SQJ migrate_failed (.*)", out)
    if m:
        mig_err = m.group(1)[:300]
    log("schema created from %s%s" % (schema, (" (migrations failed: %s)" % mig_err) if mig_err else ""))
    m = re.search(r"SQJ data_ops ok=(\d+) skipped=(\d+)", out)
    if m:
        log("reference data from the migrations: %s operations replayed, %s skipped" % m.groups())
    phase("seed")
    q = sd.INTROSPECT[db["engine"]]
    items = [{"sql": q["columns"], "query": True, "tag": "columns"}, {"sql": q["pks"], "query": True, "tag": "pks"},
             {"sql": q["fks"], "query": True, "tag": "fks"}]
    res = run_sql(td, env, items, "introspect")
    got = {r["tag"]: r.get("rows") or [] for r in res if r.get("ok")}
    if "columns" not in got:
        fail("seed", "schema introspection failed: %s" % res[:2])
    cols, pks, fks = sd.normalize(db["engine"], got["columns"], got.get("pks", []), got.get("fks", []))
    solo = bool(plan.get("seed_single_tenant"))     # journey-seed-single-tenant (sq-draft 2026-11-20)
    gk = {"gates": plan["seed_gates"]} if plan.get("seed_gates") else {}     # journey-access-gates (sq-draft r4)
    p = sd.plan(db["engine"], cols, pks, fks, roles=plan.get("seed_roles") or None,
                actors=plan["seed_actors"] if "seed_actors" in plan else None, **gk)
    if p.get("error") and solo and hasattr(sd, "INTROSPECT_ALL"):
        # no tenant table in the default schema: read every user schema, then seed a one-owner product
        log("seed: %s — reading every schema" % sd.no_tenant_reason(cols, p.get("roles") or {}))
        qa = sd.INTROSPECT_ALL[db["engine"]]
        res = run_sql(td, env, [{"sql": qa["columns"], "query": True, "tag": "columns"},
                                {"sql": qa["pks"], "query": True, "tag": "pks"},
                                {"sql": qa["fks"], "query": True, "tag": "fks"}], "introspect_all")
        ga = {r["tag"]: r.get("rows") or [] for r in res if r.get("ok")}
        if ga.get("columns"):
            cols, pks, fks = sd.normalize(db["engine"], ga["columns"], ga.get("pks", []), ga.get("fks", []))
        else:
            log("seed: every-schema read failed: %s" % str(res[:1])[:300])
        p = sd.plan(db["engine"], cols, pks, fks, roles=plan.get("seed_roles") or None,
                    actors=plan["seed_actors"] if "seed_actors" in plan else None, single_tenant=True, **gk)
        if not p.get("error"):
            log("seed: %s" % ("one-owner product (no tenant table): owner = first %s row" % p["roles"].get("user")
                              if (p.get("seed") or {}).get("single_tenant") else "tenant %s" % p["roles"].get("tenant")))
    if p.get("error"):
        fail("seed", p["error"])
    stmts = [{"sql": s, "query": False, "tag": "s%d" % i} for i, s in enumerate(p["statements"])]
    res = run_sql(td, env, stmts, "seed")
    bad = [r for r in res if not r.get("ok")]
    log("seed: %d statements, %d failed" % (len(stmts), len(bad)))
    if (p.get("seed") or {}).get("grants") or (p.get("seed") or {}).get("linked"):
        log("seed: owner grants %s; linked priced rows %s" % (json.dumps((p["seed"].get("grants") or {}))[:200],
                                                              len(p["seed"].get("linked") or [])))
    for b in bad[:8]:
        log("seed failed %s: %s" % (b.get("tag"), b.get("error")))
    # a failed tenant / user insert makes every owner journey meaningless
    first = {r["tag"]: r for r in res}
    if not first.get("s1", {}).get("ok", False) and not first.get("s0", {}).get("ok", False):
        fail("seed", "the %s row could not be inserted: %s" % ("owner" if (p.get("seed") or {}).get("single_tenant") else "tenant",
                                                                (bad[0].get("error") if bad else "?")))
    tables = len({c["t"] for c in cols})
    return {"schema": schema, "migrate_error": mig_err, "tables": tables, "roles": p["roles"],
            "seed": p["seed"], "seed_failed": [(b.get("tag"), (b.get("error") or "")[:160], _stmt_of(p, b.get("tag")))
                                               for b in bad[:10]],
            "statements": len(stmts)}


def _stmt_of(p, tag):
    """The start of the seed statement a failed tag ran (sq-draft r4: which table / column failed)."""
    try:
        return re.sub(r"\s+", " ", p["statements"][int(str(tag).lstrip("s"))])[:140]
    except (ValueError, IndexError, KeyError, TypeError) as e:
        debug("seed statement of %s not found (%s)" % (tag, type(e).__name__))
        return ""


def run_sql(td, env, items, logname):
    fp = os.path.join(RUN, logname + ".json")
    with open(fp, "w") as f:
        json.dump(items, f)
    lf = os.path.join(RUN, logname + ".out")
    with open(lf, "w") as out:
        subprocess.run("%s run --no-build -- sql %s" % (dotnet(), fp), shell=True, cwd=td,
                       env={**os.environ, **env}, stdout=out, stderr=subprocess.STDOUT, timeout=1800)
    import seed as sd  # noqa: E402
    return sd.parse_tool_lines(open(lf, errors="replace").read())


def retry_env(svc, env, lf, logname, kind="dotnet"):
    """A start that failed NAMING a missing / too short config key ("Missing required
    configuration 'AppSettings:Secret'", "Section 'X' not found", "Missing environment variable
    X" …) → {env name: throwaway value of that key's shape}; {} = nothing to retry with."""
    if not THROWAWAY["on"]:
        return {}
    try:
        import required as rq  # noqa: E402 — copied next to this file
    except ImportError as e:
        log("no throwaway helper (%s)" % type(e).__name__)
        return {}
    adds = {}
    for key, min_len in rq.missing_from_log(tail(lf, 20000)):
        name = rq.env_name(key, kind)
        cur = env.get(name) or ""
        if cur and len(cur) >= max(min_len, 1) and cur.strip().lower() != "dummy":
            continue
        adds[name] = rq.throwaway(key, (svc.get("shapes") or {}).get(key), min_len)
        THROWAWAY["filled"].append({"service": logname, "key": key, "from": "startup error"})
    if THROWAWAY.get("parsed") and hasattr(rq, "parse_null_from_log"):
        # int.Parse(null) at startup: the member below the Parse frame names the config key it reads
        root = os.path.join(RUN, svc.get("dir") or "")
        for member, ty in rq.parse_null_from_log(tail(lf, 20000)):
            key = rq.key_for_member(root, member) if os.path.isdir(root) else member
            name = rq.env_name(key, kind)
            if env.get(name) or name in adds:
                continue
            adds[name] = rq.PARSED[ty]
            THROWAWAY["filled"].append({"service": logname, "key": key, "from": "startup error (parsed %s)" % ty})
    if adds:
        log("%s: the app named required config %s at startup — throwaway values set, starting once more"
            % (logname, sorted(k.replace("__", ":") for k in adds)))
    return adds


def _stop(p):
    try:
        os.killpg(p.pid, signal.SIGTERM)
        p.wait(timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        log("ignored %s (stack_journey.py:_stop)" % type(e).__name__)
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            log("ignored %s (stack_journey.py:_stop kill)" % sys.exc_info()[0].__name__)


def start_dotnet(svc, logname, db=None):
    od = out_dir(svc)
    if not od:
        fail(logname, "built output of %s not found" % svc["project"])
    write_settings(svc, od)
    env = {k: str(v) for k, v in (svc.get("env") or {}).items()}
    for attempt in (1, 2, 3):
        p, lf = start("%s %s --contentRoot %s" % (dotnet(), svc["dll"], od), od, env, logname)
        if wait_http(int(svc["port"]), svc.get("health") or "/", p, int(svc.get("start_s") or 300)):
            break
        # a retry may name the next missing key (sq-draft: up to two retries, each with new keys only)
        adds = retry_env(svc, env, lf, logname) if attempt < (3 if THROWAWAY.get("parsed") else 2) else {}
        if not adds:
            fail(logname, "%s did not start listening on :%s" % (svc["dll"], svc["port"]), lf)
        _stop(p)
        env.update(adds)
    log("%s up on :%s" % (logname, svc["port"]))
    return p


# ── Node / Next back (Prisma + Postgres) ────────────────────────────────────
NPM_INSTALL = ("npm ci --no-audit --no-fund || npm install --no-audit --no-fund || "
               "npm install --no-audit --no-fund --legacy-peer-deps")


def node_back(plan, db):
    b = plan["back"]
    d = os.path.join(RUN, b["dir"])
    env = {**{k: str(v) for k, v in (b.get("env") or {}).items()}, "DATABASE_URL": db_url(db)}
    ok, lf = sh(NPM_INSTALL, d, env, "back_build")
    if not ok:
        fail("back_build", "npm install failed", lf)
    phase("schema")
    ok, lf = sh("npx prisma migrate deploy || npx prisma db push --accept-data-loss --skip-generate", d, env, "schema")
    if not ok:
        fail("schema", "prisma could not create the schema", lf)
    return env


# ── front ───────────────────────────────────────────────────────────────────
class Proxy(http.server.BaseHTTPRequestHandler):
    root = "."
    prefixes = ()
    back_port = 0
    services = {}       # sq-journey-reach-actors: {"/__sq/<service>/": port} — a front key that points at a service
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        return

    def _proxy(self, port=None, path=None):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else None
        hdrs = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection", "accept-encoding")}
        try:
            c = http.client.HTTPConnection("127.0.0.1", port or self.back_port, timeout=300)
            c.request(self.command, path or self.path, body=body, headers=hdrs)
            r = c.getresponse()
            data = r.read()
            self.send_response(r.status)
            for k, v in r.getheaders():
                if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError as e:
            log("ignored %s (stack_journey.py:406)" % type(e).__name__)
            msg = ("proxy error: %s" % e).encode()
            self.send_response(502)
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)

    def _static(self):
        p = self.path.split("?", 1)[0].split("#", 1)[0]
        full = os.path.normpath(os.path.join(self.root, p.lstrip("/")))
        if not full.startswith(os.path.abspath(self.root)) or not os.path.isfile(full):
            full = os.path.join(self.root, "index.html")
        ext = os.path.splitext(full)[1]
        ctype = {".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css",
                 ".html": "text/html; charset=utf-8", ".json": "application/json", ".svg": "image/svg+xml",
                 ".png": "image/png", ".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf",
                 ".ico": "image/x-icon", ".webp": "image/webp", ".jpg": "image/jpeg"}.get(ext, "application/octet-stream")
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _handle(self):
        for pfx, port in (self.services or {}).items():
            if self.path.startswith(pfx) or self.path == pfx.rstrip("/"):
                return self._proxy(int(port), "/" + self.path[len(pfx):].lstrip("/"))
        if any(self.path.startswith(pfx) for pfx in self.prefixes):
            return self._proxy()
        if self.command in ("GET", "HEAD"):
            return self._static()
        return self._proxy()

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_HEAD = _handle


class TServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def find_dist(front_dir, hint):
    for h in [hint, os.path.join(hint or "", "browser")] if hint else []:
        p = h if os.path.isabs(h) else os.path.join(front_dir, h)
        if os.path.isfile(os.path.join(p, "index.html")):
            return p
    best = None
    for base in ("dist", "build", "out"):
        for dp, _dns, fns in os.walk(os.path.join(front_dir, base)):
            if "index.html" in fns and (best is None or len(dp) < len(best)):
                best = dp
    return best


def same_lock(a, b):
    for n in ("package-lock.json", "yarn.lock", "pnpm-lock.yaml"):
        pa, pb = os.path.join(a, n), os.path.join(b, n)
        if os.path.isfile(pa) or os.path.isfile(pb):
            try:
                return open(pa, "rb").read() == open(pb, "rb").read()
            except OSError as e:
                log("ignored %s (same_lock)" % type(e).__name__)
                return False
    return False


BASE_FRONT_TIMEOUT_S = 600       # the visual check's base front: 10 min at most (install + build)


class FrontBuildError(Exception):
    """The visual check's BASE front could not be built (non-fatal: only the "before" shots go)."""


def build_front(plan, f=None, out_name="front_dist", fatal=True):
    f = f or plan["front"]
    if not fatal:                  # visual check base front: never stops the stack
        def fail(ph, error, logfile=None):  # noqa: ARG001 — same shape as the module fail()
            raise FrontBuildError(str(error))
        limit = int(f.get("timeout_s") or BASE_FRONT_TIMEOUT_S)   # …nor holds it past the walk's time
    else:
        fail = globals()["fail"]
        limit = 3000
    if f.get("prebuilt_dist"):
        d = find_dist(f["prebuilt_dist"], f["prebuilt_dist"])
        if not d:
            fail("front_build", "prebuilt dist has no index.html")
        log("front: prebuilt dist %s" % d)
        return d
    fdir = os.path.join(RUN, f["dir"])
    saved = {}
    for pt in f.get("patches") or []:
        fp = os.path.join(fdir, pt["file"])
        if not os.path.isfile(fp):
            continue
        txt = saved.setdefault(fp, open(fp).read())
        cur = open(fp).read()
        new = re.sub(r"(\b%s\s*:\s*)(['\"])[^'\"]*\2" % re.escape(pt["key"]),
                     lambda mm: mm.group(1) + mm.group(2) + pt["value"] + mm.group(2), cur)
        with open(fp, "w") as fh:
            fh.write(new)
        log("patched %s %s -> %s" % (pt["file"], pt["key"], pt["value"]))
    env = {**{k: str(v) for k, v in (f.get("env") or {}).items()}, "CI": "true", "NG_CLI_ANALYTICS": "false"}
    src_nm = os.path.join(RUN, f.get("reuse_node_modules") or "", "node_modules") if f.get("reuse_node_modules") else ""
    if src_nm and os.path.isdir(src_nm) and not os.path.exists(os.path.join(fdir, "node_modules")) and \
            same_lock(os.path.dirname(src_nm), fdir):
        ok, lf = sh("cp -al %s node_modules" % shlex.quote(src_nm), fdir, env, "front_build")   # same lockfile: hard links
    else:
        ok, lf = False, None
    logname = "front_build" if fatal else "front_build_base"
    t_start = time.time()
    if not ok:
        ok, lf = sh(NPM_INSTALL, fdir, env, logname, timeout=min(2400, limit))
    if not ok:
        fail("front_build", "npm install failed" + ("" if fatal else " (or took over %d min)" % (limit // 60)), lf)
    out = os.path.join(RUN, out_name)
    ok, lf = sh(f["build"].replace("{out}", out), fdir, env, logname,
                timeout=max(60, int(limit - (time.time() - t_start))) if not fatal else limit)
    for fp, txt in saved.items():
        with open(fp, "w") as fh:
            fh.write(txt)
    if not ok:
        fail("front_build", "front build failed" + ("" if fatal else " (or took over %d min)" % (limit // 60)), lf)
    d = find_dist(out, out) or find_dist(fdir, f.get("dist"))
    if not d:
        fail("front_build", "no built index.html found", lf)
    return d


def build_base_front(plan):
    """Visual check: the same front at the PR's BASE branch, for the
    before/after screenshots. Built right after the head front (same memory peak, sequential).
    -> (dist | None, error '')."""
    fe = plan.get("front") or {}
    base = fe.get("base")
    if not base:
        return None, ""
    phase("front_build_base")
    try:
        bf = {**fe, **base}
        bf.pop("base", None)
        if not base.get("prebuilt_dist"):
            bf.pop("prebuilt_dist", None)
        return build_front(plan, bf, out_name="front_dist_base", fatal=False), ""
    except FrontBuildError as e:
        log("visual: base front not built: %s" % e)
        return None, "the base branch front did not build: %s" % e
    except Exception as e:  # noqa: BLE001
        log("visual: base front crashed: %s" % e)
        return None, "the base branch front did not build: %s: %s" % (type(e).__name__, e)


def serve_base_front(fe, base_dist, b):
    port = int((fe.get("base") or {}).get("port") or 0)
    if not port:
        return None
    handler = type("ProxyBase", (Proxy,), {"root": base_dist, "prefixes": tuple(fe.get("proxy_prefixes") or ()),
                                            "back_port": int(b["port"]), "services": dict(fe.get("service_proxy") or {})})
    for _i in range(5):
        try:
            srv = TServer(("0.0.0.0", port), handler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            log("visual: base front served from %s on :%s" % (base_dist, port))
            return port
        except OSError as e:
            log("base front port :%s busy (%s) — retrying" % (port, e))
            time.sleep(2)
    return None


def main():
    plan = json.load(open(sys.argv[1]))
    open(LOG, "w").close()
    rid = plan.get("run_id") or os.path.basename(RUN)
    if plan.get("fast_build"):
        BUILD_FLAGS["dotnet"] = "-nodeReuse:false"
    THROWAWAY["on"] = bool(plan.get("throwaway", True))
    THROWAWAY["parsed"] = bool(plan.get("parsed_config"))      # journey-parsed-config (sq-draft 2026-11-20)
    THROWAWAY["filled"] = list(plan.get("throwaway_config") or [])
    phase("resources")
    why = check_resources(plan.get("resources") or {})
    if why and not plan.get("skip_resource_check"):
        fail("resources", why)
    out = {"ok": True}
    fe = plan.get("front")
    dist = None
    base_dist, base_err = None, ""
    if fe and plan.get("front_first", True):
        phase("front_build")                       # the biggest build first, before the DB holds memory
        dist = build_front(plan)
        base_dist, base_err = build_base_front(plan)
    phase("db")
    db = start_db(plan["db"], rid)
    b = plan["back"]
    if b["kind"] == "dotnet":
        phase("back_build")
        build_dotnet(b, "back_build")
        info = schema_and_seed(plan, db)
        out.update(info)
        for i, s in enumerate(plan.get("services") or []):
            phase("service_%d" % i)
            build_dotnet(s, "service_%d_build" % i)
            start_dotnet(s, "service_%d_run" % i)
        phase("back_start")
        start_dotnet({**b, "env": {**(b.get("env") or {}), **{k.replace(":", "__"): v for k, v in
                                                               {"ConnectionStrings:" + plan["db"].get("conn_key", "DefaultConnection"): conn_string(db)}.items()}}},
                     "back_run")
    else:
        env = node_back(plan, db)
        phase("back_start")
        for attempt in (1, 2):
            p, lf = start(b.get("start") or "npm run dev", os.path.join(RUN, b["dir"]), {**env, "PORT": str(b["port"])},
                          "back_run")
            if wait_http(int(b["port"]), "/", p, 300):
                break
            adds = retry_env(b, env, lf, "back_run", kind="node") if attempt == 1 else {}
            if not adds:
                fail("back_start", "the back did not start listening on :%s" % b["port"], lf)
            _stop(p)
            env.update(adds)
    if fe:
        if dist is None:
            phase("front_build")
            dist = build_front(plan)
        phase("front_serve")
        Proxy.root = dist
        Proxy.prefixes = tuple(fe.get("proxy_prefixes") or ())
        Proxy.back_port = int(b["port"])
        Proxy.services = dict(fe.get("service_proxy") or {})
        srv = None
        for _i in range(20):        # a port freed a moment ago (or a short-lived probe) → retry, then say who
            try:
                srv = TServer(("0.0.0.0", int(fe["port"])), Proxy)
                break
            except OSError as e:
                log("front port :%s busy (%s) — retrying" % (fe["port"], e))
                time.sleep(3)
        if srv is None:
            fail("front_serve", "port :%s stayed in use — another process holds it" % fe["port"])
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        log("front served from %s on :%s (proxy %s -> :%s)" % (dist, fe["port"], Proxy.prefixes, b["port"]))
        if fe.get("base") and base_dist is None and not base_err:
            base_dist, base_err = build_base_front(plan)
        if base_dist:
            out["front_base_port"] = serve_base_front(fe, base_dist, b)
        if base_err or (fe.get("base") and not out.get("front_base_port")):
            out["front_base_error"] = (base_err or "the base front could not be served")[:400]
    out.update({"back_port": b["port"], "front_port": (fe or {}).get("port"), "at": time.time(),
                "throwaway_config": THROWAWAY["filled"][:40],
                # sq-journey-complete: what this run BUILT from source (the PR heads) — build evidence
                "built": {"front": (fe or {}).get("dir") if fe and not fe.get("prebuilt_dist") else None,
                          "back": b["dir"] if not b.get("prebuilt") else None,
                          "services": [s["dir"] for s in plan.get("services") or [] if not s.get("prebuilt")]}})
    phase("ready")
    write_state(out)
    end = time.time() + int(plan.get("hold_s") or 2400)
    while time.time() < end and not os.path.exists(os.path.join(RUN, "done")):
        time.sleep(1)
    stop_all()
    log("stopped")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        log("runner crashed: %s" % e)
        fail("runner", "%s: %s" % (type(e).__name__, e))
