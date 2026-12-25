"""v2/migration_check.py — the per-step ORM migration check, moved out of claude_runner
(#618 "force, don't block") + the 2026-11-08 fixes (Alex approved 12:57 UTC).

Live case S-4EGF95 (spec_8e1e21246a78476c, Example, 2026-11-08 12:34): todo 1 added two
fields to an EF entity; the per-step check tried to generate the migration, the generator
died in 10 s (the startup project was never restored — its output was thrown away) and the
customer got ONE hard-coded Levantine+English sentence that the outbound translator turned
into the same sentence twice (dialect + MSA) with a Latin «ef entity» inside — while todo 3
of the SAME request was the planned migration.

  M3 migration-card-v2 (default on): ONE English message built from facts (the entity
      files · why, the plain reason generation failed), rendered once in the user's
      language by the normal outbound path. No stack code, no tool names.
      off = the exact #618 text.
  M2 migration-autogen-diag (default on): restore the startup project first when its
      obj/project.assets.json is missing; keep the generator's stdout/stderr tail
      (secret-redacted, bounded) in the log and in the step's decision record; classify
      the failure: not_restored | build_failed | tool_missing | timeout | other.
      Never blocks the pipeline. off = no restore, no tail.
  M1 migration-autogen-spec-aware (default on): a LATER todo of the same request is a
      migration todo → the step defers (no generation, no message, a record only); the
      request is checked ONCE at the end over its own steps' records (a follow-up has its
      own spec → its own start). off = per-step as before.
  M4 migration-owner-card (default on): per-step messages are replaced by ONE
      end-of-request owner card (v2/migration_owner.py) + success-gate blocker
      needs_migration. off = per-step messages.

Records: spec.analysis key "mig_rec:<project>:<todo>" (top-level merge, like the success
gate's blockers) — the request's own steps, never the PR base. Never raises.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.migration_autogen")

REC_PREFIX = "mig_rec:"
NEEDS_MIGRATION = "needs_migration"
_OFF = {"off", "0", "false", "no"}
FAIL_CLASSES = ("not_restored", "build_failed", "tool_missing", "timeout", "design_time_context",
                "no_dbcontext", "multiple_contexts", "name_taken", "sdk_mismatch", "db_connection",
                "migration_conflict", "needs_input", "tool_error", "other")
TAIL_LINES, TAIL_LINE_CHARS, TAIL_CHARS = 40, 300, 3000


def _flag(name: str) -> bool:
    return (os.getenv(name, "on") or "on").strip().lower() not in _OFF


def card_v2_on() -> bool:
    return True


def diag_on() -> bool:
    return True


def spec_aware_on() -> bool:
    return True


def owner_card_on() -> bool:
    return True


# ── evidence: which entity files, and why (pure) ─────────────────────────────

_EF_PROP = re.compile(r"^([+-])\s*public\s+(?:virtual\s+|required\s+)*[\w<>\[\]?,. ]+?\s+(\w+)\s*\{\s*get",
                      re.M)
_DJ_FIELD = re.compile(r"^([+-])\s*(\w+)\s*=\s*models\.\w+(?:Field|Key)\b", re.M)
_DBSET = re.compile(r"^\+.*\bDbSet<", re.M)


def _norm(p: Any) -> str:
    return str(p or "").replace("\\", "/").lstrip("./") if isinstance(p, str) else ""


def entity_files(changed, stack: str) -> list:
    """PURE. The changed paths that are ORM entities for 'stack'."""
    from v2 import migration_autogen as ma  # noqa: PLC0415
    out = []
    for p in changed or []:
        s = _norm(p)
        if s and ma.entity_change_stack([s]) == stack and not ma.migration_present([s]):
            out.append(s)
    return out


def why_of(path: str, diff: str, added: bool = False) -> str:
    """PURE. Plain words for what an entity change does (English)."""
    d = diff if isinstance(diff, str) else ""
    adds = [m.group(2) for m in _EF_PROP.finditer(d) if m.group(1) == "+"] + \
        [m.group(2) for m in _DJ_FIELD.finditer(d) if m.group(1) == "+"]
    rems = [m.group(2) for m in _EF_PROP.finditer(d) if m.group(1) == "-"] + \
        [m.group(2) for m in _DJ_FIELD.finditer(d) if m.group(1) == "-"]
    gone = [r for r in rems if r not in adds]
    new = [a for a in adds if a not in rems]
    bits = []
    if added:
        bits.append("new data model")
    if new:
        bits.append(f"adds {len(new)} field{'s' if len(new) != 1 else ''} ({', '.join(new[:4])})")
    if gone:
        bits.append(f"removes {len(gone)} field{'s' if len(gone) != 1 else ''} ({', '.join(gone[:4])})")
    if _DBSET.search(d):
        bits.append("adds a table to the database context")
    return "; ".join(bits) or "changes the data model"


def fields_of(diff: str) -> list:
    """PURE. The field names a diff ADDS to an entity (EF properties / Django fields)."""
    d = diff if isinstance(diff, str) else ""
    rems = {m.group(2) for rx in (_EF_PROP, _DJ_FIELD) for m in rx.finditer(d) if m.group(1) == "-"}
    out = []
    for rx in (_EF_PROP, _DJ_FIELD):
        for m in rx.finditer(d):
            if m.group(1) == "+" and m.group(2) not in rems and m.group(2) not in out:
                out.append(m.group(2))
    return out[:12]


def evidence(changed, stack: str, diffs: Optional[dict] = None, added=()) -> list:
    """PURE. [{path, why, fields}] for the entity files of a change (≤ 8)."""
    diffs = diffs if isinstance(diffs, dict) else {}
    added = {_norm(a) for a in added or ()}
    return [{"path": p, "why": why_of(p, diffs.get(p, ""), p in added),
             "fields": fields_of(diffs.get(p, ""))}
            for p in entity_files(changed, stack)[:8]]


_COLS = (re.compile(r"\bname:\s*\"(\w+)\""), re.compile(r"\b(\w+)\s*=\s*table\.Column<"),
         re.compile(r"\bname=['\"](\w+)['\"]"), re.compile(r"\(\s*['\"](\w+)['\"]\s*,\s*models\."))


def columns_of(text: str) -> list:
    """PURE. Column / field names a migration body touches (EF AddColumn / CreateTable,
    Django AddField / CreateModel)."""
    out: list = []
    for rx in _COLS:
        for m in rx.finditer(text if isinstance(text, str) else ""):
            if m.group(1) not in out:
                out.append(m.group(1))
    return out[:200]


# ── M2: the generator's failure, kept and classified ─────────────────────────

def tail(stdout: Any, stderr: Any, workspace: str = "") -> str:
    """Last TAIL_LINES lines of stdout+stderr, secret-redacted, the workspace path
    replaced, each line ≤ TAIL_LINE_CHARS, total ≤ TAIL_CHARS. Never raises."""
    txt = "\n".join(str(x) for x in (stdout, stderr) if x)
    if workspace:
        txt = txt.replace(str(workspace).rstrip("/") + "/", "").replace(str(workspace), ".")
    try:
        from security.secret_redactor import redact_text  # noqa: PLC0415
        txt = str(redact_text(txt) or "")
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_autogen.redact_failed", error=type(e).__name__)
    txt = _KV_SECRET.sub(lambda m: m.group(1) + "=***", txt)
    lines = [ln[:TAIL_LINE_CHARS] for ln in str(txt).splitlines() if ln.strip()][-TAIL_LINES:]
    return "\n".join(lines)[-TAIL_CHARS:]


_KV_SECRET = re.compile(r"(?i)\b([\w.-]*(?:token|password|passwd|pwd|secret|api[_-]?key|access[_-]?key|"
                        r"connectionstring|credential)[\w.-]*)\s*[=:]\s*[^\s;'\",]+")
_TOOL_MISSING = re.compile(
    r"could not execute because the specified command or file was not found|dotnet-ef does not "
    r"exist|no executable found matching command|command not found|is not recognized as an "
    r"internal or external command", re.I)
_NOT_RESTORED = re.compile(
    r"project\.assets\.json|NETSDK1004|run a nuget package restore|NU1101|NU1301|unable to load the "
    r"service index|package restore failed", re.I)
_BUILD_FAILED = re.compile(r"build failed|error CS\d{4}|error MSB\d{4}|"
                           r"compilation failed|SyntaxError|ImportError|ModuleNotFoundError", re.I)


# migfix2: the common generator errors get a
# plain reason; 'other' («an unexpected error») only when the tool printed nothing at all.
_KNOWN = (
    ("design_time_context", re.compile(
        r"Unable to create a 'DbContext' of type|Unable to create an object of type '[\w.]+'|"
        r"Unable to resolve service for type '?Microsoft\.EntityFrameworkCore\.DbContextOptions|"
        r"An error occurred while accessing the Microsoft\.Extensions\.Hosting services[\s\S]*Unable to create",
        re.I)),
    ("no_dbcontext", re.compile(r"No DbContext was found in assembly", re.I)),
    ("multiple_contexts", re.compile(r"More than one DbContext was found", re.I)),
    ("name_taken", re.compile(r"The name '[\w]+' is used by an existing migration|"
                              r"Conflicting migration names", re.I)),
    ("sdk_mismatch", re.compile(r"NETSDK1045|does not support targeting \.NET|"
                                r"framework 'Microsoft\.(?:NETCore|AspNetCore)\.App', version '[\d.]+' "
                                r"\(x64\) was not found|You must install or update \.NET", re.I)),
    ("db_connection", re.compile(r"A network-related or instance-specific error|could not connect to server|"
                                 r"Connection refused|Unable to connect to any of the specified MySQL hosts|"
                                 r"OperationalError: could not translate host name|Login failed for user", re.I)),
    ("migration_conflict", re.compile(r"Conflicting migrations detected|Multiple head revisions|"
                                      r"Can't locate revision|Target database is not up to date", re.I)),
    ("needs_input", re.compile(r"impossible to (?:add|change) a non-nullable field|"
                               r"Please select a fix|without specifying a default", re.I)),
)


def classify_failure(rc: Any, stdout: Any = "", stderr: Any = "", *, timed_out: bool = False,
                     assets_missing: bool = False, ran: bool = True) -> str:
    """PURE. timeout | tool_missing | not_restored | build_failed | design_time_context |
    no_dbcontext | multiple_contexts | name_taken | sdk_mismatch | db_connection |
    migration_conflict | needs_input | tool_error (unrecognised output) | other (no output)."""
    text = f"{stdout or ''}\n{stderr or ''}"
    if timed_out or rc in (124, 137, -9):
        return "timeout"
    if not ran:
        return "other"
    if _TOOL_MISSING.search(text) or rc == 127:
        return "tool_missing"
    if _NOT_RESTORED.search(text) or assets_missing:   # still unrestored → nothing could build
        return "not_restored"
    if _BUILD_FAILED.search(text):
        return "build_failed"
    if honest_on():
        for klass, rx in _KNOWN:
            if rx.search(text):
                return klass
        return "tool_error" if text.strip() else "other"
    return "other"


def honest_on() -> bool:
    """The honest failure classes ride migration-integrity-gate (rollback = row value off)."""
    try:
        from v2 import migration_integrity as _mi  # noqa: PLC0415
        return _mi.enabled()
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_autogen.honest_flag_failed", error=type(e).__name__)
        return True


_ERR_STRONG = re.compile(r"Unable to|No DbContext|More than one DbContext|error [A-Z]{2,}\d{3,}|\w+Exception\b|"
                         r"Conflicting|Can't locate|impossible to|is used by an existing|not found", re.I)
_ERR_LINE = re.compile(r"error|exception|unable|failed|cannot|can't|could not|not found|refused", re.I)
_ERR_NOISE = re.compile(r"^Build (?:started|succeeded)|Use dotnet build to see the errors|^\s*at\s+[\w.]+\(|"
                        r"^Done\.|To undo this action", re.I)


def error_line(tail_text: Any) -> str:
    """PURE. ONE plain line of the (already redacted) tool output for the card: the first line that
    says what went wrong, without links / stack frames; ≤ 220 chars; '' when there is nothing."""
    lines = [ln.strip() for ln in str(tail_text or "").splitlines() if ln.strip()]
    pick = next((ln for ln in lines if _ERR_STRONG.search(ln) and not _ERR_NOISE.search(ln)), "")
    pick = pick or next((ln for ln in lines if _ERR_LINE.search(ln) and not _ERR_NOISE.search(ln)), "")
    if not pick:
        pick = next((ln for ln in reversed(lines) if not _ERR_NOISE.search(ln)), "")
    pick = re.sub(r"\s*For the different patterns supported at design time.*$", "", pick)
    pick = re.sub(r"https?://\S+", "", pick).replace("\x60", "'").strip()
    return (pick[:217] + "…") if len(pick) > 220 else pick


REASON_EN = {
    "not_restored": "the project's packages were not installed, so it could not be built",
    "build_failed": "the project did not build",
    "tool_missing": "the tool that creates it is not available on Squad's build server",
    "timeout": "it took too long and was stopped",
    "other": "an unexpected error stopped it",
    "design_time_context": ("the project couldn't start outside your servers (it needs settings, such as a "
                            "connection string, that Squad's build server doesn't have)"),
    "no_dbcontext": "no database context class was found in the project",
    "multiple_contexts": "the project has several database contexts and it wasn't clear which one to use",
    "name_taken": "a database change file with the same name already exists",
    "sdk_mismatch": "the project targets a framework version Squad's build server doesn't have",
    "db_connection": "it tried to reach a database, which isn't reachable from Squad's build server",
    "migration_conflict": "the existing database change files conflict with each other",
    "needs_input": ("the change needs a decision the tool can't make on its own (for example a default "
                    "value for a new required field)"),
    "tool_error": "the tool stopped with an error",
    "destructive": "it removes or renames existing data (possible data loss)",
}


def assets_missing(workspace: str, csproj: str) -> bool:
    """True when <csproj dir>/obj/project.assets.json is absent (never restored)."""
    if not csproj or not workspace:
        return False
    try:
        d = os.path.dirname(os.path.join(str(workspace), _norm(csproj)))
        return not os.path.isfile(os.path.join(d, "obj", "project.assets.json"))
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_autogen.assets_check_failed", error=type(e).__name__)
        return False


def restore_command(csproj: str) -> str:
    import shlex  # noqa: PLC0415
    return f"dotnet restore {shlex.quote(_norm(csproj))}" if csproj else ""


def ensure_restored(workspace: str, ef_project: str, ef_startup: str, run: Callable) -> dict:
    """M2: restore the startup (else the EF) project when its assets file is missing.
    run(cmd, cwd, timeout) → (rc, out, err, timed_out) | None. Never raises."""
    target = ef_startup or ef_project
    if not target or not assets_missing(workspace, target):
        return {"ran": False}
    try:
        res = run(restore_command(target), workspace, 300)
        rc = res[0] if res else -1
        out = {"ran": True, "rc": rc, "target": _norm(target),
               "still_missing": assets_missing(workspace, target)}
        if rc != 0:
            out["tail"] = tail(res[1] if res else "", res[2] if res else "", workspace)
        _log.info("migration_autogen.restore", rc=rc, target=_norm(target)[:120],
                  still_missing=out["still_missing"])
        return out
    except Exception as e:  # noqa: BLE001 — a failed restore never blocks; generation reports it
        _log.warning("migration_autogen.restore_failed", error=type(e).__name__)
        return {"ran": True, "rc": -1, "error": type(e).__name__, "target": _norm(target),
                "still_missing": True}


# ── M3: the ONE message (English; the outbound path renders it once) ─────────

def _files_block(ev: list) -> str:
    return "\n".join(f"• \x60{e['path']}\x60 · {e['why']}" for e in (ev or [])[:6])


def message_failed(ev: list, failure_class: str) -> str:
    reason = REASON_EN.get(failure_class or "other", REASON_EN["other"])
    files = _files_block(ev)
    return ("⚠️ A database change file is needed. This step changes the data model:\n"
            + (files + "\n" if files else "")
            + f"Squad couldn't create the database change file automatically: {reason}. "
            "Before merging, add a database change file for these changes.")


def message_owed(ev: list) -> str:
    files = _files_block(ev)
    return ("⚠️ A database change file is needed. This request changes the data model:\n"
            + (files + "\n" if files else "")
            + "The pull request has no database change file for these changes. Before merging, "
            "add one.")


def message_destructive(ev: list) -> str:
    files = _files_block(ev)
    return ("⚠️ This step changes the data model:\n" + (files + "\n" if files else "")
            + "Squad created the database change file, but it removes or renames existing data "
            "(possible data loss), so it was NOT added to the pull request. Please create and "
            "review the database change yourself before merging.")


# ── M1: a later todo of the same request is the migration ────────────────────

def _todo_is_migration(t: dict) -> bool:
    d = t.get("data") if isinstance(t.get("data"), dict) else {}
    if str(d.get("todo_type") or "").lower() in ("migration", "db_schema", "db_migration"):
        return True
    from v2.agents.planning import migration_authoring as mau  # noqa: PLC0415
    return mau.is_migration_todo(d.get("title", ""), t.get("description", ""),
                                 scope=d.get("scope"))


def later_migration_todo(todos: list, todo_id: str, project_id: str = "") -> str:
    """PURE. The id of a LATER todo (by order) of the request that is a migration todo for
    this project (or any project when the todo names none), else ''."""
    rows = [t for t in todos or [] if isinstance(t, dict)]
    idx = next((i for i, t in enumerate(rows) if str(t.get("id")) == str(todo_id)), None)
    if idx is None:
        return ""
    for t in rows[idx + 1:]:
        pids = t.get("project_ids") or []
        if project_id and pids and project_id not in pids:
            continue
        if str(t.get("state") or "") in ("skipped", "cancelled"):
            continue
        if _todo_is_migration(t):
            return str(t.get("id") or "")
    return ""


# ── the per-step record (spec.analysis, top-level merge) ─────────────────────

_TS = re.compile(r"(^|/)(\d{14})_[^/]+\.cs$")


def _ts(path: str) -> str:
    m = _TS.search(_norm(path))
    return m.group(2) if m else ""


def migration_facts(workspace: str, name_status: list, stack: str, before: set) -> dict:
    """The step's migration files: added bodies, missing designer / [Migration] attribute,
    back-dated ids, snapshot touched. Reads only migration files. Never raises."""
    from v2 import migration_autogen as ma  # noqa: PLC0415
    out: dict = {"migrations_added": [], "designer_missing": [], "backdated": [],
                 "snapshot_touched": False, "columns": []}
    try:
        added_now = {_norm(p) for s, p in name_status or [] if s == "A"}
        newest = max((_ts(p) for p in before or () if _ts(p) and _norm(p) not in added_now),
                     default="")
        for st, p in name_status or []:
            p = _norm(p)
            if re.search(r"ModelSnapshot\.cs$", p, re.I):
                out["snapshot_touched"] = True
                continue
            if st != "A" or not ma.is_migration_body(p, stack):
                continue
            out["migrations_added"].append(p)
            body = ""
            try:
                with open(os.path.join(workspace, p), encoding="utf-8", errors="replace") as fh:
                    body = fh.read(200_000)
            except OSError as oe:
                _log.debug("migration_autogen.body_open_failed", error=type(oe).__name__)
            out["columns"] += [c for c in columns_of(body) if c not in out["columns"]]
            if stack != "ef":
                continue
            designer = re.sub(r"\.cs$", ".Designer.cs", p)
            if not os.path.isfile(os.path.join(workspace, designer)) and "[Migration(" not in body:
                out["designer_missing"].append(p)
            if newest and _ts(p) and _ts(p) < newest:
                out["backdated"].append(p)
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_autogen.facts_failed", error=type(e).__name__)
    for k in ("migrations_added", "designer_missing", "backdated"):
        out[k] = out[k][:8]
    out["columns"] = out["columns"][:200]
    return out


def name_status(workspace: str, safe_run: Callable) -> list:
    """[(status, path)] of the staged change (what is about to be committed)."""
    try:
        r = safe_run(["git", "-c", "core.quotePath=false", "diff", "--cached", "--name-status",
                      "--no-renames"], cwd=workspace, deadline_seconds=60)
        out = []
        for ln in (r.stdout or "").splitlines():
            bits = ln.split("\t")
            if len(bits) >= 2:
                out.append((bits[0][:1], bits[-1]))
        return out
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_autogen.name_status_failed", error=type(e).__name__)
        return []


def rec_key(project_id: str, todo_id: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{project_id or 'p'}:{todo_id or 't'}")
    return f"{REC_PREFIX}{s[:90]}"


def save_record(spec_id: str, project_id: str, todo_id: str, rec: dict,
                update_spec: Optional[Callable] = None) -> bool:
    try:
        if not spec_id:
            return False
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        rec = {**rec, "project_id": project_id, "todo_id": todo_id,
               "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        update_spec(spec_id, analysis={rec_key(project_id, todo_id): rec})
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_autogen.record_failed", error=type(e).__name__)
        return False


def records_of(analysis: Any, project_id: str = "") -> list:
    """PURE. The request's per-step records (optionally for one project)."""
    a = analysis if isinstance(analysis, dict) else {}
    out = [v for k, v in a.items() if isinstance(k, str) and k.startswith(REC_PREFIX)
           and isinstance(v, dict) and (not project_id or v.get("project_id") == project_id)]
    out.sort(key=lambda r: (int(r.get("todo_index") or 0), str(r.get("at") or "")))
    return out


