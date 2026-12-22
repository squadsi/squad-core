"""v2/journey/run.py — orchestration of the journey check (Squad fix #1 + #3).

After the success gate of a spec with PRs (success_gate.finalize_gate):
  1. the "test stack recipe" of the tenant's workspace is reused from the back
     project's settings (projects.settings.journey_recipe, refreshed when the
     fingerprint of the stack-defining files moves) or discovered once from code;
  2. capacity is checked BEFORE anything starts (database + back + browser, or the
     front build — whichever peaks — plus a reserve kept for Squad itself); when it does
     not fit, or the stack is not supported yet, the record says exactly why:
     "journey not run: <reason>" (PR body + result card), never a silent pass;
  3. otherwise the repos are cloned at the PR heads, the throwaway stack is started in
     the builder sandbox (stack_journey.py: scrubbed config, dead outbound proxy, local
     JWT secret, synthetic seed), the journeys are derived from the request's goals
     (spec.derive, validated against the real routes / pages), walked (walk.py: owner
     API steps + #3 rendered-control check + logged-out visitor browser walk), and the
     ✅/❌ table goes on every PR body (verdict.section);
  4. a ❌ journey is a success-gate blocker (sg_blocker:journey_failed → the PR stays a
     draft via pr_ready_gate); ✅ clears it; then the PR-ready rule is re-applied.
While the check runs the record is "running" (pr_ready_gate holds the draft for it).
One stack at a time per process. Never raises into the pipeline.

(default on; "off" in the flag store = rollback: nothing runs,
no record, no hold).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from observability.logging import get_logger
from v2.journey import answers as _answers
from v2.journey import enabled
from v2.journey import hints as _hints
from v2.journey import self_repair as _sr
from v2.journey import verdict as vd

log = get_logger("squadcode.journey")

RESERVE_MB_DEFAULT = 2048
_lock = asyncio.Lock()
_tasks: set = set()
_HERE = os.path.dirname(os.path.abspath(__file__))


def _flag_on(flag: str, tenant_id: str = "") -> bool:
    """env > feature_flags row (tenant > global) > on. Flag store down → env / on."""
    try:
        from flags.service import env_or_flag  # noqa: PLC0415
        return str(env_or_flag(flag, "on", tenant_id=tenant_id or None) or "on").strip().lower() not in ("0", "off", "false", "no")
    except Exception:  # noqa: BLE001
        log.debug("journey.ignored", at="run.py:_flag_on", error=sys.exc_info()[0].__name__)
        return (os.getenv(flag, "on") or "on").strip().lower() not in ("0", "off", "false", "no")


def reserve_mb() -> int:
    try:
        return max(0, int(os.getenv("SQ_JOURNEY_RESERVE_MB", str(RESERVE_MB_DEFAULT))))
    except ValueError:
        log.debug("journey.ignored", at="run.py:51", error=sys.exc_info()[0].__name__)
        return RESERVE_MB_DEFAULT


# ── PURE: capacity ──────────────────────────────────────────────────────────
def need_mb(resources: dict) -> int:
    """Peak memory of the stack: the front build runs first and alone; then the
    database + back (+ helper services) + browser run together."""
    r = resources or {}
    run = int(r.get("db_mb") or 0) + int(r.get("back_mb") or 0) + int(r.get("svc_mb") or 0) + int(r.get("browser_mb") or 0)
    return max(int(r.get("front_build_mb") or 0), run) + 256


def capacity_reason(resources: dict, *, available_mb: Optional[int], cgroup_free_mb: Optional[int] = None,
                    reserve: Optional[int] = None) -> str:
    """PURE. '' when the stack fits; else the honest reason (with the numbers)."""
    res = reserve_mb() if reserve is None else reserve
    need = need_mb(resources)
    if available_mb is None:
        return "the build sandbox did not report its free memory"
    if available_mb < need + res:
        return (f"not enough memory on the build sandbox host: {available_mb} MB free, this stack needs about {need} MB "
                f"at its peak (database {int(resources.get('db_mb') or 0)} MB + back {int(resources.get('back_mb') or 0)} MB "
                f"+ browser {int(resources.get('browser_mb') or 0)} MB, front build {int(resources.get('front_build_mb') or 0)} MB) "
                f"plus {res} MB kept free for Squad itself")
    if cgroup_free_mb is not None and cgroup_free_mb < max(int(resources.get("front_build_mb") or 0),
                                                          int(resources.get("back_mb") or 0)):
        return (f"the build sandbox has {cgroup_free_mb} MB left under its memory cap; the biggest build of this "
                f"stack needs about {max(int(resources.get('front_build_mb') or 0), int(resources.get('back_mb') or 0))} MB")
    return ""


def parse_mem(text: str) -> tuple:
    """PURE. ('MemAvailable' MB, cgroup free MB | None) from the probe output."""
    m = re.search(r"MemAvailable:\s+(\d+)\s*kB", text or "")
    avail = int(m.group(1)) // 1024 if m else None
    cg = None
    mx = re.search(r"CG_MAX=(\S+)", text or "")
    cur = re.search(r"CG_CUR=(\d+)", text or "")
    if mx and cur and mx.group(1).isdigit():
        cg = (int(mx.group(1)) - int(cur.group(1))) // (1024 * 1024)
    return avail, cg


MEM_PROBE = ("grep MemAvailable /proc/meminfo; echo CG_MAX=$(cat /sys/fs/cgroup/memory.max 2>/dev/null); "
             "echo CG_CUR=$(cat /sys/fs/cgroup/memory.current 2>/dev/null)")


def token_value(token: str, storage: Optional[dict]) -> Optional[dict]:
    """PURE. The storage item the front reads its login from ({kind, key, value})."""
    if not storage or not storage.get("key"):
        return None
    val = json.dumps({storage["wrap"]: token}) if storage.get("wrap") else token
    return {"kind": storage.get("kind") or "localStorage", "key": storage["key"], "value": val}


def goals_of(spec: dict) -> list:
    ac = spec.get("acceptance_criteria") or []
    if isinstance(ac, str):
        try:
            ac = json.loads(ac)
        except ValueError:
            log.debug("journey.ignored", at="run.py:112", error=sys.exc_info()[0].__name__)
            ac = [ac]
    out = []
    for a in ac if isinstance(ac, list) else []:
        out.append(a.get("text") or a.get("criterion") or json.dumps(a, ensure_ascii=False)[:300]
                   if isinstance(a, dict) else str(a))
    return (__import__("v2.business_rules.io", fromlist=["_"]).journey_goals_of(spec) + [g for g in out if g][:20])[:28]  # fix C: testable business rules first


# ── runners ─────────────────────────────────────────────────────────────────
class SandboxRunner:
    """Prod: the builder runs the stack (sibling DB container), the browser service walks."""
    host = "builder"

    async def mem(self) -> tuple:
        from initiatives.goal_run import runs_root  # noqa: PLC0415
        from integrations import builder_client  # noqa: PLC0415
        os.makedirs(runs_root(), exist_ok=True)
        r = await asyncio.to_thread(builder_client.run_sync, MEM_PROBE, runs_root(), 60)
        return parse_mem(str(getattr(r, "stdout", "") or ""))

    async def start_stack(self, run_dir: str) -> Any:
        from integrations import builder_client  # noqa: PLC0415
        return asyncio.ensure_future(asyncio.to_thread(
            builder_client.run_sync, "python3 stack_journey.py plan.json .", run_dir, 3600))

    async def wait_stack(self, handle, timeout: float) -> None:
        try:
            await asyncio.wait_for(asyncio.shield(handle), timeout)
        except asyncio.TimeoutError:
            log.warning("journey.stack_still_running")

    def browser(self, req: dict) -> dict:
        import httpx  # noqa: PLC0415

        from integrations import browser_client  # noqa: PLC0415
        r = httpx.post(f"{browser_client.BROWSER_URL}/journey-flow", json=req,
                       headers=browser_client.auth_headers(), timeout=480)
        if r.status_code >= 400:
            raise RuntimeError(f"browser journey-flow HTTP {r.status_code}: {r.text[:200]}")
        return r.json()


class LocalRunner:
    """Replays / dev: subprocess + local Playwright (services/browser/journey_flow.py)."""
    host = "127.0.0.1"

    def __init__(self, chromium: str = ""):
        self.chromium = chromium or os.getenv("SQ_JOURNEY_CHROMIUM", "")

    async def mem(self) -> tuple:
        with open("/proc/meminfo") as f:
            return parse_mem(f.read())

    async def start_stack(self, run_dir: str) -> Any:
        return await asyncio.create_subprocess_exec("python3", "stack_journey.py", "plan.json", run_dir, cwd=run_dir,
                                                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)

    async def wait_stack(self, handle, timeout: float) -> None:
        try:
            await asyncio.wait_for(handle.wait(), timeout)
        except asyncio.TimeoutError:
            log.debug("journey.ignored", at="run.py:173", error=sys.exc_info()[0].__name__)
            handle.kill()

    def browser(self, req: dict) -> dict:
        import importlib.util  # noqa: PLC0415
        p = os.path.normpath(os.path.join(_HERE, "..", "..", "..", "browser", "journey_flow.py"))
        sp = importlib.util.spec_from_file_location("journey_flow", p)
        mod = importlib.util.module_from_spec(sp)
        sp.loader.exec_module(mod)

        async def go():
            from playwright.async_api import async_playwright  # noqa: PLC0415
            async with async_playwright() as pw:
                b = await pw.chromium.launch(headless=True, args=["--no-sandbox"],
                                             executable_path=self.chromium or None)
                try:
                    return await mod.run_journey_flow(b, req)
                finally:
                    await b.close()
        return asyncio.run(go())


# ── one run (repos already checked out) ─────────────────────────────────────
def ctx_for(ready: dict, meta: dict, browser: Optional[Callable]) -> tuple:
    """(walk.Ctx, seed_summary) for a ready stack. meta = {secret, auth, api_url, front_url,
    token_storage, session_storage}. Shared by the local path and the CodeBuild driver
    (cb_driver.py runs it next to the stack), so both log in the same way."""
    from v2.goal_run import stack as gstack  # noqa: PLC0415
    from v2.journey import discover, scrub, seed, walk  # noqa: PLC0415
    sd = ready.get("seed") or {}
    auth = meta.get("auth") or {}
    tcore = (ready.get("roles") or {}).get("tenant_core", "") or str(sd.get("owner_tenant_core") or "")
    std = {**({"iss": scrub.LOCAL_ISS} if auth.get("issuer_key") else {}),
           **({"aud": scrub.LOCAL_ISS} if auth.get("audience_key") else {})}
    claims = seed.claims_for(auth.get("claims") or [], sd, tcore, values=auth.get("claim_values"))
    order = auth.get("claim_order") or []
    if order and sd.get("owner_row") is not None:
        # sq-draft r4 the back reads its claims by position → its own generator's order
        from v2.journey import gates as _gates  # noqa: PLC0415
        token = _gates.mint_ordered(meta["secret"], _gates.ordered_claims(order, sd["owner_row"], claims), std)
    else:
        token = gstack.mint_jwt(meta["secret"], {**claims, **std})
    actors: dict = {}
    if sd.get("member"):        # sq-journey-reach-actors: the member gets a locally minted session too
        mclaims = seed.claims_for(auth.get("claims") or [], sd, tcore, actor="member", values=auth.get("claim_values"))
        if order and sd["member"].get("row") is not None:
            from v2.journey import gates as _gates  # noqa: PLC0415
            mtoken = _gates.mint_ordered(meta["secret"], _gates.ordered_claims(order, sd["member"]["row"], mclaims), std)
        else:
            mtoken = gstack.mint_jwt(meta["secret"], {**mclaims, **std})
        actors["member"] = {"token": mtoken,
                            "storage": [x for x in [token_value(mtoken, meta.get("token_storage"))] if x]
                            + discover.session_values(meta.get("session_storage") or [], mclaims,
                                                      name=str(sd["member"].get("name") or "Member"))}
    seed_summary = {"tenant_id": sd.get("tenant_id"), "user_id": sd.get("user_id"),
                    **({"member_user_id": sd["member"].get("user_id"), "member_role": sd["member"].get("role")}
                       if sd.get("member") else {}),
                    "product_ids": [p.get("id") for p in sd.get("products") or []],
                    "products": [f"{p.get('name')} ({p.get('table')}, price {p.get('price')})" for p in sd.get("products") or []],
                    **({"owner_access": _gates_access(sd)} if _gates_access(sd) else {}),
                    **({"linked": [f"{x.get('table')} {x.get('id')} (price {x.get('price')}) linked to product {x.get('product')} "
                                   f"through {x.get('via')}" for x in sd.get("linked") or []]} if sd.get("linked") else {}),
                    **({"member_records": _prestack.records_line(sd)} if sd.get("member_records") else {})}
    ctx = walk.Ctx(api_url=meta["api_url"], front_url=meta.get("front_url") or meta["api_url"], token=token,
                   seed={**sd, "product_ids": seed_summary["product_ids"]},
                   storage=[x for x in [token_value(token, meta.get("token_storage"))] if x]
                   + discover.session_values(meta.get("session_storage") or [], claims,
                                             name=str(sd.get("owner_name") or "Owner")),
                   browser=browser, services=meta.get("services") or {}, actors=actors)
    ctx.back_log = str(meta.get("back_log") or "")      # sq-draft r3: a 5xx names its inner exception
    return ctx, seed_summary


from v2.journey import prestack as _prestack  # noqa: E402 — sq-draft r5


def _gates_access(sd: dict) -> str:
    from v2.journey import gates as _gates  # noqa: PLC0415
    return _gates.owner_access(sd or {})


def _ready_facts(rec: dict, ready: dict) -> None:
    """What the stack built from source (build evidence) + the throwaway config key NAMES."""
    if isinstance(ready.get("built"), dict):
        rec["built_dirs"] = ready["built"]
    from v2.journey import gates as _gates  # noqa: PLC0415
    sf = _gates.record_facts(ready)            # sq-draft r4: what the seed did for the owner's gates
    if sf:
        rec["seed_facts"] = sf
    tc = [x for x in ready.get("throwaway_config") or [] if isinstance(x, dict)]
    if tc:
        rec["throwaway_config"] = tc[:40]


def _finish_rec(rec: dict, rows: list, ready: dict) -> dict:
    s = vd.summarize(rows)
    sd = ready.get("seed") or {}
    rec.update(status=s["status"], rows=rows, items=s["items"], passed=s["passed"], reason="")
    rec["stack"] = {"schema": ready.get("schema"), "tables": ready.get("tables"),
                    "seed": f"tenant {sd.get('tenant_id')}, owner {sd.get('user_id')}, {len(sd.get('products') or [])} products",
                    "outbound": "blocked (dead proxy)"}
    _ready_facts(rec, ready)
    if rec.get("throwaway_config"):
        rec["stack"]["throwaway config"] = ", ".join(sorted({str(x.get("key")) for x in rec["throwaway_config"]}))[:200]
    return rec


async def execute(run_dir: str, repos: dict, *, goals: list, request_text: str, runner=None,
                  recipe: Optional[dict] = None, journeys: Optional[dict] = None, llm: Optional[Callable] = None,
                  base_port: int = 0, db_mode: str = "docker", external_db: Optional[dict] = None,
                  prebuilt_dist: str = "", front_host: str = "", skip_capacity: bool = False,
                  touched_paths: Optional[list] = None, prebuilt_backs: bool = False, tenant_id: str = "",
                  visual: Optional[dict] = None,
                  changes: Optional[list] = None) -> dict:
    """repos = {name: dir relative to run_dir}. → journey record (verdict.KEY shape).

    visual = v2/journey/visual.prepare() context: the changed pages are screenshotted (head +
    base front) while the stack is up → rec["visual"] (reviewed later in finish)."""
    from v2.journey import discover, stackplan  # noqa: PLC0415
    runner = runner or SandboxRunner()
    t0 = time.time()
    rec: dict = {"status": vd.NOT_RUN, "reason": "", "rows": [], "at": datetime.now(timezone.utc).isoformat()}
    __import__("v2.journey.outbound", fromlist=["_"]).use_externals(tenant_id)   # sq-extcheck: external services
    abs_repos = {n: os.path.join(run_dir, d) for n, d in repos.items()}
    recipe = recipe or discover.discover(abs_repos)
    rec["recipe_fingerprint"] = recipe.get("fingerprint")
    if not recipe.get("runnable"):
        rec["reason"] = f"this project's stack can't be started automatically yet — {recipe.get('reason')}"
        return rec
    if not skip_capacity:
        avail, cg = await runner.mem()
        why = capacity_reason(recipe.get("resources") or {}, available_mb=avail, cgroup_free_mb=cg)
        if why:
            rec["reason"] = why
            rec["capacity"] = {"available_mb": avail, "cgroup_free_mb": cg,
                               "need_mb": need_mb(recipe.get("resources") or {}), "reserve_mb": reserve_mb()}
            return rec
    services = [{"repo": n, "project": i.get("project")} for n, i in (recipe.get("repos") or {}).items()
                if i.get("kind") == "back" and i.get("framework") == "dotnet" and n != recipe["back"]["repo"]
                and recipe["back"].get("framework") == "dotnet"]
    from v2.contracts import route_truth as rt  # noqa: PLC0415
    routes = (await asyncio.to_thread(lambda: rt.extract_facts(rt.files_from_dir(abs_repos[recipe["back"]["repo"]])))).get("routes") or []   # off the loop
    svc_facts = await asyncio.to_thread(service_facts, services, abs_repos)
    for s in services:
        s.update(svc_facts.get(s["repo"]) or {})
    actors = await asyncio.to_thread(member_actors, abs_repos[recipe["back"]["repo"]])
    built = stackplan.build(recipe, repos, run_dir, run_id=os.path.basename(run_dir), host=runner.host,
                            db_mode=db_mode, external_db=external_db, base_port=base_port,
                            prebuilt_dist=prebuilt_dist, services=services, back_routes=routes,
                            front_host=front_host, throwaway=True,
                            reach_services=True, actors=actors, front_heap_mb=stackplan.front_heap_mb(recipe.get("resources") or {}, remote=False, cgroup_free_mb=locals().get("cg")))
    reach = {"services": svc_facts, "member": member_brief(actors),
             "changed_pages": await asyncio.to_thread(changed_pages_of, visual, built.get("services") or {},
                                                      patterns=True),
             "changed_routes": changed_routes(changes, routes, recipe["back"]["repo"], svc_facts, request_text,
                                              roots=abs_repos),
             "strict": True, "np_hints": True,
             "setup": True, "params": True,
             "body": True,
             "added_labels": __import__("v2.journey.rule_ui", fromlist=["_"]).added_labels(changes)}   # sq-e2e r14
    _prestack.extend_reach(reach, changes, recipe, built["plan"])   # sq-draft r5
    rec.update(__import__("v2.journey.route_scope", fromlist=["_"]).rec_fields(reach))   # journey-changed-scope
    from v2.journey import ui_scope as _uis  # noqa: PLC0415 — sq-card-1121b: ui steps only on pages this change touches
    await _uis.attach(reach, changes, recipe, routes, abs_repos, visual, run_dir, repos, tenant_id=tenant_id)
    if visual and built.get("services"):
        visual["service_pages"] = service_shots(visual, built["services"])
    if actors is not None:
        rec["actors"] = {"member": member_brief(actors)}
    plan = built["plan"]
    if visual:  # serve the PR's base front too (before/after screenshots)
        from v2.journey import visual as _vis  # noqa: PLC0415
        _vis.plan_base_front(plan, visual, built)
    if (plan.get("back") or {}).get("leaks"):
        rec["reason"] = "the scrubbed config still contained values of the real config — stopped before starting"
        return rec
    plan["skip_resource_check"] = skip_capacity
    if prebuilt_backs:      # replays: the binaries of the exact commits are already built
        plan["back"]["prebuilt"] = True
        for s in plan.get("services") or []:
            s["prebuilt"] = True
    plan["resources"] = {**(plan.get("resources") or {}),
                         "reserve_mb": 0 if skip_capacity else reserve_mb()}
    with open(os.path.join(run_dir, "plan.json"), "w") as f:
        json.dump(plan, f)
    for name in ("stack_journey.py", "seed.py", "required.py"):
        shutil.copy(os.path.join(_HERE, name), os.path.join(run_dir, name))
    for n in ("ready.json", "done"):
        if os.path.exists(os.path.join(run_dir, n)):
            os.remove(os.path.join(run_dir, n))
    meta = {"secret": built["secret"], "auth": recipe["back"].get("auth") or {}, "api_url": built["api_url"],
            "front_url": built["front_url"] or built["api_url"], "token_storage": built.get("token_storage"),
            "session_storage": built.get("session_storage") or [], "services": built.get("services") or {}}
    if _lock.locked() and not isinstance(runner, LocalRunner):
        rec["reason"] = "another journey check is using the build sandbox (one local stack at a time)"
        return rec
    async with _lock:
        return await _execute_local(rec, run_dir, runner, meta, visual=visual, front_url=built["front_url"],
                                    recipe=recipe, routes=routes, goals=goals,
                                    request_text=request_text, journeys=journeys, llm=llm,
                                    touched_paths=touched_paths, abs_repos=abs_repos, t0=t0, reach=reach)


# ── sq-journey-reach-actors: other services + the member actor ───────────────
def service_facts(services: list, abs_repos: dict) -> dict:
    """{service: {"routes": [{method, path}], "pages": ["/path"]}} from each started service's code."""
    from v2.contracts import route_truth as rt  # noqa: PLC0415
    from v2.journey import reach as _reach  # noqa: PLC0415
    out = {}
    for s in services or []:
        root = abs_repos.get(s["repo"])
        if not root:
            continue
        try:
            r = [{"method": x.get("method"), "path": x.get("path"), **({"file": x["file"]} if x.get("file") else {})}
                 for x in rt.extract_facts(rt.files_from_dir(root)).get("routes") or []]
        except Exception as e:  # noqa: BLE001 — a service without readable routes still has pages
            log.debug("journey.ignored", at="run.py:service_facts", error=type(e).__name__)
            r = []
        pages = _reach.service_pages(root)
        out[s["repo"]] = {"routes": r[:400], "pages": [p["path"] for p in pages],
                          "page_files": {p["path"]: p["file"] for p in pages}}
    return out


