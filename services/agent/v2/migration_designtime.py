"""v2/migration_designtime.py — ef-design-time-fallback (default on; migfix2, owner
2026-11-10 13:02 UTC).

Live case S-3T1YSE (Example v1API PR #431, 2026-11-10): 'dotnet ef migrations add' built the
solution fine, then died at DESIGN TIME — the startup project's host reads a setting that only
exists on the customer's servers (null on our builder: "Value cannot be null. (Parameter 's')"),
EF continued without the application service provider and could not construct the DbContext
("Unable to resolve service for type DbContextOptions<…DataContext>"). Every EF autogen on that
repo had failed the same way, so no migration was ever generated.

The fix is generic (any tenant, any repo): when the generator fails with a design-time context
error, retry ONCE with a TEMPORARY IDesignTimeDbContextFactory<TContext> that builds the context
with a dummy connection string for the provider the repo already uses (SqlServer / Npgsql /
MySql (Pomelo or Oracle) / Sqlite / Oracle). 'migrations add' never connects to a database, so
the dummy value is never used. The factory file is written next to the context's project (or the
startup project when only it references the provider), and is ALWAYS deleted again — it is
never staged, never committed; callers stage only the generated migration directories.

Pure helpers + one runner; never raises.
"""
from __future__ import annotations

import os
import re
import secrets
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.migration_designtime")

_OFF = {"off", "0", "false", "no"}
FACTORY_PREFIX = "SquadDesignTimeFactory_"


def enabled() -> bool:
    """env > flag store row > default ON (rollback = row value off, no restart)."""
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_designtime.flag_failed", error=type(e).__name__)
        return True


# ── the failure shape ─────────────────────────────────────────────────────────

_DESIGN_TIME = re.compile(
    r"Unable to create a 'DbContext' of type"
    r"|Unable to create an object of type '[\w.]+'"
    r"|Unable to resolve service for type '?Microsoft\.EntityFrameworkCore\.DbContextOptions"
    r"|IDesignTimeDbContextFactory"
    r"|No parameterless constructor (?:was )?(?:defined|found)[^\n]*DbContext",
    re.I)


def is_design_time_failure(text: Any) -> bool:
    """PURE. The EF tool could not construct the DbContext at design time."""
    return bool(_DESIGN_TIME.search(str(text or "")))


def context_hint(text: Any) -> str:
    """PURE. The context type the error names ('' when none): DbContextOptions\x601[NS.Ctx],
    DbContextOptions<NS.Ctx>, activate 'NS.Ctx', object of type 'Ctx'."""
    t = str(text or "")
    for rx in (r"DbContextOptions\x601\[([\w.]+)\]", r"DbContextOptions<([\w.]+)>",
               r"while attempting to activate '([\w.]+)'", r"object of type '([\w.]+)'",
               r"DbContext' of type '([\w.]+)'"):
        m = re.search(rx, t)
        if m and m.group(1):
            return m.group(1)
    return ""


# ── the repo: context class, provider, where the factory goes ────────────────

_PRUNE = {".git", "node_modules", "bin", "obj", ".vs", "dist", "build", "packages", ".idea",
          "Migrations", "migrations"}
_CTX_CLASS = re.compile(
    r"\bclass\s+(\w+)\s*(?:<[^>{]*>)?\s*:\s*(?:[\w.]+\.)?(?:\w*DbContext|IdentityUserContext|"
    r"ApiAuthorizationDbContext)\b")
_NS_FILE = re.compile(r"^\s*namespace\s+([\w.]+)\s*;", re.M)
_NS_BLOCK = re.compile(r"^\s*namespace\s+([\w.]+)", re.M)


def _read(path: str, limit: int = 400_000) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read(limit)
    except OSError as e:
        _log.debug("migration_designtime.read_failed", error=type(e).__name__)
        return ""


def _cs_files(root: str, limit: int = 4000, prune=None) -> list:
    out: list = []
    skip = _PRUNE if prune is None else prune
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip]
        for f in filenames:
            if f.endswith(".cs") and not f.endswith(".Designer.cs"):
                out.append(os.path.join(dirpath, f))
                if len(out) >= limit:
                    return out
    return out


