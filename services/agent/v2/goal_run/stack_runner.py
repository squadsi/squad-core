#!/usr/bin/env python3
"""v2/goal_run/stack_runner.py — runs ONE project's front + back together in the
builder sandbox for the end-of-goal real run (stdlib only; copied into the run dir
and executed there by the builder, or locally for proofs).

  plan.json -> mock external systems (route-faithful: ONLY the routes the indexed
  producer serves; anything else = ASP.NET-style 404) -> build + start the back ->
  build the front pointed at the sandbox back -> serve it (SPA) -> ready.json ->
  hold until <run_dir>/done (or hold_s) -> stop everything.

Every outcome is written to <run_dir>/ready.json: {"ok": true, ...} or
{"ok": false, "phase": ..., "error": ..., "log_tail": ...}. Never leaves children.
"""
import http.server
import json
import mimetypes
import os
import re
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


def log(msg):
    with open(LOG, "a") as f:
        f.write(time.strftime("%H:%M:%S ") + msg + "\n")


def tail(path, n=3000):
    try:
        with open(path, errors="replace") as f:
            return f.read()[-n:]
    except OSError as e:
        log("tail failed: %s" % e)
        return "(no log: %s)" % e


def write_state(obj):
    p = os.path.join(RUN, "ready.json")
    with open(p + ".tmp", "w") as f:
        json.dump(obj, f)
    os.replace(p + ".tmp", p)


def stop_all():
    for p in PROCS:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except OSError as e:
            log("stop: %s" % e)
    time.sleep(2)
    for p in PROCS:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            log("stop: %s already gone" % p.pid)


def fail(phase, error, logfile=None):
    log("FAIL %s: %s" % (phase, error))
    write_state({"ok": False, "phase": phase, "error": str(error)[:500],
                 "log_tail": tail(logfile) if logfile else tail(LOG)})
    stop_all()
    sys.exit(0)


def sh(cmd, cwd, env=None, logname="build", timeout=1200):
    lf = os.path.join(RUN, logname + ".log")
    log("$ (%s) %s" % (os.path.relpath(cwd, RUN), cmd))
    with open(lf, "a") as out:
        out.write("\n$ " + cmd + "\n")
        out.flush()
        try:
            r = subprocess.run(cmd, shell=True, cwd=cwd, env={**os.environ, **(env or {})},
                               stdout=out, stderr=subprocess.STDOUT, timeout=timeout)
        except subprocess.TimeoutExpired:
            log("timeout after %ss: %s" % (timeout, cmd))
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


def wait_port(port, proc, secs):
    end = time.time() + secs
    while time.time() < end:
        if proc is not None and proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError as e:
            if time.time() + 1 >= end:
                log("port %s still closed: %s" % (port, e))
            time.sleep(1)
    return False


# ── mock of the external systems (route-faithful) ────────────────────────────

def _rx(path):
    segs = [s for s in path.strip("/").split("/") if s]
    parts = []
    for s in segs:
        parts.append("[^/]+" if s.startswith("{") or s.startswith(":") else re.escape(s.lower()))
    return re.compile("^/" + "/".join(parts) + "/?$")


class MockHandler(http.server.BaseHTTPRequestHandler):
    routes = []
    catch_all = False      # front-only design check: every API call answers (CORS open)
    cors = False           # runtime diagnosis: the front is served from another port

    def _cors(self):
        if self.catch_all or self.cors:
            self.send_header("Access-Control-Allow-Origin", self.headers.get("Origin") or "*")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,PATCH,DELETE,OPTIONS")
            if self.headers.get("Origin"):
                self.send_header("Access-Control-Allow-Credentials", "true")

    def do_OPTIONS(self):
        self.send_response(204 if (self.catch_all or self.cors) else 404)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        return

    def _handle(self):
        path = self.path.split("?", 1)[0]
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        hit = None
        for r in self.routes:
            if r["rx"].match(path.lower()) and r["method"] in (self.command, "ANY"):
                hit = r
                break
        if hit is None and self.catch_all:
            hit = {"path": "*"}
        t0 = time.time()
        if hit is not None and hit.get("delay_ms"):
            time.sleep(min(float(hit["delay_ms"]), 30000) / 1000.0)
        if hit is None:
            status, body = 404, {"type": "https://tools.ietf.org/html/rfc9110#section-15.5.5",
                                 "title": "Not Found", "status": 404}
        elif "body" in hit or "status" in hit:
            # runtime diagnosis (Phase 9): the body the back end's real contract
            # (DTO) / a customer HAR says this route returns
            status, body = int(hit.get("status") or 200), hit.get("body")
        elif self.command == "DELETE":
            status, body = 204, None
        elif self.command == "GET":
            status = 200
            last = path.rstrip("/").rsplit("/", 1)[-1]
            body = {"id": 1, "data": [], "items": []} if re.fullmatch(r"\d+|[0-9a-f-]{8,}", last) else []
        else:
            status, body = 200, {"id": 1, "success": True}
        with open(os.path.join(RUN, "mock_hits.jsonl"), "a") as f:
            f.write(json.dumps({"method": self.command, "path": path, "status": status,
                                "route": hit and hit["path"], "at": round(t0, 3),
                                "ms": int((time.time() - t0) * 1000)}) + "\n")
        self.send_response(status)
        self._cors()
        data = b"" if body is None else json.dumps(body).encode()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle


class SpaHandler(http.server.SimpleHTTPRequestHandler):
    root = "."

    def log_message(self, *a):
        return

    def translate_path(self, path):
        p = path.split("?", 1)[0].split("#", 1)[0]
        full = os.path.normpath(os.path.join(self.root, p.lstrip("/")))
        if not full.startswith(os.path.abspath(self.root)) or not os.path.isfile(full):
            return os.path.join(self.root, "index.html")
        return full


class TServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(handler, port):
    srv = TServer(("0.0.0.0", port), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def find_dist(front_dir, hint):
    if hint and os.path.isfile(os.path.join(front_dir, hint, "index.html")):
        return os.path.join(front_dir, hint)
    best = None
    for base in ("dist", "build", "out"):
        for dp, _dns, fns in os.walk(os.path.join(front_dir, base)):
            if "index.html" in fns and (best is None or len(dp) < len(best)):
                best = dp
    return best


# npm 10 (builder) dies on some lock-less Angular trees with "Cannot read properties of
# null (reading 'edgesOut')"; --legacy-peer-deps installs them (prod 2026-10-29, funnelsfront).
NPM_INSTALL = ("npm ci --no-audit --no-fund || npm install --no-audit --no-fund || "
               "npm install --no-audit --no-fund --legacy-peer-deps")
_ENGINE_PKGS = ("@angular/core", "@angular/cli", "vite", "next", "@nestjs/core")


def _node_major():
    try:
        out = subprocess.run(["node", "-v"], capture_output=True, text=True, timeout=30).stdout
        return int(re.match(r"v?(\d+)", out.strip()).group(1))
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError) as e:
        log("node -v failed: %s" % type(e).__name__)
        return 0


def _needs_major(rng, cur):
    """engines.node range -> a Node major to run with, or None when cur satisfies it.
    Pragmatic: alternatives split on '||'; ^X / ~X / X.y need major X; >=X needs >= X."""
    majors = []
    for alt in str(rng or "").split("||"):
        alt = alt.strip()
        m = re.match(r"^(>=|>|\^|~|=)?\s*v?(\d+)", alt)
        if not m:
            return None                               # '*', '' or unknown -> don't touch
        op, mj = m.group(1) or "", int(m.group(2))
        if op in (">=", ">"):
            if cur >= mj + (1 if op == ">" else 0):
                return None
            majors.append(mj + (1 if op == ">" else 0))
        elif cur == mj and not re.search(r"<|\s-\s", alt):
            return None
        else:
            majors.append(mj)
    up = sorted(x for x in majors if x > cur)
    return up[0] if up else None


def node_prefix(d):
    """'' or 'npx -y -p node@<major> -- ' when the app's toolchain needs a newer Node than
    the builder's (Angular 22 CLI refuses Node 20: 'requires a minimum Node.js version')."""
    cur = _node_major()
    if not cur:
        return ""
    ranges = []
    for p in [os.path.join(d, "package.json")] + [os.path.join(d, "node_modules", n, "package.json")
                                                   for n in _ENGINE_PKGS]:
        if not os.path.isfile(p):
            continue
        try:
            with open(p) as fh:
                ranges.append(((json.load(fh).get("engines") or {}).get("node")))
        except (OSError, ValueError) as e:
            log("unreadable %s: %s" % (os.path.relpath(p, d), type(e).__name__))
    need = max([m for m in (_needs_major(r, cur) for r in ranges if r) if m] or [0])
    if not need:
        return ""
    log("node %s on the builder; the app needs node %s -> running its build with node@%s"
        % (cur, need, need))
    return "npx -y -p node@%d -- " % need