_NOT_BODY = re.compile(r"^(string|int|long|bool|Guid|decimal|double|float|DateTime\w*|CancellationToken|IFormFile\w*|"
                       r"HttpRequest|object|dynamic|byte|short)\??$")


def _cs_texts(root: str, limit: int = 8000) -> dict:
    out = {}
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in ("bin", "obj", ".git", "node_modules", "Migrations", "wwwroot")
                  and not d.endswith(("Tests", ".Tests"))]
        for f in fns:
            if f.endswith(".cs"):
                p = os.path.join(dp, f)
                try:
                    with open(p, encoding="utf-8", errors="replace") as fh:
                        out[os.path.relpath(p, root).replace(os.sep, "/")] = fh.read(300_000)
                except OSError:
                    log.debug("journey.ignored", at="run.py:_cs_texts", error=sys.exc_info()[0].__name__)
                if len(out) >= limit:
                    return out
    return out


_CS_SCALAR = {"int": "integer", "long": "integer", "short": "integer", "byte": "integer", "uint": "integer",
              "decimal": "number", "double": "number", "float": "number", "bool": "true/false",
              "string": "string", "Guid": "uuid string", "DateTime": "ISO date-time string",
              "DateTimeOffset": "ISO date-time string", "DateOnly": "ISO date string (yyyy-mm-dd)", "char": "string"}


