"""v2/migration_integrity.py — migration-integrity-gate (default on; migfix2, owner
2026-11-10 13:02 UTC).

Live case S-3T1YSE (Example v1API PR #431): the request added two tables (entity + DbSet), the
generator failed, and the pull request opened READY with no database change file at all; the
final card even told the owner which PR to merge first. Earlier (#417) a hand-written EF migration
shipped without its Designer file (no [Migration] attribute, so 'database update' skipped it).

Before a pull request leaves draft, every data-model change of the request must carry a sound
migration for the repo's own migration system:

  EF Core   a migration body exists for the change; the class carries [DbContext(typeof(X))] AND
            [Migration("<14-digit id>_<Name>")] (main file or .Designer.cs); the id sorts after the
            newest existing migration; the ModelSnapshot is updated and holds every table the
            migration creates; Up/Down agree (every table/column Up creates, Down drops).
  Alembic   revision + down_revision; down_revision is the current head; upgrade()+downgrade().
  Django    class Migration; number after the app's newest; depends on the app's newest.
  Prisma    <ts>_<name>/migration.sql after the newest, not empty; schema.prisma changed with it.
  Rails     <ts>_*.rb after the newest; change / up+down; schema.rb / structure.sql updated.
  Knex      <ts>_*.js|ts after the newest; up + down.
  TypeORM   <ts>-*.ts after the newest; MigrationInterface with up + down.
  Laravel   YYYY_MM_DD_HHMMSS_*.php after the newest; up + down.

A missing migration for an EF / Django / Prisma model change is reported too (the stacks whose
model files Squad can read; for the others only the migration files themselves are checked).

What happens with a problem (wired in v2/migration_check.run_step and the PR-open paths):
  1. the step's own generator (with the design-time fallback, v2/migration_designtime);
  2. ONE executor follow-up pass in the same step with a precise repair directive;
  3. still failing → the pull request stays a DRAFT, the success gate holds needs_migration and
     the owner card says so in plain words; no 'merge X first' for that PR.

Pure checks over files on disk; never raises.
"""
from __future__ import annotations

import os
import re
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.migration_integrity")

DRAFT_PREFIX = "mig_draft:"
_OFF = {"off", "0", "false", "no"}


def enabled() -> bool:
    """env > flag store row > default ON (rollback = row value off, no restart)."""
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_integrity.flag_failed", error=type(e).__name__)
        return True


def _norm(p: Any) -> str:
    return str(p or "").replace("\\", "/").lstrip("./") if isinstance(p, str) else ""


def _read(workspace: str, rel: str, limit: int = 400_000) -> str:
    try:
        with open(os.path.join(str(workspace), rel), encoding="utf-8", errors="replace") as fh:
            return fh.read(limit)
    except OSError as e:
        _log.debug("migration_integrity.read_failed", error=type(e).__name__)
        return ""


def _p(kind: str, path: str = "", detail: str = "") -> dict:
    return {"kind": kind, "path": path, "detail": str(detail or "")[:240]}


# ── stacks: which migration files a path is ───────────────────────────────────

_STACK_RX = (
    ("ef", re.compile(r"(^|/)Migrations/(\d{14})_[^/]+\.cs$", re.I)),
    ("alembic", re.compile(r"(^|/)(?:alembic|migrations)/versions/([^/]+)\.py$")),
    ("django", re.compile(r"(^|/)migrations/(\d{4})_[^/]+\.py$")),
    ("prisma", re.compile(r"(^|/)prisma/migrations/(\d{14})_[^/]+/migration\.sql$")),
    ("rails", re.compile(r"(^|/)db/migrate/(\d{14})_[^/]+\.rb$")),
    ("laravel", re.compile(r"(^|/)database/migrations/(\d{4}_\d{2}_\d{2}_\d{6})_[^/]+\.php$")),
    ("typeorm", re.compile(r"(^|/)migrations?/(\d{13,14})-[^/]+\.ts$")),
    ("knex", re.compile(r"(^|/)migrations/(\d{14})_[^/]+\.(?:js|ts|cjs|mjs)$")),
)


