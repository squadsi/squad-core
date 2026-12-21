"""v2/migration_whole_diff.py — the model/migration consistency gate over the WHOLE pull request
.

Live case (Acme, spec_79a55c5f7c6e454f, acmev1#156 merged 04:04 UTC and broke production):
the per-step check (v2/migration_check.run_step → mig_rec:<project>:<todo>) only compared the entities
each todo touched with that todo's own migration. The rows for ACA_FUN_Coupon and ACA_DEF_Academies
passed; ACA_FUN_CheckoutSession gained vatMinor / vatRatePercent / vatInclusive in a todo that recorded
nothing — and the PR went out with no migration for them. Two of the three column NAMES even existed
in the same PR's migrations (for other tables), so a name-only check would have missed most of it.

At finalize (migration_check.end_check, before the success gate evaluates) every PR is checked as ONE
diff (base...head, GitHub files API):
  * EF Core: every added / removed / re-typed mapped scalar property of an entity class must be covered
    by a column op of a migration the PR adds, ON THAT ENTITY'S TABLE (a table resolved to another changed
    entity never covers it), and be in the ModelSnapshot; an added migration whose .Designer.cs is
    missing, or has no BuildTargetModel body, is a failure too.
  * Prisma (schema.prisma model fields without prisma/migrations/*/migration.sql), Django (model fields
    without <app>/migrations/NNNN_*.py), Alembic (Column / mapped_column without alembic versions),
    TypeORM (@Column without a MigrationInterface file) — when the repo already uses that migration system.
The verdict is stored as the request record mig_rec:<project>:whole_diff (kind "whole_diff"); the existing
end-of-request path then records the needs_migration blocker (sg_blocker:needs_migration:<project>, a hard
hold for pr_ready_gate) and migration-auto-repair (v2/migration_owner) generates the migration itself.

In Squad's own build sandbox (v2/build_proof.prove_pr, after the build) the EF check is exact:
'dotnet ef migrations has-pending-model-changes' (EF 8+); older EF → a throw-away 'migrations add' probe
whose Up() must be empty (the probe is always removed). That verdict replaces the static one.
off = per-step records only (the previous behaviour). Never raises.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.migration_whole_diff")

TODO = "whole_diff"
KIND = "whole_diff"
_OFF = ("0", "off", "false", "no")


def on(tenant_id: str = "") -> bool:
    return "on" not in _OFF


def _norm(p: Any) -> str:
    return str(p or "").replace("\\", "/").lstrip("./") if isinstance(p, str) else ""


# ── a unified diff → per-file rows (fixtures, the workspace fallback) ─────────

_DIFF_HDR = re.compile(r"^diff --git a/(.+?) b/(.+)$")


def split_diff(text: str) -> list:
    """PURE. 'git diff' text → [{path, status A|M|D, patch}] (patch = from the first @@)."""
    rows: list = []
    cur: Optional[dict] = None
    for ln in str(text or "").splitlines():
        m = _DIFF_HDR.match(ln)
        if m:
            cur = {"path": _norm(m.group(2)), "status": "M", "patch": [], "body": False}
            rows.append(cur)
            continue
        if cur is None:
            continue
        if not cur["body"]:
            if ln.startswith("new file mode"):
                cur["status"] = "A"
            elif ln.startswith("deleted file mode"):
                cur["status"] = "D"
            elif ln.startswith("@@"):
                cur["body"] = True
                cur["patch"].append(ln)
            continue
        cur["patch"].append(ln.rstrip("\r"))
    return [{"path": r["path"], "status": r["status"], "patch": "\n".join(r["patch"])} for r in rows]


# migration-patch-omitted (Alex 2026-11-25, acmev1#159): GitHub's pulls/{n}/files leaves out the 'patch' of a
# large file (the EF .Designer.cs Squad wrote had 28,929 added lines). The whole-diff gate read that as an EMPTY Designer
# («BuildTargetModel is missing or empty») and held the PR as «missing database change file» although the migration,
# its Designer and the snapshot were all there. Now a file whose patch GitHub omitted is marked 'omitted'; fetch_pr reads
# its text at the PR head (contents API) and the gate judges that; a file that still cannot be read is UNKNOWN, never
# «empty» and never a hold. "off" = the previous behaviour.
_FILL_MAX_FILES = 12
_FILL_MAX_BYTES = 4_000_000


def patch_omitted_on(tenant_id: str = "") -> bool:
    return "on" not in _OFF


def files_from_api(rows: Any, *, omitted_aware: bool = False) -> list:
    """PURE. GitHub pulls/{n}/files rows → [{path, status, patch}] (+ 'omitted' when GitHub left the patch out of a
    changed file and omitted_aware is set)."""
    st = {"added": "A", "removed": "D", "renamed": "M", "modified": "M", "changed": "M", "copied": "A"}
    out = []
    for r in rows or []:
        if not (isinstance(r, dict) and r.get("filename")):
            continue
        row = {"path": _norm(r.get("filename")), "status": st.get(str(r.get("status") or ""), "M"),
               "patch": str(r.get("patch") or "")}
        if omitted_aware and not row["patch"] and row["status"] != "D":
            try:
                n = int(r.get("additions") or 0) + int(r.get("deletions") or 0) + int(r.get("changes") or 0)
            except (TypeError, ValueError) as e:
                _log.debug("migration_whole_diff.counts_unreadable", error=type(e).__name__)
                n = 1
            if n > 0:
                row["omitted"] = True
        out.append(row)
    return out


def _fill_wanted(path: str) -> bool:
    p = "/" + str(path or "").lower()
    return p.endswith((".cs", "schema.prisma", ".py", ".ts")) and (
        "/migrations/" in p or bool(_EF_ENTITY_PATH.search(p)) or p.endswith(("schema.prisma", "models.py"))
        or "/models/" in p or p.endswith(".entity.ts"))


def fill_omitted(rows: list, read_text: Callable[[str], str], *, max_files: int = _FILL_MAX_FILES) -> int:
    """For every row GitHub omitted the patch of (schema / model / migration files only), the file's text at the PR
    head as an all-added patch; read_text(path) → '' when unreadable (the row stays 'omitted' = unknown). Returns how
    many rows were filled. Never raises."""
    n = 0
    for r in rows or []:
        if n >= max_files:
            break
        if not (isinstance(r, dict) and r.get("omitted") and _fill_wanted(r.get("path"))):
            continue
        try:
            txt = read_text(r["path"]) or ""
        except Exception as e:  # noqa: BLE001
            _log.debug("migration_whole_diff.fill_read_failed", error=type(e).__name__)
            txt = ""
        if not txt or len(txt) > _FILL_MAX_BYTES:
            continue
        r["patch"] = "\n".join("+" + ln for ln in txt.splitlines())
        r["filled"] = True
        r.pop("omitted", None)
        n += 1
    return n


def _unknown(row: Optional[dict]) -> bool:
    """A file whose patch GitHub omitted and Squad could not read: its content is unknown, never 'empty'."""
    return bool(row and row.get("omitted") and not row.get("patch"))


def _plus(patch: str) -> str:
    return "\n".join(ln[1:] for ln in str(patch or "").splitlines() if ln.startswith("+") and not ln.startswith("+++"))


# ── EF Core: entity properties (the model side) ───────────────────────────────

_SCALARS = {
    "bool", "byte", "sbyte", "short", "ushort", "int", "uint", "long", "ulong", "float", "double", "decimal",
    "char", "string", "datetime", "datetimeoffset", "timespan", "dateonly", "timeonly", "guid", "byte[]",
    "boolean", "int16", "int32", "int64", "uint16", "uint32", "uint64", "single",
}
_PROP = re.compile(r"^\s*public\s+(?P<mods>(?:(?:virtual|required|override|new)\s+)*)(?P<type>[\w.<>\[\],]+\s*\??)\s+"
                   r"(?P<name>\w+)\s*\{(?P<acc>[^}]*)\}")
_CLASS = re.compile(r"\b(?:class|record)\s+(\w+)")
_TABLE_ATTR = re.compile(r"\[Table\(\s*\"(\w+)\"")
_ENUM = re.compile(r"\benum\s+(\w+)")
_ATTR_ONLY = re.compile(r"^\s*\[[^\]]*\]\s*$")
_NOT_ENTITY_PATH = re.compile(r"(^|/)(DTOs?|Dtos?|ViewModels?|Requests?|Responses?|Controllers|Contracts|"
                              r"Commands|Queries|Handlers|Services|Tests?)/|(Dto|DTO|ViewModel|Request|Response|"
                              r"Command|Query)s?\.cs$")
_EF_ENTITY_PATH = re.compile(r"(^|/)(Models|Entities|Domain|Data)/.+\.cs$", re.I)


def _scalar(t: str, enums: set) -> bool:
    b = re.sub(r"\s+", "", str(t or "")).rstrip("?")
    b = b[len("System."):] if b.startswith("System.") else b
    if b.startswith("Nullable<") and b.endswith(">"):
        b = b[len("Nullable<"):-1]
    return b.lower() in _SCALARS or b in enums


def ef_props(patch: str, enums: Optional[set] = None) -> list:
    """PURE. Mapped scalar properties a patch adds / removes, per class:
    [{class, table_attr, name, sign '+'|'-', type}] ([NotMapped], get-only, navigations skipped)."""
    enums = set(enums or ())
    out: list = []
    cls, tattr = "", ""
    pend_attrs: list = []
    for raw in str(patch or "").splitlines():
        raw = raw.rstrip("\r")
        if raw.startswith("@@"):
            m = _CLASS.search(raw.split("@@")[-1])
            if m:
                cls, tattr = m.group(1), ""
            pend_attrs = []
            continue
        sign, line = (raw[:1], raw[1:]) if raw[:1] in "+- " else (" ", raw)
        s = line.strip()
        if not s or s.startswith(("//", "/*", "*")):
            continue
        m = _CLASS.search(line)
        if m and re.match(r"^\s*(?:public|internal|private|protected|sealed|abstract|partial|static|\s)*"
                          r"(?:class|record)\s", line):
            cls = m.group(1)
            tattr = next((_TABLE_ATTR.search(a).group(1) for a in pend_attrs if _TABLE_ATTR.search(a)), "")
            pend_attrs = []
            continue
        if _ATTR_ONLY.match(line):
            pend_attrs.append(s)
            continue
        pm = _PROP.match(line)
        attrs, pend_attrs = pend_attrs, []
        if not pm or sign not in "+-":
            continue
        acc = pm.group("acc")
        if "set" not in acc and "init" not in acc:
            continue
        if any("NotMapped" in a for a in attrs) or "virtual" in pm.group("mods"):
            continue
        col = any(re.search(r"\[(?:Column|Required|MaxLength|StringLength|Precision)\b", a) for a in attrs)
        if not (_scalar(pm.group("type"), enums) or col):
            continue
        out.append({"class": cls, "table_attr": tattr, "name": pm.group("name"), "sign": sign,
                    "type": re.sub(r"\s+", "", pm.group("type"))})
    return out


def prop_changes(props: list) -> dict:
    """PURE. {class: {table_attr, added, removed, changed}} (a name removed and re-added with the same type is a
    move, not a change)."""
    by: dict = {}
    for p in props or []:
        c = by.setdefault(p["class"], {"table_attr": p.get("table_attr") or "", "plus": {}, "minus": {}})
        c["table_attr"] = c["table_attr"] or p.get("table_attr") or ""
        c["plus" if p["sign"] == "+" else "minus"][p["name"]] = p["type"]
    out = {}
    for cls, c in by.items():
        added = [n for n in c["plus"] if n not in c["minus"]]
        removed = [n for n in c["minus"] if n not in c["plus"]]
        changed = [n for n in c["plus"] if n in c["minus"] and c["plus"][n] != c["minus"][n]]
        if added or removed or changed:
            out[cls] = {"table_attr": c["table_attr"], "added": added, "removed": removed, "changed": changed}
    return out


# ── EF Core: migration ops (the database side) ────────────────────────────────

_OP = re.compile(r"migrationBuilder\.(AddColumn|AlterColumn|DropColumn|RenameColumn)\s*(?:<[^>(]*>)?\s*\(\s*"
                 r"name:\s*\"(\w+)\"\s*,\s*(?:schema:\s*\"\w+\"\s*,\s*)?table:\s*\"(\w+)\"(?:[^;]*?newName:\s*\"(\w+)\")?",
                 re.S)
_CREATE = re.compile(r"migrationBuilder\.CreateTable\s*\(\s*name:\s*\"(\w+)\"", re.S)
_TCOL = re.compile(r"\b(\w+)\s*=\s*table\.Column<")
_SQL_ADD = re.compile(r"ALTER\s+TABLE\s+\[?(?:\w+\]?\.\[?)?(\w+)\]?\s+ADD\s+\[?(\w+)\]?", re.I)
_SNAP_PROP = re.compile(r"b\.Property<[^>]*>\(\s*\"(\w+)\"")


def ef_ops(text: str) -> list:
    """PURE. [{op, table, column}] of an EF migration body (AddColumn / AlterColumn / DropColumn / RenameColumn,
    CreateTable columns, raw ALTER TABLE … ADD)."""
    t = str(text or "")
    out: list = []
    for m in _OP.finditer(t):
        out.append({"op": m.group(1), "table": m.group(3), "column": m.group(2)})
        if m.group(4):
            out.append({"op": m.group(1), "table": m.group(3), "column": m.group(4)})
    starts = [(m.start(), m.group(1)) for m in _CREATE.finditer(t)]
    for i, (pos, table) in enumerate(starts):
        end = starts[i + 1][0] if i + 1 < len(starts) else len(t)
        chunk = t[pos:end]
        cut = chunk.find("constraints:")
        for c in _TCOL.findall(chunk[:cut] if cut > 0 else chunk):
            out.append({"op": "CreateTable", "table": table, "column": c})
    for m in _SQL_ADD.finditer(t):
        out.append({"op": "Sql", "table": m.group(1), "column": m.group(2)})
    return out


_EF_BODY = re.compile(r"(^|/)Migrations/(\d{14})_(\w+)\.cs$", re.I)
_DESIGNER = re.compile(r"\.Designer\.cs$", re.I)
_SNAPSHOT = re.compile(r"ModelSnapshot\.cs$", re.I)
_BTM = re.compile(r"BuildTargetModel\s*\(\s*ModelBuilder\s+\w+\s*\)\s*\{(?P<body>[\s\S]*)")


def designer_problem(text: str) -> str:
    """PURE. '' when the migration metadata has a BuildTargetModel with a body; else 'designer_empty'."""
    m = _BTM.search(str(text or ""))
    if not m:
        return "designer_empty"
    return "" if re.search(r"modelBuilder\s*\.|\bb\.Property|\.Entity\(|HasAnnotation", m.group("body")) \
        else "designer_empty"


def _candidates(cls: str, tattr: str) -> set:
    c = {cls, cls + "s", cls + "es"} | ({cls[:-1] + "ies"} if cls.endswith("y") else set())
    return {x.lower() for x in c | ({tattr} if tattr else set()) if x}


def ef_analyze(files: list, *, enums: Optional[set] = None, known_entities: Optional[set] = None,
               repo_uses_ef: Optional[bool] = None) -> dict:
    """PURE. The EF whole-diff verdict: {applies, owed, entity:[{path, class, table, why, fields}],
    migrations, columns, snapshot_touched, designer_missing, warnings}."""
    rows = [r for r in files or [] if isinstance(r, dict) and r.get("path")]
    enums = set(enums or ()) | {m for r in rows for m in _ENUM.findall(str(r.get("patch") or ""))}
    bodies = [r for r in rows if r["status"] == "A" and _EF_BODY.search("/" + r["path"])
              and not _DESIGNER.search(r["path"]) and not _SNAPSHOT.search(r["path"])]
    designers = {r["path"]: r for r in rows if _DESIGNER.search(r["path"]) and r["status"] != "D"}
    snaps = [r for r in rows if _SNAPSHOT.search(r["path"])]
    snap_added = {n.lower() for r in snaps for n in _SNAP_PROP.findall(_plus(r["patch"]))}
    ops = [o for r in bodies for o in ef_ops(_plus(r["patch"]))]
    uses = repo_uses_ef if repo_uses_ef is not None else bool(bodies or snaps or any(
        "/migrations/" in "/" + r["path"].lower() and r["path"].endswith(".cs") for r in rows))
    out = {"applies": False, "owed": False, "entity": [], "migrations": [r["path"] for r in bodies][:8],
           "columns": sorted({o["column"] for o in ops})[:200], "snapshot_touched": bool(snaps),
           "designer_missing": [], "warnings": [], "stack": "ef"}
    # the PR's own migrations: a Designer with [Migration] + a BuildTargetModel body
    dmiss, dempty = [], []
    for b in bodies:
        d = re.sub(r"\.cs$", ".Designer.cs", b["path"])
        main = _plus(b["patch"])
        if d not in designers:
            if _unknown(b):
                continue
            if "[Migration(" not in main:
                dmiss.append(b["path"])
            elif designer_problem(main):
                dempty.append(b["path"])
            continue
        if _unknown(designers[d]):
            continue          # unreadable ≠ empty
        if designers[d]["status"] == "A" and designer_problem(_plus(designers[d]["patch"])):
            dempty.append(d)
    out["designer_missing"] = dmiss[:8]
    if dmiss:
        out["warnings"].append({"kind": "designer_missing", "paths": dmiss[:6]})
    if dempty:
        out["warnings"].append({"kind": "designer_empty", "paths": dempty[:6],
                                "detail": "BuildTargetModel is missing or empty"})
    # the model side
    changes: dict = {}
    for r in rows:
        p = r["path"]
        if not p.endswith(".cs") or _NOT_ENTITY_PATH.search("/" + p) or "/migrations/" in "/" + p.lower():
            continue
        if known_entities is None and not _EF_ENTITY_PATH.search("/" + p):
            continue
        for cls, ch in prop_changes(ef_props(r["patch"], enums)).items():
            if known_entities is not None and cls not in known_entities:
                continue
            changes[(p, cls)] = ch
    out["applies"] = bool(bodies) or bool(dmiss or dempty) or bool(changes and uses)
    if not changes or not uses:
        return out
    if any(_unknown(b) for b in bodies):
        # a migration of this PR could not be read: its column ops are unknown → no static «owed» verdict
        # (the build sandbox's exact EF check still decides); recorded as information only
        out["unknown"] = [b["path"] for b in bodies if _unknown(b)][:6]
        return out
    op_tables = {o["table"].lower() for o in ops}
    resolved = {k: sorted(_candidates(k[1], ch["table_attr"]) & op_tables) for k, ch in changes.items()}
    claimed = {t for ts in resolved.values() for t in ts}
    cols_of: dict = {}
    for o in ops:
        cols_of.setdefault(o["table"].lower(), set()).add(o["column"].lower())
    snap_miss: list = []
    for (path, cls), ch in changes.items():
        tables = resolved[(path, cls)] or sorted(op_tables - claimed)
        have = set().union(*(cols_of.get(t, set()) for t in tables)) if tables else set()
        need = ch["added"] + ch["changed"] + ch["removed"]
        miss = [n for n in need if n.lower() not in have]
        if not miss:
            if ch["added"] and (not snaps or [n for n in ch["added"] if n.lower() not in snap_added]):
                snap_miss.append(path)
            continue
        bits = []
        a = [n for n in miss if n in ch["added"]]
        if a:
            bits.append(f"adds {len(a)} field{'s' if len(a) != 1 else ''} ({', '.join(a[:4])})")
        c = [n for n in miss if n in ch["changed"]]
        if c:
            bits.append("changes the type of " + ", ".join(c[:4]))
        d = [n for n in miss if n in ch["removed"]]
        if d:
            bits.append("removes " + ", ".join(d[:4]))
        out["entity"].append({"path": path, "class": cls, "table": (resolved[(path, cls)] or [""])[0],
                              "why": "; ".join(bits) + " without a database change", "fields": miss[:12]})
    if snap_miss and any(_unknown(s) for s in snaps):
        snap_miss = []        # the snapshot's patch is unknown → never «snapshot not updated»
    if snap_miss and not out["entity"]:
        out["warnings"].append({"kind": "snapshot_not_updated", "paths": snap_miss[:6]})
    out["owed"] = bool(out["entity"])
    out["entity"] = out["entity"][:8]
    return out


# ── other ORMs (file-level, when the repo already uses that migration system) ─

_DJ_FIELD = re.compile(r"^\s*(\w+)\s*=\s*models\.\w+(?:Field|Key)\b", re.M)
_ALB_FIELD = re.compile(r"^\s*(\w+)\s*(?::\s*Mapped\[[^\]]*\])?\s*=\s*(?:sa\.|db\.)?(?:Column|mapped_column)\(", re.M)
_PRISMA_FIELD = re.compile(r"^\s*(\w+)\s+[A-Z]\w*(?:\[\])?\??(?:\s|$)", re.M)
_TYPEORM_COL = re.compile(r"@(?:Column|PrimaryGeneratedColumn|PrimaryColumn|CreateDateColumn|UpdateDateColumn)\b[^\n]*\n"
                          r"\s*(?:readonly\s+)?(\w+)\s*[!?]?\s*:", re.M)


def _owed(path: str, fields: list, mig_text: str, migs: list) -> Optional[dict]:
    if not fields:
        return None
    low = mig_text.lower()
    miss = [f for f in fields if not re.search(r"\b" + re.escape(f.lower()) + r"\b", low)] if migs else list(fields)
    if not miss:
        return None
    return {"path": path, "class": "", "table": "", "fields": miss[:12],
            "why": f"adds {len(miss)} field{'s' if len(miss) != 1 else ''} ({', '.join(miss[:4])}) "
                   "without a database change"}


def other_analyze(files: list, repo_stacks: Optional[set] = None) -> list:
    """PURE. [{stack, owed, entity, migrations}] for Prisma / Django / Alembic / TypeORM."""
    rows = [r for r in files or [] if isinstance(r, dict) and r.get("path")]
    stacks = set(repo_stacks or ())
    res: list = []
    added = [r for r in rows if r["status"] == "A"]
    pm = [r for r in added if re.search(r"(^|/)prisma/migrations/.+/migration\.sql$", r["path"])]
    for r in rows:
        if r["path"].endswith("schema.prisma") and ("prisma" in stacks or pm):
            flds = [f for f in _PRISMA_FIELD.findall(_plus(r["patch"]))
                    if f not in ("model", "enum", "datasource", "generator", "type", "view")]
            e = _owed(r["path"], flds, "\n".join(_plus(x["patch"]) for x in pm), pm)
            res.append({"stack": "prisma", "owed": bool(e), "entity": [e] if e else [],
                        "migrations": [x["path"] for x in pm][:8]})
    for r in rows:
        m = re.match(r"(.*?)(?:/models\.py|/models/[^/]+\.py)$", "/" + r["path"])
        if not m:
            continue
        app = m.group(1).lstrip("/")
        dm = [x for x in added if re.match(re.escape(app + "/migrations/") + r"\d{4}_\w+\.py$", x["path"])]
        if ("django" not in stacks and not dm) or not re.search(r"models\.Model|models\.\w+Field", r["patch"]):
            continue
        e = _owed(r["path"], _DJ_FIELD.findall(_plus(r["patch"])), "\n".join(_plus(x["patch"]) for x in dm), dm)
        res.append({"stack": "django", "owed": bool(e), "entity": [e] if e else [],
                    "migrations": [x["path"] for x in dm][:8]})
    am = [x for x in added if re.search(r"(^|/)(alembic|migrations)/versions/[^/]+\.py$", x["path"])]
    if "alembic" in stacks or am:
        for r in rows:
            if not r["path"].endswith(".py") or "/versions/" in "/" + r["path"]:
                continue
            fl = _ALB_FIELD.findall(_plus(r["patch"]))
            if fl:
                e = _owed(r["path"], fl, "\n".join(_plus(x["patch"]) for x in am), am)
                res.append({"stack": "alembic", "owed": bool(e), "entity": [e] if e else [],
                            "migrations": [x["path"] for x in am][:8]})
    tm = [x for x in added if x["path"].endswith(".ts") and ("MigrationInterface" in x["patch"]
                                                           or re.search(r"(^|/)migrations?/\d{10,}", x["path"]))]
    if "typeorm" in stacks or tm:
        for r in rows:
            if not r["path"].endswith(".ts") or r in tm:
                continue
            if not (r["path"].endswith(".entity.ts") or "@Entity(" in r["patch"]):
                continue
            fl = _TYPEORM_COL.findall(_plus(r["patch"]))
            if fl:
                e = _owed(r["path"], fl, "\n".join(_plus(x["patch"]) for x in tm), tm)
                res.append({"stack": "typeorm", "owed": bool(e), "entity": [e] if e else [],
                            "migrations": [x["path"] for x in tm][:8]})
    return res


def analyze(files: list, *, enums: Optional[set] = None, known_entities: Optional[set] = None,
            repo_stacks: Optional[set] = None) -> dict:
    """PURE. ONE verdict for the whole PR: {applies, owed, stack, entity, migrations, columns, warnings,
    snapshot_touched, designer_missing}."""
    stacks = set(repo_stacks or ())
    ef = ef_analyze(files, enums=enums, known_entities=known_entities,
                    repo_uses_ef=(True if "ef" in stacks else None))
    others = other_analyze(files, stacks)
    ent = ef["entity"] + [e for o in others for e in o["entity"]]
    migs = ef["migrations"] + [m for o in others for m in o["migrations"] if m not in ef["migrations"]]
    stack = "ef" if (ef["applies"] or not others) else next((o["stack"] for o in others if o["owed"]),
                                                            others[0]["stack"])
    return {"applies": ef["applies"] or bool(others), "owed": bool(ent), "stack": stack, "entity": ent[:8],
            "migrations": migs[:8], "columns": ef["columns"], "warnings": ef["warnings"],
            "snapshot_touched": ef["snapshot_touched"], "designer_missing": ef["designer_missing"]}


def needs_hold(v: dict) -> bool:
    """PURE. The verdict holds the PR (owed, or a migration whose designer is missing / empty)."""
    return bool((v or {}).get("owed")) or any(w.get("kind") in ("designer_missing", "designer_empty")
                                              for w in (v or {}).get("warnings") or [])


# ── the repo (workspace) facts: which classes are entities, enums, stacks ─────

_PRUNE = {".git", "node_modules", "bin", "obj", ".venv", "venv", "dist", "build", "__pycache__", ".next"}
_REF = (re.compile(r"DbSet<\s*([\w.]+)\s*>"), re.compile(r"\.Entity<\s*([\w.]+)\s*>"),
        re.compile(r"IEntityTypeConfiguration<\s*([\w.]+)\s*>"), re.compile(r"\.Entity\(\s*\"([\w.]+)\""))


class _Cap(Exception):
    pass


def repo_facts(workspace: str, max_files: int = 6000) -> dict:
    """{entities: set|None, enums: set, stacks: set} from the checked-out repo (bounded walk). Never raises."""
    out: dict = {"entities": None, "enums": set(), "stacks": set()}
    root = str(workspace or "")
    if not root or not os.path.isdir(root):
        return out
    ents: set = set()
    n = 0
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _PRUNE]
            low = "/" + os.path.relpath(dirpath, root).replace("\\", "/").lower() + "/"
            if "/prisma/migrations/" in low:
                out["stacks"].add("prisma")
            if re.search(r"/(alembic|migrations)/versions/$", low) or "alembic.ini" in filenames:
                out["stacks"].add("alembic")
            for f in filenames:
                n += 1
                if n > max_files:
                    raise _Cap()
                if f.endswith(".py") and low.endswith("/migrations/") and re.match(r"\d{4}_", f):
                    out["stacks"].add("django")
                if not (f.endswith(".cs") or (f.endswith(".ts") and "migration" in low)):
                    continue
                full = os.path.join(dirpath, f)
                try:
                    if os.path.getsize(full) > 4_000_000:
                        continue
                    with open(full, encoding="utf-8", errors="replace") as fh:
                        txt = fh.read()
                except OSError as oe:
                    _log.debug("migration_whole_diff.read_failed", error=type(oe).__name__)
                    continue
                if f.endswith(".ts"):
                    if "MigrationInterface" in txt:
                        out["stacks"].add("typeorm")
                    continue
                if "/migrations/" in low:
                    out["stacks"].add("ef")
                for rx in _REF:
                    ents |= {m.split(".")[-1] for m in rx.findall(txt)}
                out["enums"] |= set(_ENUM.findall(txt))
    except _Cap:
        _log.info("migration_whole_diff.walk_capped", files=n)
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_whole_diff.walk_failed", error=type(e).__name__)
    out["entities"] = ents or None
    return out


# ── I/O: the PR (GitHub), the record, the blocker ─────────────────────────────

_PR = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")


def fetch_pr(tenant_id: str, pr_url: str) -> dict:
    """{files, head_ref, head_sha, base_ref, state, merged} of a PR (≤ 3000 files). {} on failure."""
    m = _PR.search(pr_url or "")
    if not m:
        return {}
    try:
        from initiatives import bounds_modify as bm  # noqa: PLC0415
        httpx, h, ok = bm._gh(tenant_id, m.group(1))
        if not ok:
            return {}
        base = f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}"
        pr = httpx.get(base, headers=h, timeout=20)
        if pr.status_code != 200:
            return {}
        meta = pr.json() or {}
        rows: list = []
        for page in range(1, 31):
            r = httpx.get(base + "/files", params={"per_page": 100, "page": page}, headers=h, timeout=20)
            if r.status_code != 200:
                break
            got = r.json() or []
            rows += got
            if len(got) < 100:
                break
        aware = patch_omitted_on(tenant_id)
        files = files_from_api(rows, omitted_aware=aware)
        head_sha = str((meta.get("head") or {}).get("sha") or "")
        if aware and head_sha and any(f.get("omitted") for f in files):
            import urllib.parse  # noqa: PLC0415
            raw_h = {**h, "Accept": "application/vnd.github.raw"}

            def _read(path: str) -> str:
                rr = httpx.get(f"https://api.github.com/repos/{m.group(1)}/contents/{urllib.parse.quote(path)}",
                               params={"ref": head_sha}, headers=raw_h, timeout=30)
                return rr.text if rr.status_code == 200 else ""
            filled = fill_omitted(files, _read)
            _log.info("migration_whole_diff.patch_omitted", omitted=sum(1 for f in files if f.get("omitted")) + filled,
                      filled=filled)
        return {"files": files, "head_ref": str((meta.get("head") or {}).get("ref") or ""),
                "head_sha": str((meta.get("head") or {}).get("sha") or ""),
                "base_ref": str((meta.get("base") or {}).get("ref") or ""),
                "state": str(meta.get("state") or ""), "merged": bool(meta.get("merged"))}
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_whole_diff.fetch_failed", error=type(e).__name__)
        return {}


def record(v: dict, *, branch: str = "", head: str = "", source: str = "static") -> dict:
    """PURE. The request record (mig_rec:<project>:whole_diff) evaluate_request reads."""
    return {"kind": KIND, "stack": v.get("stack") or "ef", "action": "whole_diff", "owed": bool(v.get("owed")),
            "entity": v.get("entity") or [], "migrations_added": v.get("migrations") or [],
            "columns": v.get("columns") or [], "warnings": v.get("warnings") or [],
            "snapshot_touched": bool(v.get("snapshot_touched")), "designer_missing": v.get("designer_missing") or [],
            "branch": branch, "head": head[:12], "source": source, "todo_index": 9999,
            "sandbox": v.get("sandbox") or {}}


def _workspace(spec_id: str, project_id: str) -> str:
    try:
        from v2 import workspace_pool  # noqa: PLC0415
        return workspace_pool.workspace_path(spec_id, project_id)
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_whole_diff.no_workspace", error=type(e).__name__)
        return ""


def check_pr(spec_id: str, pr: dict, *, tenant_id: str = "", fetch: Optional[Callable] = None,
             facts: Optional[Callable] = None, save: Optional[Callable] = None) -> Optional[dict]:
    """The finalize step for ONE PR: whole-diff verdict → mig_rec:<project>:whole_diff. Returns the verdict
    (with 'files' for the caller) or None when it could not run / does not apply. Never raises."""
    try:
        pid = str(pr.get("project_id") or "")
        url = str(pr.get("url") or "")
        if not spec_id or not pid or not url or not on(tenant_id):
            return None
        got = (fetch or fetch_pr)(tenant_id, url) or {}
        if not got.get("files") or got.get("merged"):
            return None
        rf = (facts or repo_facts)(_workspace(spec_id, pid)) or {}
        v = analyze(got["files"], enums=rf.get("enums"), known_entities=rf.get("entities"),
                    repo_stacks=rf.get("stacks"))
        if not v.get("applies"):
            return None
        if save is None:
            from v2.migration_check import save_record as save  # noqa: PLC0415
        save(spec_id, pid, TODO, record(v, branch=got.get("head_ref") or "", head=got.get("head_sha") or ""))
        _log.info("migration_whole_diff.checked", spec_id=spec_id[:16], project=pid[:20], owed=v["owed"],
                  orm=v["stack"], entity=[f"{e.get('class') or e.get('path')}:{','.join(e.get('fields') or [])}"
                                            for e in v["entity"]][:6],
                  warnings=",".join(w["kind"] for w in v["warnings"]), migrations=len(v["migrations"]))
        return {**v, "files": got["files"], "head_ref": got.get("head_ref") or ""}
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_whole_diff.check_failed", error=type(e).__name__)
        return None


def latest(records: list) -> Optional[dict]:
    """PURE. The newest whole-diff record of a project's records."""
    rows = [r for r in records or [] if isinstance(r, dict) and r.get("kind") == KIND]
    return max(rows, key=lambda r: str(r.get("at") or "")) if rows else None