_ENUM_ANY = re.compile(r"\benum\s+(\w+)\b[^{]*\{([^}]*)\}")
_ENUM_STR = re.compile(r"\b(JsonStringEnumConverter|StringEnumConverter)\b")
_ENUM_IDX: list = []


def _enum_index(texts: dict) -> tuple:
    """({enum name: body (first file in order wins)}, serializes enums as strings) of one text set — built once
    (sq-e2e r7: cs_enum_hint scanned every file of the back per body field, ~45 s of the 4-min body hints)."""
    key = (id(texts), len(texts or {}), next(iter(texts), "") if texts else "")
    for k, v in _ENUM_IDX:
        if k == key:
            return v
    bodies: dict = {}
    strings = False
    for t in (texts or {}).values():
        if "enum" in t:
            for m in _ENUM_ANY.finditer(t):
                bodies.setdefault(m.group(1), m.group(2))
        if not strings and _ENUM_STR.search(t):
            strings = True
    _ENUM_IDX.append((key, (bodies, strings)))
    del _ENUM_IDX[:-4]
    return bodies, strings


def cs_enum_hint(name: str, texts_list: list) -> str:
    """'enum FunnelType — send the number: CourseOffer=1, LeadMagnet=2 …' (or the name when the API
    serializes enums as strings: JsonStringEnumConverter / StringEnumConverter). '' = not an enum."""
    strings = False
    body = None
    for texts in texts_list:
        bodies, s = _enum_index(texts or {})
        strings = strings or s
        if body is None:
            body = bodies.get(name)
    if body is None:
        return ""
    members, nxt = [], 0
    for part in re.sub(r"//[^\n]*|/\*[\s\S]*?\*/|\[[^\]]*\]", "", body).split(","):
        mm = re.match(r"\s*(\w+)\s*(?:=\s*(-?\d+))?\s*$", part)
        if not mm:
            continue
        nxt = int(mm.group(2)) if mm.group(2) else nxt
        members.append((mm.group(1), nxt))
        nxt += 1
    if not members:
        return ""
    shown = ", ".join(f"{n}={v}" for n, v in members[:12])
    return f"enum {name} — send the {'name' if strings else 'number'}: {shown}"


def cs_type_hint(ty: str, texts_list: list) -> str:
    """What value a C# property of type ty takes on the wire ('' = unknown)."""
    t = re.sub(r"\s+", "", str(ty or "")).rstrip("?")
    if not t:
        return ""
    lm = re.match(r"^(?:List|IList|IEnumerable|ICollection|IReadOnlyList|HashSet)<(.+)>$|^(.+)\[\]$", t)
    if lm:
        inner = cs_type_hint(lm.group(1) or lm.group(2), texts_list)
        return "array" + (f" of {inner}" if inner else "")
    if t in _CS_SCALAR:
        return _CS_SCALAR[t]
    return cs_enum_hint(t.split(".")[-1], texts_list) or "object"


def http_attrs(t: str, verb: str, path: str) -> list:
    """The [HttpVerb("tmpl")] attributes of a controller text, those whose template the route path ends with FIRST,
    then the bare [HttpVerb] ones. sq-e2e r7: in file order a bare [HttpPost] (POST /v1/funnels) came before
    [HttpPost("from-template")], so POST /v1/funnels/from-template, /bridge-event, /order-bump all got the bare
    action's body type and answer."""
    ms = list(re.finditer(r"\[Http" + verb + r'(?:\(\s*"([^"]*)"[^)]*\))?\s*\]', t))
    p = "/" + str(path or "").strip("/").lower()
    named = [m for m in ms if (m.group(1) or "").strip("/") and (p.endswith("/" + (m.group(1) or "").strip("/").lower())
                                                                  or p == "/" + (m.group(1) or "").strip("/").lower())]
    return named + [m for m in ms if m not in named]


