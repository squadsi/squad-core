#!/usr/bin/env python3
"""v2/runtime_diag/sandbox.py — the builder half of a runtime diagnosis (Phase 9).

stdlib only; copied next to stack_runner.py into the run dir and executed there
by the builder (prod) or a subprocess (local proofs):

  python3 sandbox.py plan.json <run_dir>     build + serve
  python3 sandbox.py test.json <run_dir>     run ONE component test

BUILD + SERVE (plan.json):
  {"front": {"dir", "build", "env", "patches":[{file,key,value}], "out_flag"},
   "builds": [{"name": "baseline", "edits": [{file,start,end,text}]}, …],
   "mock":   {"port", "routes":[{method,path,status,body,delay_ms}], "cors": true},
   "ports":  {"<build name>": port}, "hold_s": 900}
  → npm install ONCE, then per build: apply its edits to the pristine sources,
  build into dist-<name>, restore the sources. Every dist is served (SPA) on its
  own port, the mock answers the API. ready.json = {"ok", "fronts": {name: port},
  "mock_port", "builds": {name: {ok, ms}}}; hold until <run_dir>/done.

TEST (test.json):
  {"dir", "framework", "spec": "src/…spec.ts", "edits":[…], "port", "status_port",
   "files": {rel: content}, "timeout_s"}
  → writes the files, applies edits, runs the test; Karma runs WITHOUT a local
  browser launcher (the builder has none) — the browser service captures it at
  http://<builder>:<port>/ and polls http://<builder>:<status_port>/status until
  done. test_result.json = {"ok", "rc", "passed", "failed", "summary", "log_tail"}.
"""
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import stack_runner as sr  # noqa: E402

RUN = sr.RUN


def _sha(txt):
    import hashlib
    return hashlib.sha1(txt.encode("utf-8", "replace")).hexdigest()


def apply_edits(root, edits):
    """Edits on PRISTINE files: offset edits (descending) then anchor edits, per
    file. All new texts are computed before anything is written; an offset edit
    whose file no longer hashes to the planned 'sha' is refused (never edit a
    drifted file). Returns {path: original text} for restore()."""
    by_file = {}
    for e in edits or []:
        by_file.setdefault(e["file"], []).append(e)
    staged = {}
    for rel, es in by_file.items():
        fp = os.path.join(root, rel)
        with open(fp, encoding="utf-8", errors="replace", newline="") as f:
            orig = f.read()
        txt = orig
        for e in sorted([x for x in es if "find" not in x], key=lambda x: -int(x["start"])):
            if e.get("sha") and e["sha"] != _sha(orig):
                raise RuntimeError("source drifted, refusing offset edit: %s" % rel)
            s, en = int(e["start"]), int(e["end"])
            txt = txt[:s] + e.get("text", "") + txt[en:]
        for e in [x for x in es if "find" in x]:
            if e["find"] not in txt:
                raise RuntimeError("edit anchor not found in %s" % rel)
            txt = txt.replace(e["find"], e.get("text", ""), 1)
        staged[fp] = (orig, txt)
    backups = {fp: o for fp, (o, _t) in staged.items()}
    jp = os.path.join(RUN, ".edit-journal.json")       # crash-safe: a killed run is undone next start
    prev = {}
    if os.path.exists(jp):
        try:
            prev = json.load(open(jp))
        except (OSError, ValueError):
            sr.log("swallowed at sandbox.py:80")
            prev = {}
    with open(jp + ".tmp", "w") as f:
        json.dump({**backups, **prev}, f)
    os.replace(jp + ".tmp", jp)
    for fp, (_orig, txt) in staged.items():
        with open(fp, "w", encoding="utf-8", newline="") as f:
            f.write(txt)
    return backups


def restore(backups):
    for fp, txt in backups.items():
        with open(fp, "w", encoding="utf-8", newline="") as f:
            f.write(txt)
    jp = os.path.join(RUN, ".edit-journal.json")
    try:
        left = {k: v for k, v in json.load(open(jp)).items() if k not in backups}
        if left:
            json.dump(left, open(jp, "w"))
        else:
            os.remove(jp)
    except (OSError, ValueError):
        sr.log("swallowed at sandbox.py:102")
        pass


def recover():
    """Undo the edits of a run that was killed before it could restore them."""
    jp = os.path.join(RUN, ".edit-journal.json")
    if os.path.exists(jp):
        try:
            for fp, txt in json.load(open(jp)).items():
                if txt is None:                       # a file the run created
                    if os.path.exists(fp):
                        os.remove(fp)
                    continue
                with open(fp, "w", encoding="utf-8", newline="") as f:
                    f.write(txt)
            sr.log("recovered %s file(s) from an interrupted run" % len(json.load(open(jp))))
        except (OSError, ValueError) as e:
            sr.log("recover failed: %s" % e)
        os.remove(jp)