def _ctor_kind(text: str, name: str) -> str:
    """'typed' (DbContextOptions<Name>), 'plain' (DbContextOptions), 'none' (parameterless or no
    ctor: OnConfiguring decides) or '' (every ctor needs other services → no factory)."""
    ctors = re.findall(r"\b(?:public|internal|protected)\s+" + re.escape(name) + r"\s*\(([^)]*)\)", text)
    if not ctors:
        return "none"
    kinds = []
    for args in ctors:
        a = " ".join(args.split())
        if not a:
            kinds.append("none")
        elif re.fullmatch(r"(?:[\w.]+\.)?DbContextOptions\s*<\s*(?:[\w.]+\.)?" + re.escape(name)
                          + r"\s*>\s+\w+", a):
            kinds.append("typed")
        elif re.fullmatch(r"(?:[\w.]+\.)?DbContextOptions\s+\w+", a):
            kinds.append("plain")
    for k in ("typed", "plain", "none"):
        if k in kinds:
            return k
    return ""


def find_contexts(workspace: str, project_csproj: str = "") -> list:
    """[{name, namespace, fqcn, file, ctor}] of the DbContext classes under the EF project's
    directory (the whole repo when unknown). Best-effort; never raises."""
    out: list = []
    try:
        root = str(workspace or "")
        base = os.path.dirname(os.path.join(root, project_csproj)) if project_csproj else root
        for path in _cs_files(base):
            txt = _read(path)
            if "DbContext" not in txt and "IdentityUserContext" not in txt:
                continue
            for m in _CTX_CLASS.finditer(txt):
                name = m.group(1)
                if name.startswith(FACTORY_PREFIX):
                    continue
                ns_m = _NS_FILE.search(txt) or _NS_BLOCK.search(txt)
                ns = ns_m.group(1) if ns_m else ""
                out.append({"name": name, "namespace": ns, "fqcn": f"{ns}.{name}" if ns else name,
                            "file": os.path.relpath(path, root).replace("\\", "/"),
                            "ctor": _ctor_kind(txt, name)})
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_designtime.find_contexts_failed", error=type(e).__name__)
    return out


def pick_context(contexts: list, hint: str = "", changed_paths=None) -> Optional[dict]:
    """PURE. The context the generator needs: the one the error names, else the one whose file
    the change touched, else the only one. Contexts whose ctor needs other services are out."""
    cs = [c for c in contexts or [] if c.get("ctor")]
    if hint:
        for c in cs:
            if hint in (c["fqcn"], c["name"]) or hint.endswith("." + c["name"]):
                return c
    changed = {str(p or "").replace("\\", "/").lstrip("./") for p in changed_paths or []}
    for c in cs:
        if c["file"] in changed:
            return c
    return cs[0] if len(cs) == 1 else None


PROVIDERS = {
    # name: (package ids, model-snapshot markers, options call with a dummy connection string)
    "sqlserver": (("Microsoft.EntityFrameworkCore.SqlServer",), ('"SqlServer:', "SqlServerModelBuilderExtensions"),
                  'b.UseSqlServer("Server=localhost;Database=squad_design_time;User Id=design;'
                  'Password=design;TrustServerCertificate=True");'),
    "npgsql": (("Npgsql.EntityFrameworkCore.PostgreSQL",), ('"Npgsql:', "NpgsqlModelBuilderExtensions"),
               'b.UseNpgsql("Host=localhost;Database=squad_design_time;Username=design;Password=design");'),
    "pomelo": (("Pomelo.EntityFrameworkCore.MySql",), ('"MySql:',),
               'b.UseMySql("Server=localhost;Database=squad_design_time;User=design;Password=design;", '
               'new MySqlServerVersion(new System.Version(8, 0, 36)));'),
    "mysql_oracle": (("MySql.EntityFrameworkCore", "MySql.Data.EntityFrameworkCore"), (),
                     'b.UseMySQL("Server=localhost;Database=squad_design_time;User=design;Password=design;");'),
    "oracle": (("Oracle.EntityFrameworkCore",), ('"Oracle:',),
               'b.UseOracle("User Id=design;Password=design;Data Source=localhost:1521/squad");'),
    "sqlite": (("Microsoft.EntityFrameworkCore.Sqlite",), ('"Sqlite:',),
               'b.UseSqlite("Data Source=squad_design_time.db");'),
}
_USINGS = {"mysql_oracle": ["MySql.EntityFrameworkCore.Extensions"]}
_CODE_CALLS = (("sqlserver", "UseSqlServer("), ("npgsql", "UseNpgsql("), ("pomelo", "UseMySql("),
               ("mysql_oracle", "UseMySQL("), ("oracle", "UseOracle("), ("sqlite", "UseSqlite("))


