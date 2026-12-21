"""v2/journey/stackplan.py — recipe + checkouts → the runner's plan.json (reads files,
generates the throwaway secrets; no network, no DB).

Everything secret in the plan is generated HERE for this run only (database password,
JWT signing secret); the tenant's real config values never enter it (scrub.py).
"""
from __future__ import annotations

import collections
import json
import os
import re
import secrets
import sys
from typing import Optional

from observability.logging import get_logger
from v2.journey import reach, required, scrub, seed

log = get_logger("squadcode.journey")


PORT_BASE = 47000      # browser service accepts the builder only on 47000-47999 (goal-run range)


def _read_json(p: str) -> dict:
    try:
        with open(p, encoding="utf-8-sig", errors="replace") as f:
            txt = re.sub(r"^\s*//.*$", "", f.read(), flags=re.M)
        d = json.loads(txt or "{}")
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        log.debug("journey.ignored", at="stackplan.py:27", error=sys.exc_info()[0].__name__)
        return {}


def _tfm(csproj: str) -> str:
    try:
        t = open(csproj, encoding="utf-8", errors="replace").read()
    except OSError:
        log.debug("journey.ignored", at="stackplan.py:34", error=sys.exc_info()[0].__name__)
        return "net8.0"
    m = re.search(r"<TargetFrameworks?>\s*([^<;]+)", t)
    return (m.group(1).strip() if m else "net8.0")


def _assembly_name(csproj: str) -> str:
    try:
        t = open(csproj, encoding="utf-8", errors="replace").read()
    except OSError:
        log.debug("journey.ignored", at="stackplan.py:43", error=sys.exc_info()[0].__name__)
        t = ""
    m = re.search(r"<AssemblyName>\s*([^<]+)", t)
    return (m.group(1).strip() if m else os.path.splitext(os.path.basename(csproj))[0]) + ".dll"


def proxy_prefixes(back_root: str, routes: Optional[list] = None) -> list:
    """The back's top route segments the front must reach through the same-origin proxy
    (/v1/, /api/ …): segments carrying ≥ 5% of the routes, plus api/v<n> ones."""
    if routes is None:
        from v2.contracts import route_truth as rt  # noqa: PLC0415
        routes = rt.extract_facts(rt.files_from_dir(back_root)).get("routes") or []
    cnt = collections.Counter("/" + str(r.get("path") or "").strip("/").split("/")[0] + "/" for r in routes)
    total = max(1, sum(cnt.values()))
    out = [p for p, n in cnt.most_common() if p != "//" and (n / total >= 0.05 or re.fullmatch(r"/(api|v\d+)/", p))]
    return out[:6] or ["/api/"]


def _service_binding(settings: dict, service_repo: str) -> list:
    """Config ':'-paths of the main back whose URL setting names the helper service
    (AiService:BaseUrl ↔ acmeAI)."""
    toks = {t for t in re.split(r"[^a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", service_repo).lower()) if t}
    toks = {t for t in toks if len(t) >= 2} - {"service", "api", "app", "server", "back", "backend"}
    toks |= {t[-2:] for t in [service_repo.lower()] if t.endswith("ai")}
    out = []

    def walk(v, path):
        if isinstance(v, dict):
            for k, x in v.items():
                walk(x, path + [k])
        elif isinstance(v, str) and path and re.search(r"(?i)(base)?(url|uri|address|endpoint)$", path[-1]):
            words = {w for w in re.split(r"[^a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", ":".join(path[:-1])).lower()) if w}
            if words & toks:
                out.append(":".join(path))
    walk(settings, [])
    return out


def throwaway_env(project_dir: str, original: dict, scrubbed: dict, env: dict, *, kind: str = "dotnet",
                  same_as: Optional[dict] = None, pem: str = "", who: str = "back", parsed_root: str = "") -> tuple:
    """sq-journey-complete: the config keys the project's code
    refuses to start without (required.scan) that the scrub left blank ("" / "dummy" / absent)
    → RANDOM throwaway values of the original's shape (only kind + length of the original are
    used). → (env additions, [{"service", "key", "from"}] — names only, never values)."""
    req = required.scan(project_dir, kind)
    if parsed_root and kind == "dotnet" and parsed_config():      # sq-draft: int.Parse(Configuration["X"]) anywhere in the back
        try:
            for k, v in required.scan_parsed(parsed_root).items():
                req.setdefault(k, v)
        except (OSError, ValueError) as e:
            log.debug("journey.ignored", at="stackplan.parsed", error=type(e).__name__)
    adds = required.fill(req, settings=scrubbed, env=env, shapes=required.shapes_of(original or {}), kind=kind,
                         same_as=same_as, pem=pem)
    names = [{"service": who, "key": k.replace("__", ":"), "from": "code"} for k in sorted(adds)]
    if adds:
        log.info("journey.throwaway_config", service=who, keys=",".join(n["key"] for n in names)[:300])
    return adds, names


