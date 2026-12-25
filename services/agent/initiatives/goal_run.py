"""initiatives/goal_run.py — the END-OF-GOAL REAL RUN (2026-10-29, Acme Funnels
forensics: 33 PRs merged, every goal "done", and in a real browser nothing worked —
CORS 401, empty prod API URL, /compose-step 404, save-page 404 on V1).

Before a project goal can be confirmed done, Squadcode RUNS it:
  1. clone the project's repos (default branch heads; workspace/branch_resolver.py) into the shared sandbox volume;
  2. pick the front and the back it calls (route truth binds the front's calls to
     the back), stub ONLY external systems the back calls with route-faithful mocks
     (exactly the routes the indexed producer — e.g. V1 controllers — serves;
     anything else 404s like ASP.NET);
  3. in the builder (3 GB cap): build + start the back, build the front pointed at
     it, serve it (v2/goal_run/stack_runner.py);
  4. headless Chromium (browser service /goal-flow, egress limited to the sandbox)
     opens every page with a login token injected the way the app stores it,
     records every API call (status, CORS), probes each endpoint the UI calls from
     the front's origin, screenshots each page;
  5. evaluates: production API base URL configured, CORS, every endpoint the UI
     calls answers non-4xx/5xx, the back's calls to external systems exist there,
     pages render; then per acceptance criterion pass / fail / not verified (an LLM
     only MAPS criteria to evidence — the verdict is computed from the evidence);
  6. posts a per-criterion card with screenshots to the owner and stores the record
     (epic event 'goal_run') — the done gate and Jev read it (initiatives/gates.py).

If the stack can't be run automatically the record says so ("لم نجرّبه فعلياً")
and the goal is never presented as verified.

Limits (documented, honest): Angular / React(Vite/CRA) fronts; ASP.NET Core and
Node backs; no database is provisioned (a back that needs one at startup -> not
run); flows are page loads + endpoint probes from the UI's origin, not form
filling; external systems with no readable source are not mocked (their calls
404 and are reported as such).

Flag SQ_GOAL_RUN = on (default) | off. Never raises into the tick.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger(__name__)

EVENT = "goal_run"
EVENT_STARTED = "goal_run_started"
PASSED, FAILED, NOT_RUN, NOT_VERIFIED = "passed", "failed", "not_run", "not_verified"
_RUNNING_MAX_S = 45 * 60
_lock = asyncio.Lock()
_running: dict = {}


def enabled() -> bool:
    return (os.getenv("SQ_GOAL_RUN", "on") or "on").strip().lower() not in ("off", "0", "false", "no")


def runs_root() -> str:
    return os.getenv("SQ_GOAL_RUN_ROOT", "/workspaces/goal_runs")


# ── planning (pure given the checkouts) ─────────────────────────────────────

class NotRunnable(Exception):
    """The stack can't be run automatically — said explicitly to the owner."""


def _url(api: str, path: str) -> str:
    return api.rstrip("/") + "/" + re.sub(r"\{[^}]*\}", "1", path).lstrip("/")