# ── end of request: ONE decision per project over the request's own steps ───

def evaluate_request(records: list) -> dict:
    """PURE. {owed, entity, migrations, warnings, failure, deferred, needs_card, stack}."""
    wd = _whole_diff(records)
    if wd is None:   # migration-whole-diff off → the steps' own records only (the previous behaviour)
        records = [r for r in records or [] if not (isinstance(r, dict) and r.get("kind") == "whole_diff")]
    ent: dict = {}
    migs: list = []
    dmiss: list = []
    back: list = []
    cols: set = set()
    failure, deferred, snap, err_line = "", False, False, ""
    integ: list = []
    for r in records or []:
        integ += [p for p in r.get("integrity") or [] if isinstance(p, dict)
                  and p.get("kind") != "migration_missing" and p not in integ]
        for e in r.get("entity") or []:
            if isinstance(e, dict) and e.get("path"):
                cur = ent.setdefault(e["path"], {"why": e.get("why") or "changes the data model",
                                                 "fields": []})
                cur["fields"] += [f for f in e.get("fields") or [] if f not in cur["fields"]]
        cols |= {str(c).lower() for c in r.get("columns") or []}
        migs += [m for m in r.get("migrations_added") or [] if m not in migs]
        dmiss += [m for m in r.get("designer_missing") or [] if m not in dmiss]
        back += [m for m in r.get("backdated") or [] if m not in back]
        snap = snap or bool(r.get("snapshot_touched"))
        if r.get("action") == "deferred":
            deferred = True
        if r.get("action") in ("failed", "destructive") and r.get("failure_class"):
            failure = r["failure_class"]
            err_line = str(r.get("error_line") or "")
    stacks = sorted({str(r.get("stack")) for r in records or [] if r.get("stack")})
    # an entity is covered when a migration of the request names every field it adds (or,
    # when its fields are unknown, when the request has any migration at all)
    uncovered = {p: e for p, e in ent.items()
                 if not migs or (e["fields"] and not all(f.lower() in cols for f in e["fields"]))}
    if wd is not None:   # the PR's whole diff (table-aware) decides, not the steps' subsets
        uncovered = {str(e.get("path") or e.get("class") or "model"): {
            "why": e.get("why") or "changes the data model", "fields": list(e.get("fields") or [])}
            for e in wd.get("entity") or [] if isinstance(e, dict)} if wd.get("owed") else {}
        migs += [m for m in wd.get("migrations_added") or [] if m not in migs]
    owed = bool(uncovered)
    warnings = []
    if dmiss:
        warnings.append({"kind": "designer_missing", "paths": dmiss[:6]})
    if migs and "ef" in stacks and not snap:
        warnings.append({"kind": "snapshot_not_updated", "paths": []})
    if back:
        warnings.append({"kind": "backdated", "paths": back[:6]})
    if integ:   # the full check replaces the coarse warnings
        warnings = [{"kind": p.get("kind"), "paths": [p["path"]] if p.get("path") else [],
                     "detail": str(p.get("detail") or "")[:240]} for p in integ[:6]]
    if wd is not None:
        warnings += [w for w in wd.get("warnings") or [] if isinstance(w, dict)
                     and w.get("kind") not in {x["kind"] for x in warnings}]
    needs = owed or bool(integ) or any(w["kind"] in ("designer_missing", "snapshot_not_updated", "designer_empty")
                                       for w in warnings)
    shown = uncovered or ent
    return {"owed": owed, "entity": [{"path": p, "why": e["why"], "fields": e["fields"][:8]}
                                     for p, e in list(shown.items())[:8]],
            "migrations": migs[:8], "warnings": warnings, "failure": failure,
            "error_line": err_line if owed else "",
            "deferred": deferred, "needs_card": needs, "stack": stacks[0] if stacks else ""}