def stack_of(path: str) -> tuple:
    """PURE. (stack, sort key) of a migration file path, ('', '') when it is none. The EF
    Designer partial and the ModelSnapshot are not migrations."""
    s = "/" + _norm(path)
    if re.search(r"\.Designer\.cs$|ModelSnapshot\.cs$", s, re.I):
        return "", ""
    for stack, rx in _STACK_RX:
        m = rx.search(s)
        if m:
            if stack == "django" and os.path.basename(s) == "__init__.py":
                return "", ""
            return stack, m.group(2)
    return "", ""


_SCAN_PRUNE = {".git", "node_modules", "bin", "obj", ".vs", "dist", "build", ".venv", "venv",
               "__pycache__", "packages", ".idea", "vendor"}


def scan(workspace: str, limit: int = 20_000) -> set:
    """Every migration file on disk (all stacks), relative. Bounded; never raises."""
    out: set = set()
    root = str(workspace or "")
    try:
        if not root or not os.path.isdir(root):
            return out
        n = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _SCAN_PRUNE]
            for f in filenames:
                n += 1
                if n > limit:
                    return out
                rel = os.path.relpath(os.path.join(dirpath, f), root).replace("\\", "/")
                if stack_of(rel)[0]:
                    out.add(rel)
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_integrity.scan_failed", error=type(e).__name__)
    return out


def migration_files(paths) -> dict:
    """PURE. {stack: [paths]} of the migration files among paths."""
    out: dict = {}
    for p in paths or []:
        st, _k = stack_of(p)
        if st:
            out.setdefault(st, []).append(_norm(p))
    return out


def _same_dir(a: str, b: str) -> bool:
    return os.path.dirname(_norm(a)) == os.path.dirname(_norm(b))


def _newest_before(path: str, stack: str, before) -> str:
    """The newest existing migration key of the same stack in the same directory."""
    keys = []
    for b in before or ():
        st, k = stack_of(b)
        if st != stack or _norm(b) == _norm(path):
            continue
        if stack == "prisma":
            same = os.path.dirname(os.path.dirname(_norm(b))) == os.path.dirname(os.path.dirname(_norm(path)))
        else:
            same = _same_dir(b, path)
        if same:
            keys.append(k)
    return max(keys) if keys else ""


# ── EF Core ────────────────────────────────────────────────────────────────

_ATTR_CTX = re.compile(r"\[\s*DbContext\s*\(\s*typeof\s*\(\s*([\w.]+)\s*\)\s*\)\s*\]")
_ATTR_MIG = re.compile(r"\[\s*Migration\s*\(\s*\"([^\"]+)\"\s*\)\s*\]")
_CREATE_TABLE = re.compile(r"CreateTable\s*\(\s*name:\s*\"(\w+)\"")
_DROP_TABLE = re.compile(r"DropTable\s*\(\s*name:\s*\"(\w+)\"")
_ADD_COL = re.compile(r"AddColumn<[^>]+>\s*\(\s*name:\s*\"(\w+)\",\s*(?:schema:\s*\"\w+\",\s*)?table:\s*\"(\w+)\"")
_DROP_COL = re.compile(r"DropColumn\s*\(\s*name:\s*\"(\w+)\",\s*(?:schema:\s*\"\w+\",\s*)?table:\s*\"(\w+)\"")
_OP = re.compile(r"migrationBuilder\.[A-Z]\w*\s*[<(]")


def _method_body(text: str, name: str) -> str:
    """The body of 'void Up(' / 'void Down(' (brace-matched)."""
    m = re.search(r"\bvoid\s+" + name + r"\s*\([^)]*\)\s*\{", text)
    if not m:
        return ""
    i, depth = m.end(), 1
    while i < len(text) and depth:
        c = text[i]
        depth += 1 if c == "{" else -1 if c == "}" else 0
        i += 1
    return text[m.end():i - 1]


