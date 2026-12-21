"""v2/migration_deploy.py — a repo that does NOT update its database on deploy gets the database update with
the pull request.

Live case (Acme, acmev1#156, 2026-11-25 04:04 UTC): even a merged EF migration would not have reached the
production database — Program.cs has 'Database.Migrate()' commented out and nothing in the Dockerfile / buildspec /
workflows runs 'dotnet ef database update'. Nobody told the owner the database had to be updated by hand.

  * detect(files) — PURE: the repo auto-migrates when its startup code has an ACTIVE Database.Migrate() /
    MigrateAsync() (a commented-out call counts as absent; also Django call_command("migrate"), Alembic
    command.upgrade, TypeORM migrationsRun: true) or a deploy file (Dockerfile*, buildspec*.yml, .github/workflows,
    .ebextensions, .platform hooks, Procfile, package.json scripts, docker-compose, entrypoint scripts) runs a
    migration step ('dotnet ef database update', a migrations bundle, 'prisma migrate deploy', 'manage.py migrate',
    'alembic upgrade', 'typeorm migration:run', …). The verdict is stored per project: analysis 'mig_deploy:<project>'.
  * a PR that carries a migration into a repo that does not auto-migrate gets, in its body, the marker section
    <!-- sq:db-deploy:start --> … <!-- sq:db-deploy:end --> (MSA Arabic when the request is Arabic, else English):
    ONE plain line that the database must be updated before or together with the deploy + a collapsed <details> with
    an idempotent SQL script — 'dotnet ef migrations script <from> <to> --idempotent' in Squad's build sandbox, else
    guarded SQL generated from the migration ops (IF COL_LENGTH(...) IS NULL ALTER TABLE ... ADD ...). Patched into
    the live PR through the GitHub app token, idempotently (the section is replaced, never duplicated).
  * owner_db_line(an, prs, lang, dialect) — ONE plain owner line (levantine / msa / en), '' when not applicable.
off = no detection, no section, no line. Never raises.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.migration_deploy")

KEY = "mig_deploy:"
START, END = "<!-- sq:db-deploy:start -->", "<!-- sq:db-deploy:end -->"
_SECTION_RX = re.compile(r"\n*<!-- sq:db-deploy:start -->[\s\S]*?<!-- sq:db-deploy:end -->\n?")
_OFF = ("0", "off", "false", "no")
SCRIPT_MAX = 40_000
FENCE = "\x60\x60\x60"


def on(tenant_id: str = "") -> bool:
    return "on" not in _OFF


# ── fixed owner / PR texts (en, levantine, msa) ───────────────────────────────

_OWNER = {
    "en": "Before you deploy this change, the database has to be updated — the script is ready in the pull request.",
    "levantine": "قبل ما تنشر هالتعديل لازم تتحدّث قاعدة البيانات — السكربت جاهز بطلب الدمج",
    "msa": "قبل نشر هذا التعديل يجب تحديث قاعدة البيانات — السكربت جاهز في طلب الدمج",
}
_PR_T = {
    "en": {"title": "### 🗄️ Database update needed",
           "line": "This repository does not update its database when it is deployed: run the script below on the "
                   "database before deploying this change, or together with it.",
           "summary": "SQL script (safe to run more than once)",
           "partial": "-- The full script was too long for this description; these are its first statements."},
    "msa": {"title": "### 🗄️ يلزم تحديث قاعدة البيانات",
            "line": "هذا المستودع لا يحدّث قاعدة بياناته عند النشر: شغّل السكربت أدناه على قاعدة البيانات قبل نشر هذا "
                    "التعديل أو معه.",
            "summary": "سكربت SQL (آمن عند تشغيله أكثر من مرة)",
            "partial": "-- The full script was too long for this description; these are its first statements."},
}


def _variant(lang: Any, dialect: Any = "") -> str:
    lg = str(lang or "").strip().lower()
    d = str(dialect or "").strip().lower()
    if lg in ("levantine", "msa"):
        return lg
    if not lg.startswith("ar"):
        return "en"
    if d in ("msa", "fusha") or lg.endswith("msa"):
        return "msa"
    return "levantine"


# ── detection (pure) ──────────────────────────────────────────────────────────

_DEPLOY_PATH = re.compile(r"(^|/)(Dockerfile[^/]*|[^/]*\.dockerfile|buildspec[^/]*\.ya?ml|Procfile|package\.json|"
                          r"docker-compose[^/]*\.ya?ml|compose[^/]*\.ya?ml|appspec\.ya?ml|[^/]*entrypoint[^/]*\.sh|"
                          r"start[^/]*\.sh|deploy[^/]*\.(?:sh|ya?ml|ps1)|Makefile|fly\.toml|render\.yaml|app\.yaml)$"
                          r"|(^|/)\.github/workflows/[^/]+\.ya?ml$|(^|/)\.ebextensions/[^/]+$|(^|/)\.platform/.+$"
                          r"|(^|/)\.gitlab-ci\.ya?ml$|(^|/)azure-pipelines[^/]*\.ya?ml$|(^|/)bitbucket-pipelines\.yml$",
                          re.I)
_DEPLOY_STEP = re.compile(
    r"dotnet\s+ef\s+database\s+update|dotnet\s+ef\s+migrations\s+bundle|\befbundle\b|\bbundle\b[^\n]*--connection|"
    r"prisma\s+migrate\s+deploy|prisma\s+db\s+push|manage\.py\s+migrate\b|django-admin\s+migrate\b|"
    r"alembic\s+upgrade|flask\s+db\s+upgrade|typeorm[^\n]*migration:run|migration:run\b|knex\s+migrate:latest|"
    r"sequelize[^\n]*db:migrate|rails\s+db:migrate|rake\s+db:migrate|flyway\s+[^\n]*migrate|liquibase\s+[^\n]*update|"
    r"\bdb:migrate\b|npm\s+run\s+migrate\b|yarn\s+migrate\b|--migrate\b", re.I)
_CODE_PATH = re.compile(r"\.(cs|py|ts|js|mjs|cjs)$", re.I)
_CODE_MIGRATE = re.compile(
    r"\.Database\s*\.\s*Migrate(?:Async)?\s*\(|\bcall_command\(\s*['\"]migrate['\"]|\bcommand\.upgrade\s*\(|"
    r"migrationsRun\s*:\s*true|\.runMigrations\s*\(|\bmigrate\(\s*\)\s*\.\s*latest|\bmigrator\.MigrateUp\(", re.I)
_HASH_COMMENT = re.compile(r"(?m)^\s*(#|REM\b|::).*$")


def _strip_c_comments(text: str) -> str:
    t = re.sub(r"/\*[\s\S]*?\*/", " ", str(text or ""))
    out = []
    for ln in t.splitlines():
        i = ln.find("//")
        while i >= 0 and ln[:i].count('"') % 2 == 1:   # inside a string ("http://…")
            i = ln.find("//", i + 2)
        out.append(ln[:i] if i >= 0 else ln)
    return "\n".join(out)


def _strip_py_comments(text: str) -> str:
    return "\n".join(ln.split("#", 1)[0] if not ln.lstrip().startswith("#") else "" for ln in str(text or "").splitlines())


def detect(files: dict) -> dict:
    """PURE. files = {path: text} (startup code + deploy files). → {auto_migrates, evidence:[path: why], checked}."""
    ev: list = []
    checked = 0
    for p, txt in (files or {}).items():
        p = str(p or "").replace("\\", "/")
        if not isinstance(txt, str):
            continue
        checked += 1
        if _DEPLOY_PATH.search(p) or p.lower().endswith((".sh", ".ps1")):
            body = _HASH_COMMENT.sub("", txt) if not p.endswith(".json") else txt
            m = _DEPLOY_STEP.search(body)
            if m:
                ev.append(f"{p}: {m.group(0)[:60]}")
                continue
        if _CODE_PATH.search(p):
            body = _strip_py_comments(txt) if p.endswith(".py") else _strip_c_comments(txt)
            m = _CODE_MIGRATE.search(body)
            if m:
                ev.append(f"{p}: {m.group(0)[:60]}")
    return {"auto_migrates": bool(ev), "evidence": ev[:8], "checked": checked}


def interesting(path: str) -> bool:
    """PURE. A file detect() should read."""
    p = str(path or "").replace("\\", "/")
    if re.search(r"(^|/)(node_modules|bin|obj|\.git|dist|build|vendor|venv|\.venv|migrations|Migrations)/", p):
        return False
    if _DEPLOY_PATH.search(p):
        return True
    base = os.path.basename(p)
    return bool(re.match(r"(Program|Startup|Main|main|app|server|index|wsgi|asgi|settings|data-source|ormconfig|"
                         r"datasource|database|db)\b[\w.-]*\.(cs|py|ts|js)$", base)
                or re.search(r"(Extensions|Migrat\w*|Bootstrap\w*|Seeder|DbInit\w*)\.(cs|py|ts|js)$", base))


def read_workspace(workspace: str, max_files: int = 8000, max_read: int = 200) -> dict:
    """{path: text} of the interesting files of a checked-out repo (bounded). {} when there is none."""
    root = str(workspace or "")
    out: dict = {}
    if not root or not os.path.isdir(root):
        return out
    n = 0
    prune = {".git", "node_modules", "bin", "obj", ".venv", "venv", "dist", "build", "__pycache__", ".next", "vendor"}
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in prune]
            for f in filenames:
                n += 1
                if n > max_files or len(out) >= max_read:
                    return out
                rel = os.path.relpath(os.path.join(dirpath, f), root).replace("\\", "/")
                if not interesting(rel):
                    continue
                try:
                    full = os.path.join(dirpath, f)
                    if os.path.getsize(full) > 1_000_000:
                        continue
                    with open(full, encoding="utf-8", errors="replace") as fh:
                        out[rel] = fh.read()
                except OSError as oe:
                    _log.debug("migration_deploy.read_failed", error=type(oe).__name__)
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_deploy.walk_failed", error=type(e).__name__)
    return out


def read_github(tenant_id: str, repo: str, ref: str, max_read: int = 40) -> dict:
    """{path: text} of the interesting files of a repo at a ref (git tree + raw contents). {} on failure."""
    try:
        import base64  # noqa: PLC0415

        from initiatives import bounds_modify as bm  # noqa: PLC0415
        httpx, h, ok = bm._gh(tenant_id, repo)
        if not ok or not ref:
            return {}
        tr = httpx.get(f"https://api.github.com/repos/{repo}/git/trees/{ref}", params={"recursive": "1"},
                       headers=h, timeout=30)
        if tr.status_code != 200:
            return {}
        paths = [str(t.get("path") or "") for t in (tr.json() or {}).get("tree") or []
                 if t.get("type") == "blob" and int(t.get("size") or 0) < 1_000_000 and interesting(t.get("path"))]
        out: dict = {}
        for p in paths[:max_read]:
            r = httpx.get(f"https://api.github.com/repos/{repo}/contents/{p}", params={"ref": ref}, headers=h,
                          timeout=20)
            if r.status_code == 200 and (r.json() or {}).get("content"):
                out[p] = base64.b64decode(r.json()["content"]).decode("utf-8", errors="replace")
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_deploy.github_read_failed", error=type(e).__name__)
        return {}


# ── the SQL script (fallback: guarded SQL from the migration ops) ─────────────

_ADD_BLOCK = re.compile(r"migrationBuilder\.AddColumn\s*<[^>(]*>\s*\(([\s\S]*?)\);")
_CREATE_BLOCK = re.compile(r"migrationBuilder\.CreateTable\s*\(\s*name:\s*\"(\w+)\"([\s\S]*?)\n\s*\}\s*\)\s*;|"
                           r"migrationBuilder\.CreateTable\s*\(\s*name:\s*\"(\w+)\"([\s\S]*?)\);\s*\n")
_SQL_BLOCK = re.compile(r"migrationBuilder\.Sql\(\s*@?\"((?:[^\"]|\"\")*)\"\s*\)\s*;")
_ARG = {k: re.compile(rx) for k, rx in {
    "name": r"\bname:\s*\"(\w+)\"", "table": r"\btable:\s*\"(\w+)\"", "type": r"\btype:\s*\"([^\"]+)\"",
    "nullable": r"\bnullable:\s*(true|false)", "default": r"\bdefaultValue:\s*([^,\n)]+)",
    "schema": r"\bschema:\s*\"(\w+)\""}.items()}


def provider_of(text: str) -> str:
    """PURE. 'sqlserver' | 'postgres' | 'mysql' | 'sqlite' from the column types / annotations of a migration."""
    t = str(text or "")
    if re.search(r"Npgsql|\"(?:boolean|integer|text|timestamp with time zone|uuid|character varying)\b", t):
        return "postgres"
    if re.search(r"MySql|Pomelo|\"(?:longtext|tinyint\(1\)|datetime\(6\))\"", t):
        return "mysql"
    if re.search(r"Sqlite|\"(?:INTEGER|TEXT|REAL)\"", t):
        return "sqlite"
    return "sqlserver"


def _lit(v: str, typ: str, prov: str) -> str:
    v = (v or "").strip()
    if v in ("true", "false"):
        if prov == "postgres":
            return v.upper()
        return "CAST(1 AS bit)" if (v == "true" and prov == "sqlserver") else \
            ("CAST(0 AS bit)" if prov == "sqlserver" else ("1" if v == "true" else "0"))
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)[mMdDfFlL]?", v)
    if m:
        return m.group(1)
    m = re.fullmatch(r"\"((?:[^\"\\]|\\.)*)\"", v)
    if m:
        return "N'" + m.group(1).replace("'", "''") + "'" if prov == "sqlserver" else "'" + m.group(1).replace("'", "''") + "'"
    if v.startswith("new DateTime"):
        return "'0001-01-01T00:00:00.0000000'"
    return ""


def _q(name: str, prov: str) -> str:
    return f"[{name}]" if prov == "sqlserver" else (f"\x60{name}\x60" if prov == "mysql" else f'"{name}"')


def _ops_sql(body: str, prov: str) -> list:
    """Guarded statements for one migration's Up() (AddColumn, CreateTable, Sql). Unknown ops are listed as a
    comment, never silently dropped."""
    stmts: list = []
    for m in _ADD_BLOCK.finditer(body):
        a = {k: (rx.search(m.group(1)).group(1) if rx.search(m.group(1)) else "") for k, rx in _ARG.items()}
        if not a["name"] or not a["table"]:
            continue
        typ = a["type"] or "nvarchar(max)"
        null = "NULL" if a["nullable"] == "true" else "NOT NULL"
        d = _lit(a["default"], typ, prov) if a["default"] else ""
        if null == "NOT NULL" and not d:
            d = {"bit": "CAST(0 AS bit)", "boolean": "FALSE"}.get(typ, "") or \
                ("0" if re.match(r"(int|bigint|smallint|tinyint|decimal|numeric|float|real|double|integer)", typ)
                 else ("N''" if prov == "sqlserver" else "''"))
        dflt = f" DEFAULT {d}" if d else ""
        t, c = _q(a["table"], prov), _q(a["name"], prov)
        if prov == "sqlserver":
            sch = a["schema"] or "dbo"
            stmts.append(f"IF COL_LENGTH(N'[{sch}].[{a['table']}]', N'{a['name']}') IS NULL\n"
                         f"    ALTER TABLE {t} ADD {c} {typ} {null}{dflt};")
        elif prov == "postgres":
            stmts.append(f"ALTER TABLE {t} ADD COLUMN IF NOT EXISTS {c} {typ} {null}{dflt};")
        else:
            stmts.append(f"-- add only if missing:\nALTER TABLE {t} ADD {c} {typ} {null}{dflt};")
    for m in _CREATE_BLOCK.finditer(body):
        table = m.group(1) or m.group(3)
        chunk = m.group(2) or m.group(4) or ""
        cols = []
        for cm in re.finditer(r"\b(\w+)\s*=\s*table\.Column<[^>]*>\(((?:[^()\"]|\"[^\"]*\")*)\)((?:\s*\.Annotation\([^)]*\))*)", chunk):
            ty = (re.search(r"type:\s*\"([^\"]+)\"", cm.group(2)) or [None, "nvarchar(max)"])[1]
            nl = "NULL" if re.search(r"nullable:\s*true", cm.group(2)) else "NOT NULL"
            ident = " IDENTITY(1,1)" if prov == "sqlserver" and "Identity" in cm.group(3) else ""
            cols.append(f"    {_q(cm.group(1), prov)} {ty}{ident} {nl}")
        pk = re.search(r"table\.PrimaryKey\(\s*\"(\w+)\"\s*,\s*x\s*=>\s*x\.(\w+)", chunk)
        if pk:
            cols.append(f"    CONSTRAINT {_q(pk.group(1), prov)} PRIMARY KEY ({_q(pk.group(2), prov)})")
        ddl = f"CREATE TABLE {_q(table, prov)} (\n" + ",\n".join(cols) + "\n)"
        if prov == "sqlserver":
            stmts.append(f"IF OBJECT_ID(N'[{table}]') IS NULL\nBEGIN\n{ddl};\nEND;")
        elif prov == "postgres":
            stmts.append(ddl.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1) + ";")
        else:
            stmts.append(ddl.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1) + ";")
    for m in _SQL_BLOCK.finditer(body):
        raw = m.group(1).replace('""', '"').strip().rstrip(";")
        # SQL Server compiles a batch at once: a raw statement that reads a column added above runs through EXEC
        stmts.append("EXEC(N'" + raw.replace("'", "''") + "');" if prov == "sqlserver" else raw + ";")
    known = {"AddColumn", "CreateTable", "Sql", "CreateIndex", "AddForeignKey"}
    other = sorted(set(re.findall(r"migrationBuilder\.(\w+)", body)) - known)
    for m in re.finditer(r"migrationBuilder\.CreateIndex\(\s*name:\s*\"(\w+)\"\s*,\s*table:\s*\"(\w+)\"\s*,\s*"
                         r"columns?:\s*(?:new\[\]\s*\{\s*)?\"?([\w\", ]+?)\"?\s*\}?\s*(?:,|\))", body):
        cols_ = ", ".join(_q(c.strip(' "'), prov) for c in m.group(3).split(","))
        if prov == "sqlserver":
            stmts.append(f"IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'{m.group(1)}')\n"
                         f"    CREATE INDEX {_q(m.group(1), prov)} ON {_q(m.group(2), prov)} ({cols_});")
        else:
            stmts.append(f"CREATE INDEX IF NOT EXISTS {_q(m.group(1), prov)} ON {_q(m.group(2), prov)} ({cols_});")
    if other:
        stmts.append("-- also in this change (not scripted here, apply with the project's migration tool): "
                     + ", ".join(other[:8]))
    return stmts


def _up(text: str) -> str:
    try:
        from v2 import migration_autogen as ma  # noqa: PLC0415
        return ma._ef_up_body(text) or text
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_deploy.up_failed", error=type(e).__name__)
        return text


def fallback_script(migrations: list, product_version: str = "8.0.0") -> str:
    """PURE. migrations = [{id, text}] (EF migration source, oldest first) → an idempotent script: each migration
    runs only when its id is not in __EFMigrationsHistory, and every statement is guarded on its own."""
    rows = [m for m in migrations or [] if isinstance(m, dict) and m.get("id")]
    if not rows:
        return ""
    prov = provider_of("\n".join(str(m.get("text") or "") for m in rows))
    out: list = []
    hist = _q("__EFMigrationsHistory", prov)
    if prov == "sqlserver":
        out.append("IF OBJECT_ID(N'[__EFMigrationsHistory]') IS NULL\nBEGIN\n    CREATE TABLE [__EFMigrationsHistory] "
                   "(\n        [MigrationId] nvarchar(150) NOT NULL,\n        [ProductVersion] nvarchar(32) NOT NULL,\n"
                   "        CONSTRAINT [PK___EFMigrationsHistory] PRIMARY KEY ([MigrationId])\n    );\nEND;\nGO")
    else:
        out.append(f"CREATE TABLE IF NOT EXISTS {hist} ({_q('MigrationId', prov)} varchar(150) NOT NULL PRIMARY KEY, "
                   f"{_q('ProductVersion', prov)} varchar(32) NOT NULL);")
    for m in rows:
        mid = str(m["id"])
        stmts = _ops_sql(_up(str(m.get("text") or "")), prov)
        ins = (f"INSERT INTO {hist} ({_q('MigrationId', prov)}, {_q('ProductVersion', prov)}) "
               f"VALUES ('{mid}', '{product_version}');")
        if prov == "sqlserver":   # one batch per statement (like EF's own idempotent script)
            for s in stmts + [ins.replace("VALUES ('", "VALUES (N'").replace("', '", "', N'")]:
                body = "\n".join("    " + ln for ln in s.splitlines())
                out.append(f"IF NOT EXISTS (SELECT * FROM [__EFMigrationsHistory] WHERE [MigrationId] = N'{mid}')\n"
                           f"BEGIN\n{body}\nEND;\nGO")
        elif prov == "postgres":
            body = "\n".join("        " + ln for s in stmts + [ins] for ln in s.splitlines())
            out.append(f"DO $sq$\nBEGIN\n    IF NOT EXISTS (SELECT 1 FROM {hist} WHERE \"MigrationId\" = '{mid}') THEN\n"
                       f"{body}\n    END IF;\nEND $sq$;")
        else:
            out.append(f"-- migration {mid} (run once; skip when it is already in {hist})\n"
                       + "\n".join(stmts + [ins]))
    return "\n\n".join(out) + "\n"


def migration_id(path: str) -> str:
    m = re.search(r"(\d{14}_\w+)\.cs$", str(path or ""))
    return m.group(1) if m else ""


def from_files(files: list) -> list:
    """PURE. The PR's added EF migrations (whole-diff rows) → [{id, text}] oldest first."""
    out = []
    for r in files or []:
        p = str(r.get("path") or "")
        if r.get("status") == "A" and migration_id(p) and not p.endswith(".Designer.cs"):
            text = "\n".join(ln[1:] for ln in str(r.get("patch") or "").splitlines() if ln.startswith("+"))
            out.append({"id": migration_id(p), "text": text})
    return sorted(out, key=lambda m: m["id"])