def engines_max_major(d):
    """Highest Node major the app's framework engines range allows (downgrade
    fallback when the builder's Node is newer than an old toolchain accepts)."""
    best = 0
    for n in ("@angular/core", "@angular/cli", "vite", "react-scripts"):
        p = os.path.join(d, "node_modules", n, "package.json")
        if not os.path.isfile(p):
            continue
        try:
            rng = (json.load(open(p)).get("engines") or {}).get("node") or ""
        except (OSError, ValueError):
            sr.log("swallowed at sandbox.py:134")
            continue
        for alt in str(rng).split("||"):
            m = re.match(r"\s*[\^~>=]*\s*v?(\d+)", alt)
            if m:
                best = max(best, int(m.group(1)))
    return best


def build_all(plan):
    f = plan["front"]
    fdir = os.path.join(RUN, f["dir"])
    for pt in f.get("patches") or []:
        fp = os.path.join(fdir, pt["file"])
        txt = open(fp).read()
        new = re.sub(r"(\b%s\s*:\s*)(['\"])[^'\"]*\2" % re.escape(pt["key"]),
                     lambda mm: mm.group(1) + mm.group(2) + pt["value"] + mm.group(2), txt)
        with open(fp, "w") as fh:
            fh.write(new)
        sr.log("patched %s %s -> %s" % (pt["file"], pt["key"], pt["value"]))
    fenv = {k: str(v) for k, v in (f.get("env") or {}).items()}
    if not os.path.isdir(os.path.join(fdir, "node_modules")):
        ok, lf = sr.sh(sr.NPM_INSTALL, fdir, fenv, "front_install", timeout=1500)
        if not ok:
            return {"ok": False, "phase": "install", "log_tail": sr.tail(lf)}
    npx = sr.node_prefix(fdir)
    results = {}
    for b in plan.get("builds") or [{"name": "baseline", "edits": []}]:
        t0 = time.time()
        out = os.path.join(RUN, "dist-" + b["name"])
        shutil.rmtree(out, ignore_errors=True)
        backups = apply_edits(fdir, b.get("edits"))
        try:
            cmd = f["build"] + ((" " + f["out_flag"] + " " + out) if f.get("out_flag") else "")
            ok, lf = sr.sh(npx + cmd, fdir, fenv, "build_" + b["name"], timeout=1500)
            if not ok and not npx:
                mx = engines_max_major(fdir)
                cur = sr._node_major()
                if mx and cur and mx < cur:
                    sr.log("build failed on node %s; the toolchain allows up to node %s -> retry" % (cur, mx))
                    npx = "npx -y -p node@%d -- " % mx
                    ok, lf = sr.sh(npx + cmd, fdir, fenv, "build_" + b["name"], timeout=1500)
        finally:
            restore(backups)
        if ok and not f.get("out_flag"):
            d = sr.find_dist(fdir, f.get("dist"))
            if d:
                shutil.move(d, out)
        ok = ok and os.path.isfile(os.path.join(out, "index.html"))
        vendored = vendor_external(out) if ok else []
        results[b["name"]] = {"ok": ok, "ms": int((time.time() - t0) * 1000), "vendored": vendored,
                              **({} if ok else {"log_tail": sr.tail(lf, 2500)})}
        sr.log("build %s ok=%s %ss" % (b["name"], ok, int(time.time() - t0)))
    return {"ok": any(r["ok"] for r in results.values()), "builds": results}


def vendor_external(dist):
    """The sandboxed browser may reach only this run; an app that loads scripts /
    stylesheets from a public CDN (jQuery, fonts CSS …) would break for THAT
    reason. Fetch them here (the builder has egress) and point index.html at the
    local copies. Failures are logged and left as they are."""
    import hashlib
    import urllib.request
    idx = os.path.join(dist, "index.html")
    try:
        html = open(idx, encoding="utf-8", errors="replace").read()
    except OSError:
        sr.log("swallowed at sandbox.py:200")
        return []
    done = []
    pat = re.compile(r"""(<script[^>]+src=|<link[^>]+href=)(["'])((?:https?:)?//[^"']+)\2""", re.I)
    for m in list(pat.finditer(html))[:25]:
        url = m.group(3)
        full = ("https:" + url) if url.startswith("//") else url
        if not re.search(r"\.(js|css)(\?|$)|/css2?\?|jquery|bootstrap", full, re.I):
            continue
        name = "__ext__/" + hashlib.sha1(full.encode()).hexdigest()[:16] + (".css" if "css" in full.lower() else ".js")
        try:
            req = urllib.request.Request(full, headers={"User-Agent": "Mozilla/5.0 squad-diag"})
            with urllib.request.urlopen(req, timeout=15) as r:
                body = r.read(3_000_000)
            os.makedirs(os.path.join(dist, "__ext__"), exist_ok=True)
            with open(os.path.join(dist, name), "wb") as fh:
                fh.write(body)
            html = html.replace(m.group(0), m.group(1) + m.group(2) + "/" + name + m.group(2), 1)
            done.append(full)
        except Exception as e:  # noqa: BLE001
            sr.log("vendor %s failed: %s" % (full[:80], type(e).__name__))
    with open(idx, "w", encoding="utf-8") as fh:
        fh.write(html)
    return done


