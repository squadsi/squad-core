"""v2/runtime_diag/engine.py — the runtime diagnoser (Phase 9, 2026-10-30).

    request text (+ the repeat series' texts)
      → page to open (URL in the texts | the routed component that shows a quoted text)
      → static chain (bootstrap root … leaf) + the leaf's HTTP calls
      → route-faithful mock (HAR/sample > back-end DTO contract > front shape)
      → sandbox: install + diagnostic build (+ bisection variants) + serve
      → headless Chromium: DOM timeline, network, console, framework probes,
        forced refresh of the leaf view
      → hypotheses.classify → ONE confirmed class or none
      → confirmed + fixable: the LLM writes a failing test + the minimal fix;
        the sandbox proves it RED on the current code and GREEN with the fix,
        and the fixed build renders the page (after-evidence)
      → not reproduced / not runnable: a SPECIFIC evidence request instead of a guess

Nothing here pushes, comments or writes outside its own run directory. In
dry_run the caller gets the report only (the proof mode).
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import random
import re
import shutil
import time
import uuid
from typing import Any, Callable, Optional

from observability.logging import get_logger
from v2.runtime_diag import hypotheses as hyp
from v2.runtime_diag import intake, knowledge, mock_contract, session_seed, ui_tree
from v2.runtime_diag import plan as dplan

_log = get_logger("squadcode.runtime_diag")
HERE = os.path.dirname(os.path.abspath(__file__))


def mode(tenant_id: str = "") -> str:
    """on | shadow | off (default shadow: runs, records, never
    changes the customer-facing flow)."""
    if tenant_id:
        # an EXPLICIT flag value wins over the env in both directions: on → on, off → off
        # (Alex/Example 2026-11-03: runtime_diag=off was ignored while runtime-diag on and
        # every repeat request got «🔬 … sandbox»). Unset / unparsable → the env value.
        t = tenant_flag(tenant_id)
        if t in ("on", "off"):
            return t
    return "on"


def tenant_flag(tenant_id: str) -> str:
    """'on' | 'off' when the runtime_diag flag is explicitly set for the tenant, else ''."""
    try:
        from flags import get  # noqa: PLC0415
        raw = str(get("runtime_diag", tenant_id=tenant_id, default="") or "").strip().strip('"').lower()
    except Exception as e:  # noqa: BLE001
        _log.debug("runtime_diag.flag_read_failed", error=type(e).__name__)
        return ""
    if raw in ("true", "1", "yes", "on"):
        return "on"
    if raw in ("false", "0", "no", "off"):
        return "off"
    return ""


def runs_root() -> str:
    return os.getenv("SQ_RUNTIME_DIAG_ROOT", "/workspaces/runtime_diag")


# ── runners ────────────────────────────────────────────────────────────────

class LocalRunner:
    """Subprocess sandbox + local Playwright (proofs / dev)."""
    host = "127.0.0.1"

    def __init__(self, chromium: str = ""):
        self.chromium = chromium or os.getenv("SQ_RUNTIME_DIAG_CHROMIUM", "")

    async def sandbox(self, run_dir: str, spec_name: str) -> Any:
        return await asyncio.create_subprocess_exec(
            "python3", "sandbox.py", spec_name, run_dir, cwd=run_dir,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)

    async def wait(self, handle, timeout: float) -> None:
        try:
            await asyncio.wait_for(handle.wait(), timeout)
        except asyncio.TimeoutError:
            _log.debug("runtime_diag.swallowed", where="engine.py:75")
            handle.kill()

    async def flow(self, req: dict) -> dict:
        """One flow per clean subprocess (python diag_flow.py in.json out.json)."""
        import sys  # noqa: PLC0415
        import tempfile  # noqa: PLC0415
        from urllib.parse import urlsplit  # noqa: PLC0415
        gf = os.path.normpath(os.path.join(HERE, "..", "..", "..", "browser", "diag_flow.py"))
        urls = [req["front_url"], req["api_url"]] + [u for u in (req.get("capture_url"), req.get("status_url")) if u]
        allow = sorted({f"{urlsplit(u).hostname}:{urlsplit(u).port}" for u in urls})
        with tempfile.TemporaryDirectory(prefix="rd-flow-") as td:
            inp, outp = os.path.join(td, "in.json"), os.path.join(td, "out.json")
            with open(inp, "w") as f:
                json.dump({**req, "allow": allow, "_chromium": self.chromium or None}, f)
            p = await asyncio.create_subprocess_exec(sys.executable, gf, inp, outp,
                                                     stdout=asyncio.subprocess.DEVNULL,
                                                     stderr=asyncio.subprocess.PIPE)
            _o, err = await p.communicate()
            if p.returncode != 0 or not os.path.exists(outp):
                raise RuntimeError(f"diag flow failed rc={p.returncode}: {(err or b'')[-400:].decode(errors='replace')}")
            with open(outp) as f:
                return json.load(f)


class SandboxRunner:
    """Prod: the builder runs sandbox.py, the browser service drives Chromium."""
    host = "builder"

    async def sandbox(self, run_dir: str, spec_name: str) -> Any:
        from integrations import builder_client  # noqa: PLC0415
        return asyncio.ensure_future(asyncio.to_thread(
            builder_client.run_sync, f"python3 sandbox.py {spec_name} .", run_dir, 2400))

    async def wait(self, handle, timeout: float) -> None:
        try:
            await asyncio.wait_for(asyncio.shield(handle), timeout)
        except asyncio.TimeoutError:
            _log.warning("runtime_diag.sandbox_still_running")

    async def flow(self, req: dict) -> dict:
        import httpx  # noqa: PLC0415

        from integrations import browser_client  # noqa: PLC0415
        async with httpx.AsyncClient(timeout=1000) as c:
            r = await c.post(f"{browser_client.BROWSER_URL}/diag-flow", json=req,
                             headers=browser_client.auth_headers())
        if r.status_code >= 400:
            raise RuntimeError(f"browser diag-flow HTTP {r.status_code}: {r.text[:200]}")
        return r.json()


# ── LLM ────────────────────────────────────────────────────────────────────

async def default_llm(system: str, user: str) -> dict:
    """Squad's structured LLM path (model chosen by task type 'analysis')."""
    from v2 import brain  # noqa: PLC0415
    out = await asyncio.to_thread(brain._llm_structured_call, system, user, "analysis", 16000,
                                  kind="runtime_diag")
    return out if isinstance(out, dict) else {}