def recheck(spec_id: str, project_id: str, pr_url: str, *, tenant_id: str = "", fetch: Optional[Callable] = None,
            facts: Optional[Callable] = None) -> Optional[dict]:
    """After Squad pushed a repair: the whole diff again, then the blocker follows the request's verdict."""
    try:
        v = check_pr(spec_id, {"project_id": project_id, "url": pr_url}, tenant_id=tenant_id, fetch=fetch,
                     facts=facts)
        if v is None:
            return None
        _sync_blocker(spec_id, project_id)
        return v
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_whole_diff.recheck_failed", error=type(e).__name__)
        return None


def _sync_blocker(spec_id: str, project_id: str) -> bool:
    """needs_migration blocker = the request's verdict over all its records. True when it holds. Never raises."""
    try:
        from v2 import migration_check as mc  # noqa: PLC0415
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        from v2.spec import get_spec  # noqa: PLC0415
        an = sg._analysis(get_spec(spec_id) or {})
        ev = mc.evaluate_request(mc.records_of(an, project_id))
        if ev.get("needs_card"):
            sg.record_blocker(spec_id, mc.NEEDS_MIGRATION, project_id,
                              "; ".join([e["path"] for e in ev["entity"]][:3] + [w["kind"] for w in ev["warnings"]])[:300])
            return True
        sg.clear_blocker(spec_id, mc.NEEDS_MIGRATION, project_id)
        return False
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_whole_diff.blocker_sync_failed", error=type(e).__name__)
        return True


