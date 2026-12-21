"""v2/topology.py — the deployment-topology SUBSTRATE (S3.0, the fundamental-fix
S3 foundation). PURE extraction: from what Squad already has — the URLs the
tenant sends + the connected repos' config — derive each project's deployment
ORIGINS and their ROLE (frontend / api / auth), so the diagnosis phase can later
reason about cross-origin / CORS / iframe / redirect bugs that are INVISIBLE in
any single repo (the SCORM class: the SPA on one origin, the content/API on
another → window.parent.API SecurityError → nothing tracked).

This module is deliberately PURE + I/O-free (config file contents are injected),
so it is unit-tested without a repo, a DB, or the network. Persistence (into the
existing `projects.settings` JSONB under `deployment_topology`), the live
populate hook, and DNS/pinned-IP enrichment are separate slices (S3.0b) — this
one just proves the extraction against the real SCORM shapes. Everything is
best-effort and never raises; an empty result simply means "no topology known"
and the diagnosis phase degrades to today's behaviour.

Design note (from the adversarial review): mined origins are NOT ground truth —
every origin carries a `confidence` and a `confirmed` flag (set later by DNS
enrichment). A URL the tenant OPENS in a browser is the single most reliable
frontend signal, so it wins.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from observability.logging import get_logger

_log = get_logger("squadcode.topology")

FRONTEND = "frontend"
API = "api"
AUTH = "auth"
UNKNOWN = "unknown"

# Never treat these as real deployment origins (pollution guard).
_JUNK_HOST = re.compile(
    r"(^|\.)(localhost|127\.0\.0\.1|0\.0\.0\.0|example\.(com|org)|"
    r"test|invalid|local)$", re.IGNORECASE)
# Config files found under these path segments are fixtures, not deploy config.
_JUNK_PATH = re.compile(r"(^|/)(test|tests|spec|specs|__mocks__|fixtures?|e2e|node_modules)/",
                        re.IGNORECASE)
# Content/share hosts a tenant PASTES as references — never THEIR deployment
# origin. (Measured 2026-08-02: without this, chatgpt.com / docs.google.com from
# pasted links were mislabeled the tenant's `frontend`.)
_CONTENT_HOST = re.compile(
    r"(^|\.)(chatgpt\.com|chat\.openai\.com|openai\.com|docs\.google\.com|"
    r"drive\.google\.com|sheets\.google\.com|github\.com|gist\.github\.com|"
    r"notion\.so|notion\.site|medium\.com|youtube\.com|youtu\.be|loom\.com|"
    r"figma\.com|dropbox\.com|pastebin\.com|stackoverflow\.com)$", re.IGNORECASE)
# Note the trailing `|` exclusion: Slack sends links as `<url|label>` — stop the
# URL at the pipe so the label never leaks into the origin.
_URL_RE = re.compile(r"https?://[^\s\"'`,<>)\]}|]+")


@dataclass
class TopologyOrigin:
    url: str                       # normalized scheme://host[:port]
    role: str = UNKNOWN            # frontend | api | auth | unknown
    infra: str = ""               # cloudfront | cloudflare | vercel | "" (DNS later)
    source: str = ""              # tenant_url | domain_urls | repo:<file>:<key>
    confidence: float = 0.5
    confirmed: bool = False        # set by DNS/header enrichment (S3.0b)


def normalize_origin(url: str) -> str:
    """scheme://host[:port], lowercased host, no path/query. '' if unparseable."""
    try:
        p = urlsplit(url.strip())
        if p.scheme not in ("http", "https") or not p.hostname:
            return ""
        host = p.hostname.lower()
        if _JUNK_HOST.search(host) or _CONTENT_HOST.search(host):
            return ""
        port = f":{p.port}" if p.port and p.port not in (80, 443) else ""
        return f"{p.scheme}://{host}{port}"
    except Exception as e:  # noqa: BLE001
        _log.debug("topology_normalize_failed", url=str(url)[:80], error=str(e)[:80])
        return ""


def _host_role_hint(url: str) -> str:
    """Cheap role guess from the host/path: api./v1./.../api/... → api; auth. → auth."""
    try:
        p = urlsplit(url)
        host = (p.hostname or "").lower()
        first = host.split(".", 1)[0]
        if first in ("api", "v1", "v2", "backend", "b2bservice", "b2b") or "/api/" in (p.path or ""):
            return API
        if first in ("auth", "a1", "sso", "login", "accounts"):
            return AUTH
    except Exception as e:  # noqa: BLE001
        _log.debug("topology_role_hint_failed", error=str(e)[:80])
    return ""