def _shapes(original: dict) -> dict:
    """Shapes (kind + length, never a value) for the startup-retry in stack_journey.py."""
    return dict(list(required.shapes_of(original or {}).items())[:200])


def service_auth() -> bool:
    """journey-service-auth (default on; sq-journey-truth 2026-11-23): a helper service (Acme sso) gets the
    back's local JWT secret + issuer + audience (the keys the back's auth reads) — sso has no Authority:Issuer in its
    repo, validates ValidateIssuer=true against null, so EVERY signed-in sso call of the local stack was 401
    (spec_a5ce0bf1 createacademy, spec_aa965f19 refresh-token, spec_4133228d). =off → as before."""
    try:
        return True
    except Exception as e:  # noqa: BLE001
        log.debug("journey.ignored", at="stackplan.service_auth", error=type(e).__name__)
        return True


def parsed_config() -> bool:
    """journey-parsed-config (default on; sq-draft 2026-11-20): a config key the back parses at
    startup (int.Parse(Configuration["X"])) and only production sets gets a parseable throwaway
    ("60", "false", …) — Example's back died "Value cannot be null … at System.Int32.Parse at
    Constants.get_FileExpirationInMinutes()". =off → as before."""
    return True


def seed_single_tenant() -> bool:
    """journey-seed-single-tenant (default on; sq-draft 2026-11-20): when the default schema has
    no tenant / academy / company table the stack reads every schema and, still none, seeds a
    one-owner product (owner = a user row) instead of failing 'no tenant / owner entity found in
    the schema' — every Example journey since 11-18 stopped there, so no PR left draft. =off → as before."""
    return True


def access_gates_on() -> bool:
    """journey-access-gates (default on; sq-draft r4) — see v2/journey/gates.py."""
    from v2.journey import gates as _gates  # noqa: PLC0415
    return _gates.on()
LOCAL_AWS_REGION = "us-east-1"     # never reached: every outbound call goes to the dead proxy


def aws_region_on() -> bool:
    """journey-aws-region (default on; sq-draft r3): Example's back injects AddAWSService<IAmazonS3> into
    its main API service; the local copy has no appsettings AWS section and no instance metadata, so every
    /v1 call died "Amazon.Runtime.AmazonClientException: No RegionEndpoint or ServiceURL configured"
    (wrapped as TargetInvocationException → HTTP 500). A back that references the AWS SDK gets a region.
    =off → as before."""
    return True


def uses_aws_sdk(root: str, limit: int = 400) -> bool:
    """A .csproj / packages.config under root references the AWS SDK for .NET (AWSSDK.*)."""
    n = 0
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in ("node_modules", ".git", "bin", "obj")]
        for f in files:
            if f.endswith(".csproj") or f == "packages.config":
                n += 1
                try:
                    with open(os.path.join(d, f), encoding="utf-8", errors="replace") as fh:
                        if re.search(r'Include="AWSSDK\.|id="AWSSDK\.', fh.read()):
                            return True
                except OSError as e:
                    log.debug("journey.ignored", at="stackplan.uses_aws_sdk", error=type(e).__name__)
                if n >= limit:
                    return False
    return False


def aws_region_env(scrubbed: dict, root: str) -> dict:
    """PURE over the files. The AWS region env a back that uses the AWS SDK needs to construct its clients
    locally: AWS_REGION / AWS_DEFAULT_REGION, and the AWS:Region config key (AddAWSService reads it) when
    the scrubbed settings have none. {} when the flag is off or the back does not use the SDK."""
    if not aws_region_on() or not uses_aws_sdk(root):
        return {}
    env = {"AWS_REGION": LOCAL_AWS_REGION, "AWS_DEFAULT_REGION": LOCAL_AWS_REGION}
    aws = next((v for k, v in (scrubbed or {}).items() if str(k).lower() == "aws" and isinstance(v, dict)), {})
    if not any(str(k).lower() in ("region", "serviceurl") and v for k, v in aws.items()):
        env["AWS__Region"] = LOCAL_AWS_REGION
    return env