# ── Squad's build sandbox: the exact EF check ─────────────────────────────────

_PENDING = re.compile(r"Changes have been made to the model since the last migration|pending model changes", re.I)
_CLEAN = re.compile(r"No changes have been made to the model since the last migration", re.I)
_UNSUPPORTED = re.compile(r"Unrecognized command or argument '?has-pending-model-changes|"
                          r"has-pending-model-changes'? is not a", re.I)


def classify_pending(run: Any) -> str:
    """PURE. builder tuple of 'has-pending-model-changes' → clean | pending | unsupported | error."""
    if not run:
        return "error"
    rc, text = run[0], f"{run[1] or ''}\n{run[2] or ''}"
    if _UNSUPPORTED.search(text):
        return "unsupported"
    if _PENDING.search(text) and not _CLEAN.search(text):
        return "pending"
    if rc == 0:
        return "clean"
    return "error"


def ef_flags(ef_proj: str, ef_startup: str) -> str:
    import shlex  # noqa: PLC0415
    return ((f" --project {shlex.quote(ef_proj)}" if ef_proj else "")
            + (f" --startup-project {shlex.quote(ef_startup)}" if ef_startup else ""))


def sandbox_ef_check(workspace: str, *, run_builder: Optional[Callable] = None, changed=None,
                     git: Optional[Callable] = None, timeout: int = 600) -> dict:
    """In the build sandbox, at the PR head: {ran, verdict clean|pending|error, how, failure_class}. The probe
    migration (older EF) is always removed. Never raises."""
    out: dict = {"ran": False, "verdict": "", "how": ""}
    try:
        from v2 import migration_autogen as ma  # noqa: PLC0415
        from v2 import migration_check as mc  # noqa: PLC0415
        from v2 import migration_designtime as _dt  # noqa: PLC0415
        if "ef" not in ma.detect_repo_migration_stacks(workspace):
            return out
        if run_builder is None:
            from v2.tools.local_tools import _run_via_builder as run_builder  # noqa: PLC0415
        ef_proj, ef_startup = ma.resolve_ef_projects(workspace, changed or [])
        mc.ensure_restored(workspace, ef_proj, ef_startup, run_builder)
        cmd = "dotnet ef migrations has-pending-model-changes" + ef_flags(ef_proj, ef_startup)
        run, _info = _dt.run_with_fallback(run_builder, cmd, workspace, timeout, ef_project=ef_proj,
                                           ef_startup=ef_startup, changed_paths=changed or [])
        out.update(ran=True, how="has_pending")
        verdict = classify_pending(run)
        if verdict == "unsupported":
            verdict = _probe(workspace, run_builder, ef_proj, ef_startup, changed, git, timeout)
            out["how"] = "probe"
        out["verdict"] = verdict
        if verdict == "error" and run:
            out["failure_class"] = mc.classify_failure(run[0], run[1], run[2], timed_out=bool(run[3]))
        _log.info("migration_whole_diff.sandbox_check", verdict=verdict, how=out["how"],
                  failure_class=out.get("failure_class", ""))
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_whole_diff.sandbox_failed", error=type(e).__name__)
        return {**out, "verdict": "error", "failure_class": "other"}