def up_down_problems(text: str) -> list:
    """PURE. Up and Down disagree: a table / column Up creates is not removed by Down, or Down is
    empty while Up does something."""
    up, down = _method_body(text, "Up"), _method_body(text, "Down")
    if not up and not down:
        return [_p("up_down_missing", detail="no Up/Down methods")]
    out = []
    if _OP.search(up) and not _OP.search(down):
        out.append(_p("up_down_mismatch", detail="Down() does nothing while Up() changes the schema"))
        return out
    miss_t = [t for t in _CREATE_TABLE.findall(up) if t not in set(_DROP_TABLE.findall(down))]
    dropped_cols = set(_DROP_COL.findall(down))
    dropped_tables = set(_DROP_TABLE.findall(down))
    miss_c = [f"{t}.{c}" for c, t in _ADD_COL.findall(up) if (c, t) not in dropped_cols and t not in dropped_tables]
    if miss_t or miss_c:
        out.append(_p("up_down_mismatch", detail="Down() does not undo: " + ", ".join((miss_t + miss_c)[:6])))
    return out


def ef_problems(workspace: str, added, modified, before) -> list:
    """Problems of the EF migrations a change ADDS (bodies under Migrations/). Never raises."""
    out: list = []
    try:
        added = [_norm(p) for p in added or []]
        modified = {_norm(p) for p in modified or []}
        bodies = [p for p in added if stack_of(p)[0] == "ef"]
        if not bodies:
            return []
        snaps = [p for p in set(added) | modified if p.endswith("ModelSnapshot.cs")]
        snap_text = "\n".join(_read(workspace, s) for s in snaps)
        for b in bodies:
            text = _read(workspace, b)
            designer = re.sub(r"\.cs$", ".Designer.cs", b)
            dtext = _read(workspace, designer) if os.path.isfile(os.path.join(str(workspace), designer)) else ""
            both = text + "\n" + dtext
            if not _ATTR_CTX.search(both) or not _ATTR_MIG.search(both):
                miss = [n for n, rx in (("[DbContext(typeof(…))]", _ATTR_CTX), ("[Migration(\"…\")]", _ATTR_MIG))
                        if not rx.search(both)]
                out.append(_p("missing_attributes", b, "missing " + " and ".join(miss)
                              + ("" if dtext else " (no .Designer.cs file)")))
            mid = (_ATTR_MIG.search(both).group(1) if _ATTR_MIG.search(both) else os.path.basename(b)[:-3])
            ts = mid.split("_", 1)[0]
            if not re.fullmatch(r"\d{14}", ts):
                out.append(_p("bad_id", b, f"migration id {mid[:60]} does not start with a 14-digit timestamp"))
            else:
                newest = _newest_before(b, "ef", before)
                if newest and ts <= newest:
                    out.append(_p("id_not_latest", b, f"id {ts} is not after the newest existing {newest}"))
                if not os.path.basename(b).startswith(ts):
                    out.append(_p("bad_id", b, f"file name does not match the migration id {mid[:60]}"))
            out += [{**p, "path": b} for p in up_down_problems(text)]
            created = _CREATE_TABLE.findall(_method_body(text, "Up"))
            if not snaps:
                out.append(_p("snapshot_not_updated", b, "the model snapshot was not updated"))
            else:
                gone = [t for t in created if not re.search(r"ToTable\(\s*\"" + re.escape(t) + r"\"", snap_text)]
                if gone:
                    out.append(_p("snapshot_missing_entity", snaps[0],
                                  "the model snapshot does not contain: " + ", ".join(gone[:6])))
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_integrity.ef_failed", error=type(e).__name__)
    return out


# ── the other stacks ─────────────────────────────────────────────────────────