def _whole_diff(records: list) -> Optional[dict]:
    """The newest migration-whole-diff record of a project (None when there is none / the flag is off)."""
    try:
        from v2 import migration_whole_diff as mwd  # noqa: PLC0415
        return mwd.latest(records) if mwd.on() else None
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_autogen.whole_diff_read_failed", error=type(e).__name__)
        return None


def _whole_diff_pass(spec_id: str, prs: list, tenant_id: str = "") -> None:
    """migration-whole-diff + migration-deploy-note at finalize: every PR's whole diff is checked (its record
    joins the steps' records) and a repo that does not auto-migrate gets the database update on the PR. Never raises."""
    try:
        from v2 import migration_deploy as mdp  # noqa: PLC0415
        from v2 import migration_whole_diff as mwd  # noqa: PLC0415
        if not mwd.on(tenant_id) and not mdp.on(tenant_id):
            return
        for pr in prs or []:
            v = mwd.check_pr(spec_id, pr, tenant_id=tenant_id) if mwd.on(tenant_id) else None
            if v and v.get("migrations"):
                mdp.on_finalize(spec_id, pr, v, tenant_id=tenant_id)
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_autogen.whole_diff_pass_failed", error=type(e).__name__)


def end_check(spec_id: str, prs: list, *, get_spec: Optional[Callable] = None,
              record_blocker: Optional[Callable] = None, whole_diff: Optional[Callable] = None) -> Optional[dict]:
    """At finalize, BEFORE the success gate evaluates: one decision per project with a PR.
    M4 on → a needs_migration blocker per project that needs it (the gate then never says
    done / ready) + the owner-card payload; M4 off + M1 on → the M3 message payload for a
    deferred step still owing. Returns {spec_id, items, card} or None. Never raises."""
    try:
        if not spec_id:
            return None
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        (whole_diff or _whole_diff_pass)(spec_id, prs, str(spec.get("tenant_id") or ""))
        spec = get_spec(spec_id) or spec
        an = spec.get("analysis") if isinstance(spec.get("analysis"), dict) else {}
        items = []
        for pr in prs or []:
            pid = str(pr.get("project_id") or "")
            recs = records_of(an, pid)
            if not recs:
                continue
            ev = evaluate_request(recs)
            _log.info("migration_autogen.request_check", spec_id=spec_id[:16], project=pid[:20],
                      owed=ev["owed"], needs_card=ev["needs_card"], deferred=ev["deferred"],
                      migrations=len(ev["migrations"]), entity=len(ev["entity"]),
                      warnings=",".join(w["kind"] for w in ev["warnings"]), failure=ev["failure"])
            if not ev["needs_card"]:
                continue
            if record_blocker is None:
                from v2.orchestration.success_gate import record_blocker  # noqa: PLC0415
            record_blocker(spec_id, NEEDS_MIGRATION, pid,
                           "; ".join([e["path"] for e in ev["entity"]][:3]
                                     + [w["kind"] for w in ev["warnings"]])[:300])
            items.append({**ev, "project_id": pid, "pr_url": str(pr.get("url") or ""),
                          "draft": bool(an.get("mig_draft:" + pid)),
                          "branch": next((r.get("branch") for r in reversed(recs)
                                          if r.get("branch")), "")})
        return {"spec_id": spec_id, "items": items, "card": True} if items else None
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_autogen.request_check_failed", error=type(e).__name__)
        return None