def _probe(ws: str, run_builder: Callable, ef_proj: str, ef_startup: str, changed, git: Optional[Callable],
           timeout: int) -> str:
    """EF < 8: a throw-away 'migrations add' whose Up() must be empty; always undone. clean | pending | error."""
    from v2 import migration_autogen as ma  # noqa: PLC0415
    from v2 import migration_designtime as _dt  # noqa: PLC0415
    if git is None:
        from v2.migration_owner import _git  # noqa: PLC0415

        def git(*a):
            return _git(ws, *a)
    before = ma.list_migration_files(ws, "ef")
    name = "SqProbe" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    run, _i = _dt.run_with_fallback(run_builder, f"dotnet ef migrations add {name}" + ef_flags(ef_proj, ef_startup),
                                    ws, timeout, ef_project=ef_proj, ef_startup=ef_startup, changed_paths=changed or [])
    new = sorted(ma.list_migration_files(ws, "ef") - before)
    dirs = sorted({os.path.dirname(f) for f in new if os.path.dirname(f)})
    verdict = "error"
    try:
        if run and run[0] == 0:
            klass = "empty"
            for b in [f for f in new if ma.is_migration_body(f, "ef")]:
                with open(os.path.join(ws, b), encoding="utf-8", errors="replace") as fh:
                    if ma.classify_migration(fh.read(), "ef") != "empty":
                        klass = "changes"
            verdict = "clean" if klass == "empty" else "pending"
    except OSError as oe:
        _log.debug("migration_whole_diff.probe_read_failed", error=type(oe).__name__)
    finally:
        if dirs:   # the snapshot (tracked) back, the probe files (untracked) gone
            git("checkout", "--", *dirs)
            git("clean", "-fd", "--", *dirs)
    return verdict