# ── front build heap ────────────────────────────────────────────────
# 02:45:49 the kernel killed the Acme front build of a local journey stack ("node (acme…", 3.59 GB RSS)
# inside the 5 GB builder: its heap was fixed at front_build_mb − 512 = 3584 MB whatever else ran there. On
# CodeBuild (LARGE, 15 GB) the same 3584 MB was too SMALL for the app (its own scripts ask for 8 GB).
#   remote (CodeBuild LARGE): 6144 MB (more when the recipe asks), at most 8192;
#   local (builder sandbox):  front_build_mb − 512, never above the sandbox's free memory − 768, kept 1536..3584.
FRONT_HEAP_REMOTE_MB = 6144
FRONT_HEAP_REMOTE_MAX_MB = 8192


def front_heap_mb(resources: dict, *, remote: bool, cgroup_free_mb: Optional[int] = None) -> Optional[int]:
    """PURE (flag read). --max-old-space-size of the journey's front build; None = flag off (the old rule)."""
    want = int((resources or {}).get("front_build_mb") or 4096) - 512
    if remote:
        return max(2048, min(FRONT_HEAP_REMOTE_MAX_MB, max(FRONT_HEAP_REMOTE_MB, want)))
    cap = want if cgroup_free_mb is None else min(want, int(cgroup_free_mb) - 768)
    return max(1536, min(3584, cap))