# ── the per-step entry (claude_runner, before the commit) ────────────────────

async def run_step(*, tmpdir: str, changed_files: list, diff_per_file: Optional[dict],
                   commit_title: str, emit: Callable, safe_run: Callable,
                   pr_meta: Optional[dict] = None, project_id: str = "",
                   branch: str = "", run_builder: Optional[Callable] = None,
                   load_todos: Optional[Callable] = None) -> dict:
    """FORCE the ORM migration (#618) with M1–M4. Never raises; never blocks the todo."""
    try:
        return await _run_step(tmpdir=tmpdir, changed_files=list(changed_files or []),
                               diffs=diff_per_file or {}, commit_title=commit_title, emit=emit,
                               safe_run=safe_run, pr_meta=pr_meta or {}, project_id=project_id,
                               branch=branch, run_builder=run_builder, load_todos=load_todos)
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_autogen.skipped", error=type(e).__name__)
        return {"action": "skipped"}


async def _run_step(*, tmpdir, changed_files, diffs, commit_title, emit, safe_run, pr_meta,
                    project_id, branch, run_builder, load_todos) -> dict:
    import asyncio  # noqa: PLC0415

    from v2 import migration_autogen as ma  # noqa: PLC0415
    mode = "on"
    if mode == "off":
        return {"action": "off"}
    from v2 import migration_designtime as _dt  # noqa: PLC0415
    _dt.purge_leftovers(tmpdir, safe_run)   # a crashed earlier run must never leave its factory behind
    stacks = ma.detect_repo_migration_stacks(tmpdir)
    spec_id = str(pr_meta.get("spec_id") or "")
    todo_id = str(pr_meta.get("todo_id") or "")
    keep = bool(spec_id and todo_id) and True
    quiet = bool(spec_id) and True   # M4: the end-of-request card is the one surface
    dec = ma.owes_migration(changed_files, repo_migration_stacks=stacks, file_contents=diffs)
    stack = dec.get("stack") or (stacks[0] if stacks else "")
    rec: dict = {"stack": stack, "reason": dec.get("reason"), "branch": branch,
                 "todo_index": pr_meta.get("todo_index")}
    if keep and stack and stack in stacks:
        ns = name_status(tmpdir, safe_run)
        rec["entity"] = evidence(changed_files, stack, diffs, [p for s, p in ns if s == "A"])
        rec.update(migration_facts(tmpdir, ns, stack, ma.list_migration_files(tmpdir, stack)))
    ev = rec.get("entity") or evidence(changed_files, stack, diffs)

    def _save(action: str, **kw) -> None:
        if keep and stack in stacks and (rec.get("entity") or rec.get("migrations_added")
                                         or action not in ("none", "present")):
            save_record(spec_id, project_id, todo_id, {**rec, "action": action, **kw})

    if not dec.get("owes"):
        integ = integrity(tmpdir, safe_run)
        prisma = _prisma_owed(tmpdir, changed_files, spec_id, project_id, todo_id, branch, pr_meta)
        if keep and integ and stack in stacks:
            rec["integrity"] = integ
        elif keep and integ:   # a migration system migration_autogen doesn't generate for
            from v2 import migration_integrity as _mi  # noqa: PLC0415
            save_record(spec_id, project_id, todo_id, {
                "stack": _mi.stack_of(integ[0].get("path") or "")[0] or "other", "action": "present",
                "branch": branch, "todo_index": pr_meta.get("todo_index"), "integrity": integ,
                "migrations_added": [p.get("path") for p in integ if p.get("path")][:8]})
        _save("present" if dec.get("reason") == "migration_already_present" else "none")
        return {"action": "not_owed", "reason": dec.get("reason"), "integrity": integ + prisma}
    if mode == "shadow":
        _log.info("migration_autogen.shadow_would_force", ma_stack=stack, repo_stacks=stacks)
        _save("shadow")
        return {"action": "shadow"}
    if mode != "on":   # any other value → no-op (safe)
        return {"action": "noop"}
    # M1 deferral assumes the later migration todo WRITES the migration by hand
    #. With authoring OFF (default since 2026-11-09)
    # the generator runs HERE, on the step that changed the entity, and the
    # later migration todo is told the branch already has it.

    ef_proj, ef_startup, dj_app = "", "", ""
    if stack == "ef":
        ef_proj, ef_startup = ma.resolve_ef_projects(tmpdir, changed_files)
    elif stack == "django":
        dj_app = ma.resolve_django_app(tmpdir, changed_files)
    cmd = ma.build_migration_command(stack, name=(commit_title or "Squad_change"),
                                     ef_project=ef_proj, ef_startup=ef_startup, django_app=dj_app)
    before = ma.list_migration_files(tmpdir, stack)
    if run_builder is None:
        from v2.tools.local_tools import _run_via_builder as run_builder  # noqa: PLC0415
    restore = (await asyncio.to_thread(ensure_restored, tmpdir, ef_proj, ef_startup, run_builder)
               if stack == "ef" and cmd else {"ran": False})
    # off the event loop (the builder restore+build can take minutes)
    if cmd and stack == "ef":   # one retry with a temporary factory
        run, dt_info = await asyncio.to_thread(_dt.run_with_fallback, run_builder, cmd, tmpdir, 300,
                                               ef_project=ef_proj, ef_startup=ef_startup,
                                               changed_paths=changed_files)
        if dt_info.get("fallback"):
            rec["designtime"] = dt_info
    else:
        run = (await asyncio.to_thread(run_builder, cmd, tmpdir, 300)) if cmd else None
    rc = run[0] if run else -1
    new = sorted(ma.list_migration_files(tmpdir, stack) - before)
    bodies = [f for f in new if ma.is_migration_body(f, stack)]
    dirs = sorted({os.path.dirname(f) for f in new if os.path.dirname(f)})

    def _restore_tree():
        # Undo generation so a NOT-shipped migration can't be swept into the NEXT todo's
        # 'git add -A' — the workspace PERSISTS across a spec's todos. Revert the modified
        # snapshot (tracked) + drop the new untracked body/Designer. Staged executor files are
        # already in the index, so checkout/clean leave them untouched. (fable R1)
        if dirs:
            safe_run(["git", "checkout", "--", *dirs], cwd=tmpdir, deadline_seconds=60)
            safe_run(["git", "clean", "-fd", "--", *dirs], cwd=tmpdir, deadline_seconds=60)

    if rc == 0 and bodies:
        classes = []
        _mentioned = ma.mentioned_names(diffs, ev) if stack == "ef" and ma.scope_trim_on() else None
        for bf in bodies:
            try:
                with open(os.path.join(tmpdir, bf), encoding="utf-8", errors="replace") as fh:
                    _src = fh.read()
                if _mentioned is not None:   # other tables' drift is not this change
                    _new, _trim = ma.trim_out_of_scope(_src, _mentioned)
                    if _trim:
                        with open(os.path.join(tmpdir, bf), "w", encoding="utf-8") as fh:
                            fh.write(_new)
                        rec.setdefault("trimmed_ops", []).extend(_trim[:20])
                        _log.info("migration_autogen.scope_trimmed", ma_stack=stack, n=len(_trim),
                                  tables=sorted({t["table"] for t in _trim})[:8])
                        _src = _new
                    rec.setdefault("destructive_ops", []).extend(
                        {"op": op, "table": t} for _s, _e, op, t in ma.ef_statements(ma._ef_up_body(_src))
                        if ma._EF_DESTRUCTIVE.search("migrationBuilder." + op))
                classes.append(ma.classify_migration(_src, stack))
            except Exception as bke:  # noqa: BLE001
                classes.append("additive")
                _log.debug("migration_autogen.body_read_failed", error=type(bke).__name__)
        klass = ("destructive" if "destructive" in classes
                 else "additive" if "additive" in classes else "empty")
        if klass == "additive":
            safe_run(["git", "add", "--", *dirs], cwd=tmpdir, deadline_seconds=120)
            _log.info("migration_autogen.forced_additive", ma_stack=stack, bodies=bodies[:5],
                      designtime=(rec.get("designtime") or {}).get("fallback", ""))
            integ = integrity(tmpdir, safe_run)
            rec.update(migrations_added=bodies[:8], designer_missing=[], snapshot_touched=True,
                       integrity=integ)
            _save("generated_additive")
            return {"action": "generated_additive", "bodies": bodies, "integrity": integ}
        _restore_tree()
        if klass == "destructive":
            # Never auto-commit a data-loss migration: drop it + TELL the customer.
            _log.warning("migration_autogen.destructive_not_committed", ma_stack=stack,
                         bodies=bodies[:5])
            _save("destructive", failure_class="destructive")
            if not quiet:
                await emit("pipeline", {"msg": message_destructive(ev)})
            return {"action": "destructive"}
        _log.info("migration_autogen.empty_discarded", ma_stack=stack)
        _save("empty")
        return {"action": "empty"}
    if rc == 0:
        # Ran clean but produced no migration body (no real model delta / snapshot-only).
        _restore_tree()
        _log.info("migration_autogen.no_migration_needed", ma_stack=stack)
        _save("no_migration_needed")
        return {"action": "no_migration_needed"}
    # Couldn't generate (build fail / builder down / timeout): undo any partial, NEVER block,
    # and SURFACE so a needed migration isn't silently missing (the Example failure mode).
    _restore_tree()
    diag: dict = {"failure_class": "other"}
    out, err, tmo = (run[1], run[2], bool(run[3])) if run else ("", "", False)
    klass = classify_failure(rc, out, err, timed_out=tmo, ran=bool(run),
                             assets_missing=bool(restore.get("still_missing")))
    diag = {"failure_class": klass, "rc": rc, "tail": tail(out, err, tmpdir),
            "restore": {k: v for k, v in restore.items() if k != "tail"}}
    diag["error_line"] = error_line(diag["tail"])
    _log.warning("migration_autogen.generate_failed_not_blocking", ma_stack=stack, rc=rc,
                 cmd=cmd, failure_class=klass, restore_ran=bool(restore.get("ran")),
                 restore_rc=restore.get("rc"), tail=diag["tail"][-1500:])
    integ = missing_problem(ev, diag, stack)
    _save("failed", **diag, integrity=integ)
    if not quiet:
        await emit("pipeline", {"msg": message_failed(ev, diag["failure_class"])})
    return {"action": "failed", **diag, "integrity": integ}