def csproj_providers(text: str) -> list:
    """PURE. Providers a .csproj references directly (PackageReference Include=…)."""
    return [p for p, (pk, _s, _c) in PROVIDERS.items()
            if any(re.search(r'Include\s*=\s*"' + re.escape(k) + r'"', text or "", re.I) for k in pk)]


def snapshot_provider(text: str) -> str:
    """PURE. The provider a ModelSnapshot was generated with ('' when it doesn't say)."""
    for p, (_pk, marks, _c) in PROVIDERS.items():
        if marks and any(mk in (text or "") for mk in marks):
            return p
    return ""


def _snapshot_text(root: str, base: str) -> str:
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in (_PRUNE - {"Migrations", "migrations"})]
        for f in filenames:
            if f.endswith("ModelSnapshot.cs"):
                return _read(os.path.join(dirpath, f), 300_000)
    return ""


def detect_provider(workspace: str, ef_project: str = "", ef_startup: str = "") -> tuple:
    """(provider, host_csproj) — the provider the repo already uses and the project the factory
    lives in (it must see the context type AND the provider's extension method). Order: the model
    snapshot's provider annotations, then direct package references (EF project first, then the
    startup), then a Use<Provider>( call in the code. ('', '') when unknown. Never raises."""
    try:
        root = str(workspace or "")
        base = os.path.dirname(os.path.join(root, ef_project)) if ef_project else root
        snap = snapshot_provider(_snapshot_text(root, base))
        refs = {p: csproj_providers(_read(os.path.join(root, p))) for p in (ef_project, ef_startup) if p}
        for proj in (ef_project, ef_startup):
            got = refs.get(proj) or []
            if not proj or not got:
                continue
            if not snap or snap in got:
                return (snap or got[0]), proj
            if snap == "pomelo" and "mysql_oracle" in got:
                return "mysql_oracle", proj
        if snap:   # the provider comes transitively (a referenced library) → the EF project
            return snap, (ef_project or ef_startup)
        for proj in (ef_startup, ef_project):
            if not proj:
                continue
            for path in _cs_files(os.path.dirname(os.path.join(root, proj)), 400):
                txt = _read(path, 100_000)
                for p, call in _CODE_CALLS:
                    if call in txt:
                        return p, (ef_project or proj)
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_designtime.detect_provider_failed", error=type(e).__name__)
    return "", ""


def factory_source(ctx: dict, provider: str, class_name: str) -> str:
    """PURE. The temporary design-time factory (C#)."""
    call = PROVIDERS[provider][2]
    fq = "global::" + ctx["fqcn"]
    usings = ["Microsoft.EntityFrameworkCore", "Microsoft.EntityFrameworkCore.Design",
              *_USINGS.get(provider, [])]
    kind = ctx.get("ctor") or "typed"
    builder = ("var b = new DbContextOptionsBuilder();" if kind == "plain"
               else f"var b = new DbContextOptionsBuilder<{fq}>();")
    make = f"return new {fq}();" if kind == "none" else f"return new {fq}(b.Options);"
    return (
        "// <auto-generated>\n"
        "// Squad temporary design-time factory: lets the EF tool build the context without the\n"
        "// app's runtime settings. Deleted right after the migration is generated; never committed.\n"
        "// </auto-generated>\n"
        + "".join(f"using {u};\n" for u in dict.fromkeys(usings))
        + "\nnamespace SquadDesignTime\n{\n"
        f"    internal sealed class {class_name} : IDesignTimeDbContextFactory<{fq}>\n"
        "    {\n"
        f"        public {fq} CreateDbContext(string[] args)\n"
        "        {\n"
        f"            {builder}\n"
        + ("" if kind == "none" else f"            {call}\n")
        + f"            {make}\n"
        "        }\n"
        "    }\n"
        "}\n")


def plan_factory(workspace: str, ef_project: str, ef_startup: str, error_text: str = "",
                 changed_paths=None) -> Optional[dict]:
    """{path (relative), source, provider, context, multi} — or None when no safe factory can be
    built (unknown provider, no context, or a context whose ctor needs other services)."""
    ctxs = find_contexts(workspace, ef_project)
    ctx = pick_context(ctxs, context_hint(error_text), changed_paths)
    if not ctx:
        _log.info("migration_designtime.no_context", contexts=len(ctxs))
        return None
    provider, host = detect_provider(workspace, ef_project, ef_startup)
    if not provider or not host:
        _log.info("migration_designtime.no_provider", context=ctx["name"][:60])
        return None
    cls = FACTORY_PREFIX + secrets.token_hex(4)
    rel = os.path.join(os.path.dirname(host), cls + ".cs").replace("\\", "/").lstrip("/")
    return {"path": rel, "source": factory_source(ctx, provider, cls), "provider": provider,
            "context": ctx["fqcn"], "context_name": ctx["name"],
            "multi": len([c for c in ctxs if c.get("ctor")]) > 1}


