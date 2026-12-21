"""v2/journey/scrub.py — PURE config scrubbing for the throwaway local stack.

Exactly what worked by hand on Acme (acad-tv/mkconf.py), made general:
  * every connection string → the local throwaway database;
  * every secret-looking value (key / secret / password / token / api key /
    credentials / private key / connection) → "dummy";
  * every external URL → the dead proxy http://127.0.0.1:9 (and HTTP(S)_PROXY points
    there too, NO_PROXY = loopback only), so the stack can never reach production or
    a third party;
  * the JWT signing secret → a fresh local secret; issuer / audience → a local value
    the minted owner token carries;
  * harmless scalars (numbers, booleans, log levels, feature switches) are kept so the
    app starts the same way.
Never reads or returns a real secret value: the scrubbed output contains none of the
input's string values except allow-listed harmless ones.
"""
from __future__ import annotations

import re
from typing import Any

DEAD = "http://127.0.0.1:9"
LOCAL_ISS = "http://squad.local"
_SECRET_LEAF = re.compile(r"(?i)pass(word)?|secret|token|api_?key|private|credential|signing|cert|"
                          r"^key$|keyid|access_?key|client_?id|tenant_?id|account|dsn|webhook|salt|hash|"
                          r"pem|license|sid$|auth")
_HARMLESS_LEAF = re.compile(r"(?i)^(loglevel|default|microsoft.*|system.*|enabled|enable\w*|disable\w*|"
                            r"mode|region|culture|timezone|lang(uage)?|currency|"
                            r"max\w*|min\w*|timeout\w*|interval\w*|retries|retry\w*|port|count|size|limit)$")
_HARMLESS_VAL = re.compile(r"(?i)^(true|false|none|information|warning|error|debug|trace|critical|"
                           r"\*|[a-z]{2}(-[a-z]{2})?|\d+(\.\d+)?|us-[a-z]+-\d|eu-[a-z]+-\d|test|local|"
                           r"development|production|staging|"
                           r"\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?|"
                           r"\d{1,2}:\d{2}(:\d{2})?)$")   # dates / times are not secrets


def _leafname(path: list) -> str:
    return str(path[-1]) if path else ""


_PEM_PRIV = re.compile(r"-----BEGIN ((?:RSA |EC )?PRIVATE KEY)-----")


def throwaway_pem() -> str:
    """A FRESH throwaway RSA key in PKCS#8 PEM (never the project's key). Apps that parse a
    service-account key at startup (Firebase / Google credentials) crash on "dummy"; a
    well-formed key that signs nothing anyone trusts lets them start. "" if unavailable."""
    try:
        from cryptography.hazmat.primitives import serialization  # noqa: PLC0415
        from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: PLC0415
        k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        return k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                               serialization.NoEncryption()).decode()
    except Exception as e:  # noqa: BLE001 — no crypto lib: the value stays "dummy"
        import logging  # noqa: PLC0415
        logging.getLogger("squadcode.journey").warning("journey.pem_unavailable %s", type(e).__name__)
        return ""


def scrub_value(path: list, v: Any, *, conn: str, secret_path: tuple, secret: str,
                iss_paths: tuple, overrides: dict, pem: str = "") -> Any:
    key = ":".join(str(p) for p in path)
    if key in overrides:
        return overrides[key]
    if isinstance(v, dict):
        return {k: scrub_value(path + [k], x, conn=conn, secret_path=secret_path, secret=secret,
                               iss_paths=iss_paths, overrides=overrides, pem=pem) for k, x in v.items()}
    if isinstance(v, list):
        return [scrub_value(path + [str(i)], x, conn=conn, secret_path=secret_path, secret=secret,
                            iss_paths=iss_paths, overrides=overrides, pem=pem) for i, x in enumerate(v)]
    if isinstance(v, bool) or v is None or isinstance(v, (int, float)):
        return v
    s = str(v)
    top = str(path[0]) if path else ""
    if top.lower() == "connectionstrings":
        return conn
    if tuple(path) == secret_path:
        return secret
    if tuple(path) in iss_paths:
        return LOCAL_ISS
    if re.match(r"(?i)^[a-z][a-z0-9+.-]*://", s) or re.match(r"(?i)^www\.", s):
        return DEAD
    if s == "":
        return ""
    if pem and _PEM_PRIV.search(s):      # a private key → a throwaway key of the same format
        return pem
    leaf = _leafname(path)
    if top.lower() == "logging":
        return s
    if _SECRET_LEAF.search(leaf):
        return "dummy"
    if _HARMLESS_LEAF.match(leaf) or _HARMLESS_VAL.match(s):
        return s
    return "dummy"