def apply_sandbox(spec_id: str, project_id: str, verdict: dict, *, get_spec: Optional[Callable] = None,
                  save: Optional[Callable] = None, sync: Optional[Callable] = None,
                  start_repair: Optional[Callable] = None) -> str:
    """The sandbox verdict replaces the static one in the whole-diff record; pending → owed + blocker + Squad's
    own repair; clean → the static model verdict is lifted (designer problems stay).
    Returns 'pending' | 'clean' | ''. Never raises."""
    try:
        v = str((verdict or {}).get("verdict") or "")
        if v not in ("pending", "clean") or not spec_id or not project_id:
            return ""
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        from v2 import migration_check as mc  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        an = spec.get("analysis") if isinstance(spec.get("analysis"), dict) else {}
        cur = latest(mc.records_of(an, project_id)) or record({"stack": "ef"})
        cur = {k: val for k, val in cur.items() if k not in ("project_id", "todo_id", "at")}
        was = bool(cur.get("owed"))
        cur["sandbox"] = {k: verdict.get(k) for k in ("verdict", "how", "failure_class") if verdict.get(k)}
        cur["source"] = "sandbox"
        if v == "pending":
            cur["owed"] = True
            cur["entity"] = cur.get("entity") or [{"path": "", "class": "", "table": "", "fields": [],
                                                   "why": "the data model has changes without a database change"}]
        else:
            cur["owed"] = False
            cur["entity"] = []
        (save or mc.save_record)(spec_id, project_id, TODO, cur)
        holds = (sync or _sync_blocker)(spec_id, project_id)
        if v == "pending" and not was and holds:
            (start_repair or _start_repair)(spec_id, str(spec.get("tenant_id") or ""), project_id, cur)
        _log.info("migration_whole_diff.sandbox_applied", spec_id=spec_id[:16], project=project_id[:20], verdict=v,
                  was_owed=was, holds=holds)
        return v
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_whole_diff.apply_sandbox_failed", error=type(e).__name__)
        return ""


def _start_repair(spec_id: str, tenant_id: str, project_id: str, rec: dict) -> None:
    try:
        from v2 import migration_owner as mo  # noqa: PLC0415
        if mo.auto_repair_on(tenant_id):
            mo._auto_repair_start(spec_id, None, {"spec_id": spec_id, "items": [
                {"project_id": project_id, "entity": rec.get("entity"), "warnings": rec.get("warnings")}]})
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_whole_diff.repair_start_failed", error=type(e).__name__)


__all__ = ["on", "analyze", "ef_analyze", "other_analyze", "ef_props", "ef_ops", "split_diff", "files_from_api",
           "check_pr", "recheck", "latest", "needs_hold", "sandbox_ef_check", "apply_sandbox", "classify_pending",
           "designer_problem", "record", "repo_facts", "fetch_pr", "ef_flags", "TODO", "KIND",
           "patch_omitted_on", "fill_omitted"]
