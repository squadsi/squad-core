"""v2/migration_autogen.py — FORCE the ORM migration, don't just block the spec.

Example spec_1fcf4528 (2026-10-15): the executor added a new EF entity
(`MAS_USR_Balance` + a `DbSet` on `DataContext`) in a repo that uses EF Core
migrations, but produced NO migration. The code compiled, so the milestone read
`complete` and a PR opened — yet at runtime the balance table doesn't exist →
first `/me/balance` call crashes, and the EF model snapshot is now out of sync.

Founder's call (verbatim): "ليه تمنعه؟ ليه ما تجبره انه يعملها" — don't BLOCK the
spec for a missing migration, FORCE it to generate one. The toolchain is already
there: SDK commands route to the builder container (`local_tools._run_via_builder`
runs `dotnet ef …`), and `integrations.buildspec_gen.detect_stack` identifies the
stack. The gap is that generating the migration is left to the LLM to remember —
this makes it DETERMINISTIC: when a change touches an ORM entity in a
migration-using repo and the executor didn't add a migration, the pipeline RUNS
the framework's own generator and commits the result. Blocking/surfacing is only
the LAST resort, when generation genuinely cannot run.

Decision + command layer: detect whether a migration is owed, whether one is
already present, build the exact generator command per stack, and — once
generated — CLASSIFY the result (`classify_migration`: empty | additive |
destructive). Plus best-effort filesystem helpers the wiring needs:
`detect_repo_migration_stacks` (never introduce a migration system a repo
doesn't already run), `resolve_ef_projects` (EF `--project/--startup-project`),
`resolve_django_app`. dotnet-ef now ships in the builder image (PR #619).

The executor wiring (claude_runner, at the per-todo commit) runs the generator
in the builder — agent + builder share the /workspaces volume, so the generated
files land in the agent's working tree and the existing `git add` + commit picks
them up — then applies the preconditions WITHOUT a pre-gate (the generator is
itself the ground truth: an empty result is DISCARDED, so no no-op migration ever
ships; an ADDITIVE result is committed; a DESTRUCTIVE one — Drop/Rename/Alter,
possible data loss — is REVERTED out of the working tree (never auto-committed,
and never left to leak into a later todo's commit) and the customer is told to
create + review it). It NEVER blocks the spec: a build/compile/CLI failure reverts
any partial, SURFACES an advisory to the customer, and the todo commits as before.

NOTE on `migration_present`: pass ADDED paths (not modified) when possible — a
MODIFIED pre-existing migration, or a touched EF ModelSnapshot, must NOT clear a
real debt. The ModelSnapshot is already excluded here; the added-vs-modified
distinction is the caller's to enforce.

(off | shadow | on; default ON — wired + active).
`shadow` detects + logs what it WOULD generate without running/committing; `off`
is the instant rollback. Best-effort; never raises on arbitrary input.
"""
from __future__ import annotations

import os
import re
import shlex

from observability.logging import get_logger

_log = get_logger("squadcode.migration_autogen")

# ── ORM-entity change signals (per stack) ────────────────────────────────
# A change to any of these is a schema change that OWES a migration.
_EF_ENTITY_HINTS = re.compile(
    r"(DataContext|DbContext)\.cs$|/Models/.+\.cs$|/Entities/.+\.cs$",
)
_EF_ENTITY_CONTENT = re.compile(
    r"\bDbSet<|\[Table\(|: *DbContext\b|modelBuilder\.Entity<",
)
_DJANGO_MODELS = re.compile(r"(^|/)models(/.+)?\.py$|/models\.py$")
_DJANGO_CONTENT = re.compile(r"\bmodels\.Model\b|\bmodels\.[A-Z]\w*Field\b")