def origins_from_tenant_urls(urls: list[str]) -> list[TopologyOrigin]:
    """URLs the tenant SENDS/opens — the most reliable FRONTEND signal (what let
    the human know the SPA host with no repo). An api-looking host → api instead."""
    out: list[TopologyOrigin] = []
    seen: set[str] = set()
    for u in urls or []:
        for raw in _URL_RE.findall(str(u)):
            norm = normalize_origin(raw)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            role = _host_role_hint(raw) or FRONTEND
            out.append(TopologyOrigin(
                url=norm, role=role, source="tenant_url",
                confidence=0.9 if role == FRONTEND else 0.7))
    return out


# key -> role for frontend env/config files (apiUrl points AT the api, etc.)
_ENV_KEY_ROLE = [
    (re.compile(r"(api[_-]?base[_-]?url|apiurl|api_url|backend[_-]?url)", re.I), API),
    (re.compile(r"(auth[_-]?url|authurl|sso[_-]?url|accounts[_-]?url)", re.I), AUTH),
    (re.compile(r"(home[_-]?url|homeurl|site[_-]?url|app[_-]?url|domain)", re.I), FRONTEND),
]
_ENV_LINE = re.compile(r"""['"]?([A-Za-z0-9_]{2,40})['"]?\s*[:=]\s*['"`]?(https?://[^\s'"`,;]+)""")
_WITH_ORIGINS = re.compile(r"WithOrigins\s*\(([^)]*)\)", re.I)


def origins_from_repo_configs(files: dict[str, str]) -> list[TopologyOrigin]:
    """Deterministic origins from connected-repo config. `files` maps a repo path
    to its text. Handles: frontend env (environment*.ts / .env) key→role; .NET
    `AddCors(...WithOrigins(...))` (the backend NAMES its allowed frontends — free
    topology); CNAME (frontend). Fixture paths + junk hosts are skipped."""
    out: list[TopologyOrigin] = []
    seen: set[tuple[str, str]] = set()

    def add(url: str, role: str, src: str, conf: float) -> None:
        norm = normalize_origin(url)
        if not norm:
            return
        key = (norm, role)
        if key in seen:
            return
        seen.add(key)
        out.append(TopologyOrigin(url=norm, role=role, source=src, confidence=conf))

    for path, text in (files or {}).items():
        if not text or _JUNK_PATH.search("/" + str(path)):
            continue
        low = str(path).lower()
        base = path.rsplit("/", 1)[-1].lower()

        # CORS allow-lists in .NET Program.cs / Startup.cs → those are FRONTENDS
        if base.endswith((".cs",)) or "program" in base or "startup" in base:
            for m in _WITH_ORIGINS.finditer(text):
                for u in _URL_RE.findall(m.group(1)):
                    add(u, FRONTEND, f"repo:{path}:WithOrigins", 0.8)

        # frontend env config: key → role
        if base.startswith((".env", "environment")) or base.endswith(
                (".env", "environment.ts", "environment.prod.ts")) or "environment" in base:
            for mm in _ENV_LINE.finditer(text):
                key, url = mm.group(1), mm.group(2)
                role = UNKNOWN
                for rx, r in _ENV_KEY_ROLE:
                    if rx.search(key):
                        role = r
                        break
                if role == UNKNOWN:
                    role = _host_role_hint(url) or UNKNOWN
                add(url, role, f"repo:{path}:{key}", 0.75 if role != UNKNOWN else 0.5)

        # CNAME → the frontend custom domain
        if base == "cname":
            dom = text.strip().splitlines()[0].strip() if text.strip() else ""
            if dom and "." in dom:
                add("https://" + dom, FRONTEND, f"repo:{path}:CNAME", 0.7)

    return out


def merge_origins(*lists: list[TopologyOrigin]) -> list[TopologyOrigin]:
    """Dedup by normalized origin; keep the HIGHEST-confidence role per origin,
    but never let a low-confidence 'unknown' shadow a real role."""
    best: dict[str, TopologyOrigin] = {}
    for lst in lists:
        for o in lst or []:
            cur = best.get(o.url)
            if cur is None:
                best[o.url] = o
                continue
            # prefer a known role over unknown; then higher confidence
            cur_known = cur.role != UNKNOWN
            new_known = o.role != UNKNOWN
            if (new_known and not cur_known) or (
                    new_known == cur_known and o.confidence > cur.confidence):
                best[o.url] = o
    return sorted(best.values(), key=lambda o: (-o.confidence, o.url))