def plan_stack(run_dir: str, repos: dict, *, host: str, base_port: Optional[int] = None,
               secret: Optional[str] = None, touched: Optional[dict] = None) -> dict:
    """repos = {name: dir_relative_to_run_dir}. Raises NotRunnable(reason)."""
    from v2.contracts import route_truth as rt  # noqa: PLC0415
    from v2.goal_run import stack  # noqa: PLC0415
    info = {}
    for name, rel in repos.items():
        d = os.path.join(run_dir, rel)
        info[name] = {"dir": rel, "cls": stack.classify(d),
                      "facts": rt.extract_facts(rt.files_from_dir(d))}
    fronts = [n for n, i in info.items() if i["cls"]["kind"] == "front"]
    backs = [n for n, i in info.items() if i["cls"]["kind"] == "back"]
    if not fronts or not backs:
        raise NotRunnable(f"no front+back pair in {sorted(info)} "
                          f"(fronts={fronts}, backs={backs}); only Angular/React + .NET/Node "
                          "are run automatically today")
    producers = {n: i["facts"]["routes"] for n, i in info.items() if i["facts"]["routes"]}
    pick = None
    for f in fronts:
        calls = info[f]["facts"]["calls"]
        bound = rt._bind(calls, {n: producers.get(n) or [] for n in backs}, f) if calls else None
        if bound:
            pick = (f, bound, calls)
            break
    if pick is None:   # probe the back routes the goal's steps touched
        pick = __import__("v2.goal_run.api_fallback", fromlist=["_"]).pick(info, fronts, backs, touched)
    if pick is None:
        raise NotRunnable("could not tell which back the front calls (no front call matched a back route)")
    front, back, fcalls = pick
    mocks: list = []
    mocked_from: list = []
    unmocked: list = []
    by_file: dict = {}
    for c in info[back]["facts"]["calls"]:
        by_file.setdefault(c["file"], []).append(c)
    for file, calls in by_file.items():
        others = {n: r for n, r in producers.items() if n not in (front, back)}
        prod = rt._bind(calls, others, back) or _related(calls, others)
        if prod:
            if prod not in mocked_from:
                mocked_from.append(prod)
                mocks += [{"method": r["method"], "path": r["path"]} for r in producers[prod]]
        else:
            unmocked += [f"{c['method']} {c['path']}" for c in calls]
    p0 = base_port or random.randrange(47000, 47900, 3)
    ports = {"mock": p0, "back": p0 + 1, "front": p0 + 2}
    secret = secret or uuid.uuid4().hex + uuid.uuid4().hex
    api_url = f"http://{host}:{ports['back']}"
    bcls = info[back]["cls"]
    bdir = os.path.join(run_dir, info[back]["dir"])
    claims = {}
    if bcls["framework"] == "dotnet":
        benv = stack.dotnet_env(bdir, bcls["project"], mock_url=f"http://127.0.0.1:{ports['mock']}",
                                secret=secret)
        claims = {n: "1" for n in stack.claim_names(bdir)}
        claims.update(stack.jwt_settings(bdir))
        cenv, cclaims = stack.code_config(bdir, mock_url=f"http://127.0.0.1:{ports['mock']}",
                                          secret=secret)
        benv = {**cenv, **benv} if not cclaims else {**benv, **cenv}
        claims.update(cclaims)
        back_plan = {"kind": "dotnet", "dir": info[back]["dir"], "project": bcls["project"],
                     "port": ports["back"], "env": benv}
    else:
        back_plan = {"kind": "node", "dir": info[back]["dir"], "start": bcls.get("start"),
                     "port": ports["back"], "env": {"JWT_SECRET": secret}}
    fdir = os.path.join(run_dir, info[front]["dir"])
    fp = stack.front_plan(fdir, info[front]["cls"]["framework"], api_url)
    storage = stack.token_storage(fdir)
    token = stack.mint_jwt(secret, claims)
    probes = []
    seen = set()
    for c in fcalls:
        k = (c["method"], c["path"])
        if k in seen:
            continue
        seen.add(k)
        probes.append({"method": c["method"], "path": c["path"], "url": _url(api_url, c["path"])})
    return {
        "run_dir": run_dir, "front": front, "back": back, "mocked_from": mocked_from,
        "unmocked": unmocked[:30], "hold_s": 900,
        "stack": {"mock": {"port": ports["mock"], "routes": mocks},
                  "back": back_plan,
                  "front": {"dir": info[front]["dir"], "port": ports["front"], **fp}},
        "flow": {"front_url": f"http://{host}:{ports['front']}", "api_url": api_url,
                 "pages": stack.front_routes(fdir), "probes": probes,
                 "storage": ({**storage, "value": token} if storage else None)},
        "prod_api": stack.prod_api_config(fdir),
        "frameworks": {"front": info[front]["cls"]["framework"], "back": bcls["framework"]},
        **__import__("v2.goal_run.api_fallback", fromlist=["_"]).mark(fcalls),
    }


def _related(calls: list, producers: dict) -> Optional[str]:
    """The one producer that serves the RESOURCE these calls name (even when the
    exact path is wrong — that is what the run must show), else None."""
    from v2.contracts.route_existence import route_existence_verdict  # noqa: PLC0415
    hits = {n for n, routes in producers.items() for c in calls
            if route_existence_verdict(c["path"], [r["path"] for r in routes]) in ("match", "mismatch")}
    return next(iter(hits)) if len(hits) == 1 else None


# ── evaluation (pure) ────────────────────────────────────────────────────────

def _chk(cid: str, ok: Optional[bool], en: str, ar: str, detail: str = "") -> dict:
    return {"id": cid, "ok": ok, "en": en, "ar": ar, "detail": detail[:400]}