# ── Migration-file signals (per stack) — "a migration IS present" ─────────
# NON-EF stacks (each requires a real, numbered/versioned migration file).
_MIGRATION_PATH_NONEF = re.compile(
    r"(^|/)migrations/\d{4}.+\.py$"            # Django
    r"|(^|/)migrations/versions/.+\.py$"       # Alembic
    r"|(^|/)db/migrate/\d+.+\.rb$"             # Rails
    r"|(^|/)prisma/migrations/.+/migration\.sql$",  # Prisma
    re.IGNORECASE,
)
# EF Core: a migration is a .cs under Migrations/ that is NOT the model snapshot
# (the snapshot lives under Migrations/ too, and editing it alone is NOT a
# migration — it's exactly the false-clear this must avoid).
_EF_MIGRATION = re.compile(r"/Migrations/.+\.cs$", re.IGNORECASE)
_EF_SNAPSHOT = re.compile(r"ModelSnapshot\.cs$", re.IGNORECASE)


def _norm(p) -> str:
    if not isinstance(p, str):
        return ""
    return p.replace("\\", "/").lstrip("./")


def migration_present(changed_paths) -> bool:
    """True if the change already includes a real migration file (any supported
    stack). The EF ModelSnapshot is NOT a migration. Never raises."""
    for p in (changed_paths or []):
        s = _norm(p)
        if not s:
            continue
        s = "/" + s
        if _MIGRATION_PATH_NONEF.search(s):
            return True
        if _EF_MIGRATION.search(s) and not _EF_SNAPSHOT.search(s):
            return True
    return False


def entity_change_stack(changed_paths, file_contents=None) -> str:
    """Return the stack whose ORM ENTITY the change touches: 'ef' | 'django' | ''.

    Path signals are primary; `file_contents` (path→added-text) only WIDENS
    detection (a DbSet/[Table]/DbContext in a .cs outside /Models/, a field-bearing
    Django model outside models.py) — never vetoes a path hit (fail toward owing a
    migration: a false 'owes' costs a no-op generate, a false 'clear' ships a
    broken feature). Never raises on non-str paths/keys/content."""
    for p in (changed_paths or []):
        np = _norm(p)
        if not np:
            continue
        np = "/" + np
        if _DJANGO_MODELS.search(np):
            return "django"
        if _EF_ENTITY_HINTS.search(np):
            return "ef"
    if isinstance(file_contents, dict):
        for p, txt in file_contents.items():
            np = _norm(p)
            if not np or not isinstance(txt, str):
                continue
            if np.endswith(".cs") and _EF_ENTITY_CONTENT.search(txt):
                return "ef"
            if np.endswith(".py") and _DJANGO_CONTENT.search(txt):
                return "django"
    return ""


def owes_migration(changed_paths, *, repo_migration_stacks=None,
                   file_contents=None) -> dict:
    """The core decision. Returns {owes: bool, stack: str, reason: str}.

    Owes a migration IFF: the change touches an ORM entity, the repo ALREADY uses
    migrations FOR THAT STACK (`repo_migration_stacks` — we never INTRODUCE a
    migration system, and a Flask/SQLAlchemy repo whose models.py looks 'django'
    must not be told to run makemigrations), and no migration file is in the
    change. Pure; never raises on well-formed input."""
    stack = entity_change_stack(changed_paths, file_contents)
    if not stack:
        return {"owes": False, "stack": "", "reason": "no_entity_change"}
    stacks = set(repo_migration_stacks or ())
    if stack not in stacks:
        return {"owes": False, "stack": stack, "reason": "repo_has_no_migrations"}
    if migration_present(changed_paths):
        return {"owes": False, "stack": stack, "reason": "migration_already_present"}
    return {"owes": True, "stack": stack, "reason": "entity_changed_no_migration"}


def build_migration_command(stack: str, *, name: str,
                            ef_project: str = "", ef_startup: str = "",
                            django_app: str = "") -> str:
    """The exact generator command to run in the builder sandbox. Pure.

    EF needs --project/--startup-project when the solution is multi-project (ours
    are) — the wiring resolves them; when unknown EF works from the dir only if
    single-project. Django gets `--noinput` so a non-nullable-field / rename prompt
    fails fast (exit 3) instead of HANGING the builder on stdin. Returns '' for an
    unknown stack."""
    safe = re.sub(r"[^A-Za-z0-9_]", "_", (name or "Squad_change"))[:60] or "Squad_change"
    # The builder runs this as a SHELL string → shell-quote the resolved paths/labels
    # (a .csproj path with spaces — common: "My Project/App.csproj" — otherwise splits
    # and the command fails). The migration NAME is already [A-Za-z0-9_]-sanitized.
    if stack == "ef":
        cmd = f"dotnet ef migrations add {safe}"
        if ef_project:
            cmd += f" --project {shlex.quote(ef_project)}"
        if ef_startup:
            cmd += f" --startup-project {shlex.quote(ef_startup)}"
        return cmd
    if stack == "django":
        cmd = "python manage.py makemigrations"
        if django_app:
            cmd += f" {shlex.quote(django_app)}"
        return cmd + " --noinput"
    return ""