def bounded(script: str, partial_note: str = "") -> str:
    s = str(script or "")
    if len(s) <= SCRIPT_MAX:
        return s
    cut = s[:SCRIPT_MAX]
    cut = cut[: cut.rfind("\nGO") + 3] if "\nGO" in cut else cut[: cut.rfind("\n")]
    return (partial_note or _PR_T["en"]["partial"]) + "\n" + cut.replace(FENCE, "") + "\n"


# ── the verdict record, the PR section, the owner line ────────────────────────

def _pid_of(an: dict, pr_url: str) -> str:
    g = an.get("success_gate") if isinstance(an.get("success_gate"), dict) else {}
    for p in g.get("prs") or []:
        if isinstance(p, dict) and str(p.get("url") or "") == str(pr_url or ""):
            return str(p.get("project_id") or "")
    for k, v in an.items():
        if isinstance(k, str) and k.startswith(KEY) and isinstance(v, dict) and v.get("pr_url") == pr_url:
            return k[len(KEY):]
    return ""


def applies(rec: Any) -> bool:
    """PURE. The project does not auto-migrate and its PR carries a migration."""
    return isinstance(rec, dict) and rec.get("auto_migrates") is False and bool(rec.get("migrations"))


def pr_body_section(an: dict, pr_url: str, lang: str = "en") -> str:
    """The <!-- sq:db-deploy --> block for a PR ('' when not applicable / flag off). MSA Arabic for an Arabic
    request, else English. Never raises."""
    try:
        an = an if isinstance(an, dict) else {}
        if not on():
            return ""
        rec = an.get(KEY + _pid_of(an, pr_url)) if _pid_of(an, pr_url) else None
        if not applies(rec):
            return ""
        t = _PR_T["msa" if str(lang or "").lower().startswith("ar") or str(lang or "").lower() in ("msa", "levantine")
                  else "en"]
        script = bounded(str(rec.get("script") or ""), t["partial"]).strip()
        lines = [START, t["title"], "", t["line"]]
        if script:
            lines += ["", "<details><summary>" + t["summary"] + "</summary>", "", FENCE + "sql", script, FENCE, "",
                      "</details>"]
        return "\n".join(lines + [END])
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_deploy.section_failed", error=type(e).__name__)
        return ""