def body_fields(root: str, routes: list, *, texts: Optional[dict] = None, shared: Optional[dict] = None,
                types_out: Optional[dict] = None, required_out: Optional[dict] = None) -> dict:
    """{"POST /path": [wire field names]} — the request body a C# action reads ([FromBody] T, or the
    complex parameter [ApiController] binds from the body), T's serialized properties (cs_dto_fields:
    camelCase by default, [JsonPropertyName] wins). Only for POST / PUT / PATCH routes with a source
    file. Unknown → no entry (never a guess). required_out (sq-e2e r6) gets {"POST /path": "<body type>"} for every
    action that reads a NON-optional body (no "?" / "= null") even when T's fields are not found. Never raises."""
    out: dict = {}
    want = [r for r in routes or [] if str(r.get("method") or "").upper() in ("POST", "PUT", "PATCH") and r.get("file")]
    if not want or not root or not os.path.isdir(root):
        return out
    try:
        from v2.contracts import cs_dto_fields as cdf  # noqa: PLC0415
        texts = texts if texts is not None else _cs_texts(root)
        pol = cdf.naming_policy(texts)[0] or "camel"
        cache: dict = {}
        for r in want:
            t = texts.get(str(r["file"]).replace(os.sep, "/"))
            if not t:
                continue
            verb = str(r["method"]).capitalize()
            path = "/" + str(r.get("path") or "").strip("/").lower()
            for m in http_attrs(t, verb, path):
                tmpl = (m.group(1) or "").strip("/").lower()
                if tmpl and not path.endswith("/" + tmpl) and path != "/" + tmpl:
                    continue
                # the action's own parameter list (attributes such as [ProducesResponseType(...)] come first)
                params = re.search(r"\b(?:public|internal|protected)\b[^(;{=]*\(([^)]*)\)", t[m.end():m.end() + 2500])
                ty = ""
                optional = False
                for prm in (params.group(1).split(",") if params else []):
                    prm = prm.strip()
                    fb = re.match(r"\[FromBody\]\s*([\w.]+)(\??)\s+\w+", prm)
                    if fb:
                        ty, optional = fb.group(1), bool(fb.group(2)) or "=" in prm
                        break
                    if re.match(r"\[From(Query|Route|Form|Services|Header)\]", prm):
                        continue
                    pm = re.match(r"(?:\[[^\]]*\]\s*)*([A-Z][\w.]*)(\??)\s+\w+", prm)
                    if pm and not _NOT_BODY.match(pm.group(1)) and not ty:
                        ty, optional = pm.group(1), bool(pm.group(2)) or "=" in prm
                if not ty:
                    break
                ty = ty.split(".")[-1]
                if required_out is not None and not optional:
                    required_out[f"{str(r['method']).upper()} {r.get('path')}"] = ty
                if ty not in cache:
                    cache[ty] = cdf.dto_fields(texts, ty, pol)
                    if cache[ty] is None and shared:
                        # the DTO lives in a project the service references from another repo (SSO → ../AcmeAPI/ACA.Data)
                        cache[ty] = cdf.dto_fields(shared, ty, pol)
                if cache[ty]:
                    key = f"{str(r['method']).upper()} {r.get('path')}"
                    out[key] = list(cache[ty])[:20]
                    if types_out is not None and isinstance(cache[ty], dict):
                        # sq-e2e-followalong: the VALUE each field takes (an enum's members, integer, …) —
                        # the real request sent "type": "course_offer" to an int enum → 400
                        tl = [texts] + ([shared] if shared else [])
                        bt = {w: h for w, v in list(cache[ty].items())[:20]
                              if isinstance(v, dict) and (h := cs_type_hint(str(v.get("type") or ""), tl))
                              and h != "string"}
                        if bt:
                            types_out[key] = bt
                break
    except Exception as e:  # noqa: BLE001 — body hints are optional
        log.debug("journey.ignored", at="run.py:body_fields", error=type(e).__name__)
    return out


_RESULT_STATUS = {"Ok": 200, "Created": 201, "CreatedAtAction": 201, "CreatedAtRoute": 201, "Accepted": 202,
                  "NoContent": 204, "BadRequest": 400, "ValidationProblem": 400, "Unauthorized": 401, "Forbid": 403,
                  "NotFound": 404, "Conflict": 409, "UnprocessableEntity": 422, "Problem": 500}
_RESULT_RX = re.compile(r"(?:\breturn\s+(?:await\s+)?|=>\s*)(?:this\.)?(" + "|".join(sorted(_RESULT_STATUS, key=len, reverse=True))
                        + r"|StatusCode)\s*\(")


def _action_body(t: str, start: int) -> str:
    """The action's body text after offset start (balanced braces; an expression body to ';')."""
    m = re.search(r"\)\s*(\{|=>)", t[start:start + 3000])
    if not m:
        return ""
    i = start + m.start(1)
    if m.group(1) == "=>":
        j = t.find(";", i)
        return t[i:j if j > 0 else i + 600]
    depth = 0
    for k in range(i, min(len(t), i + 40000)):
        if t[k] == "{":
            depth += 1
        elif t[k] == "}":
            depth -= 1
            if depth == 0:
                return t[i:k + 1]
    return t[i:i + 40000]


def action_responses(t: str, start: int) -> list:
    """PURE. [{"status", "says"}] an action's code returns (Ok / NotFound(new { message = "x" }) / StatusCode(429, …))."""
    out: list = []
    body = _action_body(t, start)
    for m in _RESULT_RX.finditer(body):
        arg = body[m.end():m.end() + 300]
        if m.group(1) == "StatusCode":
            n = re.match(r"\s*(?:StatusCodes\.Status)?(\d{3})", arg)
            if not n:
                continue
            st = int(n.group(1))
        else:
            st = _RESULT_STATUS[m.group(1)]
        lit = re.match(r'[^;"]*?"([^"]{1,120})"', arg.split(");")[0]) if '"' in arg.split(");")[0] else None
        row = {"status": st, **({"says": lit.group(1)} if lit else {})}
        fm = re.search(r'(\w+)\s*=\s*"([^"]{1,120})"', arg.split(");")[0]) if lit else None
        if fm and fm.group(2) == lit.group(1):      # new { message = "x" } → serialized camelCase "message"
            row["field"] = fm.group(1)[:1].lower() + fm.group(1)[1:]
        if row not in out:
            out.append(row)
        if len(out) >= 8:
            break
    return out


action_query = _hints.action_query      # sq-draft r4 (PURE, in hints.py)


def route_hints(root: str, routes: list, *, texts: Optional[dict] = None, answers: bool = False) -> dict:
    """{"METHOD /path": {"responses": [...], "tenant_field": "academyId", "answer": [...]}} for C# actions (the body
    fields come from body_fields; "answer" only with answers=True, journey-answer-hints). Never raises."""
    out: dict = {}
    want = [r for r in routes or [] if r.get("file")]
    if not want or not root or not os.path.isdir(root):
        return out
    try:
        from v2.journey import seed as _seed  # noqa: PLC0415
        texts = texts if texts is not None else _cs_texts(root)
        pol = "camel"
        if answers:
            from v2.contracts import cs_dto_fields as _cdf  # noqa: PLC0415
            pol = _cdf.naming_policy(texts)[0] or "camel"
        for r in want:
            t = texts.get(str(r["file"]).replace(os.sep, "/"))
            if not t:
                continue
            verb = str(r.get("method") or "").capitalize()
            path = "/" + str(r.get("path") or "").strip("/").lower()
            for m in http_attrs(t, verb, path):
                tmpl = (m.group(1) or "").strip("/").lower()
                if tmpl and not path.endswith("/" + tmpl) and path != "/" + tmpl:
                    continue
                k = f"{str(r.get('method')).upper()} {r.get('path')}"
                resp = action_responses(t, m.end())
                if resp:
                    out.setdefault(k, {})["responses"] = resp
                if answers:
                    ans = _answers.action_answer(t, m.end(), texts, pol)
                    if ans:
                        out.setdefault(k, {})["answer"] = ans
                break
            for m in re.finditer(r'\[[^\[\]]*?\bHttp' + verb + r'(?:\(\s*"([^"]*)"[^)]*\))?[^\[\]]*\]', t):
                tmpl = (m.group(1) or "").strip("/").lower()
                if tmpl and not path.endswith("/" + tmpl) and path != "/" + tmpl:
                    continue
                qp = action_query(t, m.end(), str(r.get("path") or ""))
                if qp:
                    out.setdefault(f"{str(r.get('method')).upper()} {r.get('path')}", {})["query"] = qp
                break
            tf = next((f for f in r.get("body") or [] if re.match(r"(?i)^(.+?)_?id$", f)
                       and _seed._TENANT_RX.search(re.match(r"(?i)^(.+?)_?id$", f).group(1))), "")
            if tf:
                out.setdefault(f"{str(r.get('method')).upper()} {r.get('path')}", {})["tenant_field"] = tf
    except Exception as e:  # noqa: BLE001 — hints are optional
        log.debug("journey.ignored", at="run.py:route_hints", error=type(e).__name__)
    return out