# ── Generated-migration classification (pure) ────────────────────────────
# After generation we READ the migration source and decide what to do with it:
#   empty       → DISCARD (a no-op migration must never ship)
#   additive    → COMMIT (CreateTable/AddColumn… — the Example new-entity case)
#   destructive → SURFACE, never auto-commit (Drop/Rename/Alter can LOSE data; a
#                 human must review before it rides a PR). This is the concrete,
#                 reliable form of the docstring's "inspect + surface out-of-scope".
_EF_DESTRUCTIVE = re.compile(
    r"migrationBuilder\.(DropTable|DropColumn|DropForeignKey|DropIndex|DropPrimaryKey|"
    r"DropUniqueConstraint|DropSchema|RenameColumn|RenameTable|AlterColumn)\b")
_EF_ADDITIVE = re.compile(
    r"migrationBuilder\.(CreateTable|AddColumn|CreateIndex|AddForeignKey|AddPrimaryKey|"
    r"AddUniqueConstraint|CreateSchema|Sql)\b")
_EF_ANY_OP = re.compile(r"migrationBuilder\.[A-Z]\w+\(")
_DJ_DESTRUCTIVE = re.compile(
    r"migrations\.(DeleteModel|RemoveField|RenameField|RenameModel|AlterField|"
    r"RemoveConstraint|RemoveIndex|AlterUniqueTogether|AlterIndexTogether)\b")
_DJ_ADDITIVE = re.compile(
    r"migrations\.(CreateModel|AddField|AddIndex|AddConstraint|AlterModelOptions|RunSQL|RunPython)\b")
_DJ_ANY_OP = re.compile(r"migrations\.[A-Z]\w+\(")


def _ef_up_body(text: str) -> str:
    """The body of 'void Up(…)' (brace-matched); the whole text when there is no Up method."""
    m = re.search(r"\bvoid\s+Up\s*\([^)]*\)\s*\{", text)
    if not m:
        return text
    i, depth = m.end(), 1
    while i < len(text) and depth:
        depth += 1 if text[i] == "{" else -1 if text[i] == "}" else 0
        i += 1
    return text[m.end():i - 1]


def classify_migration(text, stack: str) -> str:
    """'empty' | 'additive' | 'destructive' for a generated migration's source. Pure.

    DESTRUCTIVE wins (a Drop/Rename/Alter can lose data → surface, never auto-commit).
    A migration with no recognizable operation at all is 'empty' → discard. Unknown
    stack → 'additive' (never claim empty for something we can't read). Never raises."""
    t = text if isinstance(text, str) else ""
    if stack == "ef":
        # migfix2 2026-11-10: only Up() says what the migration DOES to the database — every
        # generated CreateTable / AddColumn migration has DropTable / DropColumn in Down(), which
        # made a purely additive migration read 'destructive' and dropped it.
        t = _ef_up_body(t)
        if _EF_DESTRUCTIVE.search(t):
            return "destructive"
        return "additive" if (_EF_ADDITIVE.search(t) or _EF_ANY_OP.search(t)) else "empty"
    if stack == "django":
        if _DJ_DESTRUCTIVE.search(t):
            return "destructive"
        return "additive" if (_DJ_ADDITIVE.search(t) or _DJ_ANY_OP.search(t)) else "empty"
    return "additive"