# ── helpers ────────────────────────────────────────────────────────────────

_SETUP_ERR = re.compile(r"NullInjectorError|No provider for [\w<>]+|R3InjectorError|NG0201|error TS\d+|"
                        r"Cannot find module|Can't bind to '\w+' since it isn't a known "
                        r"property(?! of '\w+' \(used in the)|Module not found")


# the sandbox's test run died of the builder's memory cap (or produced nothing at all):
# that is NOT a verdict on the test or the fix — never retry the LLM for it, never ✅
_OOM = re.compile(r"JavaScript heap out of memory|Allocation failed - JavaScript heap|FATAL ERROR: .*(?:heap|Allocation)|"
                  r"Reached heap limit|ENOMEM|Cannot allocate memory|\bKilled\b|exited with code 137|signal SIGKILL")


def test_infra_failure(res: dict) -> str:
    """'' when the test run produced a real result; 'oom' when it ran out of memory
    (rc 137/-9/134 or a V8/kernel out-of-memory line); 'no_result' when the sandbox
    produced no result file (builder killed / timed out)."""
    if not res or (res.get("rc") is None and not res.get("summary") and not res.get("log_tail")):
        return "no_result"
    tail = str(res.get("log_tail") or "")
    executed = int((res.get("summary") or {}).get("executed") or 0)
    if not executed and (_OOM.search(tail) or res.get("rc") in (137, -9, 134, -6)):
        return "oom"
    return ""


def _global_errors(log: str) -> set:
    return {re.sub(r"\s+", " ", ln.strip())[:200] for ln in (log or "").splitlines()
            if re.search(r"Uncaught\b|An error was thrown in afterAll", ln)}


def _ports() -> dict:
    p0 = random.randrange(47000, 47800, 10)
    return {"mock": p0, "baseline": p0 + 1, "ancestors_default": p0 + 2, "fixed": p0 + 3,
            "karma": p0 + 4, "status": p0 + 5, "karma2": p0 + 6, "status2": p0 + 7}


def _copy_sources(src: str, dst: str) -> None:
    root = os.path.abspath(src)

    def _ignore(d, names):
        # build outputs only at the top level — vendored assets keep their own dist/ (bower_components/*/dist)
        top = os.path.abspath(d) == root
        return [n for n in names if n in ("node_modules", ".git", ".angular") or (top and n in ("dist", "coverage"))]
    shutil.copytree(src, dst, ignore=_ignore, symlinks=True)
    os.chmod(dst, 0o755)                      # the checkout may be read-only; the copy must not be
    for dp, dns, fns in os.walk(dst):
        for n in dns + fns:
            try:
                os.chmod(os.path.join(dp, n), 0o755 if n in dns else 0o644)
            except OSError:
                _log.debug("runtime_diag.swallowed", where="engine.py:168")
                pass


async def _wait_file(path: str, timeout: float, handle: Any = None, grace: float = 20) -> dict:
    end = time.time() + timeout
    done_at = None
    while time.time() < end:
        if handle is not None and done_at is None and _handle_done(handle):
            done_at = time.time()           # e.g. the builder was OOM-killed: no file will ever come
        if done_at is not None and time.time() - done_at > grace and not os.path.exists(path):
            return {}
        if os.path.exists(path):
            try:
                with open(path) as f:
                    return json.load(f)
            except ValueError:
                _log.debug("runtime_diag.swallowed", where="engine.py:179")
                pass
        await asyncio.sleep(2)
    return {}


def _handle_done(handle: Any) -> bool:
    try:
        if isinstance(handle, asyncio.Future):
            return handle.done()
        return getattr(handle, "returncode", None) is not None
    except Exception:  # noqa: BLE001
        _log.debug("runtime_diag.swallowed", where="engine._handle_done")
        return False


def _save_shot(run_dir: str, name: str, b64: Optional[str]) -> str:
    if not b64:
        return ""
    d = os.path.join(run_dir, "shots")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, name + ".png")
    with open(p, "wb") as f:
        f.write(base64.b64decode(b64))
    return p


def _strip_b64(flow: dict) -> dict:
    return {k: v for k, v in (flow or {}).items() if not k.endswith("_b64")}


# ── the diagnoser ──────────────────────────────────────────────────────────