def evaluate(plan: dict, ready: dict, flow: Optional[dict], mock_hits: list) -> dict:
    """The checks of one run. ok: True / False / None (couldn't check)."""
    checks: list = []
    if not ready.get("ok"):
        checks.append(_chk("stack", False, "Front + back started together in the sandbox",
                           "تشغيل الواجهة والخادم معاً", f"{ready.get('phase')}: {ready.get('error')}"))
        return {"checks": checks, "pages": [], "probes": []}
    checks.append(_chk("stack", True, "Front + back started together in the sandbox",
                       "تشغيل الواجهة والخادم معاً"))
    empty = [f"{f}:{k}" for f, keys in (plan.get("prod_api") or {}).items()
             for k, v in keys.items() if not str(v).strip()]
    checks.append(_chk("prod_api_url", (None if not plan.get("prod_api") else not empty),
                       "Production build has the API base URL configured",
                       "عنوان الخادم مضبوط في نسخة الإنتاج",
                       ("empty: " + ", ".join(empty)) if empty else
                       ("" if plan.get("prod_api") else "no API URL setting found")))
    flow = flow or {}
    pages = flow.get("pages") or []
    probes = flow.get("probes") or []
    cors_bad = [p for p in probes if p.get("error")] + [
        c for pg in pages for c in pg.get("api_calls") or [] if c.get("failure")]
    cors_console = [e for pg in pages for e in pg.get("console_errors") or [] if "CORS" in e]
    checks.append(_chk("cors", not (cors_bad or cors_console),
                       "Browser may call the back from the front (CORS)",
                       "المتصفح بيقدر يكلّم الخادم من الواجهة (CORS)",
                       "; ".join([f"{c.get('method')} {c.get('url') or c.get('path')}: "
                                  f"{c.get('error') or c.get('failure')}" for c in cors_bad[:4]]
                                 + cors_console[:2])))
    ui_bad = [c for pg in pages for c in pg.get("api_calls") or []
              if c.get("failure") or (c.get("status") or 0) >= 400]
    n_ui = sum(len(pg.get("api_calls") or []) for pg in pages)
    checks.append(_chk("ui_calls", (None if not n_ui else not ui_bad),
                       "Every API call the UI made answered without an error (non-4xx/5xx)",
                       "كل طلب عملته الواجهة رجع بدون خطأ",
                       "; ".join(f"{c['method']} {c['url']} -> {c.get('status') or c.get('failure')}"
                                 for c in ui_bad[:5]) or ("no API call observed" if not n_ui else "")))
    pr_bad = []
    for p in probes:
        st = p.get("status")
        if p.get("error") or st in (404, 405) or (st or 0) >= 500 or st in (401, 403):
            pr_bad.append(p)
    checks.append(_chk("endpoints", (None if not probes else not pr_bad),
                       "Each endpoint the UI calls exists and answers from the UI's origin",
                       "كل عنوان بتطلبه الواجهة موجود وبيرد",
                       "; ".join(f"{p['method']} {p.get('path')} -> {p.get('status') or p.get('error')}"
                                 for p in pr_bad[:6])))
    ext_bad = [h for h in mock_hits if h.get("status") == 404]
    checks.append(_chk("external", (None if not mock_hits else not ext_bad),
                       "The back's calls to external systems hit routes that exist there",
                       "طلبات الخادم للأنظمة الخارجية بتروح لعناوين موجودة",
                       "; ".join(f"{h['method']} {h['path']} -> 404 (not a route there)"
                                 for h in ext_bad[:5])
                       + ("" if mock_hits else "the back called no external system during the run")))
    pg_bad = [pg for pg in pages if pg.get("error")]
    checks.append(_chk("pages", (None if not pages else not pg_bad),
                       "Every page opens", "كل صفحة بتفتح",
                       "; ".join(f"{pg['path']}: {pg['error']}" for pg in pg_bad[:4])))
    return {"checks": checks,
            "pages": [{k: v for k, v in pg.items() if k != "screenshot_b64"} for pg in pages],
            "probes": probes}