# ── migration-scope-trim (2026-11-18) ─────────────────────────────────
# Example «Advisor»: a step that only ADDED three new tables was refused with
# "it removes or renames existing data" — 'dotnet ef migrations add' diffs the WHOLE
# model against the snapshot, so pre-existing drift on tables this change never
# touched (AlterColumn / Drop… on other tables) rode along and made the whole file
# 'destructive'. Ops on tables the change does not mention are not this change's
# operations: they are trimmed out of Up() and Down(), recorded, and told to the
# owner; what remains is classified as before (a destructive op on a table the
# change DOES mention still refuses). Conservative: a table counts as "mentioned"
# when its name appears anywhere in the change's diff or entity evidence.
def scope_trim_on() -> bool:
    return True


def _ef_body_span(text: str, method: str) -> tuple:
    m = re.search(r"\bvoid\s+" + method + r"\s*\([^)]*\)\s*\{", text)
    if not m:
        return -1, -1
    i, depth = m.end(), 1
    while i < len(text) and depth:
        depth += 1 if text[i] == "{" else -1 if text[i] == "}" else 0
        i += 1
    return m.end(), i - 1


def ef_statements(body: str) -> list:
    """[(start, end, op, table)] of every top-level migrationBuilder.Op(...); statement."""
    out = []
    for m in re.finditer(r"migrationBuilder\s*\.\s*([A-Z]\w*)\s*(?:<[^>]*>)?\s*\(", body):
        if any(s <= m.start() < e for s, e, _o, _t in out):
            continue
        i, depth = m.end() - 1, 0
        while i < len(body):
            ch = body[i]
            if ch == '"':
                i += 1
                while i < len(body) and body[i] != '"':
                    i += 2 if body[i] == "\\" else 1
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        j = body.find(";", i)
        end = (j + 1) if j >= 0 else i + 1
        stmt = body[m.start():end]
        t = re.search(r"\btable\s*:\s*\"([^\"]+)\"", stmt) or re.search(r"\bname\s*:\s*\"([^\"]+)\"", stmt)
        out.append((m.start(), end, m.group(1), t.group(1) if t else ""))
    return out


def _tidy_body(body: str) -> str:
    """PURE. A trimmed Up()/Down() body without the blank lines the removed statements left
    (sq-advisor-migration 2026-11-18: v1API#452's generated file kept 5 whitespace-only blocks).
    Keeps the text on the brace lines; drops leading/trailing blank lines and collapses runs."""
    lines = body.split("\n")
    if len(lines) < 3:
        return body
    mid: list = []
    for ln in lines[1:-1]:
        if not ln.strip():
            if mid and mid[-1] != "":
                mid.append("")
            continue
        mid.append(ln)
    while mid and mid[-1] == "":
        mid.pop()
    return "\n".join([lines[0], *mid, lines[-1]])


def trim_out_of_scope(text: str, mentioned: set) -> tuple:
    """(new_text, trimmed:[{"op","table"}]) — EF migration ops on tables the change
    never mentions removed from Up() and Down(). Tables CREATED by this migration
    are always in scope. Pure; returns (text, []) when nothing to trim."""
    try:
        us, ue = _ef_body_span(text, "Up")
        if us < 0:
            return text, []
        up = ef_statements(text[us:ue])
        created = {t.lower() for _s, _e, op, t in up if op == "CreateTable" and t}
        scope = created | {str(x).lower() for x in (mentioned or set()) if x}
        foreign = {t.lower() for _s, _e, _op, t in up if t and t.lower() not in scope}
        if not foreign or not created:
            return text, []
        trimmed = [{"op": op, "table": t} for _s, _e, op, t in up if t and t.lower() in foreign]
        new = text
        for meth in ("Down", "Up"):    # Down first: it sits after Up, offsets stay valid
            s, e = _ef_body_span(new, meth)
            if s < 0:
                continue
            body, cut = new[s:e], False
            for bs, be, _op, t in sorted(ef_statements(body), reverse=True):
                if t and t.lower() in foreign:
                    body, cut = body[:bs] + body[be:], True
            new = new[:s] + (_tidy_body(body) if cut else body) + new[e:]
        return new, trimmed
    except Exception as _swallowed:  # noqa: BLE001
        __import__("observability.logging", fromlist=["get_logger"]).get_logger("v2.migration_autogen").debug("best_effort_default", error=type(_swallowed).__name__)
        return text, []