class Diagnoser:
    def __init__(self, *, text: str, repos: dict, prior_texts: Optional[list] = None,
                 runner=None, llm_call: Optional[Callable] = None, har: str = "",
                 samples: Optional[list] = None, run_dir: str = "", latency_ms: int = 800,
                 dry_run: bool = True, prior_files: Optional[list] = None, max_fix_attempts: int = 4):
        self.text = text or ""
        self.prior_texts = [t for t in (prior_texts or []) if t]
        self.repos = repos                     # {name: absolute checkout dir} (read-only)
        self.runner = runner or LocalRunner()
        self.llm = llm_call or default_llm
        self.har = har
        self.samples = samples or []
        self.latency_ms = latency_ms
        self.dry_run = dry_run
        self.prior_files = prior_files or []
        self.max_fix = max_fix_attempts
        self.run_dir = run_dir or os.path.join(runs_root(), "rd-" + uuid.uuid4().hex[:10])
        self.report: dict = {"version": 1, "at": time.time(), "run_dir": self.run_dir, "dry_run": dry_run,
                             "steps": [], "llm_log": [], "edits_for_observation": []}

    def fail(self, stage: str, en: str, ar: str) -> None:
        """WHY the reproduction failed, in one plain line (repro loop 2026-11-03):
        stage = no_front | no_url | route_mapping | build | auth | mock | not_reproduced |
        unconfirmed | error — goes into the report, the customer card and Ops."""
        self.report["fail_stage"] = stage
        self.report["fail_why"] = {"en": en[:240], "ar": ar[:240]}
        self.step("repro_failed", stage=stage, why=en[:200])

    def step(self, name: str, **kw) -> None:
        rec = {"step": name, "t": round(time.time() - self.report["at"], 1), **kw}
        self.report["steps"].append(rec)
        _log.info("runtime_diag.step", step=name, **{k: (str(v)[:200]) for k, v in kw.items()})

    # 1. which front, which page
    def locate(self) -> Optional[dict]:
        fronts, backs = [], []
        for name, d in self.repos.items():
            fw = ui_tree.detect(d)
            if fw["framework"] != "unknown":
                fronts.append((name, d, fw))
            elif mock_contract._cs_files(d)[:1]:
                backs.append((name, d))
        if not fronts:
            self.report["outcome"] = "not_runnable"
            self.report["why"] = "no front-end (Angular/React/Vue) checkout among " + ", ".join(self.repos)
            self.fail("no_front", "none of the connected repositories is a front end I can run",
                      "ولا مستودع من المربوطة هو واجهة بقدر شغّلها")
            return None
        texts = [self.text] + self.prior_texts
        paths = intake.url_paths(texts)
        quotes = intake.quoted_texts(texts)
        hints = [f for f in self.prior_files if isinstance(f, str)]
        best = None
        for name, d, fw in fronts:
            rt = ui_tree.RouteTable(d, fw["framework"])
            for p in paths:
                ch = rt.component_chain(p)
                if ch["matched"] and ch["components"]:
                    where = ("this request" if p in intake.url_paths([self.text])
                             else "an earlier message of the same repeat series")
                    best = best or {"front": name, "root": d, "fw": fw, "rt": rt, "url": p, "chain": ch,
                                    "how": f"URL {p} in {where}"}
            if best:
                break
            hits = rt.find_by_text(quotes)
            if not hits and hints:
                hits = [{"component": n.component, "file": n.component_file, "url": u, "text": "",
                         "template_file": ""}
                        for u, c in rt.all_paths() for n in c[-1:]
                        if n.component_file and any(h.endswith(os.path.relpath(n.component_file, d))
                                                    for h in hints)]
            if hits:
                h = hits[0]
                params = {}
                for p in paths:
                    ch0 = rt.resolve(p)
                    params.update(ch0["params"])
                ids = re.findall(r"(?<![\w/])(\d{1,9})(?![\w/])", " ".join(texts))
                url = h["url"]
                assumed = []
                for pm in re.findall(r":(\w+)", url):
                    val = params.get(pm) or (ids[0] if ids else "1")
                    if not params.get(pm):
                        assumed.append(f":{pm}={val}")
                    url = url.replace(":" + pm, val)
                ch = rt.component_chain(url)
                if ch["matched"]:
                    how = (f"the customer quoted «{h['text']}» — shown by {h['component']}" if h.get("text")
                           else f"{h['component']} — changed by the earlier attempts")
                    best = {"front": name, "root": d, "fw": fw, "rt": rt, "url": url, "chain": ch,
                            "how": how + (f"; assumed {', '.join(assumed)}" if assumed else "")}
                    break
        if not best and paths:
            # The customer DID give the page — the route table could not map it. Never ask
            # for the URL again; say why in one line and ask for something different.
            self.report["outcome"] = "needs_evidence"
            self.report["unmapped_paths"] = paths[:4]
            self.report["why"] = (f"couldn't map {paths[0]} to a page component in the app's routes "
                                  f"({', '.join(n for n, _d, _f in fronts)})")
            self.fail("route_mapping", f"I couldn't map {paths[0]} to a page of the app's code (its route "
                      "isn't declared in a way I can follow)",
                      f"ما قدرت اربط {paths[0]} بصفحة بكود التطبيق (المسار مش معرّف بطريقة بقدر اتتبّعها)")
            self.report["ask"] = ["a screenshot of the page plus the browser console"]
            return None
        if not best:
            self.report["outcome"] = "needs_evidence"
            self.report["why"] = ("could not tell which page shows the problem: no URL in the messages and no "
                                  "component shows the quoted text")
            self.fail("no_url", "no page URL in the messages and no screen shows the quoted text",
                      "ما في رابط صفحة بالرسائل ولا في شاشة بتعرض النص المذكور")
            self.report["ask"] = ["the page URL (copy it from the browser address bar)"]
            return None
        best["backs"] = backs
        return best

    async def run(self) -> dict:
        try:
            return await self._run()
        except Exception as e:  # noqa: BLE001
            _log.warning("runtime_diag.failed", error=f"{type(e).__name__}: {str(e)[:300]}")
            self.report.setdefault("outcome", "error")
            self.report["error"] = f"{type(e).__name__}: {str(e)[:500]}"
            if not self.report.get("fail_stage"):
                self.fail("error", f"the diagnosis itself failed ({type(e).__name__})",
                          f"التشخيص نفسه فشل ({type(e).__name__})")
            return self.report

    async def _run(self) -> dict:
        self.report["symptoms"] = intake.ui_symptoms(self.text) or intake.ui_symptoms(" ".join(self.prior_texts))
        loc = self.locate()
        if not loc:
            return self.report
        fw = loc["fw"]["framework"]
        root = loc["root"]
        comps = loc["chain"]["components"]
        leaf = comps[-1]["meta"]
        calls = ui_tree.http_calls_of(leaf, root, loc["rt"].index)
        self.report.update(front=loc["front"], framework=fw, framework_version=loc["fw"]["version"],
                           url=loc["url"], located_by=loc["how"],
                           chain=[{"level": c["level"], **c["meta"].to_dict(),
                                   "file": os.path.relpath(c["meta"].file, root),
                                   "template_file": (os.path.relpath(c["meta"].template_file, root)
                                                     if c["meta"].template_file else "")} for c in comps],
                           routes=[n.brief(root) for n in loc["chain"]["routes"]],
                           leaf_calls=[{**c, "file": os.path.relpath(c["file"], root)} for c in calls])
        self.step("located", url=loc["url"], leaf=leaf.name, how=loc["how"])
        back = loc["backs"][0][1] if loc["backs"] else None
        mock = mock_contract.build_mock(root, back, har=self.har, samples=self.samples,
                                        latency_ms=self.latency_ms, target_calls=calls)
        tgt = [r for r in mock["routes"] if any(mock_contract.paths_match(c["path"], r["path"]) for c in calls)]
        self.report["mock"] = {"routes": len(mock["routes"]), "backend": mock["backend"],
                               "target": [{k: r[k] for k in ("method", "path", "status", "source", "delay_ms")}
                                          | {"body": r["body"]} for r in tgt][:4],
                               "unresolved": len(mock["unresolved"])}
        self.step("mock", routes=len(mock["routes"]), target=[r["source"] for r in tgt][:2])
        # sandbox
        os.makedirs(self.run_dir, exist_ok=True)
        fdir_rel = "front"
        fdir = os.path.join(self.run_dir, fdir_rel)
        if not os.path.isdir(fdir):
            _copy_sources(root, fdir)
        for f in ("sandbox.py",):
            shutil.copy(os.path.join(HERE, f), os.path.join(self.run_dir, f))
        shutil.copy(os.path.join(HERE, "..", "goal_run", "stack_runner.py"), os.path.join(self.run_dir,
                                                                                     "stack_runner.py"))
        ports = _ports()
        self.ports = ports
        api_url = f"http://{self.runner.host}:{ports['mock']}"
        self.api_url = api_url
        # offsets are computed on the read-only checkout; the copy is byte-identical
        base, notes = dplan.base_edits(root, fw, loc["chain"]["routes"])
        self.storage = session_seed.infer(root)
        self.report["edits_for_observation"] = notes + [f"API base URL → the mock ({api_url})"] + [
            f"signed-in session seeded: {s['kind']}['{s['key']}'] ({s['why']})" for s in self.storage]
        self.base_edits = base
        self.var_edits, var_notes = dplan.strategy_variant(root, comps) if fw == "angular" else ([], [])
        if self.var_edits:
            self.report["bisection"] = {"ancestors_default": var_notes}
        self.mock_routes = mock["routes"]
        self.fdir, self.fdir_rel, self.fw = fdir, fdir_rel, fw
        self.loc, self.comps, self.leaf, self.calls = loc, comps, leaf, calls
        self.module_scope = ui_tree.module_scope(loc["rt"], leaf.name) if fw == "angular" else {}
        self.report["module_scope"] = {k: self.module_scope.get(k) for k in ("declared_in", "declared_in_loaded")} \
            if self.module_scope else None
        cl, flows = await self._observe("baseline", [])
        if cl is None:
            return self.report
        self.report["observations"] = cl["summary"]
        self.report["hypotheses"] = cl["hypotheses"]
        self.report["confirmed"] = cl["confirmed"]
        self.report["raw_flow"] = {k: _strip_b64(v) for k, v in flows.items()}
        c = cl["confirmed"]
        if c is None or c == "not_reproduced":
            self.report["outcome"] = "not_reproduced" if c else "unconfirmed"
            self.report["ask"] = self._evidence_ask(cl)
            self._classify_unreproduced(cl, calls, tgt)
            return self.report
        if c == "data_empty":
            self.report["outcome"] = "data_empty"
            self.report["ask"] = ["the record id you opened (the number in the page URL) and, if possible, a copy of "
                                  "the API response (browser DevTools → Network → the request → Response)"]
            return self.report
        if c not in hyp.FIXABLE:
            self.report["outcome"] = "confirmed_no_autofix"
            return self.report
        await self._rounds(cl)
        return self.report

    async def _observe(self, name: str, edits: list) -> tuple:
        """Build <name> (+ its bisection variant) with base + edits, open the page in
        each, classify. (classification, flows) or (None, {}) when it can't run."""
        builds = [{"name": name, "edits": self.base_edits + edits}]
        if self.var_edits:
            builds.append({"name": name + "__ancestors_default", "edits": self.base_edits + edits + self.var_edits})
        ports = dict(self.ports)
        p0 = random.randrange(47000, 47800, 10)
        for i, b in enumerate(builds):
            ports[b["name"]] = p0 + i
        pl = dplan.build_plan(self.fdir, self.fdir_rel, self.fw, api_url=self.api_url,
                              mock={"port": self.ports["mock"], "routes": self.mock_routes}, ports=ports,
                              builds=builds)
        if self.fw == "angular":
            pl["front"]["build"] += " --optimization=false --source-map=false"
        spec = f"plan_{name}.json"
        with open(os.path.join(self.run_dir, spec), "w") as f:
            json.dump(pl, f)
        rp = os.path.join(self.run_dir, "ready.json")
        if os.path.exists(rp):
            os.remove(rp)
        self.step("sandbox_start", builds=[b["name"] for b in builds])
        handle = await self.runner.sandbox(self.run_dir, spec)
        ready = await _wait_file(rp, 2400)
        self.report.setdefault("sandbox", {})[name] = {k: v for k, v in ready.items() if k != "log_tail"}
        if not ready.get("ok"):
            await self._stop(handle)
            self.report["outcome"] = "not_runnable"
            self.report["why"] = f"the front did not build in the sandbox ({ready.get('phase') or 'timeout'})"
            self.fail("build", f"the front end didn't build in my sandbox ({ready.get('phase') or 'timeout'})",
                      f"الواجهة ما انبنت بالنسخة التجريبية ({ready.get('phase') or 'timeout'})")
            self.report["sandbox_log_tail"] = str(ready.get("log_tail") or json.dumps(ready.get("builds"))
                                                  or "")[-1500:]
            return None, {}
        self.step("sandbox_ready", fronts=ready.get("fronts"))
        comps = self.comps
        probe = {"framework": self.fw, "components": [{"name": c["meta"].name, "selector": c["meta"].selector}
                                                       for c in comps if c["meta"].selector or self.fw != "angular"],
                 "skip": sorted({i["name"] for c in comps for i in c["meta"].injects})}
        flows = {}
        try:
            for bname, port in (ready.get("fronts") or {}).items():
                req = {"front_url": f"http://{self.runner.host}:{port}", "api_url": self.api_url,
                       "path": self.loc["url"], "probe": probe, "forced_refresh": bname == name,
                       "samples_ms": [500, 1500, 3000, 5000, 8000], "storage_items": self.storage}
                flows[bname] = await self.runner.flow(req)
                self.step("flow", build=bname, final_url=flows[bname].get("final_url"),
                          requests=len(flows[bname].get("requests") or []))
        finally:
            await self._stop(handle)
        for bname, fl in flows.items():
            self.report.setdefault("shots", {})[bname] = _save_shot(self.run_dir, bname, fl.get("screenshot_end_b64"))
            if fl.get("screenshot_refresh_b64"):
                self.report["shots"][bname + "__forced_refresh"] = _save_shot(
                    self.run_dir, bname + "__forced_refresh", fl.get("screenshot_refresh_b64"))
        with open(os.path.join(self.run_dir, f"flows_{name}.json"), "w") as f:
            json.dump({k: _strip_b64(v) for k, v in flows.items()}, f, ensure_ascii=False, default=str)
        obs = {"flow": flows.get(name) or {}, "calls": self.calls,
               "leaf": {"name": self.leaf.name, "template": self.leaf.template},
               "route_params": self.loc["chain"]["params"], "module_scope": self.module_scope,
               "variants": {k.split("__", 1)[-1]: v for k, v in flows.items() if k != name}}
        cl = hyp.classify(obs)
        self.step("classified", build=name, confirmed=cl["confirmed"])
        return cl, flows

    async def _rounds(self, cl: dict, max_rounds: int = 3) -> None:
        """Peel defects one at a time: fix the confirmed one (red→green), rebuild
        with it, look again; stop when the page renders or nothing is confirmed."""
        cum: list = []
        tests: list = []
        for rnd in range(1, max_rounds + 1):
            res = await self._fix_round(rnd, cl, cum, tests)
            if not res:
                self.report["outcome"] = "confirmed_fix_unverified" if rnd == 1 else "partially_fixed"
                if rnd > 1:
                    self._keep_verified(cum, tests, remaining=cl.get("confirmed"))
                return
            cum += res["edits"]
            tests.append(res["test_file"])
            self.report.setdefault("rounds", []).append(res)
            cl2, flows = await self._observe(f"fixed_r{rnd}", cum)
            if cl2 is None:
                self.report["outcome"] = "partially_fixed"
                self._keep_verified(cum, tests)
                return
            res["after"] = {"confirmed": cl2["confirmed"], "summary": cl2["summary"],
                            "hypotheses": cl2["hypotheses"]}
            self.report["after"] = {"ok": True, "round": rnd, "classified": cl2["confirmed"],
                                    "stuck": cl2["summary"].get("dom_stuck_on_loading"),
                                    "leaf_text_final": cl2["summary"].get("leaf_text_final"),
                                    "shot": self.report.get("shots", {}).get(f"fixed_r{rnd}")}
            if cl2["confirmed"] == "not_reproduced":
                self.report.update(outcome="fixed_verified", fix_edits=cum, test_files=tests,
                                   test_file=tests[0] if len(tests) == 1 else {
                                       "path": ", ".join(t["path"] for t in tests), "content": "\n\n".join(
                                           t["content"] for t in tests)},
                                   root_cause=" | ".join(r["root_cause"] or "" for r in self.report["rounds"]),
                                   mechanism=" | ".join(r["mechanism"] or "" for r in self.report["rounds"]),
                                   diff=self._diff(self.loc["root"], cum, tests),
                                   confirmed_chain=[r["confirmed"] for r in self.report["rounds"]])
                return
            if cl2["confirmed"] not in hyp.FIXABLE or cl2["confirmed"] in [r["confirmed"] for r in
                                                                          self.report["rounds"]]:
                self.report["outcome"] = "partially_fixed"
                self._keep_verified(cum, tests, remaining=cl2["confirmed"])
                return
            cl = cl2
        self.report["outcome"] = "partially_fixed"
        self._keep_verified(cum, tests)

    def _keep_verified(self, cum: list, tests: list, remaining: Optional[str] = None) -> None:
        """partially_fixed: the rounds that DID verify red→green stay usable downstream."""
        rounds = self.report.get("rounds") or []
        if remaining:
            self.report["remaining"] = remaining
        if not rounds:
            return
        self.report.update(fix_edits=cum, test_files=tests,
                           root_cause=" | ".join(r.get("root_cause") or "" for r in rounds),
                           mechanism=" | ".join(r.get("mechanism") or "" for r in rounds),
                           diff=self._diff(self.loc["root"], cum, tests),
                           confirmed_chain=[r.get("confirmed") for r in rounds])

    async def _fix_round(self, rnd: int, cl: dict, prev_edits: list, prev_tests: list) -> Optional[dict]:
        feedback = ""
        history: list = []
        root = self.loc["root"]
        for attempt in range(1, self.max_fix + 1):
            system, user = self._fix_prompt(self.loc, self.comps, self.leaf, self.calls, cl, feedback,
                                            prev_edits=prev_edits, rnd=rnd)
            t0 = time.time()
            out = await self.llm(system, user)
            parsed = out.get("parsed") if isinstance(out, dict) and "parsed" in out else out
            self.report["llm_log"].append({"round": rnd, "attempt": attempt, "system": system, "user": user,
                                           "response": parsed if isinstance(parsed, dict) else str(out)[:4000],
                                           "model": (out or {}).get("model") if isinstance(out, dict) else "",
                                           "ms": int((time.time() - t0) * 1000)})
            with open(os.path.join(self.run_dir, "prompts.jsonl"), "a") as f:
                f.write(json.dumps(self.report["llm_log"][-1], ensure_ascii=False, default=str) + "\n")
            if not isinstance(parsed, dict) or not parsed.get("fix_edits") or not parsed.get("test_file"):
                feedback = "The reply was not the requested JSON with fix_edits and test_file."
                continue
            edits, bad = [], []
            for e in parsed["fix_edits"]:
                rel = str(e.get("file") or "")
                fp = os.path.join(root, rel)
                cur = ui_tree._read(fp)
                for pe in prev_edits:
                    if pe["file"] == rel:
                        cur = cur.replace(pe["find"], pe["text"], 1)
                find, repl = str(e.get("find") or ""), str(e.get("replace") or "")
                if "\r\n" in cur and find not in cur:
                    find, repl = find.replace("\n", "\r\n"), repl.replace("\n", "\r\n")
                if not cur or not find or cur.count(find) != 1:
                    bad.append(rel)
                    continue
                edits.append({"file": rel, "find": find, "text": repl})
            if bad:
                feedback = f"These find strings do not occur exactly once in the current text: {bad}"
                continue
            tf = parsed["test_file"]
            if not isinstance(tf, dict) or not tf.get("path") or not tf.get("content"):
                feedback = "test_file must be {path, content}."
                continue
            taken = {t.get("path") for t in prev_tests}
            if os.path.exists(os.path.join(root, str(tf["path"]))) or tf["path"] in taken:
                # never overwrite an existing test: same directory, a new name
                m = re.match(r"^(.*?)(\.(?:spec|test)\.[jt]sx?)$", str(tf["path"]))
                stem, ext = (m.group(1), m.group(2)) if m else (str(tf["path"]), ".spec.ts")
                n = 1
                while os.path.exists(os.path.join(root, f"{stem}.repro{n}{ext}")) or f"{stem}.repro{n}{ext}" in taken:
                    n += 1
                tf = {**tf, "path": f"{stem}.repro{n}{ext}"}
                self.step("test_renamed", path=tf["path"])
            ver = await self._verify(tf, edits, prev_edits, rnd, attempt)
            self.report.setdefault("verification_attempts", []).append({"round": rnd, "attempt": attempt, **ver})
            if ver.get("infra"):
                # the cause is confirmed at runtime; only the test run could not finish in the
                # builder (memory cap / killed) → "cause confirmed, fix not verified", no retries
                self.report["test_infra"] = ver["infra"]
                self.report.setdefault("unverified_fix", {"round": rnd, "root_cause": parsed.get("root_cause"),
                                                          "mechanism": parsed.get("mechanism"), "edits": edits,
                                                          "test_file": tf})
                return None
            if ver.get("red") and ver.get("green"):
                return {"round": rnd, "confirmed": cl["confirmed"], "root_cause": parsed.get("root_cause"),
                        "mechanism": parsed.get("mechanism"), "why_minimal": parsed.get("why_minimal"),
                        "edits": edits, "test_file": tf, "verification": ver}
            history.append(f"attempt {attempt}: test {tf['path']} red={ver.get('red')} green={ver.get('green')}")
            feedback = ("Verification result (the test must FAIL on the current code for the CONFIRMED reason "
                        "only — isolate it from other defects that may still be present — and PASS with your fix): "
                        + json.dumps({k: ver.get(k) for k in ("red", "green", "before", "after")},
                                     default=str)[:3500] + "\nEarlier attempts: " + "; ".join(history))
        return None

    def _classify_unreproduced(self, cl: dict, calls: list, tgt: list) -> None:
        """auth (the page bounced to a sign-in screen) / mock (no realistic data for its
        API calls) / not_reproduced (it rendered fine) / unconfirmed."""
        blob = json.dumps(cl.get("summary") or {}, default=str).lower()
        if re.search(r"/(login|signin|sign-in|auth)\b|unauthori[sz]ed|\b401\b", blob):
            self.fail("auth", "the page needs login data I can't simulate (it sent me to the sign-in screen)",
                      "الصفحة بدها بيانات تسجيل دخول ما بقدر حاكيها (رجّعتني لشاشة الدخول)")
        elif calls and not tgt:
            self.fail("mock", "I couldn't build realistic data for the page's API calls",
                      "ما قدرت جهّز بيانات واقعية لطلبات الصفحة")
        elif cl.get("confirmed") == "not_reproduced":
            self.fail("not_reproduced", "the page showed its data in my sandbox — the problem didn't appear",
                      "الصفحة عرضت بياناتها بالنسخة التجريبية — المشكلة ما ظهرت عندي")
        else:
            self.fail("unconfirmed", "the run didn't single out one cause", "التجربة ما حدّدت سبب واحد")

    def _evidence_ask(self, cl: dict) -> list:
        s = cl["summary"]
        ask = []
        if not s.get("targets"):
            ask.append("the page URL where it happens")
        ask.append("a HAR export or the response of the data request (DevTools → Network → right-click → "
                    "Save all as HAR / copy response)")
        ask.append("a screenshot of the page plus the browser console")
        return ask

    async def _stop(self, handle) -> None:
        open(os.path.join(self.run_dir, "done"), "w").close()
        await self.runner.wait(handle, 60)
        try:
            os.remove(os.path.join(self.run_dir, "done"))
        except OSError:
            _log.debug("runtime_diag.swallowed", where="engine.py:565")
            pass

    # ── fix: LLM writes test + minimal fix; the sandbox proves red → green ──
    def _fix_prompt(self, loc: dict, comps: list, leaf, calls: list, cl: dict, feedback: str = "", *,
                    prev_edits: Optional[list] = None, rnd: int = 1) -> tuple:
        root = loc["root"]
        fw = loc["fw"]["framework"]
        chk = knowledge.render(knowledge.entries_for(fw, [cl["confirmed"]]))
        files = {}

        def add(p):
            if p and os.path.isfile(p) and len(files) < 8:
                rel = os.path.relpath(p, root)
                if rel not in files:
                    txt = ui_tree._read(p)
                    for pe in prev_edits or []:
                        if pe["file"] == rel:
                            txt = txt.replace(pe["find"], pe["text"], 1)
                    files[rel] = txt.replace("\r\n", "\n")[:14000]
        for pe in prev_edits or []:
            add(os.path.join(root, pe["file"]))
        add(leaf.file)
        add(leaf.template_file)
        for c in calls:
            add(os.path.join(root, c["file"]) if not os.path.isabs(c["file"]) else c["file"])
        route_files = sorted({n.file for n in loc["chain"]["routes"]})
        ms = getattr(self, "module_scope", None) or {}
        if cl["confirmed"] == "template_scope_missing":
            for d in ms.get("declared_in") or []:
                add(d["file"])
            for rf in route_files:
                add(rf)
        route_snips = []
        for rf in route_files:
            t = ui_tree._read(rf).splitlines()
            for n in loc["chain"]["routes"]:
                if n.file == rf:
                    a = max(0, n.line - 2)
                    route_snips.append(f"{os.path.relpath(rf, root)}:{n.line}\n" + "\n".join(t[a:a + 12]))
        chain_rows = []
        for c in comps:
            m = c["meta"]
            chain_rows.append({"level": c["level"], "component": m.name, "file": os.path.relpath(m.file, root),
                               "changeDetection (as written)": m.change_detection or "(not set)",
                               "line": m.change_detection_line or m.line,
                               "hosts router outlet": m.hosts_router_outlet,
                               "injects a change-detector ref": bool(m.refresh_handle),
                               "async pipe": m.uses_async_pipe, "signals": m.uses_signals})
        test_setup = self._test_setup(root, fw)
        obs = {k: v for k, v in cl["summary"].items() if k not in ("leaf_state_final",)}
        obs["leaf_state_final"] = cl["summary"].get("leaf_state_final")
        system = (
            "You are Squad's front-end runtime bug fixer. A sandbox run of the customer's real front end "
            "REPRODUCED the reported problem and a runtime probe CONFIRMED its class (evidence below). "
            "Your job: (1) a test that reproduces the confirmed conditions and FAILS on the current code, "
            "(2) the MINIMAL code change that makes it pass. Rules: base every claim on the evidence and "
            "the source shown; edit only files shown under SOURCE (or the new test file); each edit is an "
            "exact find/replace on the current text (the find string must occur exactly once); keep the "
            "change minimal — no refactors, no new features, no changes to unrelated components; the test "
            "must use the project's existing test runner and must fail for the confirmed reason (not "
            "because of a typo or a missing provider). Reply with ONE JSON object only.")
        user = "\n\n".join([
            "## CUSTOMER REQUEST (verbatim)\n" + self.text,
            f"## FRAMEWORK\n{fw} {loc['fw']['version']}",
            f"## PAGE\n{loc['url']} (located by: {loc['how']})",
            "## CONFIRMED CLASS\n" + cl["confirmed"] + "\n" + "\n".join(
                "- " + e for h in cl["hypotheses"] if h["cls"] == cl["confirmed"] for e in h["evidence"]),
            "## RULED OUT\n" + "\n".join(f"- {h['cls']}: {'; '.join(h['against'])}" for h in cl["hypotheses"]
                                          if h["status"] == "ruled_out") ,
            ("## NOT YET OBSERVABLE (may surface after this fix; the test must not depend on them)\n" + "\n".join(
                f"- {h['cls']}: {'; '.join(h['against'])}" for h in cl["hypotheses"]
                if h["status"] != "ruled_out" and any("masked" in a for a in h.get("against") or [])))
            if any(any("masked" in a for a in h.get("against") or []) for h in cl["hypotheses"]) else "",
            "## OBSERVATIONS (sandbox run)\n" + json.dumps(obs, ensure_ascii=False, default=str)[:5000],
            "## BISECTION\n" + json.dumps({"variant_edits": self.report.get("bisection"),
                                           "results": cl["summary"].get("variants")},
                                          ensure_ascii=False)[:2000],
            "## ROUTE CHAIN (bootstrap root → leaf), facts read from the repo\n" + json.dumps(
                chain_rows, ensure_ascii=False, indent=0),
            "## ROUTE CONFIG\n" + "\n---\n".join(route_snips)[:4000],
            ("## NGMODULE SCOPE OF THE LEAF (static)\n" + json.dumps({
                "declared_in": [{"module": d["module"], "file": os.path.relpath(d["file"], root), "line": d["line"]}
                                for d in ms.get("declared_in") or []],
                "declared_in_a_loaded_module": ms.get("declared_in_loaded"),
                "lazy_route_modules": ms.get("lazy_modules")}, ensure_ascii=False)) if ms else "",
            "## HTTP CALLS OF THE LEAF\n" + json.dumps(calls, ensure_ascii=False, default=str)[:1500],
            "## RESPONSE THE BACK END'S CONTRACT RETURNS (mock)\n" + json.dumps(
                self.report.get("mock", {}).get("target"), ensure_ascii=False, default=str)[:2500],
            "## CHECKLIST (framework pitfalls for this class)\n" + chk,
            "## TEST SETUP\n" + test_setup,
            "## SOURCE\n" + "\n\n".join(f"### {p}\n" + "\x60\x60\x60\n" + c + "\n\x60\x60\x60"
                                         for p, c in files.items()),
            ("## FIXES ALREADY VERIFIED IN EARLIER ROUNDS (applied to the SOURCE below; keep them)\n"
             + json.dumps([{"file": e["file"], "find": e["find"].replace("\r\n", "\n"),
                            "replace": e["text"].replace("\r\n", "\n")} for e in prev_edits],
                          ensure_ascii=False)[:3000]
             + f"\nThis is round {rnd}: after those fixes the page was rebuilt and observed again; the "
               "observations above are from THAT run.") if prev_edits else "",
            ("## PREVIOUS ATTEMPT FAILED VERIFICATION\n" + feedback) if feedback else "",
            "## OUTPUT (JSON)\n" + json.dumps({
                "root_cause": "one paragraph: what happens at runtime and why, citing file:line",
                "mechanism": "the framework mechanism involved",
                "fix_edits": [{"file": "path from SOURCE", "find": "exact current text",
                               "replace": "new text"}],
                "test_file": {"path": "new spec/test path next to the leaf component",
                              "content": "full test source"},
                "why_minimal": "why this is the smallest correct change"}, indent=1)])
        return system, user.strip()

    def _test_setup(self, root: str, fw: str) -> str:
        lines = []
        pkg = {}
        try:
            pkg = json.loads(ui_tree._read(os.path.join(root, "package.json")) or "{}")
        except ValueError:
            _log.debug("runtime_diag.swallowed", where="engine.py:680")
            pkg = {}
        deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
        runner = [k for k in ("karma", "jasmine-core", "jest", "vitest", "@testing-library/react",
                              "@vue/test-utils") if k in deps]
        lines.append("runner packages: " + ", ".join(f"{k}@{deps[k]}" for k in runner))
        if fw == "angular":
            ng = {}
            try:
                ng = json.loads(ui_tree._read(os.path.join(root, "angular.json")) or "{}")
            except ValueError:
                _log.debug("runtime_diag.swallowed", where="engine.py:690")
                ng = {}
            proj = next(iter((ng.get("projects") or {}).values()), {})
            topt = ((proj.get("architect") or {}).get("test") or {}).get("options") or {}
            lines.append("ng test options: " + json.dumps({k: topt.get(k) for k in ("main", "tsConfig",
                                                                                    "karmaConfig", "polyfills")}))
            main = ui_tree._read(os.path.join(root, dplan.angular_main(root)))
            prov = re.findall(r"\{\s*provide\s*:\s*['\"][^'\"]+['\"][^}]*\}", main)
            if prov:
                lines.append("string DI tokens provided at bootstrap (main): " + "; ".join(prov[:8]))
            lines.append("The test is run alone with: ng test --watch=false --include=<your test path> "
                         "(Karma + Jasmine, a real Chromium).")
        else:
            lines.append("The test is run alone with the project's runner (vitest/jest) on that file.")
        return "\n".join(lines)

    async def _run_test(self, name: str, tf: dict, edits: list, ports: tuple) -> dict:
        fw = self.report["framework"]
        spec = {"mode": "test", "name": name, "dir": "front", "framework": fw, "spec": tf["path"],
                "files": {tf["path"]: tf["content"]}, "edits": edits, "port": ports[0],
                "status_port": ports[1], "host": self.runner.host, "timeout_s": 1200}
        if fw == "angular":
            ng = json.loads(ui_tree._read(os.path.join(self.run_dir, "front", "angular.json")) or "{}")
            proj = next(iter((ng.get("projects") or {}).values()), {})
            topt = ((proj.get("architect") or {}).get("test") or {}).get("options") or {}
            spec["karma_config"] = topt.get("karmaConfig") or "karma.conf.js"
            if topt.get("tsConfig"):
                spec["ts_config"] = topt["tsConfig"]
        sp = os.path.join(self.run_dir, f"test_{name}.json")
        with open(sp, "w") as f:
            json.dump(spec, f)
        rp = os.path.join(self.run_dir, f"test_result_{name}.json")
        if os.path.exists(rp):
            os.remove(rp)
        h = await self.runner.sandbox(self.run_dir, f"test_{name}.json")
        cap = None
        if fw == "angular":
            self.step("test_capture_start", test=name, port=ports[0])
            cap = await self.runner.flow({"front_url": f"http://{self.runner.host}:{ports[0]}",
                                          "api_url": f"http://{self.runner.host}:{ports[1]}",
                                          "capture_url": f"http://{self.runner.host}:{ports[0]}/",
                                          "status_url": f"http://{self.runner.host}:{ports[1]}/status",
                                          "hold_s": 900})
            self.step("test_capture_done", test=name, status=(cap or {}).get("capture_status"),
                      error=(cap or {}).get("error"), ms=(cap or {}).get("ms"))
        res = await _wait_file(rp, 1500, handle=h)
        await self.runner.wait(h, 30)
        if cap is not None:
            res["capture"] = {k: cap.get(k) for k in ("capture_status", "ms", "error")}
        return res

    async def _verify(self, tf: dict, edits: list, prev_edits: list, rnd: int, attempt: int) -> dict:
        p = self.ports
        tag = f"r{rnd}a{attempt}"
        before = await self._run_test(f"before_{tag}", tf, list(prev_edits), (p["karma"], p["status"]))
        infra = test_infra_failure(before)
        if infra:
            self.step("test_infra_failure", test=f"before_{tag}", kind=infra, rc=before.get("rc"))
            return {"red": False, "green": False, "infra": infra,
                    "before": {"rc": before.get("rc"), "log_tail": str(before.get("log_tail") or "")[-1200:]},
                    "after": None}
        red = bool(before.get("summary")) and int(before.get("failed") or 0) > 0 and \
            int((before.get("summary") or {}).get("executed") or 0) > 0
        setup = _SETUP_ERR.findall(before.get("log_tail") or "")
        if red and setup:
            # red for the WRONG reason (the test bed itself is broken) — not a reproduction
            red = False
            before["setup_error"] = sorted(set(setup))[:4]
        after = await self._run_test(f"after_{tag}", tf, list(prev_edits) + edits,
                                     (p["karma2"], p["status2"])) if red else {}
        passed_all = bool(after.get("summary")) and int(after.get("failed") or 0) == 0 and \
            int((after.get("summary") or {}).get("executed") or 0) > 0
        # a non-zero exit is accepted only when it comes from global page errors that the
        # UNCHANGED code produces too (pre-existing test-bed breakage, e.g. a script that
        # needs a CDN global) — never from our test or our fix
        infra_after = test_infra_failure(after) if red else ""
        if infra_after:
            self.step("test_infra_failure", test=f"after_{tag}", kind=infra_after, rc=after.get("rc"))
        new_globals = _global_errors(after.get("log_tail")) - _global_errors(before.get("log_tail"))
        green = passed_all and (after.get("rc") == 0 or not new_globals)
        if passed_all and after.get("rc") != 0:
            after["nonzero_exit_from_preexisting_global_errors"] = sorted(_global_errors(after.get("log_tail")))[:3]
        trim = (lambda r: {"rc": r.get("rc"), "summary": r.get("summary"), "setup_error": r.get("setup_error"),
                           "nonzero_exit_from_preexisting_global_errors":
                               r.get("nonzero_exit_from_preexisting_global_errors"),
                           "log_tail": (r.get("log_tail") or "")[-1800:], "capture": r.get("capture")})
        out = {"red": red, "green": green, "before": trim(before), "after": trim(after) if after else None}
        if infra_after:
            out["infra"] = infra_after
        return out

    @staticmethod
    def _diff(root: str, edits: list, tests: list) -> str:
        import difflib  # noqa: PLC0415
        out = []
        by: dict = {}
        for e in edits:
            by.setdefault(e["file"], []).append(e)
        for rel, es in by.items():
            old = ui_tree._read(os.path.join(root, rel))
            new = old
            for e in es:
                new = new.replace(e["find"], e["text"], 1)
            out += difflib.unified_diff(old.replace("\r\n", "\n").splitlines(True),
                                        new.replace("\r\n", "\n").splitlines(True), "a/" + rel, "b/" + rel)
        for tf in tests:
            out += difflib.unified_diff([], (tf.get("content") or "").splitlines(True), "/dev/null",
                                        "b/" + tf.get("path", "test"))
        return "".join(out)


async def diagnose_frontend(**kw) -> dict:
    return await Diagnoser(**kw).run()


__all__ = ["Diagnoser", "diagnose_frontend", "LocalRunner", "SandboxRunner", "mode", "default_llm"]