def with_section(body: str, section: str) -> str:
    """PURE. Replace (or remove when section == '') the db-deploy section; appended at the end of the body."""
    b = _SECTION_RX.sub("\n", body or "").rstrip("\n")
    if not section:
        return b + ("\n" if b else "")
    return (b + "\n\n" if b else "") + section.strip("\n") + "\n"


def _ref(url: str) -> str:
    m = re.search(r"github\.com/[^/\s]+/([^/\s]+)/pull/(\d+)", str(url or ""))
    return f"{m.group(1)}#{m.group(2)}" if m else ""


def owner_db_line(an: dict, prs: list, lang: str = "en", dialect: str = "") -> str:
    """ONE plain owner line when a PR of prs carries a migration into a repo that does not auto-migrate; ''
    otherwise (or flag off). prs = [{url, project_id}] or URLs. Never raises."""
    try:
        an = an if isinstance(an, dict) else {}
        if not on():
            return ""
        hit = []
        for p in prs or []:
            url = str(p.get("url") or p.get("pr_url") or "") if isinstance(p, dict) else str(p or "")
            pid = (str(p.get("project_id") or "") if isinstance(p, dict) else "") or _pid_of(an, url)
            if pid and applies(an.get(KEY + pid)):
                hit.append(url)
        if not hit:
            return ""
        line = _OWNER[_variant(lang, dialect)]
        if len([p for p in prs or [] if p]) > 1:
            refs = "، ".join(r for r in (_ref(u) for u in hit) if r) if _variant(lang, dialect) != "en" else \
                ", ".join(r for r in (_ref(u) for u in hit) if r)
            if refs:
                line += f" ({refs})"
        return line
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_deploy.owner_line_failed", error=type(e).__name__)
        return ""