def mentioned_names(diffs: dict, evidence: list) -> set:
    """Identifiers the change mentions: every word of its diffs + entity evidence."""
    out: set = set()
    for d in (diffs or {}).values():
        if isinstance(d, str):
            out |= set(re.findall(r"[A-Za-z_]\w{2,}", d[:400_000]))
    for ev in evidence or []:
        if isinstance(ev, dict):
            out |= {str(f) for f in ev.get("fields") or []}
            p = str(ev.get("path") or "")
            if p:
                out.add(os.path.splitext(os.path.basename(p))[0])
    return out


# ── Repo scanners + project resolution (filesystem I/O; best-effort) ──────
_WALK_PRUNE = {".git", "node_modules", "bin", "obj", ".vs", "dist", "build",
               ".venv", "venv", "__pycache__", "packages", ".idea"}


def detect_repo_migration_stacks(workspace) -> list:
    """Which ORM migration systems the repo ALREADY uses — subset of ['ef','django'].
    `owes_migration` gates on this so we NEVER introduce a migration system a repo
    doesn't already run. os.walk with pruning + early-exit (bounded on huge repos).
    Best-effort; never raises → [] on any error."""
    root = str(workspace or "")
    found: set = set()
    try:
        if not root or not os.path.isdir(root):
            return []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _WALK_PRUNE]
            base = os.path.basename(dirpath)
            if "ef" not in found and base.lower() == "migrations":
                if any(f.endswith(".cs") and not _EF_SNAPSHOT.search(f) for f in filenames):
                    found.add("ef")
            if "django" not in found and base == "migrations":
                if any(re.match(r"\d{4}.*\.py$", f) for f in filenames):
                    found.add("django")
            if len(found) == 2:
                break
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_autogen.detect_stacks_failed", error=type(e).__name__)
    return sorted(found)


def _snapshot_project(ef_csprojs: list) -> str:
    """The EF project whose folder holds the model snapshot (*ModelSnapshot.cs) — the migrations assembly, where
    the DbContext lives ('' = none / flag off). sq-pr159-behaviour (acmev1#159, 2026-11-25): with no changed
    path to anchor on, the FIRST csproj referencing EF Core was taken — ACA.API (it references the EF packages too)
    — and «dotnet ef … --project ACA.API» answered «No DbContext was found» (the context and snapshot live in
    ACA.Data). ef-project-snapshot, default on."""
    found = []
    for p in ef_csprojs or []:
        pdir = os.path.dirname(p)
        hit = False
        for dirpath, dirnames, filenames in os.walk(pdir):
            dirnames[:] = [d for d in dirnames if d not in _WALK_PRUNE]
            if any(f.endswith("ModelSnapshot.cs") for f in filenames):
                hit = True
                break
        if hit:
            found.append(p)
    # nested projects: the deepest folder that holds the snapshot is the migrations project
    return max(found, key=lambda x: os.path.dirname(x).count(os.sep)) if found else ""


def resolve_ef_projects(workspace, changed_paths=None) -> tuple:
    """(project, startup) for `dotnet ef` on a multi-project solution — both relative
    to `workspace`, '' when unknown (EF then works from cwd if single-project).

    project = the .csproj nearest-above the changed EF entity that references EF Core
    (the DbContext's project); startup = a web/exe .csproj (Microsoft.NET.Sdk.Web).
    Best-effort; never raises."""
    root = str(workspace or "")
    project, startup = "", ""
    try:
        if not root or not os.path.isdir(root):
            return ("", "")
        csprojs: list = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _WALK_PRUNE]
            for f in filenames:
                if f.endswith(".csproj"):
                    csprojs.append(os.path.join(dirpath, f))
        def _rel(p):
            return os.path.relpath(p, root).replace("\\", "/")
        def _read(p):
            try:
                with open(p, encoding="utf-8", errors="replace") as fh:
                    return fh.read()
            except Exception as _re:  # noqa: BLE001
                _log.debug("migration_autogen.csproj_read_failed", error=type(_re).__name__)
                return ""
        # startup: first web/exe project
        for p in csprojs:
            txt = _read(p)
            if 'Sdk="Microsoft.NET.Sdk.Web"' in txt or "<OutputType>Exe</OutputType>" in txt:
                startup = _rel(p)
                break
        # project: the EF-Core-referencing project nearest-above a changed entity, else
        # the first csproj that references EF Core.
        ef_csprojs = [p for p in csprojs if "Microsoft.EntityFrameworkCore" in _read(p)]
        changed_dirs = [os.path.dirname(os.path.join(root, _norm(c)))
                        for c in (changed_paths or []) if _norm(c)]
        for p in ef_csprojs:
            pdir = os.path.dirname(p)
            if any(cd == pdir or cd.startswith(pdir + os.sep) for cd in changed_dirs):
                project = _rel(p)
                break
        if not project and ef_csprojs:
            project = _rel(_snapshot_project(ef_csprojs) or ef_csprojs[0])
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_autogen.resolve_ef_failed", error=type(e).__name__)
    return (project, startup)