def map_criteria(criteria: list, ev: dict, *, call=None) -> list:
    """Per acceptance criterion: which evidence it depends on (LLM maps; the verdict
    is computed from the evidence). [] -> every criterion 'not_verified'."""
    if not criteria:
        return []
    items = [f"check:{c['id']} ok={c['ok']} {c['en']} {c['detail']}" for c in ev["checks"]]
    items += [f"page:{p['path']} error={p.get('error')} title={p.get('title')!r} "
              f"text={str(p.get('text') or '')[:160]!r} calls="
              + (",".join(f"{c.get('method')} {_path_of(c.get('url'))}->{c.get('status') or c.get('failure')}"
                          for c in (p.get("api_calls") or [])[:6]) or "none")
              for p in ev["pages"]]
    items += [f"probe:{p['method']} {p.get('path')} status={p.get('status')} err={p.get('error')}"
              for p in ev["probes"]]
    from initiatives import plan as pl  # noqa: PLC0415
    # Explicit string ids (C1.., E1..): a bare list index was read 1-based by the prod
    # model and shifted every criterion onto its neighbour's evidence (2026-10-29 proof).
    out = pl.llm_json(
        "You map acceptance criteria of a software goal to the evidence of a real run. "
        "Criteria have ids C1..Cn, evidence items have ids E1..Em. Return JSON "
        "{\"map\": [{\"criterion\": \"C<k>\", \"evidence\": [\"E<j>\", ...], \"interaction\": bool}]} "
        "with one entry per criterion. evidence = the items that DIRECTLY show whether the criterion "
        "works (a page that shows it, the API calls that page made, an endpoint probe, a check). "
        "The run OPENED every listed page directly by URL in a real browser and recorded what it "
        "showed and the API calls it made, so seeing / opening / loading / listing / navigating to "
        "a page is covered by that page's item. interaction=true ONLY when the criterion needs an "
        "action the run did not perform: submitting or filling a form, creating / editing / deleting "
        "/ saving data, uploading, drag and drop, payments, sending messages. Never judge; only map.",
        json.dumps({"criteria": [{"id": f"C{i + 1}", "text": c} for i, c in enumerate(criteria)],
                    "items": [{"id": f"E{j + 1}", "item": it} for j, it in enumerate(items)]},
                   ensure_ascii=False), call=call) or {}
    rows = []
    entries = [x for x in out.get("map") or [] if isinstance(x, dict)]
    for i, crit in enumerate(criteria):
        m = next((x for x in entries if _ref(x.get("criterion"), "C") == i
                  or str(x.get("criterion") or "").strip() == crit), {})
        idx = sorted({j for j in (_ref(e, "E") for e in m.get("evidence") or [])
                      if j is not None and 0 <= j < len(items)})
        oks = []
        for j in idx:
            it = items[j]
            if it.startswith("check:"):
                oks.append({"True": True, "False": False}.get(re.search(r"ok=(\w+)", it).group(1)))
            elif it.startswith("page:"):
                oks.append("error=None" in it)
            else:
                st = re.search(r"status=(\w+)", it).group(1)
                oks.append(st.isdigit() and int(st) < 400)
        if not idx or None in oks:
            v = NOT_VERIFIED
        elif not all(oks):
            v = FAILED
        elif m.get("interaction"):
            v = NOT_VERIFIED        # the pages load, but the action itself wasn't exercised
        else:
            v = PASSED
        rows.append({"criterion": crit, "verdict": v, "evidence": [items[j][:160] for j in idx]})
    return rows


def _ref(v, prefix: str) -> Optional[int]:
    """'C3' / 'E12' -> 0-based index; anything else -> None (no positional guessing)."""
    m = re.fullmatch(prefix + r"(\d+)", str(v or "").strip(), re.I)
    return int(m.group(1)) - 1 if m and int(m.group(1)) >= 1 else None


def _path_of(url) -> str:
    from urllib.parse import urlsplit  # noqa: PLC0415
    try:
        return urlsplit(str(url or "")).path or "/"
    except ValueError as e:
        log.debug("goal_run_bad_url", error=type(e).__name__)
        return str(url or "")[:80]


def verdict_of(ev: dict, crits: list) -> str:
    if not ev["checks"] or ev["checks"][0]["id"] == "stack" and ev["checks"][0]["ok"] is False:
        return NOT_RUN
    if any(c["ok"] is False for c in ev["checks"]) or any(c["verdict"] == FAILED for c in crits):
        return FAILED
    if crits and all(c["verdict"] == PASSED for c in crits) and all(
            c["ok"] is not False for c in ev["checks"]):
        return PASSED
    return NOT_VERIFIED


# ── runners ──────────────────────────────────────────────────────────────────

class LocalRunner:
    """Subprocess + local Playwright (proofs / dev)."""
    host = "127.0.0.1"

    def __init__(self, browser_factory=None):
        self._bf = browser_factory

    async def start_stack(self, run_dir: str) -> Any:
        return await asyncio.create_subprocess_exec(
            "python3", "stack_runner.py", "plan.json", run_dir, cwd=run_dir,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)

    async def wait_stack(self, handle, timeout: float) -> None:
        try:
            await asyncio.wait_for(handle.wait(), timeout)
        except asyncio.TimeoutError:
            log.warning("goal_run_local_stack_killed")
            handle.kill()

    async def flow(self, req: dict) -> dict:
        import importlib.util  # noqa: PLC0415
        here = os.path.dirname(os.path.abspath(__file__))
        gf = os.path.normpath(os.path.join(here, "..", "..", "browser", "goal_flow.py"))
        spec = importlib.util.spec_from_file_location("goal_flow", gf)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        from urllib.parse import urlsplit  # noqa: PLC0415
        allow = sorted({f"{urlsplit(u).hostname}:{urlsplit(u).port}" for u in
                        (req["front_url"], req["api_url"])})
        from playwright.async_api import async_playwright  # noqa: PLC0415
        async with async_playwright() as pw:
            exe = os.getenv("SQ_GOAL_RUN_CHROMIUM") or None
            b = await pw.chromium.launch(headless=True, args=["--no-sandbox"], executable_path=exe)
            try:
                return await mod.run_flow(b, {**req, "allow": allow})
            finally:
                await b.close()