def serve_dist(root, port):
    class H(sr.SpaHandler):
        pass
    H.root = root
    return sr.serve(H, port)


def main_build(plan):
    open(sr.LOG, "a").close()
    m = plan.get("mock") or {}
    sr.MockHandler.routes = [{**r, "method": r["method"].upper(), "rx": sr._rx(r["path"])}
                             for r in m.get("routes") or []]
    sr.MockHandler.cors = bool(m.get("cors", True))
    sr.serve(sr.MockHandler, int(m["port"]))
    sr.log("mock on :%s with %d route(s)" % (m["port"], len(sr.MockHandler.routes)))
    res = build_all(plan)
    if not res.get("ok"):
        sr.write_state({"ok": False, "phase": res.get("phase") or "build", "builds": res.get("builds"),
                        "log_tail": res.get("log_tail") or ""})
        return
    fronts = {}
    for name, r in res["builds"].items():
        if r["ok"]:
            port = int(plan["ports"][name])
            serve_dist(os.path.join(RUN, "dist-" + name), port)
            fronts[name] = port
    sr.write_state({"ok": True, "fronts": fronts, "mock_port": m["port"], "builds": res["builds"],
                    "at": time.time()})
    end = time.time() + int(plan.get("hold_s") or 900)
    while time.time() < end and not os.path.exists(os.path.join(RUN, "done")):
        time.sleep(1)
    sr.log("stopped")


# ── test mode ─────────────────────────────────────────────────────────────

STATUS = {"state": "starting"}


class StatusHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        return

    def do_GET(self):
        data = json.dumps(STATUS).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


KARMA_OVERRIDE = """// sq runtime-diag: the customer's karma config, run without a local launcher
const base = require(%(base)s);
module.exports = function (config) {
  base(config);
  config.set({ browsers: [], singleRun: true, autoWatch: false, restartOnFileChange: false,
    port: %(port)d, listenAddress: '0.0.0.0', hostname: %(host)s,
    captureTimeout: 600000, browserNoActivityTimeout: 600000, browserDisconnectTimeout: 60000,
    reporters: ['progress'], failOnEmptyTestSuite: true });
};
"""


def _karma_summary(text):
    m = None
    for m in re.finditer(r"Executed (\d+) of (\d+)(?: \((\d+) FAILED\))?(?: \((?:skipped \d+\) )?)?.*?(SUCCESS|ERROR|\))",
                         text):
        pass
    if not m:
        return None
    done, total, failed = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    return {"executed": done, "total": total, "failed": failed, "passed": done - failed}