def annotate_bodies(routes: list, root: str, text: str, touched_paths: Optional[list] = None, limit: int = 120,
                    also: Optional[list] = None, other_roots: Optional[list] = None, np_hints: bool = True,
                    body_required: bool = False) -> int:
    """Adds "body" (the field names the server reads), "tenant_field" and "responses" (status +
    message its code returns) to the routes the derivation will see (+ the changed routes in also)."""
    from v2.journey import spec  # noqa: PLC0415
    rel = spec.relevant_routes(routes, text, touched_paths, limit=limit, keep=("file",))
    keys = {f"{str(x.get('method') or '').upper()} {x.get('path')}" for x in rel}
    rel += [r for r in routes or [] if f"{str(r.get('method') or '').upper()} {r.get('path')}" in set(also or [])
            and f"{str(r.get('method') or '').upper()} {r.get('path')}" not in keys]
    if body_required:
        # sq-e2e r6 (#135 f12): a write route ranked outside the derivation's window (a back with 100+ funnel routes)
        # had no body evidence, so a step on it could go out without a body unchecked — every write route with a
        # source file gets its body hints
        keys = {f"{str(x.get('method') or '').upper()} {x.get('path')}" for x in rel}
        rel += [r for r in routes or [] if str(r.get("method") or "").upper() in ("POST", "PUT", "PATCH") and r.get("file")
                and f"{str(r.get('method') or '').upper()} {r.get('path')}" not in keys][:600]
    texts = _cs_texts(root) if root and os.path.isdir(root) else {}
    shared: dict = {}
    for i, o in enumerate(other_roots or []):
        if o and os.path.isdir(o) and os.path.abspath(o) != os.path.abspath(root or ""):
            shared.update({f"@{i}/{k}": v for k, v in _cs_texts(o).items()})
    btypes: dict = {}
    breq: dict = {}
    bf = body_fields(root, rel, texts=texts, shared=shared or None, types_out=btypes if np_hints else None,
                     required_out=breq if body_required else None)
    for r in rel:
        k = f"{str(r.get('method') or '').upper()} {r.get('path')}"
        if k in bf:
            r["body"] = bf[k]
    hints = route_hints(root, rel, texts=texts, answers=True)
    # sq-e2e-followalong: Node (Express / Nest / Next) + Python (FastAPI / Flask / DRF) routes get the
    # same body + answer hints from their code (v2/journey/hints.py)
    other = [dict(r) for r in rel if str(r.get("file") or "").endswith(_hints.NODE_EXT + _hints.PY_EXT)]
    if other and np_hints and root and os.path.isdir(root):
        try:
            _hints.annotate(other, root, texts=_hints.source_texts(root))
        except Exception as e:  # noqa: BLE001 — hints are optional
            log.debug("journey.ignored", at="run.py:annotate_bodies.hints", error=type(e).__name__)
        from v2.journey import seed as _seed  # noqa: PLC0415
        for r in other:
            k = f"{str(r.get('method') or '').upper()} {r.get('path')}"
            if r.get("body"):
                bf.setdefault(k, r["body"])
            h = {x: r[x] for x in ("responses", "body_types") if r.get(x)}
            tf = next((f for f in r.get("body") or [] if re.match(r"(?i)^(.+?)_?id$", f)
                       and _seed._TENANT_RX.search(re.match(r"(?i)^(.+?)_?id$", f).group(1))), "")
            if tf:
                h["tenant_field"] = tf
            if h:
                hints.setdefault(k, {}).update(h)
    for k, bt in btypes.items():
        hints.setdefault(k, {})["body_types"] = bt
    for k, ty in breq.items():      # sq-e2e r6: the action reads a non-optional body → a step must send one
        hints.setdefault(k, {}).update(body_required=True, body_type=ty)
    n = 0
    for r in routes or []:
        k = f"{str(r.get('method') or '').upper()} {r.get('path')}"
        if k in bf:
            r["body"] = bf[k]
            n += 1
        r.update(hints.get(k) or {})
    alts = _answers.mark_create_routes(routes)
    if texts:
        for r in routes or []:
            if r.get("body_type") and not r.get("requires"):
                req = _answers.handler_requires(texts, str(r["body_type"]))
                if req:
                    r["requires"] = req
    outb = 0
    if texts:
        from v2.journey import outbound as _outb  # noqa: PLC0415 — sq-e2e r8: AI / outside call + the field skipping it
        if _outb.enabled():
            outb = _outb.annotate(routes, texts, root)
    from v2.journey import publish as _pub  # noqa: PLC0415 — sq-e2e r9: the route that publishes a record
    pubn = _pub.annotate(routes, texts)
    if body_required:
        log.info("journey.body_hints", routes=len(rel), with_fields=n, required=len(breq),
                 answers=sum(1 for r in routes or [] if r.get("answer")), create_alternatives=alts, outbound=outb,
                 publishes=pubn)
    return n


_TS_METHOD = re.compile(r"^\s*(?:(?:public|private|protected|async|static|readonly|override)\s+)*([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\(")
_TS_NOT_METHOD = {"if", "for", "while", "switch", "catch", "return", "function", "constructor", "super", "await", "new"}


def _enclosing_method(text: str, line: int) -> str:
    """PURE. The name of the TS/JS class method a call on 1-based line sits in ('' = not found)."""
    lines = text.splitlines()
    for i in range(min(max(line, 1), len(lines)) - 1, max(-1, line - 40), -1):
        m = _TS_METHOD.match(lines[i])
        if m and m.group(1) not in _TS_NOT_METHOD:
            return m.group(1)
    return ""


def _call_sites(files: dict, f: str, line: int) -> list:
    """PURE. The files that really make a call written in a SHARED file (a service / API client, not a
    component): the files that use that class (its name appears) AND call its enclosing method
    (".createFromTemplate("). [] when f is a component or no such caller is found (= use f itself).
    Without this a shared service's call is attributed to every page that imports the service (the real
    request's from-template call was put on the template LIST page instead of the template page)."""
    text = files.get(f) or ""
    if not text or "@Component(" in text or "export default function" in text:
        return []
    name = _enclosing_method(text, line)
    cls = re.findall(r"export\s+(?:default\s+)?class\s+([A-Za-z_$][\w$]*)", text)
    if not name or not cls:
        return []
    rx = re.compile(r"\.\s*" + re.escape(name) + r"\s*\(")
    return sorted(p for p, t in files.items() if p != f and p.endswith((".ts", ".tsx", ".js", ".jsx"))
                  and not re.search(r"\.(spec|test)\.", p) and t and any(c in t for c in cls) and rx.search(t))


def front_call_pages(front_root: str, routes: list, *, max_files: int = 24, per_route: int = 6,
                     methods: tuple = ("POST", "PUT", "PATCH", "DELETE")) -> int:
    """sq-e2e-followalong: adds "ui_pages" to the routes of methods (default the writes) — the front pages whose code
    sends that call (route_truth front calls → their files → callers of a shared service method → the pages rendering
    them, visual.affected_routes). [] = no page sends it (a real owner journey created a funnel through a route no page
    calls and declared a UI page with no control for it). Only set when the front's calls were read. Returns how many
    routes got pages. Never raises."""
    want = [r for r in routes or [] if str(r.get("method") or "").upper() in methods]
    if not want or not front_root or not os.path.isdir(front_root):
        return 0
    try:
        from v2.contracts import route_truth as rt  # noqa: PLC0415
        from v2.journey import spec as _spec  # noqa: PLC0415
        from v2.journey import visual as _vis  # noqa: PLC0415
        files = rt.files_from_dir(front_root)
        calls = rt.extract_facts(files).get("calls") or []
        if not calls:
            return 0
        norm = [(str(c.get("method") or "").upper(), "/" + str(c.get("path") or "").split("?")[0].strip("/").lower(),
                 str(c.get("file") or ""), int(c.get("line") or 0)) for c in calls if c.get("file")]
        hits_of: dict = {}                       # id(route) -> [(file, [caller files])]
        for r in want:
            rx = _spec._route_rx(str(r.get("path") or ""))
            m = str(r.get("method") or "").upper()
            hits_of[id(r)] = [(f, _call_sites(files, f, ln)) for cm, cp, f, ln in norm if cm in (m, "ANY") and rx.match(cp)]
        table = _vis.route_table(front_root)
        pages_of_file: dict = {}

        def pages(f: str):
            if f not in pages_of_file:
                if len(pages_of_file) >= max_files:
                    return None
                try:
                    aff = _vis.affected_routes(front_root, [{"path": f, "patch": ""}], table=table)
                    pages_of_file[f] = sorted({"/" + str(x.get("path") or "").lstrip("/") for x in aff.get("routes") or []
                                               if x.get("via") in ("direct", "renders")}
                                              | {"/" + str(x.get("path") or "").lstrip("/") for x in aff.get("skipped") or []
                                                 if "record id" in str(x.get("why") or "")})   # "/x/:key" pattern
                except Exception as e:  # noqa: BLE001 — one file never stops the others
                    log.debug("journey.ignored", at="run.py:front_call_pages.file", error=type(e).__name__)
                    pages_of_file[f] = None
            return pages_of_file[f]
        n = 0
        for r in want:
            got: set = set()
            unknown = False
            for f, callers in hits_of.get(id(r)) or []:
                via = [pages(c) for c in callers[:8]]
                pg = {x for v in via if v for x in v}
                if not pg:                        # no caller page found: the file's own pages (old behaviour)
                    own = pages(f)
                    if own is None and not any(v is not None for v in via):
                        unknown = True
                        continue
                    pg = set(own or [])
                got |= pg
            if unknown and not got:
                continue                          # calls exist but their pages were not resolved: unknown
            r["ui_pages"] = sorted(got)[:per_route]
            n += bool(got)
        return n
    except Exception as e:  # noqa: BLE001 — the hint is optional
        log.debug("journey.ignored", at="run.py:front_call_pages", error=type(e).__name__)
        return 0


def member_actors(back_root: str) -> dict:
    from v2.journey import actors as _actors  # noqa: PLC0415
    try:
        return _actors.from_code(back_root)
    except Exception as e:  # noqa: BLE001 — a member without a role is still seeded
        log.debug("journey.ignored", at="run.py:member_actors", error=type(e).__name__)
        return {}


def member_brief(actors: Optional[dict]) -> Optional[dict]:
    """PURE. What the derivation / record shows about the member (None = no member actor)."""
    if actors is None:
        return None
    from v2.journey import seed as _seed  # noqa: PLC0415
    m = (actors or {}).get("member") or {}
    return {"user_id": _seed.MEMBER_ID, "email": _seed.MEMBER_EMAIL,
            "role": str(m.get("name") or "member (no role found in the code)"),
            **({"role_from": f"{actors.get('enum') or 'role check'} in {actors.get('source')}"} if m else {})}


def changed_pages_of(visual: Optional[dict], services: dict, *, patterns: bool = True) -> list:
    """The pages this change touched: the front's affected routes + "<service>:/path" pages.
    patterns: a touched page whose route needs a record id the local copy
    has not visited yet ("/f/:slug/:order") is still a touched page — sq-e2e r5 (acmeapp#135 rerun f10):
    the change touched only /f/:slug pages, both were "skipped" for want of a record id, the list came back
    empty, and the owner setup was checked for a product picker on the untouched /admin/funnels/new."""
    out: list = []
    if not visual:
        return out
    try:
        if visual.get("front_root") and visual.get("changed"):
            from v2.journey import visual as _vis  # noqa: PLC0415
            aff = _vis.affected_routes(visual["front_root"], visual["changed"])
            out += [r["path"] for r in aff.get("routes") or []]
            if patterns:
                out += [s["path"] for s in aff.get("skipped") or []
                        if s.get("path") and "record id" in str(s.get("why") or "") and s["path"] not in out]
    except Exception as e:  # noqa: BLE001
        log.debug("journey.ignored", at="run.py:changed_pages_of", error=type(e).__name__)
    for sc in visual.get("service_changed") or []:
        if sc.get("service") in services:
            out += [f"{sc['service']}:{p}" for p in sc.get("pages") or []]
    return out[:12]