class SandboxRunner:
    """Prod: the builder runs the stack, the browser service drives Chromium."""
    host = "builder"

    async def start_stack(self, run_dir: str) -> Any:
        from integrations import builder_client  # noqa: PLC0415
        return asyncio.ensure_future(asyncio.to_thread(
            builder_client.run_sync, "python3 stack_runner.py plan.json .", run_dir, 1800))

    async def wait_stack(self, handle, timeout: float) -> None:
        try:
            await asyncio.wait_for(asyncio.shield(handle), timeout)
        except asyncio.TimeoutError:
            log.warning("goal_run_stack_still_running")

    async def flow(self, req: dict) -> dict:
        import httpx  # noqa: PLC0415

        from integrations import browser_client  # noqa: PLC0415
        async with httpx.AsyncClient(timeout=900) as c:
            r = await c.post(f"{browser_client.BROWSER_URL}/goal-flow", json=req,
                             headers=browser_client.auth_headers())
        if r.status_code >= 400:
            raise RuntimeError(f"browser goal-flow HTTP {r.status_code}: {r.text[:200]}")
        return r.json()


# ── execution ────────────────────────────────────────────────────────────────

async def execute(run_dir: str, repos: dict, criteria: list, *, runner=None, llm_call=None,
                  base_port: Optional[int] = None, touched: Optional[dict] = None) -> dict:
    """Plan + run + evaluate one goal run in run_dir (repos already checked out)."""
    runner = runner or SandboxRunner()
    t0 = time.time()
    rec: dict = {"run_dir": run_dir, "at": datetime.now(timezone.utc).isoformat(),
                 "criteria": [], "checks": [], "shots": []}
    try:
        plan = plan_stack(run_dir, repos, host=runner.host, base_port=base_port, touched=touched)
    except NotRunnable as e:
        log.info("goal_run_not_runnable", reason=str(e)[:200])
        rec.update(verdict=NOT_RUN, reason=str(e))
        return rec
    rec.update(front=plan["front"], back=plan["back"], mocked_from=plan["mocked_from"],
               unmocked=plan["unmocked"], frameworks=plan["frameworks"],
               **({"check_mode": plan["check_mode"]} if plan.get("check_mode") else {}))
    with open(os.path.join(run_dir, "plan.json"), "w") as f:
        json.dump(plan["stack"], f)
    here = os.path.dirname(os.path.abspath(__file__))
    shutil.copy(os.path.join(here, "..", "v2", "goal_run", "stack_runner.py"),
                os.path.join(run_dir, "stack_runner.py"))
    for n in ("ready.json", "done", "mock_hits.jsonl"):
        if os.path.exists(os.path.join(run_dir, n)):
            os.remove(os.path.join(run_dir, n))
    handle = await runner.start_stack(run_dir)
    ready: dict = {}
    end = time.time() + 1500
    while time.time() < end:
        p = os.path.join(run_dir, "ready.json")
        if os.path.exists(p):
            with open(p) as f:
                ready = json.load(f)
            break
        await asyncio.sleep(3)
    flow = None
    if ready.get("ok"):
        try:
            flow = await runner.flow(plan["flow"])
        except Exception as e:  # noqa: BLE001
            log.warning("goal_run_flow_failed", error=f"{type(e).__name__}: {str(e)[:200]}")
            ready = {"ok": False, "phase": "browser", "error": f"{type(e).__name__}: {str(e)[:200]}"}
    elif not ready:
        ready = {"ok": False, "phase": "timeout", "error": "the stack did not get ready in 25 min"}
    open(os.path.join(run_dir, "done"), "w").close()
    await runner.wait_stack(handle, 60)
    hits = []
    hp = os.path.join(run_dir, "mock_hits.jsonl")
    if os.path.exists(hp):
        with open(hp) as f:
            hits = [json.loads(ln) for ln in f if ln.strip()]
    ev = evaluate(plan, ready, flow, hits)
    shots_dir = os.path.join(run_dir, "shots")
    os.makedirs(shots_dir, exist_ok=True)
    import base64  # noqa: PLC0415
    for i, pg in enumerate((flow or {}).get("pages") or []):
        if pg.get("screenshot_b64"):
            name = f"{i + 1:02d}{re.sub(r'[^A-Za-z0-9]+', '_', pg['path']).rstrip('_') or '_home'}.png"
            with open(os.path.join(shots_dir, name), "wb") as f:
                f.write(base64.b64decode(pg["screenshot_b64"]))
            rec["shots"].append({"path": pg["path"], "file": os.path.join(shots_dir, name)})
    crits = await asyncio.to_thread(map_criteria, criteria, ev, call=llm_call) if ready.get("ok") \
        else [{"criterion": c, "verdict": NOT_RUN, "evidence": []} for c in criteria]
    rec.update(checks=ev["checks"], pages=ev["pages"], probes=ev["probes"], mock_hits=hits[:50],
               criteria=crits, verdict=verdict_of(ev, crits), ready=ready,
               ms=int((time.time() - t0) * 1000))
    if not ready.get("ok"):
        rec["reason"] = f"{ready.get('phase')}: {ready.get('error')}"
    return rec


