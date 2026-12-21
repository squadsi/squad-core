"""v2/goal_run/stack.py — PURE planning for the end-of-goal real run: which repo is
the front, which is the back, how to start them in the sandbox, what to mock, how
to log in, which pages to open. No I/O beyond reading the checkouts it is given.

Scope (pragmatic, 2026-10-29): Angular / React(Vite, CRA) fronts; ASP.NET Core and
Node (Express/Nest/Fastify/Koa) backs. Anything else -> not runnable automatically
(the owner is told so: "لم نجرّبه فعلياً").
"""
from __future__ import annotations

import base64
import glob
import hashlib
import hmac
import json
import os
import re
import time
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.goal_run.stack")

_API_KEY = re.compile(r"api|backend|service|server|funnels?|base", re.I)
_NOT_API_KEY = re.compile(r"auth|login|sso|cdn|asset|image|static|logout|redirect|client_?id|"
                          r"production|version|name|google|stripe|sentry|analytics", re.I)
_ENV_PROP = re.compile(r"(\b[A-Za-z_]\w*)\s*:\s*(['\"])([^'\"]*)\2")
_CLAIM = re.compile(r"(?:FindFirst(?:Value)?|HasClaim)\(\s*\"([A-Za-z_:/.\-]+)\"|"
                    r"\.Type\s*==\s*\"([A-Za-z_:/.\-]+)\"")
_STORAGE = re.compile(r"(sessionStorage|localStorage)\.getItem\(\s*([A-Za-z_.]+|'[^']+'|\"[^\"]+\")\s*\)")
_CONST_STR = re.compile(r"\b(?:const|readonly|static)\s+(?:readonly\s+)?([A-Za-z_]\w*)\s*(?::\s*string\s*)?=\s*"
                        r"(['\"])([^'\"]+)\2")


def _read(p: str) -> str:
    """'' for a file the repo doesn't have — most probes are OPTIONAL files
    (appsettings.Development.json, .env.production, angular.json…); only a real read
    error of an existing file is logged (the 'goal_run.read_failed FileNotFoundError'
    lines of the 2026-10-29 proof were these optional probes, not a failure)."""
    if not os.path.isfile(p):
        return ""
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError as e:
        _log.debug("goal_run.read_failed", error=type(e).__name__)
        return ""


def _walk(root: str, pattern: str, depth: int = 5) -> list:
    out = []
    base = root.rstrip(os.sep).count(os.sep)
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in ("node_modules", "bin", "obj", ".git", "dist", "build")]
        if dp.count(os.sep) - base >= depth:
            dns[:] = []
        out += [os.path.join(dp, f) for f in fns if re.fullmatch(pattern, f)]
    return sorted(out)


def classify(root: str) -> dict:
    """{kind: front|back|other, framework, ...} of one checkout."""
    pkg = {}
    if os.path.isfile(os.path.join(root, "package.json")):
        try:
            pkg = json.loads(_read(os.path.join(root, "package.json")) or "{}")
        except ValueError as e:
            _log.debug("goal_run.package_json_bad", error=type(e).__name__)
            pkg = {}
    deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
    if os.path.isfile(os.path.join(root, "angular.json")):
        return {"kind": "front", "framework": "angular"}
    web = [p for p in _walk(root, r".+\.csproj")
           if "Microsoft.NET.Sdk.Web" in _read(p)
           and not re.search(r"test", os.path.relpath(p, root), re.I)]
    if web:
        return {"kind": "back", "framework": "dotnet", "project": os.path.relpath(web[0], root)}
    if any(k in deps for k in ("express", "@nestjs/core", "fastify", "koa")):
        return {"kind": "back", "framework": "node",
                "start": "npm start" if (pkg.get("scripts") or {}).get("start") else "node ."}
    if "react" in deps or "vite" in deps or "vue" in deps:
        return {"kind": "front", "framework": "vite" if "vite" in deps else "cra"}
    return {"kind": "other", "framework": "unknown"}


def _flatten(obj, prefix=()) -> list:
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out += _flatten(v, prefix + (str(k),))
    elif isinstance(obj, (str, int, float, bool)) or obj is None:
        out.append((prefix, obj))
    return out