# ── I/O: the verdict at finalize, the sandbox script, the live PR body ────────

def _update(spec_id: str, key: str, value: dict, update_spec: Optional[Callable] = None) -> None:
    if update_spec is None:
        from v2.spec import update_spec  # noqa: PLC0415
    update_spec(spec_id, analysis={key: value})


def on_finalize(spec_id: str, pr: dict, wd: Optional[dict], *, tenant_id: str = "", lang: str = "",
                read: Optional[Callable] = None, update_spec: Optional[Callable] = None,
                patch: Optional[Callable] = None, get_spec: Optional[Callable] = None) -> Optional[dict]:
    """Detect + store mig_deploy:<project> for a PR whose whole diff carries migrations; patch the live PR body.
    wd = the whole-diff verdict (with 'files'). Never raises."""
    try:
        pid, url = str(pr.get("project_id") or ""), str(pr.get("url") or "")
        if not spec_id or not pid or not url or not on(tenant_id) or not wd:
            return None
        migs = list(wd.get("migrations") or [])
        if read is None:
            def read():
                from v2 import migration_whole_diff as mwd  # noqa: PLC0415
                files = read_workspace(mwd._workspace(spec_id, pid))
                if files:
                    return files, "workspace"
                m = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/", url)
                return (read_github(tenant_id, m.group(1), str(wd.get("head_ref") or "")) if m else {}), "github"
        files, src = read()
        if not files:
            _log.info("migration_deploy.no_files", spec_id=spec_id[:16], project=pid[:20])
            return None
        v = detect(files)
        rec = {"auto_migrates": v["auto_migrates"], "evidence": v["evidence"], "checked": v["checked"],
               "source": src, "migrations": migs[:12], "pr_url": url, "stack": wd.get("stack") or "",
               "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        if applies(rec) and (wd.get("stack") or "ef") == "ef":
            rec["script"] = bounded(fallback_script(from_files(wd.get("files") or [])))
            rec["script_how"] = "fallback"
        _update(spec_id, KEY + pid, rec, update_spec)
        _log.info("migration_deploy.verdict", spec_id=spec_id[:16], project=pid[:20],
                  auto_migrates=v["auto_migrates"], evidence=v["evidence"][:3], migrations=len(migs), source=src)
        if applies(rec):
            refresh_pr(spec_id, pid, lang=lang, get_spec=get_spec, patch=patch)
        return rec
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_deploy.finalize_failed", error=type(e).__name__)
        return None


def sandbox_script(workspace: str, migration_ids: list, *, run_builder: Optional[Callable] = None,
                   changed=None, timeout: int = 600) -> str:
    """'dotnet ef migrations script <from> <to> --idempotent' in Squad's build sandbox ('' on any failure). The
    output file is always removed."""
    out_rel = ".sq_db_update.sql"
    full = os.path.join(str(workspace or ""), out_rel)
    try:
        ids = sorted(i for i in migration_ids or [] if i)
        if not ids or not workspace:
            return ""
        from v2 import migration_autogen as ma  # noqa: PLC0415
        from v2 import migration_designtime as _dt  # noqa: PLC0415
        from v2 import migration_whole_diff as mwd  # noqa: PLC0415
        existing = sorted({migration_id(p) for p in ma.list_migration_files(workspace, "ef")} - {""})
        before = [i for i in existing if i < ids[0]]
        frm = before[-1] if before else "0"
        if run_builder is None:
            from v2.tools.local_tools import _run_via_builder as run_builder  # noqa: PLC0415
        ef_proj, ef_startup = ma.resolve_ef_projects(workspace, changed or [])
        cmd = (f"dotnet ef migrations script {frm} {ids[-1]} --idempotent -o {out_rel}"
               + mwd.ef_flags(ef_proj, ef_startup))
        run, _i = _dt.run_with_fallback(run_builder, cmd, workspace, timeout, ef_project=ef_proj,
                                        ef_startup=ef_startup, changed_paths=changed or [])
        if not run or run[0] != 0 or not os.path.isfile(full):
            _log.info("migration_deploy.sandbox_script_failed", rc=run[0] if run else None)
            return ""
        with open(full, encoding="utf-8-sig", errors="replace") as fh:
            return fh.read()
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_deploy.sandbox_script_error", error=type(e).__name__)
        return ""
    finally:
        try:
            if os.path.isfile(full):
                os.remove(full)
        except OSError as oe:
            _log.debug("migration_deploy.cleanup_failed", error=type(oe).__name__)


def after_sandbox(spec_id: str, project_id: str, workspace: str, *, run_builder: Optional[Callable] = None,
                  get_spec: Optional[Callable] = None, update_spec: Optional[Callable] = None,
                  patch: Optional[Callable] = None) -> str:
    """Build sandbox hook (build_proof.prove_pr): the exact EF idempotent script replaces the fallback, then the
    PR body is refreshed. Returns 'sandbox' | 'fallback' | ''. Never raises."""
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        an = spec.get("analysis") if isinstance(spec.get("analysis"), dict) else {}
        rec = an.get(KEY + project_id)
        if not on(str(spec.get("tenant_id") or "")) or not applies(rec) or (rec.get("stack") or "ef") != "ef":
            return ""
        ids = [migration_id(p) for p in rec.get("migrations") or []]
        sql = sandbox_script(workspace, ids, run_builder=run_builder)
        if sql.strip():
            rec = {**rec, "script": bounded(sql), "script_how": "sandbox",
                   "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            _update(spec_id, KEY + project_id, rec, update_spec)
        refresh_pr(spec_id, project_id, get_spec=get_spec, patch=patch)
        return rec.get("script_how") or ""
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_deploy.after_sandbox_failed", error=type(e).__name__)
        return ""


def refresh_pr(spec_id: str, project_id: str, *, lang: str = "", get_spec: Optional[Callable] = None,
               patch: Optional[Callable] = None) -> bool:
    """Write (or remove) the db-deploy section on the live PR of a project. Never raises."""
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        an = spec.get("analysis") if isinstance(spec.get("analysis"), dict) else {}
        rec = an.get(KEY + project_id) if isinstance(an.get(KEY + project_id), dict) else {}
        url = str(rec.get("pr_url") or "")
        if not url:
            return False
        if not lang:
            try:
                from v2 import pr_body_v2 as _pbv2  # noqa: PLC0415
                lang = _pbv2.spec_lang(an, spec) or "en"
            except Exception as e:  # noqa: BLE001
                _log.debug("migration_deploy.lang_failed", error=type(e).__name__)
                lang = "en"
        return bool((patch or patch_pr_body)(url, pr_body_section(an, url, lang)))
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_deploy.refresh_failed", error=type(e).__name__)
        return False


def patch_pr_body(pr_url: str, section: str, *, http: Any = None, hdr: Optional[dict] = None) -> bool:
    """The live PR body gets the section (idempotent; open PRs only) — the GitHub app token, the same way
    pr_ready_gate writes its draft-hold section. True when it was written. Never raises."""
    try:
        m = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", pr_url or "")
        if not m:
            return False
        if http is None:
            import httpx as http  # noqa: PLC0415
        if hdr is None:
            from v2.orchestration import pr_ready_gate as prg  # noqa: PLC0415
            hdr = prg._gh(m.group(1))
        if not hdr:
            return False
        url = f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}"
        pr = http.get(url, headers=hdr, timeout=20).json() or {}
        if pr.get("merged") or pr.get("state") == "closed":
            return False
        body = pr.get("body") or ""
        new = with_section(body, section)
        if new.rstrip("\n") == body.rstrip("\n"):
            return False
        http.patch(url, headers=hdr, json={"body": new}, timeout=20)
        _log.info("migration_deploy.pr_patched", pr=pr_url[-40:], section=bool(section))
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_deploy.patch_failed", error=type(e).__name__)
        return False


__all__ = ["owner_db_line", "pr_body_section", "detect", "fallback_script", "on_finalize", "after_sandbox",
           "refresh_pr", "patch_pr_body", "with_section", "applies", "sandbox_script", "interesting", "KEY",
           "START", "END"]