def _clone(repo: str, branch: str, dest: str, token: str) -> None:
    """Shallow clone of repo@branch. The caller picks the branch with
    workspace.branch_resolver.resolve_clone_branch; a branch that still turns out
    missing (stale cache, GitHub unreachable at resolve time) is retried once on the
    repo's GitHub default branch (2026-11-01, Acme V1 'main' vs 'newversion')."""
    url = f"https://x-access-token:{token}@github.com/{repo}.git" if token else f"https://github.com/{repo}.git"
    if __import__("githost").is_local():   # SQ_GIT_HOST=local: the bare repo on disk (no GitHub)
        url = __import__("githost").current().clone_url(repo)

    def _git(br: str):
        return subprocess.run(["git", "clone", "-q", "--depth", "1", "--branch", br, url, dest],
                              capture_output=True, text=True, timeout=600)
    branch = __import__("v2.goal_run.api_fallback", fromlist=["_"]).clone_branch(repo, branch, token)
    r = _git(branch)
    if r.returncode:
        from workspace import branch_resolver  # noqa: PLC0415
        if branch_resolver.is_missing_branch_error(r.stderr or ""):
            branch_resolver.invalidate(repo)
            real = branch_resolver.github_default_branch(repo, token or None)
            if real and real != branch:
                log.warning("goal_run_clone_branch_retry", repo=repo, configured=branch, default=real)
                shutil.rmtree(dest, ignore_errors=True)
                branch, r = real, _git(real)
    if r.returncode:
        raise RuntimeError(f"clone {repo}@{branch} failed: {(r.stderr or '').replace(token or '#', '***')[-200:]}")
    subprocess.run(["git", "-C", dest, "remote", "set-url", "origin", f"https://github.com/{repo}.git"],
                   capture_output=True, timeout=30)


def _upload_shots(rec: dict, key_prefix: str) -> None:
    """Screenshots -> S3 presigned links (7 days) when a bucket is configured."""
    return


_SHOT_KEY = re.compile(r"goal-runs/[A-Za-z0-9_.-]{1,120}/[A-Za-z0-9_.-]{1,80}\.png")


def _link_secret() -> str:
    return (os.getenv("SQ_STREAM_SECRET", "") or os.getenv("INTERNAL_WA_SECRET", "")).strip()


def shot_token(key: str) -> str:
    import hashlib  # noqa: PLC0415
    import hmac  # noqa: PLC0415
    sec = _link_secret()
    if not sec or not _SHOT_KEY.fullmatch(key or ""):
        return ""
    return hmac.new(sec.encode(), f"goal-shot:{key}".encode(), hashlib.sha256).hexdigest()[:32]


async def run_for_milestone(tenant_id: str, ini: dict, m: dict, *, runner=None,
                            heads: Optional[dict] = None, record: bool = True) -> dict:
    """Clone the project's repos and run the goal. Records the result. Never raises.
    heads = {repo_full: branch} to run a PR head instead of the default branch
    (2026-10-29 Phase 6 / 21: an ops PR outside the step pipeline is run before it
    is handed over); record=False keeps such a run out of the goal's own record."""
    from cost.context import project_scope  # noqa: PLC0415 — Phase 7 / 22
    with project_scope(tenant_id=tenant_id, initiative_id=ini.get("id"),
                       project_stage="goal_run", milestone_id=m.get("id"),
                       feature_id=m.get("epic_id")):
        return await _run_for_milestone(tenant_id, ini, m, runner=runner, heads=heads,
                                        record=record)