def dotnet_env(back_root: str, project: str, *, mock_url: str, secret: str) -> dict:
    """Environment overrides for an ASP.NET Core back in the sandbox: every
    http(s) URL setting -> the mock of the external systems; JWT signing secrets
    -> our test secret (so we can mint a token the back accepts)."""
    env = {"ASPNETCORE_ENVIRONMENT": "Development", "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
           "DOTNET_NOLOGO": "1"}
    pdir = os.path.dirname(os.path.join(back_root, project))
    for name in ("appsettings.json", "appsettings.Development.json"):
        txt = re.sub(r"^\s*//.*$", "", _read(os.path.join(pdir, name)), flags=re.M)
        try:
            cfg = json.loads(txt or "{}")
        except ValueError as e:
            _log.debug("goal_run.appsettings_bad", error=type(e).__name__)
            continue
        for path, val in _flatten(cfg):
            key = "__".join(path)
            leaf = path[-1] if path else ""
            sval = str(val or "")
            if re.match(r"https?://", sval) or (re.search(r"(BaseUrl|BaseAddress|Url|Uri|Endpoint)$",
                                                           leaf) and not re.search(r"Cors|Origin", key)):
                env[key] = mock_url + ("/" if sval.endswith("/") else "")
            elif re.search(r"secret|signingkey|jwtkey|issuersigningkey", leaf, re.I) or (
                    leaf.lower() == "key" and re.search(r"jwt|auth|token|bearer", key, re.I)):
                env[key] = secret
    return env


_CFG_KEY = re.compile(r'(?:Configuration|config|cfg|_configuration)\s*\[\s*"([A-Za-z0-9_:]+)"\s*\]|'
                      r'GetValue<[^>]+>\(\s*"([A-Za-z0-9_:]+)"')


def code_config(back_root: str, *, mock_url: str, secret: str) -> tuple:
    """(env, jwt_claims) for configuration the back READS in code but the repo's
    appsettings leave empty (e.g. 'Authority:Issuer' -> startup throws). Issuer /
    audience get a sandbox value that the minted token carries too."""
    env, claims = {}, {}
    for p in _walk(back_root, r".+\.cs", 6):
        if re.search(r"test", os.path.relpath(p, back_root), re.I):
            continue
        for m in _CFG_KEY.finditer(_read(p)):
            key = m.group(1) or m.group(2)
            leaf = key.split(":")[-1]
            ek = key.replace(":", "__")
            if re.search(r"issuer", leaf, re.I):
                env[ek] = claims["iss"] = "squadcode-sandbox"
            elif re.search(r"audience", leaf, re.I):
                env[ek] = claims["aud"] = "squadcode-sandbox"
            elif re.search(r"(BaseUrl|BaseAddress|Url|Uri|Endpoint)$", leaf):
                env.setdefault(ek, mock_url)
            elif re.search(r"secret|signingkey|jwtkey", leaf, re.I):
                env[ek] = secret
    return env, claims


def jwt_settings(back_root: str) -> dict:
    """{issuer, audience} from appsettings (used when the back validates them)."""
    out = {}
    for p in _walk(back_root, r"appsettings(\.Development)?\.json", 4):
        try:
            cfg = json.loads(re.sub(r"^\s*//.*$", "", _read(p), flags=re.M) or "{}")
        except ValueError as e:
            _log.debug("goal_run.appsettings_bad", error=type(e).__name__)
            continue
        for path, val in _flatten(cfg):
            leaf = (path[-1] if path else "").lower()
            if leaf in ("issuer", "validissuer") and val:
                out.setdefault("iss", str(val))
            if leaf in ("audience", "validaudience") and val:
                out.setdefault("aud", str(val))
    return out


def claim_names(back_root: str) -> list:
    names: list = []
    for p in _walk(back_root, r".+\.cs", 6):
        if re.search(r"test", os.path.relpath(p, back_root), re.I):
            continue
        for m in _CLAIM.finditer(_read(p)):
            n = m.group(1) or m.group(2)
            if n and n not in names:
                names.append(n)
    return names[:20]