def build_topology(
    *,
    tenant_urls: list[str] | None = None,
    domain_urls: list[str] | None = None,
    repo_files: dict[str, str] | None = None,
) -> dict:
    """Assemble the substrate JSON from all available sources. Pure; returns
    {"origins":[...], "version":1}. Empty origins = nothing known (safe)."""
    dom = [TopologyOrigin(url=normalize_origin(u) or "", role=UNKNOWN,
                          source="domain_urls", confidence=0.6)
           for u in (domain_urls or []) if normalize_origin(u)]
    merged = merge_origins(
        origins_from_tenant_urls(tenant_urls or []),
        dom,
        origins_from_repo_configs(repo_files or {}),
    )
    return {
        "version": 1,
        "origins": [
            {"url": o.url, "role": o.role, "infra": o.infra, "source": o.source,
             "confidence": round(o.confidence, 2), "confirmed": o.confirmed}
            for o in merged
        ],
    }


# ── S3.0b: collect config from a checkout + persist + shadow populate ─────────

# Basenames whose CONTENT names deployment origins (frontend env, .NET CORS, CDN).
_CONFIG_NAME = re.compile(
    r"^(environment(\.[\w-]+)*\.ts|\.env(\.[\w-]+)?|program\.cs|startup\.cs|"
    r"appsettings(\.[\w-]+)?\.json|cname|vercel\.json|netlify\.toml)$", re.IGNORECASE)
_SKIP_DIR = {"node_modules", ".git", "dist", "build", "bin", "obj", ".angular",
             "coverage", "__pycache__"}


def collect_config_files(root: str, *, limit: int = 250, max_bytes: int = 20000) -> dict:
    """Walk a repo checkout and return {relpath: text} for the config files that
    NAME deployment origins. Best-effort; {} on any failure. Skips vendor/build
    dirs and fixture paths (the extractor also guards). Bounded by `limit`."""
    out: dict[str, str] = {}
    if not root or not os.path.isdir(root):
        return out
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIR]
            for fn in filenames:
                if not _CONFIG_NAME.match(fn):
                    continue
                rel = os.path.relpath(os.path.join(dirpath, fn), root)
                if _JUNK_PATH.search("/" + rel):
                    continue
                try:
                    with open(os.path.join(dirpath, fn), encoding="utf-8",
                              errors="ignore") as fh:
                        out[rel] = fh.read(max_bytes)
                except Exception as e:  # noqa: BLE001
                    _log.debug("topology_read_skip", file=rel[:80], error=str(e)[:60])
                if len(out) >= limit:
                    return out
    except Exception as e:  # noqa: BLE001
        _log.debug("topology_walk_failed", root=str(root)[:80], error=str(e)[:80])
    return out


def load_topology(project_id: str) -> dict:
    """Read the persisted substrate from projects.settings.deployment_topology.
    {} when absent or on any failure."""
    try:
        import db  # noqa: PLC0415
        proj = db.get_project(project_id) or {}
        return ((proj.get("settings") or {}).get("deployment_topology")) or {}
    except Exception as e:  # noqa: BLE001
        _log.debug("topology_load_failed", project=project_id[:20], error=str(e)[:100])
        return {}


def persist_topology(project_id: str, topo: dict) -> bool:
    """Merge the substrate into projects.settings (no schema change — settings is
    an existing JSONB column, inert when unread). Best-effort; False on failure."""
    try:
        import db  # noqa: PLC0415
        proj = db.get_project(project_id) or {}
        settings = dict(proj.get("settings") or {})
        settings["deployment_topology"] = topo
        db.update_project(project_id, {"settings": settings})
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("topology_persist_failed", project=project_id[:20], error=str(e)[:120])
        return False


def populate(project_id: str, *, tenant_urls: list[str] | None = None,
             checkout_path: str = "", tenant_id: str = "") -> dict:
    """SHADOW populate: build the substrate from tenant URLs + the checkout config
    + the project's domain_urls, persist it, and log `topology.discovered`. Gated
 + never raises. Returns the topology ({} when gated
    off or on failure). Nothing reads the result yet (S3.2+ will)."""
    try:
        import db  # noqa: PLC0415
        proj = db.get_project(project_id) or {}
        domain_urls = proj.get("domain_urls") or []
        repo_files = collect_config_files(checkout_path) if checkout_path else {}
        topo = build_topology(tenant_urls=tenant_urls or [],
                              domain_urls=domain_urls, repo_files=repo_files)
        persist_topology(project_id, topo)
        roles = {}
        for o in topo.get("origins", []):
            roles[o["role"]] = roles.get(o["role"], 0) + 1
        _log.info("topology.discovered", project=project_id[:20],
                  origins=len(topo.get("origins", [])), roles=roles,
                  config_files=len(repo_files))
        return topo
    except Exception as e:  # noqa: BLE001
        _log.warning("topology_populate_failed", project=project_id[:20],
                     error=f"{type(e).__name__}: {str(e)[:120]}")
        return {}