async def _run_for_milestone(tenant_id: str, ini: dict, m: dict, *, runner=None,
                             heads: Optional[dict] = None, record: bool = True) -> dict:
    from initiatives import plan_store, store  # noqa: PLC0415
    rid = f"{ini['id']}-m{m['id']}-{int(time.time())}" + ("-ops" if heads else "")
    run_dir = os.path.join(runs_root(), rid)
    rec: dict = {"milestone": m["id"], "run_id": rid}
    try:
        async with _lock:
            os.makedirs(run_dir, exist_ok=True)
            repos = {}
            from v2.epics.merge_watch import _token_for  # noqa: PLC0415
            for r in store.initiative_repos(tenant_id, ini["id"], role=None) or []:
                row = store._db().fetch_one("SELECT repos, default_branch FROM projects WHERE id = %s",
                                            (r["project_id"],)) or {}
                gh = (store._github_names(row.get("repos")) or [""])[0]
                if not gh:
                    continue
                short = gh.split("/")[-1]
                tok = _token_for(gh) or ""
                branch = (heads or {}).get(gh)
                if not branch:
                    # configured branch if it exists, else the repo's GitHub default
                    # (+ heal the project row) — workspace/branch_resolver.py
                    from workspace.branch_resolver import aresolve_clone_branch  # noqa: PLC0415
                    branch = await aresolve_clone_branch(
                        gh, row.get("default_branch"), token=tok or None,
                        project_id=r.get("project_id") or "", site="goal_run")
                await asyncio.to_thread(_clone, gh, branch, os.path.join(run_dir, short), tok)
                repos[gh] = short
            rec.update(await execute(run_dir, repos, list(m.get("acceptance") or []), runner=runner,
                                     touched=__import__("v2.goal_run.api_fallback",
                                                        fromlist=["_"]).touched_of(m)))
            await asyncio.to_thread(_upload_shots, rec, f"goal-runs/{rid}")
    except Exception as e:  # noqa: BLE001
        log.warning("goal_run_failed", initiative_id=ini.get("id"), milestone=m.get("id"),
                    error=f"{type(e).__name__}: {str(e)[:300]}")
        rec.update(verdict=NOT_RUN, reason=f"{type(e).__name__}: {str(e)[:300]}", infra=True)
    finally:
        if record:
            _running.pop(m["id"], None)
        for d in os.listdir(run_dir) if os.path.isdir(run_dir) else []:
            if d not in ("shots",) and os.path.isdir(os.path.join(run_dir, d)):
                shutil.rmtree(os.path.join(run_dir, d), ignore_errors=True)   # customer code copies
    rec["recorded_at"] = time.time()
    if heads:
        rec["heads"] = dict(heads)
    try:
        if record:
            plan_store.event(m["epic_id"], EVENT, {k: v for k, v in rec.items()
                                                   if k != "mock_hits"})
    except Exception as e:  # noqa: BLE001
        log.warning("goal_run_record_failed", error=str(e)[:200])
    log.info("goal_run_done", initiative_id=ini.get("id"), milestone=m.get("id"),
             verdict=rec.get("verdict"), reason=str(rec.get("reason") or "")[:160])
    return rec


def _event_data(e) -> dict:
    """epic_events row {epic_id, data_json, ts} -> the recorded dict (flat dicts pass)."""
    d = e.get("data_json", e) if isinstance(e, dict) else {}
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as e:
            log.warning("goal_run_record_unreadable", error=str(e)[:80])
            d = {}
    return d if isinstance(d, dict) else {}


def records(m: dict) -> list:
    """Every recorded run of this goal, oldest first."""
    from initiatives import plan_store  # noqa: PLC0415
    return [d for d in (_event_data(e) for e in plan_store.events_for([m["epic_id"]], EVENT))
            if int(d.get("milestone") or 0) == int(m["id"])]


def latest(m: dict) -> Optional[dict]:
    # 2026-11-01: the epic_events row keeps the record under data_json; reading
    # row["milestone"] matched nothing, so latest() was always None and gate()
    # re-ran the goal every tick forever (Acme milestone 52: 10 runs recorded,
    # never 'ready', the owner never got the goal check-in).
    rows = records(m)
    return rows[-1] if rows else None


_INFRA_RETRIES = 3
_INFRA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*(Error|Exception|Timeout)\b")


def _is_infra(rec: dict) -> bool:
    """A NOT_RUN caused by OUR side (clone / sandbox / exception), not 'this stack
    can't be run' (NotRunnable)."""
    if (rec or {}).get("verdict") != NOT_RUN:
        return False
    return bool(rec.get("infra")) or bool(_INFRA_RE.match(str(rec.get("reason") or "")))


def _retry_infra(m: dict, rec: dict) -> bool:
    """Re-run after a Squad-side failure, at most _INFRA_RETRIES flagged failures in a
    row (older unflagged records — before the flag existed — don't count), so a fixed
    bug heals on the next tick and a lasting one still reaches the owner as ⛔."""
    if not _is_infra(rec):
        return False
    n = 0
    for r in reversed(records(m)):
        if not _is_infra(r):
            break
        if r.get("infra"):
            n += 1
    return n < _INFRA_RETRIES