def changed_routes(changes: Optional[list], back_routes: list, back_repo: str, svc_facts: dict, request_text: str,
                   limit: int = 20, roots: Optional[dict] = None) -> list:
    """PURE. The API routes THIS change is about: the routes the request names (a URL / path in its
    text) first, then the routes served from the PR's changed files — back ("METHOD /path") and
    services ("<service> METHOD /path"). The derivation proves the request on these."""
    from v2.journey import spec  # noqa: PLC0415
    pools = [("", back_repo, back_routes or [])] + [(n, n, (f or {}).get("routes") or []) for n, f in (svc_facts or {}).items()]
    out: list = []

    def add(app, r):
        k = (f"{app} " if app else "") + f"{str(r.get('method') or '').upper()} {r.get('path')}"
        if k not in out:
            out.append(k)
    named = re.findall(r"(?:https?://[^\s/|>]+)?(/[A-Za-z0-9_\-./{}]+)", request_text or "")
    for raw in named:
        p = raw.split("?")[0].rstrip("/.")
        for app, _repo, rs in pools:
            for r in rs:
                if spec._route_rx(str(r.get("path") or "")).match("/" + p.strip("/").lower()) and len(p.strip("/")) > 2:
                    add(app, r)
    from v2.journey import route_scope as _rsc  # noqa: PLC0415 — the routes the hunks touch
    keys, scope = _rsc.changed(changes, pools, roots) if roots is not None and _rsc.on() else (None, {})
    for c in (changes or []) if keys is None else []:
        short = str(c.get("repo") or "").split("/")[-1]
        files = {str(f.get("path") or "") for f in c.get("files") or [] if f.get("status") != "removed"}
        for app, repo, rs in pools:
            for r in rs if repo == short else []:
                if r.get("file") and str(r["file"]).replace("\\", "/") in files:
                    add(app, r)
    return _rsc.Changed((out + [k for k in keys or [] if k not in out])[:limit], scope)


def service_shots(visual: dict, services: dict) -> list:
    """PURE. [{"service", "url", "pages"}] — the changed service pages the visual check opens."""
    return [{"service": sc["service"], "url": services[sc["service"]], "pages": list(sc.get("pages") or [])[:4]}
            for sc in visual.get("service_changed") or [] if sc.get("service") in services and sc.get("pages")]


async def _derive(journeys, *, goals, request_text, recipe, routes, touched_paths, seed_summary, llm, abs_repos,
                  reach: Optional[dict] = None):
    from v2.journey import discover, spec  # noqa: PLC0415
    if journeys is not None and _sr.split_rederive(journeys)[0] is not None:   # re-derive
        return journeys
    fr = (recipe.get("front") or {}).get("repo")
    labels = discover.ui_labels(abs_repos[fr], request_text + " " + " ".join(goals)) if fr in abs_repos else {}
    reach = reach or {}
    member = reach.get("member")
    if seed_summary is None:      # CodeBuild: derived before the stack; the seed ids are fixed (+ r5 pre-stack facts)
        seed_summary = _prestack.base_summary(member, reach.get("seed_gates"))
        if seed_summary is not None:
            # sq-e2e r7: the seed also writes one row per tenant-level website/site/domain/theme/settings table (seed.py satellites); ids = {seed.<name>_id}
            seed_summary["satellites"] = ("one seeded row per tenant-level website / site / domain / theme / settings "
                                          "table — its id is {seed.<table name>_id}, e.g. {seed.website_id}, "
                                          "{seed.site_id} (same row), {seed.domain_id}, {seed.theme_id}")
    svcs = {n: {"routes": f.get("routes") or [], "pages": f.get("pages") or []}
            for n, f in (reach.get("services") or {}).items()}
    if reach.get("services") is not None or reach.get("member") is not None:     # flags on: body field hints
        text = request_text + "\n" + "\n".join(str(g) for g in goals or [])
        back = (recipe.get("back") or {}).get("repo")
        ch = [str(x) for x in reach.get("changed_routes") or []]
        stack_roots = [abs_repos.get(back, "")] + [abs_repos.get(n, "") for n in svcs]
        await asyncio.to_thread(annotate_bodies, routes, abs_repos.get(back, ""), text, touched_paths,
                                also=[x for x in ch if x.split(" ")[0] in ("GET", "POST", "PUT", "PATCH", "DELETE")],
                                other_roots=stack_roots, np_hints=reach.get("np_hints", True),
                                body_required=reach.get("body", True))
        if reach.get("strict", True) and fr in abs_repos:
            rel_keys = {f"{str(x.get('method') or '').upper()} {x.get('path')}"
                        for x in spec.relevant_routes(routes, text, touched_paths, limit=80)} | set(ch)
            await asyncio.to_thread(front_call_pages, abs_repos[fr],
                                    [r for r in routes if f"{str(r.get('method') or '').upper()} {r.get('path')}" in rel_keys])
        for n, sv in svcs.items():
            await asyncio.to_thread(annotate_bodies, sv["routes"], abs_repos.get(n, ""), text, touched_paths,
                                    also=[x[len(n) + 1:] for x in ch if x.startswith(n + " ")], other_roots=stack_roots,
                                    np_hints=reach.get("np_hints", True), body_required=reach.get("body", True))
    return await asyncio.to_thread(spec.derive, goals, request_text, recipe, routes, touched_paths=touched_paths,
                                   seed_summary=seed_summary, llm=llm, labels=labels, services=svcs or None,
                                   changed_pages=reach.get("changed_pages") or None, member=member,
                                   changed_routes=reach.get("changed_routes") or None, **_sr.fkw(journeys),
                                   strict=reach.get("strict", True), setup_rules=reach.get("setup", True),
                                   plain_params=reach.get("params", True), body_rule=reach.get("body", True),
                                   added_labels=reach.get("added_labels") or None,
                                   unbuilt_fronts=reach.get("unbuilt_fronts") or None, ui_pages=reach.get("ui_pages"))


def _spec_rec(rec: dict, journeys: dict) -> bool:
    rec["spec"] = {"journeys": journeys.get("journeys") or [], "problems": (journeys.get("problems") or [])[:10],
                   "source": journeys.get("source", "given")}
    if not rec["spec"]["journeys"]:
        rec["reason"] = "no runnable journey could be derived from the request's goals against the real routes"
        return False
    return True






async def _execute_local(rec: dict, run_dir: str, runner, meta: dict, *, visual, front_url, recipe, routes, goals,
                         request_text,
                         journeys, llm, touched_paths, abs_repos, t0, reach: Optional[dict] = None) -> dict:
    from v2.journey import walk  # noqa: PLC0415
    handle = await runner.start_stack(run_dir)
    ready: dict = {}
    end = time.time() + 3000
    while time.time() < end:
        p = os.path.join(run_dir, "ready.json")
        if os.path.exists(p):
            with open(p) as f:
                ready = json.load(f)
            break
        await asyncio.sleep(3)
    try:
        if not ready.get("ok"):
            rec["reason"] = (f"the local copy could not be started ({ready.get('phase') or 'timeout'}): "
                             f"{ready.get('error') or 'not ready in 50 min'}")[:400]
            rec["stack_log"] = str(ready.get("log_tail") or "")[-1500:]
            return rec
        ctx, seed_summary = ctx_for(ready, meta, runner.browser)
        ctx.back_log = ctx.back_log or os.path.join(run_dir, "back_run.log")
        sd = ready.get("seed") or {}

        async def _visual(rows=None):            # screenshots while the stack is up
            if visual and front_url:
                from v2.journey import visual as _vis  # noqa: PLC0415
                rec["visual"] = await _vis.capture(runner, visual, front_url=front_url, ready=ready,
                                                   storage=ctx.storage, rows=rows,
                                                   seed={**sd, "product_ids": seed_summary["product_ids"]})
        journeys = await _derive(journeys, goals=goals, request_text=request_text, recipe=recipe, routes=routes,
                                 touched_paths=touched_paths, seed_summary=seed_summary, llm=llm, abs_repos=abs_repos,
                                 reach=reach)
        if not _spec_rec(rec, journeys):
            await _visual()
            return rec
        rows = await asyncio.to_thread(walk.run, {"journeys": rec["spec"]["journeys"]}, ctx)
        await _visual(rows)
        return _finish_rec(rec, rows, ready)
    finally:
        open(os.path.join(run_dir, "done"), "w").close()
        await runner.wait_stack(handle, 120)
        rec["ms"] = int((time.time() - t0) * 1000)


def build_evidence(built_dirs: Optional[dict], repos: dict, ghs: dict, heads: dict, shas: dict) -> list:
    """PURE. [{repo, ref, sha, parts}] — the repos this run BUILT from source at their PR head
    (front / back / service). Only these may count as build evidence (pr_ready_gate)."""
    b = built_dirs if isinstance(built_dirs, dict) else {}
    out = []
    for short, d in (repos or {}).items():
        gh = (ghs or {}).get(short) or ""
        if not gh or gh not in (heads or {}):
            continue
        nd = os.path.normpath(str(d))
        parts = [k for k in ("front", "back") if b.get(k) and os.path.normpath(str(b[k])) == nd]
        if any(os.path.normpath(str(s)) == nd for s in b.get("services") or []):
            parts.append("service")
        if parts:
            out.append({"repo": gh, "ref": heads[gh], "sha": str((shas or {}).get(short) or "")[:40], "parts": parts})
    return out


def _head_sha(d: str) -> str:
    import subprocess  # noqa: PLC0415
    try:
        return subprocess.run(["git", "-C", d, "rev-parse", "HEAD"], capture_output=True, text=True,
                              timeout=30).stdout.strip()[:40]
    except (OSError, subprocess.SubprocessError):
        log.debug("journey.ignored", at="run.py:_head_sha", error=sys.exc_info()[0].__name__)
        return ""


