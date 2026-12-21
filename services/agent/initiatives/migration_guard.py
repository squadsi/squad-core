"""initiatives/migration_guard.py — B1: a PR never edits a migration that already exists
on the base branch (2026-11-02, owner, "1 + B" on acmev1 PR #77).

What went wrong: the step «Rehearse the migration on a production-data copy …» (es114)
opened PR #77 that MODIFIED the already-merged EF migration 20261101131447_funnelsupdate.cs
(+ its Designer.cs + the ModelSnapshot). A migration on the base branch may already be
applied in production; editing it silently forks the schema history. The bounds check
did not see it.

The rule:
  * a PR file whose GitHub status is modified / changed / removed / renamed (= the file
    exists on the base branch) and whose path is a migration of any common stack — EF
    (Migrations/*.cs incl. Designer), alembic (versions/), Rails (db/migrate), Prisma
    (prisma/migrations/*/migration.sql), Django (migrations/0001_*.py), Flyway
    (V1__*.sql), knex / sequelize / golang-migrate / Laravel (migrations/…) — is a
    violation: the step is NOT done + the shared-layout card «عدّل migration موجود — لازم
    migration جديد» (step_bounds_cards.bounds_card);
  * the EF ModelSnapshot may change ONLY together with a NEW migration in the same PR;
  * the brief of every step (planning + exec) says: never edit an existing migration,
    add a new one (brief_rule / plan_rule).
PURE except enabled(). Never raises.
"""
from __future__ import annotations

import re

from observability.logging import get_logger

log = get_logger(__name__)

CHECK = "migration_edit"
EXISTING = ("modified", "changed", "removed", "renamed")

_KINDS = (
    ("ef", re.compile(r"(^|/)Migrations/[^/]+\.cs$")),
    ("alembic", re.compile(r"(^|/)(alembic|migrations)/versions/[^/]+\.py$", re.I)),
    ("rails", re.compile(r"(^|/)db/migrate/[^/]+\.rb$", re.I)),
    ("prisma", re.compile(r"(^|/)prisma/migrations/[^/]+/[^/]+\.sql$", re.I)),
    ("django", re.compile(r"(^|/)migrations/\d{4}_[^/]+\.py$", re.I)),
    ("flyway", re.compile(r"(^|/)[VU]\d+(?:[._]\d+)*__[^/]+\.sql$")),
    ("generic", re.compile(
        r"(^|/)(db/|database/)?migrations?/[^/]+\.(sql|js|ts|mjs|go|php|rb|py|cs)$", re.I)),
)
_SNAPSHOT_RX = re.compile(r"ModelSnapshot\.cs$")
_NOT_MIG_RX = re.compile(r"(^|/)(__init__\.py|README[^/]*|[^/]+\.md)$", re.I)
_DESIGNER_RX = re.compile(r"\.Designer\.cs$")


def enabled(tenant_id: str = "") -> bool:
    raw = ""
    try:
        raw = ""
    except Exception as e:  # noqa: BLE001 — flag store down → env
        log.debug("migration_guard_flag_read_failed", error=str(e)[:120])
    raw = (raw or "on" or "on").strip().lower()
    return raw not in ("off", "false", "0", "no")


def migration_kind(path: str) -> str:
    """PURE. '' = not a migration file; else the stack ('ef', 'alembic', …)."""
    p = (path or "").replace("\\", "/")
    if not p or _NOT_MIG_RX.search(p):
        return ""
    for kind, rx in _KINDS:
        if rx.search(p):
            return kind
    return ""


def is_snapshot(path: str) -> bool:
    return bool(_SNAPSHOT_RX.search(path or ""))


def _new_migration(changes: list) -> bool:
    return any(str(c.get("status") or "") == "added" and migration_kind(c.get("filename"))
               and not is_snapshot(c.get("filename"))
               and not _DESIGNER_RX.search(c.get("filename") or "") for c in changes or [])


def edited_existing(changes: list) -> list:
    """PURE. [{file, kind, status}] — migrations that exist on the base branch and the PR
    changes / deletes / renames; + the ModelSnapshot when no NEW migration comes with it."""
    out: list = []
    fresh = _new_migration(changes)
    for c in changes or []:
        st = str(c.get("status") or "")
        if st not in EXISTING:
            continue
        f = str(c.get("filename") or "")
        prev = str(c.get("previous_filename") or "")
        if is_snapshot(f) or is_snapshot(prev):
            if not fresh:
                out.append({"file": f, "kind": "snapshot", "status": st})
            continue
        k = migration_kind(f) or migration_kind(prev)
        if k:
            out.append({"file": f or prev, "kind": k, "status": st})
    return out


def _short(files: list) -> str:
    names = [f.rsplit("/", 1)[-1] for f in files]
    return ", ".join(names[:2]) + (f" (+{len(names) - 2})" if len(names) > 2 else "")


def violations(changes: list, pr_url: str = "") -> list:
    """PURE. The B1 violations of ONE PR (step_bounds.check_changes adds them)."""
    hits = edited_existing(changes)
    if not hits:
        return []
    mig = [h["file"] for h in hits if h["kind"] != "snapshot"]
    snap = [h["file"] for h in hits if h["kind"] == "snapshot"]
    out = []
    if mig:
        out.append({"check": CHECK, "pr": pr_url, "files": mig[:10],
                    "en": f"edited an existing migration ({_short(mig)}) — a migration that is "
                          "already on the base branch is never changed; the change needs a NEW "
                          "migration",
                    "ar": f"عدّلت migration موجود ({_short(mig)}) — الـmigration اللي صار على "
                          "الفرع الأساسي ما بيتعدّل؛ التغيير لازمه migration جديد"})
    if snap:
        out.append({"check": CHECK, "pr": pr_url, "files": snap[:10], "snapshot": True,
                    "en": f"changed the model snapshot ({_short(snap)}) without a new migration",
                    "ar": f"غيّرت الـmodel snapshot ({_short(snap)}) بلا migration جديد"})
    return out


def brief_rule() -> str:
    """The line in every step brief (exec) — checked on the PR."""
    if not enabled():
        return ""
    return ("- NEVER edit, delete or rename an existing migration file (one that is already on "
            "the base branch — it may already be applied in production). A schema change is "
            "ALWAYS a NEW migration; the model snapshot changes only together with that new "
            "migration.")


PLAN_RULE = ("MIGRATIONS: never plan a change to an existing (merged) migration — a schema "
             "change is always a NEW migration. ")