def mint_jwt(secret: str, claims: dict) -> str:
    def b64(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    now = int(time.time())
    body = b64(json.dumps({"sub": "1", "iat": now, "nbf": now - 60, "exp": now + 3600,
                           **claims}).encode())
    sig = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{b64(sig)}"


def front_env_files(front_root: str) -> list:
    return [os.path.relpath(p, front_root) for p in
            glob.glob(os.path.join(front_root, "src", "environments", "environment*.ts"))]


def api_keys(text: str) -> dict:
    return {m.group(1): m.group(3) for m in _ENV_PROP.finditer(text or "")
            if _API_KEY.search(m.group(1)) and not _NOT_API_KEY.search(m.group(1))
            and (m.group(1).lower().endswith(("url", "uri", "base", "baseurl", "api", "endpoint"))
                 or "api" in m.group(1).lower())}


def prod_api_config(front_root: str) -> dict:
    """{file: {key: value}} of the API base URL(s) the PRODUCTION build uses."""
    out = {}
    for rel in front_env_files(front_root):
        base = os.path.basename(rel)
        if base in ("environment.ts", "environment.prod.ts", "environment.production.ts"):
            keys = api_keys(_read(os.path.join(front_root, rel)))
            if keys:
                out[rel] = keys
    for name in (".env.production", ".env"):
        txt = _read(os.path.join(front_root, name))
        keys = {k: v for k, v in re.findall(r"^\s*((?:VITE|REACT_APP)_\w*(?:API|URL)\w*)\s*=\s*(.*)$",
                                             txt, re.M)}
        if keys:
            out[name] = keys
    return out


def front_plan(front_root: str, framework: str, api_url: str) -> dict:
    """How to build the front against the sandbox back."""
    patches, env = [], {}
    if framework == "angular":
        for rel in front_env_files(front_root):
            for k in api_keys(_read(os.path.join(front_root, rel))):
                patches.append({"file": rel, "key": k, "value": api_url})
        build = "npx ng build --configuration development"
        try:
            ng = json.loads(_read(os.path.join(front_root, "angular.json")) or "{}")
            confs = next(iter((ng.get("projects") or {}).values()), {}).get(
                "architect", {}).get("build", {}).get("configurations", {})
            if "development" not in confs:
                build = "npx ng build"
        except (ValueError, AttributeError) as e:
            _log.debug("goal_run.angular_json_bad", error=type(e).__name__)
        return {"build": build, "patches": patches, "env": env, "dist": ""}
    for name in (".env", ".env.development", ".env.production", ".env.example"):
        for k in re.findall(r"^\s*((?:VITE|REACT_APP)_\w*(?:API|URL)\w*)\s*=", _read(
                os.path.join(front_root, name)), re.M):
            env[k] = api_url
    if not env:
        env["VITE_API_URL"] = api_url
        env["REACT_APP_API_URL"] = api_url
    return {"build": "npm run build", "patches": [], "env": env, "dist": ""}


def token_storage(front_root: str) -> Optional[dict]:
    """Where the front reads its auth token: {kind, key} or None."""
    consts: dict = {}
    hits = []
    for p in _walk(os.path.join(front_root, "src"), r".+\.(ts|tsx|js|jsx)", 8):
        if re.search(r"\.(spec|test)\.", p):
            continue
        t = _read(p)
        consts.update({m.group(1): m.group(3) for m in _CONST_STR.finditer(t)})
        hits += [(m.group(1), m.group(2)) for m in _STORAGE.finditer(t)]
    for kind, tok in hits:
        key = tok.strip("'\"") if tok[0] in "'\"" else consts.get(tok.split(".")[-1], "")
        if key and re.search(r"token|jwt|auth|access", key, re.I):
            return {"kind": kind, "key": key}
    return None


def front_routes(front_root: str, limit: int = 8) -> list:
    """Page paths the app declares (Angular routes / React Router), params -> 1."""
    paths: list = ["/"]
    for p in _walk(os.path.join(front_root, "src"), r".+\.(ts|tsx|js|jsx)", 8):
        if re.search(r"\.(spec|test)\.", p):
            continue
        t = _read(p)
        if "Routes" not in t and "<Route" not in t and "createBrowserRouter" not in t:
            continue
        for m in re.finditer(r"\bpath\s*[:=]\s*\{?\s*['\"]([^'\"]*)['\"]", t):
            raw = m.group(1)
            if "**" in raw or "*" == raw:
                continue
            path = "/" + re.sub(r":\w+", "1", raw.strip("/"))
            if re.search(r"login|logout|callback|auth", path, re.I):
                continue
            if path not in paths:
                paths.append(path)
    return paths[:limit]


__all__ = ["classify", "dotnet_env", "jwt_settings", "claim_names", "mint_jwt",
           "prod_api_config", "front_plan", "token_storage", "front_routes", "api_keys"]