# ── I/O around a spec ───────────────────────────────────────────────────────
def _record(spec_id: str, rec: dict, update_spec: Optional[Callable] = None) -> None:
    rec.setdefault("business_rules", __import__("v2.business_rules.io", fromlist=["_"]).record_for(spec_id))  # fix C: rules table on the PR
    if update_spec is None:
        from v2.spec import update_spec  # noqa: PLC0415
    slim = {**rec, "rows": [{k: v for k, v in r.items() if k != "vars"} for r in rec.get("rows") or []][:40]}
    update_spec(spec_id, analysis={vd.KEY: slim})


def _local_pr_head(url: str) -> tuple:
    """(owner/repo, head branch) of a local-git-host PR (local://owner/repo/pull/N); ("", "") when unknown."""
    try:
        import githost  # noqa: PLC0415
        from githost.local import parse_url  # noqa: PLC0415
        parsed = parse_url(url or "")
        host = githost.current()
        if not parsed or not hasattr(host, "list_pull_requests"):
            return "", ""
        pr = next((p for p in host.list_pull_requests(parsed[0]) if p.number == parsed[1]), None)
        return (parsed[0], str(pr.head or "")) if pr else ("", "")
    except Exception as e:  # noqa: BLE001
        log.debug("journey.local_pr_head_failed", error=type(e).__name__)
        return "", ""


def _pr_head(url: str) -> tuple:
    if str(url or "").startswith("local://"):        # SQ_GIT_HOST=local: the PR record on disk (pytest #14853 run 3)
        return _local_pr_head(url)
    from v2.orchestration import pr_ready_gate as prg  # noqa: PLC0415
    m = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", url or "")
    if not m:
        return "", ""
    import httpx  # noqa: PLC0415
    hdr = prg._gh(m.group(1))
    pr = httpx.get(f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}", headers=hdr, timeout=20).json() if hdr else {}
    return m.group(1), str(((pr or {}).get("head") or {}).get("ref") or "")


def _patch_bodies(prs: list, rec: dict, lang: str = "en") -> None:
    """Write / replace the journey section on every open PR of the spec (in the reader's language:
    an Arabic reader gets it wholly in MSA — pr-text-verbatim-errors)."""
    import httpx  # noqa: PLC0415

    from v2.orchestration import pr_ready_gate as prg  # noqa: PLC0415
    sec = vd.section(rec, lang)
    for p in prs:
        m = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", str(p.get("url") or ""))
        if not m:
            continue
        try:
            hdr = prg._gh(m.group(1))
            if not hdr:
                continue
            u = f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}"
            pr = httpx.get(u, headers=hdr, timeout=20).json() or {}
            if pr.get("merged") or pr.get("state") == "closed":
                continue
            new = prg.body_for_write(vd.with_section(pr.get("body") or "", sec), lang, str(p.get("url") or ""))   # pr-chrome-lang
            if new != (pr.get("body") or ""):
                httpx.patch(u, headers=hdr, json={"body": new}, timeout=20)
        except Exception as e:  # noqa: BLE001
            log.warning("journey.pr_body_failed", error=type(e).__name__)


def _workspace_repos(spec: dict) -> list:
    """[(gh 'Owner/name', configured branch, project_id)] of the spec's workspace (else tenant), ≤ 6."""
    from initiatives import store  # noqa: PLC0415
    db = store._db()
    if spec.get("workspace_id"):
        rows = db.fetch_all("SELECT id, repos, default_branch FROM projects WHERE workspace_id = %s ORDER BY name",
                            (spec["workspace_id"],))
    else:
        rows = db.fetch_all("SELECT id, repos, default_branch FROM projects WHERE tenant_id = %s ORDER BY name",
                            (spec.get("tenant_id"),))
    out = []
    for r in rows or []:
        for gh in store._github_names(r.get("repos"))[:1]:
            out.append((gh, r.get("default_branch"), r["id"]))
    todo_pids = _todo_project_ids(spec)
    out = only_affected(out, spec.get("_prs"), todo_pids)
    out = one_per_repo(out, todo_pids)
    return _sr.pr_first(out, spec.get("_prs"), str(spec.get("tenant_id") or ""))[:6]   # PR repos first


def one_per_repo(rows: list, todo_pids: Optional[set] = None) -> list:
    """PURE. One row per repository — two projects on the same repo (an older trial project + the current one) were
    both cloned into run_dir/<repo> and the second clone failed «destination path … already exists» (pytest #14853
    run 3: journey not_run). The request's own project wins; order otherwise kept."""
    pids = {str(p) for p in todo_pids or ()}
    best: dict = {}
    for i, r in enumerate(rows or []):
        k = str(r[0]).split("/")[-1].lower()
        mine = str(r[2]) in pids
        if k not in best or (mine and str(best[k][1][2]) not in pids):
            best[k] = (best[k][0] if k in best else i, r)
    return [r for _i, r in sorted(best.values(), key=lambda x: x[0])]


def _todo_project_ids(spec: dict) -> set:
    try:
        from v2.spec import list_todos_for_spec  # noqa: PLC0415
        return {str(p) for t in list_todos_for_spec(str(spec.get("id") or "")) or []
                for p in (t.get("project_ids") or []) if p}
    except Exception as e:  # noqa: BLE001
        log.debug("journey.todo_projects_failed", error=type(e).__name__)
        return set()


def only_affected(rows: list, prs: Any, todo_pids: set) -> list:
    """PURE. The repos a journey clones: the projects this request changes (its todos / PRs) — never an unrelated
    workspace project (pytest #14853 run 2 tried to clone the broken sandbox repo). Unchanged when the request's
    projects are unknown."""
    from v2.journey.self_repair import repo_of  # noqa: PLC0415
    want = {repo_of(str((p or {}).get("url") or "")).lower() for p in prs or [] if isinstance(p, dict)}
    want.discard("")
    if not todo_pids and not want:
        return list(rows or [])
    keep = [r for r in rows or [] if str(r[2]) in todo_pids or str(r[0]).lower() in want]
    return keep or list(rows or [])


def _stored_recipe(project_ids: list) -> Optional[dict]:
    from initiatives import store  # noqa: PLC0415
    for pid in project_ids:
        row = store._db().fetch_one("SELECT settings->'journey_recipe' AS r FROM projects WHERE id = %s", (pid,)) or {}
        r = row.get("r")
        if isinstance(r, str):
            try:
                r = json.loads(r)
            except ValueError:
                log.debug("journey.ignored", at="run.py:368", error=sys.exc_info()[0].__name__)
                r = None
        if isinstance(r, dict) and r.get("version"):
            return r
    return None


def _store_recipe(project_id: str, recipe: dict) -> None:
    from initiatives import store  # noqa: PLC0415
    try:
        store._db().execute("UPDATE projects SET settings = COALESCE(settings, '{}'::jsonb) || %s::jsonb WHERE id = %s",
                            (json.dumps({"journey_recipe": recipe}), project_id))
    except Exception as e:  # noqa: BLE001
        log.warning("journey.recipe_store_failed", error=type(e).__name__)