_EF_BODY = re.compile(r"(^|/)Migrations/\d+_.+\.cs$", re.IGNORECASE)
_EF_DESIGNER = re.compile(r"\.Designer\.cs$", re.IGNORECASE)
_DJ_BODY = re.compile(r"(^|/)migrations/\d{4}.+\.py$")


def is_migration_body(path, stack: str) -> bool:
    """True if `path` is the actual migration BODY to classify — NOT the EF Designer
    partial or the ModelSnapshot (which the generator also writes/updates but which
    carry no Up/Down ops). Pure."""
    s = _norm(path)
    if not s:
        return False
    s = "/" + s
    if stack == "ef":
        return bool(_EF_BODY.search(s)) and not _EF_DESIGNER.search(s) and not _EF_SNAPSHOT.search(s)
    if stack == "django":
        b = os.path.basename(s)
        return bool(_DJ_BODY.search(s)) and b != "__init__.py"
    return False


def list_migration_files(workspace, stack: str) -> set:
    """Set of every migration-related file (relative, '/'-normalized) under the repo's
    migration dirs for a stack — EF: *.cs under Migrations/; Django: *.py under
    migrations/. Snapshotted before+after generation so the wiring can diff the NEW
    files (body + EF Designer + updated snapshot). Best-effort; never raises → set()."""
    root = str(workspace or "")
    out: set = set()
    try:
        if not root or not os.path.isdir(root):
            return out
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _WALK_PRUNE]
            base = os.path.basename(dirpath)
            if stack == "ef" and base.lower() == "migrations":
                ext = ".cs"
            elif stack == "django" and base == "migrations":
                ext = ".py"
            else:
                continue
            for f in filenames:
                if f.endswith(ext):
                    out.add(os.path.relpath(os.path.join(dirpath, f), root).replace("\\", "/"))
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_autogen.list_files_failed", error=type(e).__name__)
    return out


def resolve_django_app(workspace, changed_paths=None) -> str:
    """The Django app LABEL to pass to `makemigrations` — the dir name holding the
    changed models.py/models package. '' → makemigrations scans all apps. Best-effort."""
    try:
        for c in (changed_paths or []):
            np = _norm(c)
            if not np:
                continue
            if re.search(r"(^|/)models(/.+)?\.py$|/models\.py$", "/" + np):
                # app = dir containing models.py, or the package parent of models/
                parts = np.split("/")
                if "models" in parts:
                    i = parts.index("models")
                    if i >= 1:
                        return parts[i - 1]
                if parts and parts[-1].endswith(".py"):
                    return parts[-2] if len(parts) >= 2 else ""
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_autogen.resolve_django_failed", error=type(e).__name__)
    return ""


def autogen_mode() -> str:
    """off | shadow | on (default ON — wired into the executor
    commit path per the founder 'no shadow-parked features' rule; flip off to roll back).
    On `on` the pipeline RUNS the stack's generator in the builder and commits an
    ADDITIVE migration into the PR; a DESTRUCTIVE one is surfaced, never auto-committed;
    an empty one is discarded. It never BLOCKS the spec (founder: force, don't block)."""
    return "on"


__all__ = [
    "migration_present", "entity_change_stack", "owes_migration",
    "build_migration_command", "classify_migration",
    "detect_repo_migration_stacks", "resolve_ef_projects", "resolve_django_app",
    "is_migration_body", "list_migration_files", "autogen_mode",
]