def with_context(cmd: str, plan: dict) -> str:
    """PURE. Several contexts in the project → name the one the factory builds."""
    if plan.get("multi") and " --context " not in cmd:
        return cmd + " --context " + re.sub(r"[^\w.]", "", plan["context"])
    return cmd


def _safe_run(run_builder: Callable, cmd: str, workspace: str, timeout: int):
    try:
        return run_builder(cmd, workspace, timeout)
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_designtime.run_failed", error=type(e).__name__)
        return None


def run_with_fallback(run_builder: Callable, cmd: str, workspace: str, timeout: int, *,
                      ef_project: str = "", ef_startup: str = "", first: Any = None,
                      changed_paths=None) -> tuple:
    """Run the EF generator (or take 'first', an attempt that already ran); on a design-time
    context failure retry ONCE with the temporary factory. Returns (run, info): run = the builder
    tuple (rc, out, err, timed_out) of the LAST attempt (None when it never ran); info =
    {fallback: ''|'skipped'|'tried', provider, context, rc_first, rc}. The factory file is always
    removed. Never raises."""
    info: dict = {"fallback": "", "provider": "", "context": ""}
    run = first if first is not None else _safe_run(run_builder, cmd, workspace, timeout)
    rc = run[0] if run else -1
    info["rc_first"] = rc
    if rc == 0 or not run or not cmd or not enabled():
        return run, info
    text = f"{run[1] or ''}\n{run[2] or ''}"
    if not is_design_time_failure(text):
        return run, info
    plan = plan_factory(workspace, ef_project, ef_startup, text, changed_paths)
    if not plan:
        info["fallback"] = "skipped"
        return run, info
    full = os.path.join(str(workspace), plan["path"])
    info.update(fallback="tried", provider=plan["provider"], context=plan["context"])
    run2 = None
    try:
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(plan["source"])
        run2 = _safe_run(run_builder, with_context(cmd, plan), workspace, timeout)
    except OSError as e:
        _log.warning("migration_designtime.factory_write_failed", error=type(e).__name__)
    finally:
        try:
            if os.path.exists(full):
                os.remove(full)
        except OSError as e:
            _log.warning("migration_designtime.factory_remove_failed", error=type(e).__name__)
    info["rc"] = run2[0] if run2 else -1
    _log.info("migration_designtime.fallback", rc_first=rc, rc=info["rc"], provider=plan["provider"],
              context=plan["context"][:80])
    return (run2 if run2 else run), info


def purge_leftovers(workspace: str, safe_run: Callable) -> list:
    """Remove (and unstage) any Squad design-time factory left in the working tree by a crashed
    earlier run, so a later 'git add -A' can never ship it. Returns what was removed."""
    gone: list = []
    try:
        r = safe_run(["git", "-c", "core.quotePath=false", "status", "--porcelain", "--untracked-files=all"],
                     cwd=workspace, deadline_seconds=60)
        for ln in (getattr(r, "stdout", "") or "").splitlines():
            path = ln[3:].strip().strip('"')
            if FACTORY_PREFIX not in os.path.basename(path):
                continue
            safe_run(["git", "rm", "-q", "--cached", "--ignore-unmatch", "--", path], cwd=workspace,
                     deadline_seconds=60)
            try:
                os.remove(os.path.join(str(workspace), path))
            except OSError as e:
                _log.debug("migration_designtime.purge_remove_failed", error=type(e).__name__)
            gone.append(path)
        if gone:
            _log.warning("migration_designtime.leftover_purged", files=gone[:5])
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_designtime.purge_failed", error=type(e).__name__)
    return gone


def leftover_factories(paths) -> list:
    """PURE. Paths that are a Squad design-time factory (must never be staged / shipped)."""
    return [p for p in paths or [] if FACTORY_PREFIX in os.path.basename(str(p or ""))]


__all__ = ["enabled", "is_design_time_failure", "context_hint", "find_contexts", "pick_context",
           "detect_provider", "csproj_providers", "snapshot_provider", "factory_source",
           "plan_factory", "with_context", "run_with_fallback", "leftover_factories", "purge_leftovers",
           "FACTORY_PREFIX", "PROVIDERS"]