async def _run_for_spec(spec_id: str, verdict: dict, gate_rec: dict, *, runner=None, journeys=None) -> dict:
    from initiatives.goal_run import _clone, runs_root  # noqa: PLC0415
    from v2.epics.merge_watch import _token_for  # noqa: PLC0415
    from v2.journey import discover  # noqa: PLC0415
    from v2.spec import get_spec  # noqa: PLC0415
    runner = runner or SandboxRunner()
    spec = get_spec(spec_id) or {}
    prs = [p for p in verdict.get("prs") or [] if isinstance(p, dict)]
    rec: dict = {"status": vd.NOT_RUN, "reason": "", "rows": [], "at": datetime.now(timezone.utc).isoformat()}
    run_dir = os.path.join(runs_root(), f"journey-{spec_id[-12:]}-{int(time.time())}")
    try:
        wrepos = await asyncio.to_thread(_workspace_repos, {**spec, "_prs": prs})
        stored = await asyncio.to_thread(_stored_recipe, [p for _g, _b, p in wrepos])
        tenant_id = str(spec.get("tenant_id") or "")
        if stored and stored.get("runnable"):
            avail, cg = await runner.mem()
            why = capacity_reason(stored.get("resources") or {}, available_mb=avail, cgroup_free_mb=cg)
            if why:
                rec.update(reason=why, capacity={"available_mb": avail,
                                                 "need_mb": need_mb(stored.get("resources") or {}),
                                                 "reserve_mb": reserve_mb()})
                return rec
        if _lock.locked():
            rec["reason"] = "another journey check is using the build sandbox (one local stack at a time)"
            return rec
        heads = {}
        for p in prs:
            repo, ref = await asyncio.to_thread(_pr_head, str(p.get("url") or ""))
            if repo and ref:
                heads[repo] = ref
        os.makedirs(run_dir, exist_ok=True)
        repos = {}
        ghs, shas = {}, {}
        for gh, br, pid in wrepos:
            short = gh.split("/")[-1]
            if short in repos:            # one clone per folder (one_per_repo keeps this from happening)
                continue
            branch = heads.get(gh)
            if not branch:
                from workspace.branch_resolver import aresolve_clone_branch  # noqa: PLC0415
                branch = await aresolve_clone_branch(gh, br, token=_token_for(gh) or None, project_id=pid,
                                                     site="journey")
            await asyncio.to_thread(_clone, gh, branch, os.path.join(run_dir, short), _token_for(gh) or "")
            repos[short] = short
            ghs[short] = gh
            shas[short] = await asyncio.to_thread(_head_sha, os.path.join(run_dir, short))
        # sq-journey-repo-layout: clones go where each repo's build files expect siblings (../V1/X/X.csproj …)
        from v2.journey import layout as _layout  # noqa: PLC0415
        cloned = dict(repos)
        repos, lplan = await asyncio.to_thread(_layout.lay_out, run_dir, repos, tenant_id=tenant_id)
        recipe = await asyncio.to_thread(discover.discover, {n: os.path.join(run_dir, d) for n, d in repos.items()},
                                         [gh.split("/")[-1] for gh in heads])      # the PR's front is walked
        back_pid = next((pid for gh, _b, pid in wrepos if gh.split("/")[-1] == (recipe.get("back") or {}).get("repo")),
                        wrepos[0][2] if wrepos else "")
        if back_pid and (not stored or stored.get("fingerprint") != recipe.get("fingerprint")):
            await asyncio.to_thread(_store_recipe, back_pid, {k: v for k, v in recipe.items() if k != "repos"}
                                    | {"repos": {n: {kk: vv for kk, vv in i.items() if kk != "routes"}
                                                 for n, i in (recipe.get("repos") or {}).items()}})
        lay = _layout.summary(lplan, cloned, repos) if lplan else None
        block = _layout.blocking(lplan["missing"], lplan["refs"], recipe) if lplan else []
        if block and recipe.get("runnable"):
            rec.update(reason=_layout.reason(block), layout=lay)
            log.info("journey.layout_missing", spec_id=spec_id[:16], missing=len(block))
            return rec
        from v2.journey import visual as _vis  # noqa: PLC0415
        try:        # the PR's files, once: the visual check + the routes this change touched
            changes = __import__("v2.journey.route_scope", fromlist=["_"]).with_local(
                await asyncio.to_thread(_vis.pr_changes, prs), spec.get("analysis"))
        except Exception as e:  # noqa: BLE001
            log.warning("journey.pr_changes_failed", error=type(e).__name__)
            changes = None
        vctx = await _vis.prepare(spec, prs, recipe, run_dir, repos, changes=changes)   # visual-review (None: no UI change)
        rec = await execute(run_dir, repos, goals=goals_of(spec), request_text=str(spec.get("user_message") or ""),
                            runner=runner, recipe=recipe, tenant_id=tenant_id, visual=vctx,
                            changes=changes, journeys=journeys)    # journeys: a self-repair re-walk
        if lay and (lay["moved"] or lay["missing"] or lay["notes"]):
            rec["layout"] = lay
        ev = build_evidence(rec.pop("built_dirs", None), repos, ghs, heads, shas)
        if ev:
            rec["built"] = ev          # sq-journey-complete: what this run built from the PR heads
    except Exception as e:  # noqa: BLE001
        log.warning("journey.run_failed", spec_id=spec_id[:16], error=f"{type(e).__name__}: {str(e)[:200]}")
        rec.update(status=vd.NOT_RUN, reason=f"the journey check itself failed ({type(e).__name__}: {str(e)[:160]})")
    finally:
        _sr.cleanup(run_dir, rec)      # permission facts of a ❌ step read from the code, then the copies are removed
    return rec


async def localize(rec: dict, lang: str, *, translate: Optional[Callable] = None) -> dict:
    """rec["i18n"] = {"lang", "t": {english table string: reader-language string}} so the
    journey table's titles and ❌ cells read in the same language as the rest of the PR. Calls / ids / server
    words are inline code the language layer keeps. A string that fails to translate stays English. Never raises."""
    if not isinstance(rec, dict) or rec.get("status") not in (vd.PASSED, vd.FAILED):
        return rec
    try:
        from v2 import card_sentences as _cs  # noqa: PLC0415
        base = _cs.base_lang(lang or "en")
    except Exception:  # noqa: BLE001
        log.debug("journey.ignored", at="run.py:localize.lang", error=sys.exc_info()[0].__name__)
        base = str(lang or "en")[:2].lower()
    texts = vd.texts_for(rec)
    t: dict = {}
    if base != "en" and texts:
        try:
            if translate is None:
                from v2.language_layer import translate_from_english as translate  # noqa: PLC0415
            from v2 import product_register as _preg  # noqa: PLC0415 — PR body = product text

            async def one(s: str) -> None:
                try:
                    with _preg.product_text():
                        out = str(await translate(s, base) or "").strip()
                    # every code span must come back verbatim, else keep the English line
                    if out and all(c in out for c in re.findall(r"`[^`]+`", s)):
                        t[s] = out
                except Exception:  # noqa: BLE001
                    log.debug("journey.ignored", at="run.py:localize.one", error=sys.exc_info()[0].__name__)
            await asyncio.gather(*(one(s) for s in texts))
        except Exception as e:  # noqa: BLE001
            log.warning("journey.localize_failed", error=type(e).__name__)
    rec["i18n"] = {"lang": base, "t": t}
    log.info("journey.localized", lang=base, strings=len(texts), translated=len(t))
    return rec


async def finish(spec_id: str, rec: dict, verdict: dict, gate_rec: dict, *, notify: bool = True) -> None:
    """Persist the record, set/clear the blocker, update PR bodies, re-apply the
    PR-ready rule, and (passed / failed only) tell the requester. Never raises."""
    try:
        from v2.journey import visual as _vis  # noqa: PLC0415
        from v2.orchestration import pr_ready_gate as prg  # noqa: PLC0415
        from v2.orchestration import result_settle as _rs  # noqa: PLC0415
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        if not notify:      # sq-draft r3 the 2-min sweep may not message about this run either
            await asyncio.to_thread(sg.mark_quiet, spec_id)
        rec = await _vis.on_finish(spec_id, rec, verdict)        # review + PR section + blocker
        rec = await localize(rec, str(gate_rec.get("lang") or "en"))   # journey-table-lang
        await asyncio.to_thread(_record, spec_id, rec)
        await __import__("v2.build_proof", fromlist=["after_journey"]).after_journey(spec_id)   # sq-journey-truth
        if rec.get("status") == vd.FAILED:
            sg.record_blocker(spec_id, vd.BLOCKER_KIND, "", vd.blocker_detail(rec))
        else:
            sg.clear_blocker(spec_id, vd.BLOCKER_KIND, "")
        prs = [p for p in verdict.get("prs") or [] if isinstance(p, dict)]
        await asyncio.to_thread(_patch_bodies, prs, rec, str(gate_rec.get("lang") or "en"))
        try:        # sq-e2e r6: the How-to-use section is rebuilt from the PR's current diff on every journey run
            from v2.orchestration import pr_how_to_use as _hwu  # noqa: PLC0415
            await _hwu.refresh_for_prs(spec_id, prs, str(gate_rec.get("lang") or "en"))
        except Exception as e:  # noqa: BLE001
            log.warning("journey.how_to_use_refresh_failed", error=type(e).__name__)
        if prg.enabled():
            await prg.apply_after_gate(spec_id, _rs.fresh_verdict(spec_id, verdict), lang=str(gate_rec.get("lang") or "en"))
        try:        # sq-e2e r8: the spec-time acceptance criteria / business-rule rows re-rendered in MSA
            from v2.orchestration import pr_criteria_msa as _pcm  # noqa: PLC0415
            await _pcm.refresh_for_prs(spec_id, prs, str(gate_rec.get("lang") or "en"))
        except Exception as e:  # noqa: BLE001
            log.warning("journey.criteria_msa_failed", error=type(e).__name__)
        if notify and rec.get("status") in (vd.PASSED, vd.FAILED) and gate_rec.get("phone"):
            await _rs.after_journey(spec_id, rec, gate_rec)   # the held final card, else 1 line
        elif notify and rec.get("status") == vd.NOT_RUN:      # the one follow-up line (or none)
            await __import__("v2.journey.resume", fromlist=["_"]).after_not_run(spec_id)
        log.info("journey.done", spec_id=spec_id[:16], status=rec.get("status"), items=rec.get("items"),
                 passed=rec.get("passed"), reason=str(rec.get("reason") or "")[:200])
    except Exception as e:  # noqa: BLE001
        log.warning("journey.finish_failed", spec_id=spec_id[:16], error=type(e).__name__)


async def on_finalize(spec_id: str, verdict: Optional[dict], gate_rec: Optional[dict] = None, *,
                      tenant_id: str = "", runner=None, schedule: bool = True,
                      update_spec: Optional[Callable] = None) -> Optional[dict]:
    """success_gate.finalize_gate hook. Marks the spec "running" (the card says so and
    pr_ready_gate holds the draft until the check ends) and starts the check in the
    background. Returns the initial record (None when the flag is off / no PR)."""
    if not spec_id or not verdict or not verdict.get("prs") or not enabled(tenant_id):
        return None
    rec = {"status": vd.RUNNING, "reason": "", "rows": [], "at": datetime.now(timezone.utc).isoformat()}
    try:
        await asyncio.to_thread(_record, spec_id, rec, update_spec)
    except Exception as e:  # noqa: BLE001
        log.warning("journey.mark_running_failed", error=type(e).__name__)
        return None
    if update_spec is not None and getattr(update_spec, "__module__", "") != "v2.spec":
        return rec      # an injected (test / replay) store: never start a real background run

    async def _go():
        _active.add(spec_id)
        try:
            r = await _sr.run_with_repair(_run_for_spec, spec_id, verdict, gate_rec or {}, runner=runner, tenant_id=tenant_id)
            await finish(spec_id, r, verdict, gate_rec or {})
        finally:
            _active.discard(spec_id)
    if schedule:
        __import__("v2.journey.resume", fromlist=["_"]).track(spec_id, asyncio.ensure_future(_go()))
    else:
        await _go()
    return rec


_active: set = set()      # spec ids whose check runs in this process (v2/journey/resume.py)


__all__ = ["need_mb", "capacity_reason", "parse_mem", "token_value", "goals_of", "SandboxRunner", "LocalRunner",
           "execute", "finish", "on_finalize", "reserve_mb", "MEM_PROBE"]