def _alembic_head(workspace: str, before, folder: str) -> str:
    revs, downs = set(), set()
    for b in before or ():
        if stack_of(b)[0] != "alembic" or os.path.dirname(_norm(b)) != folder:
            continue
        t = _read(workspace, b, 60_000)
        r = re.search(r"^revision\s*(?::\s*\w+\s*)?=\s*['\"](\w+)['\"]", t, re.M)
        dm = re.search(r"^down_revision\s*(?::[^=]+)?=\s*(.+)$", t, re.M)
        d = re.findall(r"['\"](\w+)['\"]", dm.group(1)) if dm else []
        if r:
            revs.add(r.group(1))
        downs |= set(d)
    heads = sorted(revs - downs)
    return heads[0] if len(heads) == 1 else ""


def generic_problems(workspace: str, stack: str, added, modified, before) -> list:
    """Problems of the non-EF migrations a change adds. Never raises."""
    out: list = []
    try:
        modified = {_norm(p) for p in modified or []}
        files = [p for p in (_norm(a) for a in added or []) if stack_of(p)[0] == stack]
        for f in files:
            t = _read(workspace, f)
            key = stack_of(f)[1]
            newest = _newest_before(f, stack, before) if stack != "alembic" else ""
            if newest and key <= newest:
                out.append(_p("id_not_latest", f, f"{key} is not after the newest existing {newest}"))
            if stack == "alembic":
                if not re.search(r"^revision\b", t, re.M) or not re.search(r"^down_revision\b", t, re.M):
                    out.append(_p("missing_attributes", f, "missing revision / down_revision"))
                head = _alembic_head(workspace, before, os.path.dirname(f))
                m = re.search(r"^down_revision\s*(?::[^=]+)?=\s*['\"](\w+)['\"]", t, re.M)
                if head and m and m.group(1) != head:
                    out.append(_p("id_not_latest", f, f"down_revision {m.group(1)} is not the current head {head}"))
                if "def upgrade(" not in t or "def downgrade(" not in t:
                    out.append(_p("up_down_missing", f, "needs upgrade() and downgrade()"))
            elif stack == "django":
                if "class Migration(" not in t:
                    out.append(_p("missing_attributes", f, "no class Migration"))
                if newest:
                    prev = next((os.path.basename(_norm(b))[:-3] for b in before or ()
                                 if stack_of(b) == ("django", newest) and _same_dir(b, f)), "")
                    if prev and prev not in t:
                        out.append(_p("id_not_latest", f, f"does not depend on the newest migration {prev}"))
            elif stack == "prisma":
                if not t.strip():
                    out.append(_p("up_down_missing", f, "migration.sql is empty"))
                if not any(m.endswith("schema.prisma") for m in modified | set(_norm(a) for a in added or [])):
                    out.append(_p("snapshot_not_updated", f, "schema.prisma was not changed with it"))
            elif stack == "rails":
                if not re.search(r"def change\b", t) and not (re.search(r"def up\b", t) and re.search(r"def down\b", t)):
                    out.append(_p("up_down_missing", f, "needs change, or up and down"))
                schema = [s for s in ("db/schema.rb", "db/structure.sql")
                          if os.path.isfile(os.path.join(str(workspace), os.path.dirname(os.path.dirname(f)), os.path.basename(s)))]
                if schema and not any(m.endswith(("db/schema.rb", "db/structure.sql")) for m in modified):
                    out.append(_p("snapshot_not_updated", f, "db/schema.rb was not updated"))
            elif stack == "knex":
                if not re.search(r"\bup\b", t) or not re.search(r"\bdown\b", t):
                    out.append(_p("up_down_missing", f, "needs up and down"))
            elif stack == "typeorm":
                if "MigrationInterface" not in t or not re.search(r"\bup\s*\(", t) or not re.search(r"\bdown\s*\(", t):
                    out.append(_p("up_down_missing", f, "needs a MigrationInterface class with up and down"))
            elif stack == "laravel":
                if not re.search(r"function\s+up\s*\(", t) or not re.search(r"function\s+down\s*\(", t):
                    out.append(_p("up_down_missing", f, "needs up() and down()"))
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_integrity.generic_failed", ma_stack=stack, error=type(e).__name__)
    return out


