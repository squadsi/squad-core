"""initiatives/stacks.py — the tech stack of the tenant's existing systems,
read from the code index (atlas project_atlas). Owner run 2026-10-26: a plan
silently assumed NestJS + PostgreSQL for a new backend while every existing
system is C# .NET / Python on SQL Server — the plan's architecture questions
and the kickoff's stack question now SHOW what already exists:

    "Acme Backend V1: C# .NET on SQL Server; Acme Python Backend V2:
     Python (Django) on SQL Server; Acme Main App: TypeScript (Angular)"

summarize() is PURE (unit-tested); detect_repo() does a few bounded,
tenant-scoped reads and never raises.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

_STMT_TIMEOUT = "3s"
_CACHE_TTL_S = 3600
_cache: dict = {}  # (tenant_id, project_id) -> (expires_at, result)

_EXT_LANG = {"cs": "C#", "py": "Python", "ts": "TypeScript", "tsx": "TypeScript",
             "js": "JavaScript", "jsx": "JavaScript", "java": "Java", "kt": "Kotlin",
             "go": "Go", "rb": "Ruby", "php": "PHP", "rs": "Rust", "swift": "Swift",
             "dart": "Dart", "scala": "Scala", "vb": "VB.NET"}

# (label, manifest/file path regex, term regex in names/signatures/attrs)
_FRAMEWORKS = (
    ("NestJS", r"(^|/)nest-cli\.json$", r"NestFactory|@nestjs/"),
    ("Angular", r"(^|/)angular\.json$", None),
    ("ASP.NET Core", r"(^|/)appsettings(\.[A-Za-z]+)?\.json$", r"WebApplication\.CreateBuilder"),
    (".NET", r"\.(csproj|sln)$", None),
    ("Django", r"(^|/)manage\.py$", r"django|models\.Model"),
    ("FastAPI", None, r"FastAPI\(|from fastapi"),
    ("Flask", None, r"Flask\(__name__\)|from flask"),
    ("Spring", r"(^|/)pom\.xml$", r"@SpringBootApplication"),
    ("Next.js", r"(^|/)next\.config\.(js|mjs|ts)$", None),
    ("React", None, r"from 'react'|from \"react\""),
    ("Express", None, r"express\(\)"),
    ("Laravel", r"(^|/)artisan$", None),
    ("Rails", r"(^|/)Gemfile$", r"ActiveRecord::Base"),
)

_FW_LANG = {"NestJS": "TypeScript", "Angular": "TypeScript", "Next.js": "TypeScript",
            "React": "JavaScript", "Express": "JavaScript", "ASP.NET Core": "C#", ".NET": "C#",
            "Django": "Python", "FastAPI": "Python", "Flask": "Python", "Spring": "Java",
            "Laravel": "PHP", "Rails": "Ruby"}

_DATABASES = (
    ("SQL Server", r"sql_server|mssql|UseSqlServer|SqlClient|nvarchar|GETDATE\(|pyodbc|"
                   r"Initial Catalog|TrustServerCertificate"),
    ("PostgreSQL", r"postgres|Npgsql|psycopg|UseNpgsql"),
    ("MySQL", r"mysql|UseMySql|pymysql|mariadb"),
    ("MongoDB", r"mongodb|mongoose|MongoClient"),
    ("SQLite", r"sqlite"),
    ("Oracle", r"oracle|cx_Oracle"),
    ("DynamoDB", r"dynamodb"),
)


def summarize(name: str, *, exts: dict, paths: Iterable[str] = (), hits: Optional[dict] = None,
              orms: Iterable[str] = ()) -> dict:
    """PURE: {name, language, framework, database, label} from atlas numbers.
    exts = {extension: file count}; paths = manifest-ish file paths; hits =
    {term label: count} for framework/database terms; orms = db_table attrs orm."""
    hits = hits or {}
    langs: dict = {}
    for ext, n in (exts or {}).items():
        lang = _EXT_LANG.get(str(ext or "").lower())
        if lang:
            langs[lang] = langs.get(lang, 0) + int(n or 0)
    language = max(langs, key=lambda k: langs[k]) if langs else ""
    files = sum(int(n or 0) for n in (exts or {}).values())
    paths = list(paths or [])
    fws: list = []
    orms = {str(o or "").lower() for o in orms or []}
    for label, prx, trx in _FRAMEWORKS:
        hit = bool(prx and any(re.search(prx, p or "", re.I) for p in paths))
        hit = hit or bool(trx and hits.get(f"fw:{label}"))
        if label == "Django" and "django" in orms:
            hit = True
        if hit and label not in fws:
            fws.append(label)
    if "ASP.NET Core" in fws and ".NET" in fws:
        fws.remove(".NET")
    if not language and fws:
        # 2026-10-26: a skeleton repo (nest-cli.json + a README) has no code
        # files yet — its manifest still says what it is
        language = _FW_LANG.get(fws[0], "")
    if language != "C#":
        fws = [f for f in fws if f not in ("ASP.NET Core", ".NET")]
    if language not in ("TypeScript", "JavaScript"):
        fws = [f for f in fws if f not in ("NestJS", "Angular", "Next.js", "React", "Express")]
    if language != "Python":
        fws = [f for f in fws if f not in ("Django", "FastAPI", "Flask")]
    dbs = sorted((label for label, _rx in _DATABASES if hits.get(f"db:{label}")),
                 key=lambda lb: -int(hits.get(f"db:{lb}") or 0))
    database = dbs[0] if dbs else ""
    lang_label = "C# .NET" if language == "C#" else language
    fw = ", ".join(f for f in fws if f != ".NET")
    label = name + ": " + (lang_label or "unknown stack")
    if fw:
        label += f" ({fw})"
    if database:
        label += f" on {database}"
    return {"name": name, "language": lang_label, "framework": fw, "database": database,
            "label": label, "files": files, "known": bool(lang_label)}


def detect_repo(tenant_id: str, project_id: str, name: str) -> Optional[dict]:
    """One repo's stack from the code index (cached 1 h per process). None when
    not indexed / on error."""
    if not tenant_id or not project_id:
        return None
    import time  # noqa: PLC0415
    hit = _cache.get((tenant_id, project_id))
    if hit and hit[0] > time.time():
        return hit[1]
    res = _detect_repo(tenant_id, project_id, name)
    if res is not None:
        _cache[(tenant_id, project_id)] = (time.time() + _CACHE_TTL_S, res)
    return res


def _detect_repo(tenant_id: str, project_id: str, name: str) -> Optional[dict]:
    try:
        from atlas.db import tenant_cursor  # noqa: PLC0415
        with tenant_cursor(tenant_id) as cur:
            cur.execute(f"SET LOCAL statement_timeout = '{_STMT_TIMEOUT}'")
            cur.execute("SELECT lower(substring(file_path from '\\.([A-Za-z0-9]+)$')) AS e, "
                        "COUNT(DISTINCT file_path) AS n FROM project_atlas WHERE tenant_id = %s "
                        "AND project_id = %s GROUP BY 1", (tenant_id, project_id))
            exts = {r["e"]: int(r["n"]) for r in cur.fetchall() or [] if r.get("e")}
            if not exts:
                return None
            cur.execute("SELECT DISTINCT file_path FROM project_atlas WHERE tenant_id = %s AND "
                        "project_id = %s AND file_path ~* %s LIMIT 60",
                        (tenant_id, project_id,
                         r"(nest-cli\.json|angular\.json|appsettings[^/]*\.json|\.csproj|\.sln|"
                         r"manage\.py|pom\.xml|next\.config\.|artisan|Gemfile)$"))
            paths = [r["file_path"] for r in cur.fetchall() or []]
            cur.execute("SELECT DISTINCT attrs_json->>'orm' AS orm FROM project_atlas WHERE "
                        "tenant_id = %s AND project_id = %s AND kind = 'db_table' LIMIT 5",
                        (tenant_id, project_id))
            orms = [r["orm"] for r in cur.fetchall() or [] if r.get("orm")]
            hits: dict = {}
            terms = [(f"fw:{lb}", trx) for lb, _p, trx in _FRAMEWORKS if trx] + \
                    [(f"db:{lb}", rx) for lb, rx in _DATABASES]
            for key, rx in terms:
                cur.execute("SELECT COUNT(*) AS n FROM (SELECT 1 FROM project_atlas WHERE "
                            "tenant_id = %s AND project_id = %s AND (name ~* %s OR "
                            "signature ~* %s OR file_path ~* %s) LIMIT 30) x",
                            (tenant_id, project_id, rx, rx, rx))
                n = int((cur.fetchone() or {}).get("n") or 0)
                if n:
                    hits[key] = n
        return summarize(name, exts=exts, paths=paths, hits=hits, orms=orms)
    except Exception as e:
        log.warning("stacks_detect_failed", tenant_id=tenant_id, project_id=project_id,
                    error=str(e)[:200])
        return None


def unknown(name: str, *, files: int = 0, framework: str = "") -> dict:
    """A linked repo the code index can't tell the stack of (owner 2026-10-26:
    shown as 'stack unknown', never silently left out). PURE."""
    return {"name": name, "language": "", "framework": framework, "database": "",
            "label": f"{name}: stack unknown", "files": int(files or 0), "known": False}


def for_initiative(tenant_id: str, initiative_id: str, *, limit: int = 10) -> list:
    """Stacks of the project's linked repos (targets first, then read-only
    context) — EVERY linked repo, an unindexed / nearly empty one as 'stack
    unknown' (2026-10-26: FunnelsBack + Funnels Front were dropped from the
    architecture card). The whole workspace (indexed repos only) when none
    are linked. Each entry carries project_id + role."""
    try:
        from initiatives import store  # noqa: PLC0415
        names = {r["project_id"]: r["name"] for r in store.tenant_repos(tenant_id)}
        linked = [(r["project_id"], r.get("role") or "target", r.get("repo_name") or "")
                  for r in store.initiative_repos(tenant_id, initiative_id, role=None)
                  if r.get("project_id")]
        linked.sort(key=lambda x: 0 if x[1] == "target" else 1)
    except Exception as e:
        log.warning("stacks_repos_failed", initiative_id=initiative_id, error=str(e)[:200])
        return []
    out = []
    if linked:
        for pid, role, rname in linked[:limit]:
            name = names.get(pid) or rname or pid
            s = detect_repo(tenant_id, pid, name)
            s = dict(s) if s and s.get("language") else unknown(
                name, files=(s or {}).get("files") or 0, framework=(s or {}).get("framework") or "")
            out.append({**s, "project_id": pid, "role": role})
        return out
    for pid in list(names)[:limit * 2]:
        s = detect_repo(tenant_id, pid, names.get(pid) or pid)
        if s and s.get("language"):
            out.append({**s, "project_id": pid, "role": ""})
        if len(out) >= limit:
            break
    return out


def line(stacks: list) -> str:
    """'Backend V1: C# .NET on SQL Server; AI Project: C# .NET; FunnelsBack:
    stack unknown' ('' when none)."""
    return "; ".join(s["label"] for s in stacks or [] if s.get("label"))