def scrub_settings(settings: dict, *, conn: str, secret_key: str = "", secret: str = "",
                   issuer_key: str = "", audience_key: str = "", overrides: dict | None = None,
                   pem: str = "") -> dict:
    """appsettings-like dict → scrubbed dict (pure). secret_key etc. are ':'-paths.
    pem = a throwaway private key (throwaway_pem()) that replaces every PEM private key."""
    sp = tuple(secret_key.split(":")) if secret_key else ()
    iss = tuple(tuple(k.split(":")) for k in (issuer_key, audience_key) if k)
    out = scrub_value([], settings or {}, conn=conn, secret_path=sp, secret=secret, iss_paths=iss,
                      overrides=dict(overrides or {}), pem=pem)
    # keys the code reads but the file lacks (e.g. the JWT secret moved to env) → set them
    for path, val in ((sp, secret),) + tuple((p, LOCAL_ISS) for p in iss):
        if not path:
            continue
        d = out
        for k in path[:-1]:
            d = d.setdefault(k, {}) if isinstance(d.get(k, {}), dict) else d
        if isinstance(d, dict):
            d[path[-1]] = val
    return out


def dotnet_env(*, conn_key: str, conn: str, secret_key: str, secret: str, issuer_key: str = "",
               audience_key: str = "", port: int, environment: str = "SquadLocal") -> dict:
    """Process env for an ASP.NET Core back (env beats appsettings): local DB, local JWT,
    dead proxy for every outbound call, no metadata service, an environment name that has
    no appsettings.<env>.json (so Production/Development overrides never load)."""
    env = {"ASPNETCORE_ENVIRONMENT": environment, "DOTNET_ENVIRONMENT": environment,
           "ASPNETCORE_URLS": f"http://127.0.0.1:{port}",
           f"ConnectionStrings__{conn_key or 'DefaultConnection'}": conn,
           "DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1",
           "AWS_EC2_METADATA_DISABLED": "true", "AWS_ACCESS_KEY_ID": "dummy", "AWS_SECRET_ACCESS_KEY": "dummy",
           **proxy_env()}
    if secret_key:
        env[secret_key.replace(":", "__")] = secret
    for k in (issuer_key, audience_key):
        if k:
            env[k.replace(":", "__")] = LOCAL_ISS
    return env


def proxy_env() -> dict:
    """Outbound network blocked: every HTTP(S) client honouring the proxy variables goes to
    a closed port; only loopback (the local stack itself) is reachable."""
    return {"HTTPS_PROXY": DEAD, "HTTP_PROXY": DEAD, "https_proxy": DEAD, "http_proxy": DEAD,
            "ALL_PROXY": DEAD, "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}


def leaked(original: Any, scrubbed: Any, allow: tuple = ()) -> list:
    """PURE safety check: string values of the original that survive in the scrubbed copy
    and are not harmless — must be [] before anything starts."""
    orig = set()

    def walk(v, path=()):
        if isinstance(v, dict):
            for k, x in v.items():
                walk(x, path + (k,))
        elif isinstance(v, list):
            for x in v:
                walk(x, path)
        elif isinstance(v, str) and len(v) >= 8 and not _HARMLESS_VAL.match(v) and str(path[:1]).lower() != "('logging',)":
            orig.add(v)
    walk(original)
    out = []

    def walk2(v):
        if isinstance(v, dict):
            for x in v.values():
                walk2(x)
        elif isinstance(v, list):
            for x in v:
                walk2(x)
        elif isinstance(v, str) and v in orig and v not in allow:
            out.append(v[:6] + "…")
    walk2(scrubbed)
    return out


__all__ = ["throwaway_pem", "scrub_settings", "dotnet_env", "proxy_env", "leaked", "DEAD", "LOCAL_ISS"]