def _merged_after(m: dict, rec: dict) -> bool:
    """A step of the goal merged after the run -> the run is stale."""
    t = float(rec.get("recorded_at") or 0)
    for s in m.get("specs") or []:
        u = s.get("updated_at")
        ts = u.timestamp() if hasattr(u, "timestamp") else 0
        if s.get("status") == "merged" and ts > t:
            return True
    return False


async def gate(tenant_id: str, ini: dict, m: dict, *, runner=None) -> dict:
    """{'state': off|running|ready, 'record'}. Starts the run in the background the
    first time; the tick asks again until it is ready."""
    if not enabled():
        return {"state": "off", "record": None}
    rec = latest(m)
    if rec and not _merged_after(m, rec) and not _retry_infra(m, rec):
        return {"state": "ready", "record": rec}
    started = _running.get(m["id"])
    if started and time.time() - started < _RUNNING_MAX_S:
        return {"state": "running", "record": None}
    _running[m["id"]] = time.time()
    asyncio.get_running_loop().create_task(run_for_milestone(tenant_id, ini, m, runner=runner))
    log.info("goal_run_started", initiative_id=ini.get("id"), milestone=m.get("id"))
    return {"state": "running", "record": None}


# ── owner card + Jev evidence ───────────────────────────────────────────────

_ICON = {True: "✅", False: "❌", None: "❔", PASSED: "✅", FAILED: "❌", NOT_VERIFIED: "❔",
         NOT_RUN: "⛔"}


def card_lines(rec: Optional[dict], lang: str = "ar") -> str:
    ar = (lang or "ar").startswith("ar")
    if not rec:
        return ("⚠️ ما انجرّب فعلياً — ما في تشغيل حقيقي لهالهدف." if ar else
                "⚠️ Not actually tried — there is no real run of this goal.")
    v = rec.get("verdict")
    if v == NOT_RUN:
        why = str(rec.get("reason") or "")[:300]
        return (f"⚠️ ما انجرّب فعلياً: ما قدر Squad يشغّل الواجهة والخادم مع بعض تلقائياً ({why})."
                if ar else f"⚠️ Not actually tried: Squad could not run the front and back together "
                           f"automatically ({why}).")
    head = {PASSED: ("✅ انجرّب فعلياً بمتصفح حقيقي: كل شي اشتغل.",
                     "✅ Tried for real in a browser: everything worked."),
            FAILED: ("❌ انجرّب فعلياً بمتصفح حقيقي: في أشياء ما اشتغلت — الهدف مش خالص.",
                     "❌ Tried for real in a browser: some things don't work — the goal is NOT done."),
            NOT_VERIFIED: ("❔ انجرّب فعلياً، بس في معايير ما انتحقّق منها.",
                           "❔ Tried for real, but some criteria could not be verified.")}[v][0 if ar else 1]
    lines = [head, f"({rec.get('front')} + {rec.get('back')})" + ((
        " — فحص على مستوى الـAPI لعناوين الخادم اللي لمستها الخطوات" if ar else
        " — API-level check of the back routes the steps touched")
        if rec.get("check_mode") else "")]
    for c in rec.get("criteria") or []:
        lines.append(f"{_ICON.get(c['verdict'], '❔')} {c['criterion']}")
    for c in rec.get("checks") or []:
        lines.append(f"{_ICON.get(c['ok'], '❔')} {c['ar'] if ar else c['en']}"
                     + (f" — {c['detail']}" if c.get("detail") and c["ok"] is not True else ""))
    shots = [s.get("url") for s in rec.get("shots") or [] if s.get("url")]
    if shots:
        lines.append(("📸 لقطات: " if ar else "📸 Screenshots: ") + " ".join(shots[:6]))
    elif rec.get("shots"):
        lines.append(("📸 اللقطات محفوظة على الخادم: " if ar else "📸 Screenshots kept on the server: ")
                     + str(len(rec["shots"])))
    return "\n".join(lines)


def jev_evidence(rec: Optional[dict]) -> list:
    if not rec:
        return ["real run: NONE — the goal was never run end to end"]
    out = [f"real run verdict: {rec.get('verdict')} ({rec.get('reason') or ''})"]
    out += [f"check {c['id']}: {c['ok']} {c['detail']}" for c in rec.get("checks") or []]
    out += [f"criterion '{c['criterion']}': {c['verdict']}" for c in rec.get("criteria") or []]
    return out


__all__ = ["gate", "execute", "plan_stack", "evaluate", "map_criteria", "verdict_of", "card_lines",
           "jev_evidence", "latest", "LocalRunner", "SandboxRunner", "NotRunnable", "enabled",
           "PASSED", "FAILED", "NOT_RUN", "NOT_VERIFIED"]