# ── the step's migration files, checked before the commit ──

def integrity(tmpdir: str, safe_run: Callable) -> list:
    """Problems of the migration files the staged change adds (all stacks). Never raises."""
    try:
        from v2 import migration_integrity as mi  # noqa: PLC0415
        if not mi.enabled():
            return []
        ns = name_status(tmpdir, safe_run)
        if not mi.migration_files([p for s, p in ns if s == "A"]):
            return []
        added = {_norm(p) for s, p in ns if s == "A"}
        probs = mi.check(tmpdir, ns, {p for p in mi.scan(tmpdir) if _norm(p) not in added})
        if probs:
            _log.warning("migration_integrity.step_problems",
                         kinds=",".join(str(p.get("kind")) for p in probs)[:200])
        return probs
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_integrity.step_check_failed", error=type(e).__name__)
        return []


def missing_problem(ev: list, diag: dict, stack: str = "", detail: str = "") -> list:
    """The generator could not create the owed migration → ONE 'migration_missing' problem."""
    from v2 import migration_integrity as mi  # noqa: PLC0415
    if not mi.enabled():
        return []
    reason = REASON_EN.get(diag.get("failure_class") or "other", REASON_EN["other"])
    return [{"kind": "migration_missing", "path": (ev[0].get("path") if ev else "") or "", "stack": stack,
             "detail": (detail or f"it could not be generated: {reason}")[:240]}]