def main():
    plan = json.load(open(sys.argv[1]))
    open(LOG, "w").close()
    mimetypes.add_type("application/javascript", ".mjs")
    # 1. mock
    m = plan.get("mock") or {}
    MockHandler.routes = [{**r, "method": r["method"].upper(), "rx": _rx(r["path"])}
                          for r in m.get("routes") or []]
    MockHandler.catch_all = bool(m.get("catch_all"))
    MockHandler.cors = bool(m.get("cors"))
    serve(MockHandler, int(m["port"]))
    log("mock on :%s with %d route(s)" % (m["port"], len(MockHandler.routes)))
    # 2. back (none for the front-only design check — the catch-all mock is the API)
    b = plan.get("back")
    bp = None
    if b:
        bp = start_back(b)
    # 3. front
    run_front(plan, b, m, bp)


def start_back(b):
    bdir = os.path.join(RUN, b["dir"])
    benv = {k: str(v) for k, v in (b.get("env") or {}).items()}
    if b["kind"] == "dotnet":
        ok, lf = sh("dotnet build %s -v q --nologo" % b["project"], bdir, benv, "back_build")
        if not ok:
            fail("back_build", "dotnet build failed", lf)
        cmd = "dotnet run --no-build --project %s --urls http://0.0.0.0:%s" % (b["project"], b["port"])
    else:
        ok, lf = sh(NPM_INSTALL, bdir, benv, "back_build")
        if not ok:
            fail("back_build", "npm install failed", lf)
        npx = node_prefix(bdir)
        if b.get("build"):
            ok, lf = sh(npx + b["build"], bdir, benv, "back_build")
            if not ok:
                fail("back_build", "back build failed", lf)
        cmd = npx + (b.get("start") or "npm start")
        benv["PORT"] = str(b["port"])
    bp, blog = start(cmd, bdir, benv, "back_run")
    if not wait_port(int(b["port"]), bp, int(b.get("start_s") or 240)):
        fail("back_start", "the back did not start listening on :%s" % b["port"], blog)
    log("back up on :%s" % b["port"])
    return bp


def run_front(plan, b, m, bp):
    f = plan["front"]
    fdir = os.path.join(RUN, f["dir"])
    for pt in f.get("patches") or []:
        fp = os.path.join(fdir, pt["file"])
        txt = open(fp).read()
        new = re.sub(r"(\b%s\s*:\s*)(['\"])[^'\"]*\2" % re.escape(pt["key"]),
                     lambda mm: mm.group(1) + mm.group(2) + pt["value"] + mm.group(2), txt)
        with open(fp, "w") as fh:
            fh.write(new)
        log("patched %s %s -> %s" % (pt["file"], pt["key"], pt["value"]))
    fenv = {k: str(v) for k, v in (f.get("env") or {}).items()}
    ok, lf = sh(NPM_INSTALL, fdir, fenv, "front_build")
    if not ok:
        fail("front_build", "npm install failed", lf)
    ok, lf = sh(node_prefix(fdir) + f["build"], fdir, fenv, "front_build")
    if not ok:
        fail("front_build", "front build failed", lf)
    dist = find_dist(fdir, f.get("dist"))
    if not dist:
        fail("front_build", "no built index.html found", lf)
    SpaHandler.root = dist
    serve(SpaHandler, int(f["port"]))
    log("front served from %s on :%s" % (os.path.relpath(dist, RUN), f["port"]))
    write_state({"ok": True, "back_port": (b or {}).get("port"), "front_port": f["port"],
                 "mock_port": m["port"], "at": time.time()})
    end = time.time() + int(plan.get("hold_s") or 900)
    while time.time() < end and not os.path.exists(os.path.join(RUN, "done")):
        if bp is not None and bp.poll() is not None:
            log("back exited during the run (rc=%s)" % bp.returncode)
            break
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