def check(workspace: str, name_status: list, before) -> list:
    """Every problem of the migration files a change adds (all stacks). name_status = [(A|M|D,
    path)] of the staged change; before = migration files on disk before the step. Never raises."""
    if not enabled():
        return []
    added = [p for s, p in name_status or [] if s == "A"]
    modified = [p for s, p in name_status or [] if s == "M"]
    out: list = []
    for st in migration_files(added):
        out += ef_problems(workspace, added, modified, before) if st == "ef" else \
            generic_problems(workspace, st, added, modified, before)
    return out[:12]


# ── owed for stacks migration_autogen does not cover ─────────────────────────

def prisma_owed(changed, repo_has_prisma_migrations: bool) -> bool:
    """PURE. schema.prisma changed, the repo keeps prisma migrations, the change adds none."""
    ch = [_norm(p) for p in changed or []]
    return bool(repo_has_prisma_migrations and any(p.endswith("schema.prisma") for p in ch)
                and "prisma" not in migration_files(ch))


def repo_has_prisma_migrations(workspace: str) -> bool:
    try:
        for d in ("prisma/migrations",):
            p = os.path.join(str(workspace), d)
            if os.path.isdir(p) and any(os.path.isfile(os.path.join(p, x, "migration.sql")) for x in os.listdir(p)):
                return True
    except OSError as e:
        _log.debug("migration_integrity.prisma_scan_failed", error=type(e).__name__)
    return False


# ── the repair directive (ONE executor follow-up in the same step) ──────────

_KIND_EN = {
    "migration_missing": "there is no migration for this data-model change",
    "missing_attributes": "the migration class lacks its identifying attributes",
    "bad_id": "the migration id is not a proper timestamped id",
    "id_not_latest": "the migration does not come after the newest existing migration",
    "snapshot_not_updated": "the model snapshot / schema file was not updated",
    "snapshot_missing_entity": "the model snapshot does not contain the new tables",
    "up_down_mismatch": "Up and Down do not match",
    "up_down_missing": "the migration has no Up/Down (upgrade/downgrade) methods",
    "designer_empty": "the migration's designer file has no target model (BuildTargetModel is missing or empty)",
}


def summary(problems: list) -> list:
    """PURE. One plain English line per problem (the card / the directive)."""
    out = []
    for p in problems or []:
        line = _KIND_EN.get(p.get("kind"), "the migration needs a fix")
        if p.get("detail"):
            line += f" ({p['detail']})"
        if p.get("path"):
            line += f": {p['path']}"
        out.append(line)
    return out[:8]


def repair_directive(problems: list, stack: str = "ef", entity: Optional[list] = None) -> str:
    """The executor follow-up task: fix exactly these migration problems, in this step."""
    lines = "\n".join(f"- {s}" for s in summary(problems))
    ents = ", ".join(str(e.get("path") or "") for e in entity or [] if e.get("path"))[:400]
    ef = ("For EF Core write BOTH files: Migrations/<yyyyMMddHHmmss>_<Name>.cs (partial class with "
          "Up/Down) and <same>.Designer.cs carrying [DbContext(typeof(<YourContext>))] and "
          "[Migration(\"<yyyyMMddHHmmss>_<Name>\")] plus BuildTargetModel; use a timestamp AFTER the "
          "newest existing migration; update <Context>ModelSnapshot.cs with every new entity / column; "
          "Down() must drop exactly what Up() creates. Copy the conventions of the newest existing "
          "migration and its Designer file.\n" if stack == "ef" else
          "Follow the conventions of the newest existing migration in the same folder (id/number after "
          "it, dependency / down_revision on it, both up and down), and update the schema file the repo "
          "keeps.\n")
    return ("\n\n## REQUIRED — database migration integrity (this step)\n"
            "This step changes the data model, and the pull request can't be marked ready until its "
            "migration is complete. Fix exactly this, nothing else:\n" + lines + "\n"
            + (f"Data-model files of this request: {ents}\n" if ents else "")
            + ef
            + "Do not change any other file. Don't run a build or a scaffolding tool in the background.")