def _prisma_owed(tmpdir, changed, spec_id, project_id, todo_id, branch, pr_meta) -> list:
    """schema.prisma changed without a prisma migration (prisma migrate needs a database, so Squad
    doesn't run it): record it like a failed generation so the gate / card see it. Never raises."""
    try:
        from v2 import migration_integrity as mi  # noqa: PLC0415
        if not mi.enabled() or not mi.prisma_owed(changed, mi.repo_has_prisma_migrations(tmpdir)):
            return []
        path = next(_norm(p) for p in changed if _norm(p).endswith("schema.prisma"))
        ev = [{"path": path, "why": "changes the data model", "fields": []}]
        integ = missing_problem(ev, {}, "prisma", "schema.prisma changed without a migration")
        if spec_id and todo_id:
            save_record(spec_id, project_id, todo_id, {
                "stack": "prisma", "entity": ev, "action": "owed", "branch": branch,
                "todo_index": (pr_meta or {}).get("todo_index"), "integrity": integ})
        return integ
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_integrity.prisma_failed", error=type(e).__name__)
        return []


__all__ = ["run_step", "end_check", "evaluate_request", "records_of", "classify_failure", "tail",
           "message_failed", "message_destructive", "later_migration_todo", "evidence",
           "migration_facts", "ensure_restored", "card_v2_on", "diag_on", "spec_aware_on",
           "owner_card_on", "NEEDS_MIGRATION", "REASON_EN", "FAIL_CLASSES"]