def main_test(t):
    fdir = os.path.join(RUN, t["dir"])
    prior = {}                                # an existing file at a test path is restored after
    journal = {}
    for rel, content in (t.get("files") or {}).items():
        fp = os.path.join(fdir, rel)
        if os.path.isfile(fp):
            prior[fp] = open(fp, encoding="utf-8", errors="replace", newline="").read()
        journal[fp] = prior.get(fp)
    if journal:
        with open(os.path.join(RUN, ".edit-journal.json"), "w") as fh:
            json.dump(journal, fh)
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        with open(fp, "w", encoding="utf-8") as fh:
            fh.write(content)
    backups = apply_edits(fdir, t.get("edits"))
    sr.serve(StatusHandler, int(t["status_port"]))
    lf = os.path.join(RUN, "test_%s.log" % t.get("name", "run"))
    try:
        if t["framework"] == "angular":
            kc = t.get("karma_config") or "karma.conf.js"
            over = os.path.join(fdir, ".sq-karma.diag.js")
            with open(over, "w") as fh:
                fh.write(KARMA_OVERRIDE % {"base": json.dumps(os.path.join(fdir, kc)),
                                           "port": int(t["port"]), "host": json.dumps(t.get("host") or "localhost")})
            ts_flag = ""
            if t.get("ts_config"):
                # type-check ONLY this spec (+ the original 'files'): an unrelated broken
                # spec elsewhere in the repo must not fail the compile of ours
                orig = os.path.join(fdir, t["ts_config"])
                tdir = os.path.dirname(orig)
                try:
                    base_cfg = json.loads(re.sub(r"^\s*//.*$", "", open(orig, encoding="utf-8-sig").read(), flags=re.M))
                except (OSError, ValueError):
                    sr.log("swallowed at sandbox.py:335")
                    base_cfg = {}
                iso = {"extends": "./" + os.path.basename(orig),
                       "include": [os.path.relpath(os.path.join(fdir, t["spec"]), tdir), "**/*.d.ts"]}
                if base_cfg.get("files"):
                    iso["files"] = base_cfg["files"]
                iso_path = os.path.join(tdir, ".sq-tsconfig.diag.json")
                with open(iso_path, "w") as fh:
                    json.dump(iso, fh)
                ts_flag = " --ts-config=%s" % os.path.relpath(iso_path, fdir)
            # no source maps / progress: halves the memory of a whole-app test bundle
            cmd = (sr.node_prefix(fdir) + "npx ng test --watch=false --source-map=false --progress=false "
                   "--karma-config=%s --include=%s%s" % (over, t["spec"], ts_flag))
        else:
            cmd = t.get("cmd") or ("npx vitest run %s" % t["spec"])
        STATUS.update(state="running", cmd=cmd)
        out = open(lf, "w")
        # a whole-app test bundle can grow past the builder's memory cap; a bounded heap
        # makes V8 collect instead of growing until the kernel kills the run
        tenv = {**os.environ, "NODE_OPTIONS": os.environ.get("SQ_DIAG_TEST_NODE_OPTIONS",
                                                             "--max-old-space-size=2048")}
        p = subprocess.Popen(cmd, shell=True, cwd=fdir, stdout=out, stderr=subprocess.STDOUT,
                             start_new_session=True, env=tenv)
        if t["framework"] == "angular":
            if sr.wait_port(int(t["port"]), p, int(t.get("compile_s") or 600)):
                # an early client connects but never registers (karma still wiring up):
                # wait for "server started" + a grace period before inviting the browser
                end = time.time() + 120
                while time.time() < end and p.poll() is None:
                    out.flush()
                    if "server started" in open(lf, errors="replace").read():
                        break
                    time.sleep(1)
                time.sleep(4)
                STATUS.update(state="capture", url="http://%s:%s/" % (t.get("host") or "localhost", t["port"]))
        try:
            rc = p.wait(timeout=int(t.get("timeout_s") or 900))
        except subprocess.TimeoutExpired:
            sr.log("swallowed at sandbox.py:372")
            os.killpg(p.pid, 9)
            rc = -9
        out.close()
        text = open(lf, errors="replace").read()
        summ = _karma_summary(text) if t["framework"] == "angular" else None
        res = {"ok": rc == 0, "rc": rc, "summary": summ, "log_tail": text[-6000:]}
        if summ:
            res.update(passed=summ["passed"], failed=summ["failed"])
    finally:
        restore(backups)
        for rel in (t.get("files") or {}):
            fp = os.path.join(fdir, rel)
            try:
                if fp in prior:
                    with open(fp, "w", encoding="utf-8", newline="") as fh:
                        fh.write(prior[fp])
                elif not t.get("keep_files"):
                    os.remove(fp)
            except OSError:
                sr.log("swallowed at sandbox.py:391")
                pass
        for extra in (os.path.join(RUN, ".edit-journal.json"), os.path.join(fdir, ".sq-karma.diag.js")) + tuple(
                os.path.join(dp, f) for dp, _d, fs in os.walk(os.path.join(fdir, "src")) for f in fs
                if f == ".sq-tsconfig.diag.json") + ((os.path.join(fdir, ".sq-tsconfig.diag.json"),)
                                                     if os.path.exists(os.path.join(fdir, ".sq-tsconfig.diag.json")) else ()):
            try:
                os.remove(extra)
            except OSError:
                sr.log("swallowed at sandbox.py:399")
                pass
    with open(os.path.join(RUN, "test_result_%s.json" % t.get("name", "run")), "w") as fh:
        json.dump(res, fh)
    STATUS.update(state="done", ok=res["ok"])
    time.sleep(3)


if __name__ == "__main__":
    try:
        spec = json.load(open(sys.argv[1]))
        recover()
        if spec.get("mode") == "test":
            main_test(spec)
        else:
            main_build(spec)
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        sr.log("sandbox crashed: %s" % e)
        sr.write_state({"ok": False, "phase": "runner", "error": "%s: %s" % (type(e).__name__, e)})
    finally:
        sr.stop_all()