def build(recipe: dict, repos: dict, run_dir: str, *, run_id: str, host: str = "127.0.0.1",
          db_mode: str = "docker", external_db: Optional[dict] = None, base_port: int = 0,
          prebuilt_dist: str = "", services: Optional[list] = None, back_routes: Optional[list] = None,
          front_host: str = "", throwaway: bool = True, reach_services: bool = False,
          actors: Optional[dict] = None, front_heap_mb: Optional[int] = None) -> dict:
    """repos = {name: dir relative to run_dir}. Returns {"plan": plan.json, "secret": jwt
    secret, "claims_template": …, "front_url", "api_url"} (secret stays agent-side for minting)."""
    b = recipe["back"]
    dbr = recipe["db"]
    p0 = base_port or (PORT_BASE + secrets.randbelow(300) * 3)
    ports = {"back": p0, "front": p0 + 1, "svc": p0 + 2}
    secret = secrets.token_hex(32)
    dbpw = "Sq" + secrets.token_urlsafe(18).replace("-", "x").replace("_", "y") + "9!"
    if db_mode == "external":
        db = {"mode": "external", "engine": dbr["engine"], **(external_db or {})}
    else:
        db = {"mode": "docker", "engine": dbr["engine"], "image": dbr.get("image"), "mem_mb": dbr.get("mem_mb"),
              "password": dbpw, "name": "squadjourney", "host": "127.0.0.1",
              "port": 1433 if dbr["engine"] == "sqlserver" else 5432}
    db["conn_key"] = dbr.get("conn_key") or "DefaultConnection"
    if dbr["engine"] == "sqlserver":
        conn = ("Server=%s,%s;Database=%s;User Id=sa;Password=%s;TrustServerCertificate=True;Encrypt=False;"
                "MultipleActiveResultSets=true" % (db.get("host", "127.0.0.1"), db["port"], db["name"], db["password"]))
    else:
        conn = "Host=%s;Port=%s;Database=%s;Username=%s;Password=%s" % (
            db.get("host", "127.0.0.1"), db["port"], db["name"], db.get("user", "postgres"), db["password"])
    auth = b.get("auth") or {}
    back_dir = repos[b["repo"]]
    back_abs = os.path.join(run_dir, back_dir)
    plan: dict = {"run_id": run_id, "db": db, "resources": recipe.get("resources") or {}, "hold_s": 2700}
    svc_plans = []
    filled: list = []
    plan["throwaway"] = bool(throwaway)
    plan["seed_single_tenant"] = seed_single_tenant()
    plan["parsed_config"] = parsed_config()
    if b["framework"] == "dotnet":
        pdir = os.path.join(back_abs, os.path.dirname(b["project"]))
        settings = _read_json(os.path.join(pdir, "appsettings.json"))
        pem = scrub.throwaway_pem() if "PRIVATE KEY-----" in json.dumps(settings) else ""
        overrides = {}
        for i, s in enumerate(services or []):
            port = ports["svc"] + i
            for key in _service_binding(settings, s["repo"]):
                overrides[key] = f"http://127.0.0.1:{port}"
            sdir = os.path.join(run_dir, repos[s["repo"]])
            sproj = os.path.join(sdir, os.path.dirname(s["project"]))
            ss = _read_json(os.path.join(sproj, "appsettings.json"))
            ssc = scrub.scrub_settings(ss, conn=conn, pem=pem)
            senv = scrub.dotnet_env(conn_key="DefaultConnection", conn=conn, secret_key="", secret="", port=port)
            if service_auth():      # sq-journey-truth: the service validates the SAME local token as the back
                senv.update({k: v for k, v in scrub.dotnet_env(       # (the secret itself: throwaway_env same_as)
                    conn_key="DefaultConnection", conn=conn, secret_key="", secret="",
                    issuer_key=auth.get("issuer_key", ""), audience_key=auth.get("audience_key", ""),
                    port=port).items() if k not in senv})
            if reach_services:      # sq-journey-reach-actors: the browser opens the service's own pages
                senv["ASPNETCORE_URLS"] = f"http://0.0.0.0:{port}"
            senv.update(aws_region_env(ssc, sdir))                     # sq-draft r3 journey-aws-region
            sp = {"kind": "dotnet", "repo": s["repo"], "dir": repos[s["repo"]], "project": s["project"],
                  "dll": _assembly_name(os.path.join(sdir, s["project"])), "port": port,
                  "settings_files": {"appsettings.json": ssc}, "env": senv, "start_s": 240}
            if throwaway:
                adds, names = throwaway_env(sproj, ss, ssc, senv, same_as={auth["secret_key"]: secret}
                                            if auth.get("secret_key") else None, pem=pem, who=s["repo"])
                senv.update(adds)
                filled += names
                sp["shapes"] = _shapes(ss)
            svc_plans.append(sp)
        sc = scrub.scrub_settings(settings, conn=conn, secret_key=auth.get("secret_key", ""), secret=secret,
                                  issuer_key=auth.get("issuer_key", ""), audience_key=auth.get("audience_key", ""),
                                  overrides=overrides, pem=pem)
        plan["back"] = {"kind": "dotnet", "dir": back_dir, "project": b["project"],
                        "dll": _assembly_name(os.path.join(back_abs, b["project"])), "port": ports["back"],
                        "settings_files": {"appsettings.json": sc, "appsettings.SquadLocal.json": {}},
                        "env": scrub.dotnet_env(conn_key=db["conn_key"], conn=conn, secret_key=auth.get("secret_key", ""),
                                                secret=secret, issuer_key=auth.get("issuer_key", ""),
                                                audience_key=auth.get("audience_key", ""), port=ports["back"]),
                        "start_s": 420, "leaks": scrub.leaked(settings, sc)}
        plan["back"]["env"].update(aws_region_env(sc, back_abs))     # sq-draft r3 journey-aws-region
        if throwaway:
            adds, names = throwaway_env(pdir, settings, sc, plan["back"]["env"], same_as={auth["secret_key"]: secret}
                                        if auth.get("secret_key") else None, pem=pem, who=b["repo"], parsed_root=back_abs)
            plan["back"]["env"].update(adds)
            filled += names
            plan["back"]["shapes"] = _shapes(settings)
        ctx = dbr.get("context") or {}
        data_csproj = os.path.join(back_abs, ctx.get("project") or "")
        tool_dir = "sqj_tool"
        rel = os.path.relpath(data_csproj, os.path.join(run_dir, tool_dir))
        plan["tool"] = {"dir": tool_dir, "mode": "migrate",
                        "files": seed.dotnet_tool(context_class=ctx.get("class", ""), context_ns=ctx.get("namespace", ""),
                                                  data_csproj_rel=rel, tfm=_tfm(data_csproj), engine=dbr["engine"])}
    else:
        plan["back"] = {"kind": "node", "dir": back_dir, "port": ports["back"],
                        "env": {**scrub.proxy_env(), **({auth["secret_key"]: secret} if auth.get("secret_key") else {}),
                                "NODE_ENV": "development"},
                        "start": "npm run dev -- -p %d" % ports["back"] if b["framework"] == "next" else "npm start"}
        if throwaway:
            adds, names = throwaway_env(back_abs, {}, {}, plan["back"]["env"], kind="node", who=b["repo"])
            plan["back"]["env"].update(adds)
            filled += names
    if access_gates_on():          # sq-draft r4 the owner passes the back's own gates
        from v2.journey import gates as _gates  # noqa: PLC0415
        kind = "dotnet" if b["framework"] == "dotnet" else "node"
        srcs = _gates.texts(back_abs, (".cs",) if kind == "dotnet" else (".ts", ".js", ".mjs", ".py"))
        plan["seed_gates"] = _gates.seed_gates(srcs, auth)
        from v2.journey import prestack as _pre  # noqa: PLC0415 — sq-draft r5 journey-member-records
        _pre.plan_gates(plan["seed_gates"])
        keys = _gates.allow_list_keys(srcs)
        if keys:
            plan["seed_gates"]["allow_lists"] = keys
            plan["back"]["env"].update(_gates.allow_env(keys, seed.TENANT_ID, kind))
            filled += [{"service": b["repo"], "key": k, "from": "allow-list"} for k in keys]
            log.info("journey.allow_list", keys=",".join(keys)[:300])
    plan["throwaway_config"] = filled
    plan["services"] = svc_plans
    if actors is not None:          # sq-journey-reach-actors: the member / end-user next to the owner
        plan["seed_actors"] = actors
    fr = recipe.get("front") or None
    origin_host = front_host or host
    front_url = f"http://{origin_host}:{ports['front']}" if fr else ""
    svc_urls = {sp["repo"]: f"http://{origin_host}:{sp['port']}" for sp in svc_plans} if reach_services else {}
    if fr and fr.get("repo") != b["repo"]:
        fdir = repos[fr["repo"]]
        patches = [{"file": rel, "key": k, "value": front_url}
                   for rel, keys in (fr.get("api_keys") or {}).items() for k in keys
                   if not re.search(r"(?i)key$|token|secret", k) or re.search(r"(?i)^api\d?$", k)]
        ng = fr.get("angular") or {}
        mem = int(front_heap_mb) if front_heap_mb else \
            max(2048, int((recipe.get("resources") or {}).get("front_build_mb") or 4096) - 512)
        build_cmd = ("node node_modules/@angular/cli/bin/ng build" +
                     (f" --configuration {ng['configuration']}" if ng.get("configuration") else "") +
                     " --source-map=false --output-path {out}") if fr.get("framework") == "angular" else "npm run build"
        svc_proxy: dict = {}
        if reach_services and svc_plans:
            # the front's config keys that point at a started service → the front's own origin
            # + /__sq/<service> (the proxy forwards there): same origin, no live host
            skip = {k for keys in (fr.get("api_keys") or {}).values() for k in keys}
            facts = [{"repo": s["repo"], "routes": s.get("routes") or [], "pages": s.get("pages") or []}
                     for s in services or []]
            port_of = {sp["repo"]: sp["port"] for sp in svc_plans}
            for w in reach.front_service_keys(os.path.join(run_dir, fdir), facts, skip_keys=skip):
                if w["service"] not in port_of:
                    continue
                pfx = f"{reach.PROXY_ROOT}{w['service']}"
                svc_proxy[pfx + "/"] = port_of[w["service"]]
                patches.append({"file": w["file"], "key": w["key"], "value": front_url + pfx})
            if svc_proxy:
                log.info("journey.front_service_keys", keys=",".join(sorted({p["key"] for p in patches}))[:300])
        plan["front"] = {"dir": fdir, "framework": fr.get("framework"), "port": ports["front"], "patches": patches,
                         "service_proxy": svc_proxy,
                         "build": build_cmd, "env": {"NODE_OPTIONS": f"--max-old-space-size={mem}"},
                         "proxy_prefixes": proxy_prefixes(back_abs, back_routes),
                         **({"prebuilt_dist": prebuilt_dist} if prebuilt_dist else {})}
    else:
        plan["front"] = None
    return {"plan": plan, "secret": secret, "auth": auth, "front_url": front_url,
            "api_url": front_url or f"http://{host}:{ports['back']}", "back_url": f"http://{host}:{ports['back']}",
            "services": svc_urls,
            "token_storage": (fr or {}).get("token_storage"), "session_storage": recipe.get("front_session") or []}


__all__ = ["build", "proxy_prefixes"]