def followup_task(result: Any, repair_iter: int, max_iters: int) -> str:
    """The serial-todo loop's ONE migration follow-up: the step's result carries integrity problems
    (spec_pipeline._run_one_serial_todo_inner) and a repair pass is still allowed → the directive
    appended to the step's task, else ''. Never raises."""
    try:
        if not enabled() or repair_iter >= max_iters or not isinstance(result, dict):
            return ""
        probs = [p for p in result.get("migration_integrity") or [] if isinstance(p, dict)]
        if not probs:
            return ""
        stack = next((p.get("stack") for p in probs if p.get("stack")), "") or \
            stack_of(next((p.get("path") for p in probs if stack_of(p.get("path") or "")[0]), ""))[0]
        _log.warning("migration_integrity.followup_pass", iter=repair_iter,
                     kinds=",".join(str(p.get("kind")) for p in probs)[:200])
        return repair_directive(probs, stack or "ef")
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_integrity.followup_failed", error=type(e).__name__)
        return ""


# ── the PR gate ────────────────────────────────────────────────────────────

def _spec_id_of(session: Any) -> str:
    if not isinstance(session, dict):
        return ""
    d = session.get("data")
    if isinstance(d, str):
        import json  # noqa: PLC0415
        try:
            d = json.loads(d or "{}")
        except ValueError as e:
            _log.debug("migration_integrity.session_data_unreadable", error=type(e).__name__)
            d = {}
    return str((d or {}).get("spec_id") or "") if isinstance(d, dict) else ""


def pr_needs_migration(analysis: Any, project_id: str) -> Optional[dict]:
    """PURE. The request's own records for this project say a migration is missing / broken →
    {owed, problems, failure} else None."""
    from v2 import migration_check as mc  # noqa: PLC0415
    recs = mc.records_of(analysis, project_id)
    if not recs:
        return None
    ev = mc.evaluate_request(recs)
    probs = [w for w in ev.get("warnings") or []]
    if ev.get("owed") or probs:
        return {"owed": bool(ev.get("owed")), "problems": probs, "failure": ev.get("failure") or ""}
    return None


def keep_draft_for(spec_id: str, project_id: str, *, get_spec=None, update_spec=None) -> bool:
    """At PR open / ready: True = keep (or open) the pull request as a DRAFT because the request's
    migration for this project is missing or broken; records 'mig_draft:<project>' so the card
    says so honestly and the follow-up may flip it back. Never raises (False on error)."""
    try:
        if not enabled() or not spec_id or not project_id:
            return False
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        an = spec.get("analysis") if isinstance(spec.get("analysis"), dict) else {}
        need = pr_needs_migration(an, project_id)
        if not need:
            return False
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        from datetime import datetime, timezone  # noqa: PLC0415
        update_spec(spec_id, analysis={DRAFT_PREFIX + project_id: {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "owed": need["owed"],
            "problems": [p.get("kind") for p in need["problems"]][:8]}})
        _log.warning("migration_integrity.pr_kept_draft", spec_id=spec_id[:16], project=project_id[:20],
                     owed=need["owed"], problems=",".join(str(p.get("kind")) for p in need["problems"])[:200])
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_integrity.keep_draft_failed", error=type(e).__name__)
        return False


def keep_draft_for_session(session: Any, project_id: str) -> bool:
    return keep_draft_for(_spec_id_of(session), project_id)


def drafted(analysis: Any, project_id: str) -> bool:
    a = analysis if isinstance(analysis, dict) else {}
    return bool(a.get(DRAFT_PREFIX + str(project_id or "")))


__all__ = ["enabled", "check", "ef_problems", "generic_problems", "up_down_problems", "stack_of",
           "migration_files", "prisma_owed", "repo_has_prisma_migrations", "summary",
           "repair_directive", "followup_task", "scan", "pr_needs_migration", "keep_draft_for", "keep_draft_for_session",
           "drafted", "DRAFT_PREFIX"]
