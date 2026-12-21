"""initiatives/store.py — DB access for Projects Phase 1 (tenant-scoped).

Every query filters by tenant_id explicitly (R9.3 — the app role bypasses
RLS). Callers MUST gate on initiatives.flag before calling anything here
.

decision_log lifecycle used here: proposed → active (explicit approval by the
A, R6.2) | rejected | superseded. Approved charter items are written as
active rows ONLY at approval time.
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any, Iterable, Optional

from initiatives import raci
from observability.logging import get_logger
from security.secret_redactor import redact_text as _redact_text

log = get_logger(__name__)

KINDS = ("new", "continuation")


class StoreError(ValueError):
    """A request the store refuses (bad kind, foreign repo, wrong state…)."""


def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


def _sc_open(alias: str = "") -> str:
    """SQL: not a self-closed Squad alert (initiatives/self_close.py, 2026-11-02)."""
    from initiatives import self_close  # noqa: PLC0415
    return self_close.open_sql(alias)


def _sc_seen(rows: list) -> list:
    from initiatives import self_close  # noqa: PLC0415
    return self_close.as_seen(rows)


def _json(v: Any):
    from psycopg2.extras import Json  # noqa: PLC0415
    return Json(v)


def _load(v: Any) -> Any:
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            log.debug("initiatives_json_parse_failed", raw=v[:80])
            return {}
    return v


def new_id() -> str:
    return f"ini_{uuid.uuid4().hex[:10]}"


# ── identity ────────────────────────────────────────────────────────────

def get_user(user_id: str, tenant_id: str) -> Optional[dict]:
    """A user of THIS tenant (None for another tenant's user)."""
    if not user_id:
        return None
    return _db().fetch_one(
        "SELECT id, tenant_id, role, name, email, phone, lang FROM users "
        "WHERE id = %s AND tenant_id = %s", (user_id, tenant_id))


def find_user(tenant_id: str, ref: str) -> Optional[dict]:
    """A tenant user by id or email (case-insensitive)."""
    ref = (ref or "").strip()
    if not ref:
        return None
    return _db().fetch_one(
        "SELECT id, tenant_id, role, name, email, phone, lang FROM users "
        "WHERE tenant_id = %s AND (id = %s OR lower(email) = lower(%s)) LIMIT 1",
        (tenant_id, ref, ref))


def user_roles(tenant_id: str, user_ids: Iterable[str]) -> dict:
    ids = sorted({u for u in user_ids if u and u != raci.SQUAD_USER_ID})
    if not ids:
        return {}
    rows = _db().fetch_all(
        "SELECT id, role FROM users WHERE tenant_id = %s AND id = ANY(%s)", (tenant_id, ids))
    return {r["id"]: r.get("role") or "" for r in rows}


def tenant_owner(tenant_id: str) -> Optional[dict]:
    """The workspace owner: tenants.owner_id, else the first role=owner user."""
    row = _db().fetch_one("SELECT owner_id FROM tenants WHERE id = %s", (tenant_id,)) or {}
    uid = (row.get("owner_id") or "").strip()
    if uid:
        u = get_user(uid, tenant_id)
        if u:
            return u
    return _db().fetch_one(
        "SELECT id, tenant_id, role, name, email, phone, lang FROM users "
        "WHERE tenant_id = %s AND role = 'owner' ORDER BY created_at LIMIT 1", (tenant_id,))


# ── repos (SquadCode "projects" rows = one repo each) ────────────────────

def _github_names(repos_json: Any) -> list[str]:
    """projects.repos ({alias: 'Owner/name'}) → ['Owner/name', …]. Never raises."""
    v = _load(repos_json) if isinstance(repos_json, str) else repos_json
    if not isinstance(v, dict):
        return []
    return [str(x).strip() for x in v.values() if isinstance(x, str) and "/" in x][:20]


def tenant_repos(tenant_id: str) -> list[dict]:
    rows = _db().fetch_all(
        "SELECT id, name, workspace_id, repos FROM projects WHERE tenant_id = %s ORDER BY name",
        (tenant_id,))
    return [{"project_id": r["id"], "name": r.get("name") or r["id"],
             "workspace_id": r.get("workspace_id") or "",
             "github": _github_names(r.get("repos"))} for r in rows]


def _clean_ref(ref: str) -> str:
    """'https://github.com/Owner/name(.git)' / 'github.com/Owner/name' → 'Owner/name'."""
    s = re.sub(r"^(https?://)?(www\.)?github\.com/", "", (ref or "").strip(), flags=re.I)
    return re.sub(r"\.git$", "", s.strip("/"), flags=re.I)


def resolve_repo_refs(tenant_id: str, refs: Iterable[str]) -> list[dict]:
    """Repo refs → tenant repos. A ref is the Squad project id, its name,
    its 1-based number in tenant_repos order, or the GitHub repo it points at
    ('Owner/name', a github.com URL, or the bare repo 'name' when exactly one
    project of this tenant has it). Anything not in THIS tenant — or a bare
    name that matches several projects — raises StoreError (R1.2)."""
    repos = tenant_repos(tenant_id)
    by_id = {r["project_id"]: r for r in repos}
    by_name = {r["name"].lower(): r for r in repos}
    by_full: dict = {}
    by_short: dict = {}
    for r in repos:
        for full in r.get("github") or []:
            by_full.setdefault(full.lower(), r)
            short = by_short.setdefault(full.split("/")[-1].lower(), [])
            if r not in short:
                short.append(r)
    out: list[dict] = []
    bad: list[str] = []
    for ref in refs:
        ref = str(ref or "").strip()
        if not ref:
            continue
        r = by_id.get(ref) or by_name.get(ref.lower())
        if r is None and ref.isdigit() and 1 <= int(ref) <= len(repos):
            r = repos[int(ref) - 1]
        if r is None:
            gh = _clean_ref(ref).lower()
            r = by_full.get(gh)
            if r is None and "/" not in gh and len(by_short.get(gh) or []) == 1:
                r = by_short[gh][0]
        if r is None:
            bad.append(ref)
        elif r not in out:
            out.append(r)
    if bad:
        raise StoreError(f"not repos of this workspace: {', '.join(bad[:5])}")
    return out


def link_repos(cur, *, tenant_id: str, initiative_id: str, repos: list[dict],
               added_by: str) -> int:
    n = 0
    for r in repos:
        cur.execute(
            "INSERT INTO initiative_repos (initiative_id, tenant_id, project_id, repo_name, "
            "added_by) VALUES (%s, %s, %s, %s, %s) ON CONFLICT (initiative_id, project_id) "
            "DO UPDATE SET role = 'target' WHERE initiative_repos.role <> 'target'",
            (initiative_id, tenant_id, r["project_id"], r.get("name"), added_by))
        n += cur.rowcount or 0
    return n


def set_repos(*, tenant_id: str, initiative_id: str, refs: Iterable[str], added_by: str) -> list:
    repos = resolve_repo_refs(tenant_id, refs)
    with _db().get_cursor() as cur:
        _require(cur, tenant_id, initiative_id)
        link_repos(cur, tenant_id=tenant_id, initiative_id=initiative_id, repos=repos,
                   added_by=added_by)
    return repos


REPO_ROLES = ("target", "context")


def initiative_repos(tenant_id: str, initiative_id: str, role: Optional[str] = "target") -> list:
    """The project's linked repos. role='target' (default): the CHANGE
    targets; 'context': read-only context repos (migration 098); None: all,
    with their role."""
    if role is None:
        return _db().fetch_all(
            "SELECT project_id, repo_name, role FROM initiative_repos "
            "WHERE tenant_id = %s AND initiative_id = %s ORDER BY id", (tenant_id, initiative_id))
    return _db().fetch_all(
        "SELECT project_id, repo_name FROM initiative_repos "
        "WHERE tenant_id = %s AND initiative_id = %s AND role = %s ORDER BY id",
        (tenant_id, initiative_id, role if role in REPO_ROLES else "target"))


def context_repos(tenant_id: str, initiative_id: str) -> list[dict]:
    return initiative_repos(tenant_id, initiative_id, role="context")


def link_context_repos(*, tenant_id: str, initiative_id: str, repos: list[dict],
                       added_by: str) -> int:
    """Link read-only CONTEXT repos (never change targets). A repo already
    linked as a target stays a target (ON CONFLICT DO NOTHING)."""
    n = 0
    with _db().get_cursor() as cur:
        _require(cur, tenant_id, initiative_id)
        for r in repos:
            cur.execute(
                "INSERT INTO initiative_repos (initiative_id, tenant_id, project_id, repo_name, "
                "added_by, role) VALUES (%s, %s, %s, %s, %s, 'context') ON CONFLICT DO NOTHING",
                (initiative_id, tenant_id, r["project_id"], r.get("name"), added_by))
            n += cur.rowcount or 0
    return n


# ── initiatives ─────────────────────────────────────────────────────────

def _require(cur, tenant_id: str, initiative_id: str) -> dict:
    cur.execute("SELECT * FROM initiatives WHERE id = %s AND tenant_id = %s FOR UPDATE",
                (initiative_id, tenant_id))
    row = cur.fetchone()
    if not row:
        raise StoreError("project not found")
    return dict(row)


def create(*, tenant_id: str, name: str, kind: str, creator: dict, goal: str = "",
           description: str = "", repo_refs: Iterable[str] = (),
           kickoff: Optional[dict] = None) -> dict:
    """Create a project + its repos + its initiative-level RACI (creator =
    owner template → the A; Squad = R). One transaction."""
    name = (name or "").strip()
    if not name:
        raise StoreError("a project needs a name")
    if kind not in KINDS:
        raise StoreError("kind must be 'new' or 'continuation'")
    if (creator or {}).get("tenant_id") != tenant_id:
        raise StoreError("creator is not a member of this workspace")
    if not raci.can_hold_accountability(creator.get("role") or ""):
        raise StoreError("not_accountable")
    from entitlements import check as _ent_check  # noqa: PLC0415 — Option B: active Projects
    _d = _ent_check(tenant_id, "active_projects")
    if not _d.allowed:
        raise StoreError(_d.message)
    repos = resolve_repo_refs(tenant_id, repo_refs)
    iid = new_id()
    cj = {"kickoff": kickoff or {}, "versions": []}
    with _db().get_cursor() as cur:
        cur.execute(
            "INSERT INTO initiatives (id, tenant_id, name, goal, description, kind, status, "
            "charter_json, charter_version, created_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, 'kickoff', %s, 0, %s) RETURNING *",
            (iid, tenant_id, name[:200], (goal or "")[:2000] or None,
             (description or "")[:4000] or None, kind, _json(cj), creator["id"]))
        row = dict(cur.fetchone())
        link_repos(cur, tenant_id=tenant_id, initiative_id=iid, repos=repos,
                   added_by=creator["id"])
        raci.seed_scope(cur, tenant_id=tenant_id, level="initiative", scope_id=iid,
                        owner_user_id=creator["id"], owner_role=creator.get("role") or "",
                        created_by=creator["id"])
    log.info("initiative_created", tenant_id=tenant_id, initiative_id=iid, kind=kind,
             repos=len(repos))
    row["repos"] = repos
    return row


def get(tenant_id: str, initiative_id: str) -> Optional[dict]:
    row = _db().fetch_one("SELECT * FROM initiatives WHERE id = %s AND tenant_id = %s",
                          (initiative_id, tenant_id))
    if row:
        row["charter_json"] = _load(row.get("charter_json")) or {}
    return row


def list_for_tenant(tenant_id: str, limit: int = 50) -> list[dict]:
    """The tenant's projects WITHOUT the archived ones (alembic 101: an
    archived project is hidden from every list — /projects, the portal, the
    chat resolver / router). list_archived() lists those."""
    return _db().fetch_all(
        "SELECT id, name, kind, status, goal, charter_version, created_by, created_at, "
        "updated_at FROM initiatives WHERE tenant_id = %s AND archived_at IS NULL "
        "ORDER BY created_at DESC LIMIT %s",
        (tenant_id, int(limit)))


def list_with_open_steps(statuses: tuple = ("executing", "paused"), limit: int = 500) -> list[dict]:
    """Every live project (any tenant) that can have open PRs — the merge
    sweep after a worker restart (initiatives/merge_sync.sweep)."""
    return _db().fetch_all(
        "SELECT id, tenant_id, status FROM initiatives WHERE status = ANY(%s) "
        "AND archived_at IS NULL ORDER BY updated_at DESC LIMIT %s",
        (list(statuses), int(limit)))


def list_archived(tenant_id: str, limit: int = 50) -> list[dict]:
    """/projects archived — only the archived projects, newest archive first."""
    return _db().fetch_all(
        "SELECT id, name, kind, status, goal, charter_version, created_by, created_at, "
        "updated_at, archived_at, archived_by FROM initiatives WHERE tenant_id = %s AND "
        "archived_at IS NOT NULL ORDER BY archived_at DESC LIMIT %s",
        (tenant_id, int(limit)))


def save_kickoff(tenant_id: str, initiative_id: str, kickoff: dict) -> None:
    """Persist the kickoff discussion state (resumable, R3.1)."""
    _db().execute(
        "UPDATE initiatives SET charter_json = jsonb_set(COALESCE(charter_json, '{}'::jsonb), "
        "'{kickoff}', %s, true), updated_at = now() WHERE id = %s AND tenant_id = %s",
        (_json(kickoff), initiative_id, tenant_id))


def save_charter_key(tenant_id: str, initiative_id: str, key: str, value: Any) -> None:
    """Persist one top-level key of charter_json (e.g. the inventory review
    walk state, Phase 2b) without touching the others."""
    if key not in ("kickoff", "review", "plan", "progress_notify", "decision_change",
                   "plan_diff", "design_sources", "discovery"):
        raise StoreError(f"unknown charter key {key}")
    _db().execute(
        "UPDATE initiatives SET charter_json = jsonb_set(COALESCE(charter_json, '{}'::jsonb), "
        "%s, %s, true), updated_at = now() WHERE id = %s AND tenant_id = %s",
        ([key], _json(value), initiative_id, tenant_id))


def update_fields(*, tenant_id: str, initiative_id: str, name: Optional[str] = None,
                  goal: Optional[str] = None, description: Optional[str] = None) -> int:
    sets, vals = [], []
    for col, v in (("name", name), ("goal", goal), ("description", description)):
        if v is not None:
            sets.append(f"{col} = %s")
            vals.append(v.strip()[:4000])
    if not sets:
        return 0
    return _db().execute(
        f"UPDATE initiatives SET {', '.join(sets)}, updated_at = now() "
        "WHERE id = %s AND tenant_id = %s", (*vals, initiative_id, tenant_id))


# ── RACI resolution (R8.1) ──────────────────────────────────────────────

def raci_rows(tenant_id: str, level: str, scope_id: str) -> list:
    with _db().get_cursor() as cur:
        return raci.load_rows(cur, tenant_id=tenant_id, level=level, scope_id=scope_id)


def parent_scope(tenant_id: str, level: str, scope_id: str) -> Optional[tuple]:
    """(level, scope_id) one level up, or None at the top (initiative)."""
    if level == "milestone":
        row = _db().fetch_one(
            "SELECT p.epic_id FROM epic_phases p JOIN epics e ON e.id = p.epic_id "
            "WHERE p.id = %s AND e.tenant_id = %s", (int(scope_id), tenant_id))
        return ("feature", str(row["epic_id"])) if row else None
    if level == "feature":
        row = _db().fetch_one("SELECT initiative_id FROM epics WHERE id = %s AND tenant_id = %s",
                              (int(scope_id), tenant_id))
        return ("initiative", row["initiative_id"]) if row and row.get("initiative_id") else None
    return None


def resolve_cell(tenant_id: str, level: str, scope_id: str, decision_type: str) -> dict:
    """R/A/C/I for (level, scope, type). Missing/ineligible A falls back to
    the parent level, then to the workspace owner (source recorded)."""
    lv, sid = level, scope_id
    cell: dict = {"R": [], "A": None, "C": [], "I": []}
    while lv:
        rows = raci_rows(tenant_id, lv, sid)
        roles = user_roles(tenant_id, [r.user_id for r in rows])
        c = raci.cell_from_rows(rows, decision_type, roles)
        for k in ("R", "C", "I"):
            cell[k] = cell[k] or c[k]
        if c["A"]:
            cell["A"], cell["a_source"] = c["A"], f"{lv}:{sid}"
            return cell
        up = parent_scope(tenant_id, lv, sid)
        lv, sid = (up if up else (None, None))
    owner = tenant_owner(tenant_id)
    cell["A"] = owner["id"] if owner else None
    cell["a_source"] = "workspace_owner"
    return cell


def escalation_target(tenant_id: str, level: str, scope_id: str, decision_type: str,
                      current_a: str) -> tuple:
    """(user_id, source) the parent level's A, else the workspace owner; never
    the person already asked (None if nobody else exists)."""
    up = parent_scope(tenant_id, level, scope_id)
    if up:
        cell = resolve_cell(tenant_id, up[0], up[1], decision_type)
        if cell.get("A") and cell["A"] != current_a:
            return cell["A"], cell.get("a_source") or f"{up[0]}:{up[1]}"
    owner = tenant_owner(tenant_id)
    if owner and owner["id"] != current_a:
        return owner["id"], "workspace_owner"
    return None, "none"


def assign_template(*, tenant_id: str, initiative_id: str, user_id: str, template: str,
                    actor_id: str, replace_a: bool = False) -> raci.Plan:
    user = get_user(user_id, tenant_id)
    if not user:
        raise StoreError("that person is not a member of this workspace")
    with _db().get_cursor() as cur:
        _require(cur, tenant_id, initiative_id)
        return raci.assign(cur, tenant_id=tenant_id, level="initiative", scope_id=initiative_id,
                           user_id=user_id, template=template, role=user.get("role") or "",
                           created_by=actor_id, replace_a=replace_a)


# ── decision log (R8.7) ─────────────────────────────────────────────────

_DEC_COLS = ("tenant_id, decision_type, level, initiative_id, title, body, source, "
             "raci_snapshot, irreversible, status, decided_by, decided_at, outcome, "
             "jev_verdict, jev_confidence, jev_evidence")


def insert_decision(cur, *, tenant_id: str, initiative_id: str, decision_type: str,
                    title: str, body: Any = None, source: str = "", snapshot: Any = None,
                    status: str = "proposed", decided_by: Optional[str] = None,
                    outcome: Optional[str] = None, irreversible: bool = False,
                    jev: Optional[dict] = None, full_title: bool = False) -> int:
    """One decision_log row (R8.7). jev = the Jev verdict that informed it
    (verdict / confidence / evidence), when a seam ran."""
    # Secret redaction (2026-10-26): decision bodies / Jev evidence quote code.
    from security.secret_redactor import redact_obj, redact_text
    jev = redact_obj(jev or {})
    title, outcome = redact_text(title), redact_text(outcome)
    body = redact_text(body) if isinstance(body, str) else redact_obj(body)
    cur.execute(
        f"INSERT INTO decision_log ({_DEC_COLS}) VALUES "
        "(%s, %s, 'initiative', %s, %s, %s, %s, %s, %s, %s, %s, "
        "CASE WHEN %s IS NULL THEN NULL ELSE now() END, %s, %s, %s, %s) RETURNING id",
        (tenant_id, decision_type, initiative_id, (title or "") if full_title else
         (title or "")[:300],
         body if isinstance(body, str) or body is None else json.dumps(body, ensure_ascii=False),
         source, _json(snapshot or {}), bool(irreversible), status, decided_by, decided_by,
         outcome, jev.get("verdict"), jev.get("confidence"),
         _json(jev.get("evidence")) if jev.get("evidence") else None))
    return int(cur.fetchone()["id"])


def get_decision(tenant_id: str, decision_id: int) -> Optional[dict]:
    row = _db().fetch_one("SELECT * FROM decision_log WHERE id = %s AND tenant_id = %s",
                          (int(decision_id), tenant_id))
    if row:
        row["raci_snapshot"] = _load(row.get("raci_snapshot")) or {}
    return row


def list_decisions(tenant_id: str, initiative_id: str, limit: int = 200) -> list[dict]:
    rows = _db().fetch_all(
        "SELECT id, decision_type, level, title, body, source, status, decided_by, decided_at, "
        "outcome, raci_snapshot, supersedes_id, created_at FROM decision_log "
        "WHERE tenant_id = %s AND initiative_id = %s ORDER BY id DESC LIMIT %s",
        (tenant_id, initiative_id, int(limit)))
    for r in rows:
        r["raci_snapshot"] = _load(r.get("raci_snapshot")) or {}
    return _sc_seen(rows)


def decision_log_rows(tenant_id: str, initiative_id: str, limit: int = 500) -> list[dict]:
    """Phase 4 portal decision log: every row incl. staleness subjects."""
    rows = _db().fetch_all(
        "SELECT id, decision_type, level, title, body, source, status, decided_by, decided_at, "
        "outcome, raci_snapshot, supersedes_id, subject_kind, subject_key, milestone_id, "
        "created_at FROM decision_log WHERE tenant_id = %s AND initiative_id = %s "
        "ORDER BY id DESC LIMIT %s", (tenant_id, initiative_id, int(limit)))
    for r in rows:
        r["raci_snapshot"] = _load(r.get("raci_snapshot")) or {}
    return _sc_seen(rows)


def pending_charter(tenant_id: str, initiative_id: str) -> Optional[dict]:
    row = _db().fetch_one(
        "SELECT * FROM decision_log WHERE tenant_id = %s AND initiative_id = %s "
        "AND decision_type = 'charter_approval' AND status = 'proposed' "
        "ORDER BY id DESC LIMIT 1", (tenant_id, initiative_id))
    if row:
        row["raci_snapshot"] = _load(row.get("raci_snapshot")) or {}
    return row


def propose_charter(*, tenant_id: str, initiative_id: str, charter: dict, snapshot: dict,
                    actor_id: str, jev: Optional[dict] = None) -> int:
    """Store charter vN (versions history + charter_version) and its PROPOSED
    charter_approval decision; older proposals become superseded."""
    with _db().get_cursor() as cur:
        ini = _require(cur, tenant_id, initiative_id)
        cj = _load(ini.get("charter_json")) or {}
        versions = list(cj.get("versions") or [])
        versions.append(charter)
        cur.execute(
            "UPDATE decision_log SET status = 'superseded', updated_at = now() "
            "WHERE tenant_id = %s AND initiative_id = %s AND decision_type = 'charter_approval' "
            "AND status = 'proposed'", (tenant_id, initiative_id))
        did = insert_decision(
            cur, tenant_id=tenant_id, initiative_id=initiative_id,
            decision_type="charter_approval", title=f"Project sheet v{charter['version']}",
            body=charter, source=f"kickoff:v{charter['version']}", snapshot=snapshot, jev=jev)
        cur.execute(
            "UPDATE initiatives SET charter_json = jsonb_set(COALESCE(charter_json, '{}'::jsonb),"
            " '{versions}', %s, true), charter_version = %s, updated_at = now() "
            "WHERE id = %s AND tenant_id = %s",
            (_json(versions[-20:]), int(charter["version"]), initiative_id, tenant_id))
    log.info("charter_proposed", tenant_id=tenant_id, initiative_id=initiative_id,
             version=charter["version"], decision_id=did)
    return did


def supersede_charter(*, tenant_id: str, initiative_id: str, decision_id: int,
                      reason: str) -> Optional[int]:
    """Withdraw a PROPOSED sheet, recorded as system (decided_by stays NULL —
    never an approval / rejection on anyone's behalf). 2026-10-26: a sheet
    drafted from a clarifying question (kickoff.reopen). Returns the id, or
    None when it was no longer proposed."""
    row = _db().fetch_one(
        "UPDATE decision_log SET status = 'superseded', outcome = %s, updated_at = now() "
        "WHERE id = %s AND tenant_id = %s AND initiative_id = %s "
        "AND decision_type = 'charter_approval' AND status = 'proposed' RETURNING id",
        (_redact_text(reason)[:500], int(decision_id), tenant_id, initiative_id))
    log.info("charter_superseded_by_system", tenant_id=tenant_id, initiative_id=initiative_id,
             decision_id=int(decision_id), done=bool(row))
    return int(row["id"]) if row else None


def may_decide(decision: dict, user_id: str) -> bool:
    """The snapshot's A or anyone the question was escalated to."""
    snap = decision.get("raci_snapshot") or {}
    allowed = {snap.get("A")} | {e.get("to") for e in snap.get("escalations") or []}
    return bool(user_id) and user_id in allowed


def decide_charter(*, tenant_id: str, initiative_id: str, decision_id: int, user_id: str,
                   approve: bool, note: str = "") -> dict:
    """Explicit A decision on a proposed charter. On approval: the charter row
    and its initial decisions become ACTIVE (R6.2), the previous active charter
    is superseded, the project moves on (continuation → inventory, new →
    planning). Raises StoreError when not allowed / not pending."""
    from initiatives import charter as ch  # noqa: PLC0415
    with _db().get_cursor() as cur:
        ini = _require(cur, tenant_id, initiative_id)
        cur.execute("SELECT * FROM decision_log WHERE id = %s AND tenant_id = %s "
                    "AND initiative_id = %s FOR UPDATE", (int(decision_id), tenant_id,
                                                          initiative_id))
        dec = cur.fetchone()
        if not dec or dec["decision_type"] != "charter_approval":
            raise StoreError("no such project sheet")
        dec = dict(dec)
        dec["raci_snapshot"] = _load(dec.get("raci_snapshot")) or {}
        if dec["status"] != "proposed":
            raise StoreError(f"already {dec['status']}")
        if not may_decide(dec, user_id):
            raise StoreError("not_accountable")
        if approve:
            # 2026-10-29: never approved while a start card (♻️ what exists / 📏 a
            # customer rule) is open — initiatives/start_check.py
            from initiatives import start_check  # noqa: PLC0415
            if start_check.open_for(tenant_id, initiative_id):
                raise StoreError("start_questions_open")
        charter = _load(dec.get("body")) or {}
        if not approve:
            cur.execute("UPDATE decision_log SET status = 'rejected', decided_by = %s, "
                        "decided_at = now(), outcome = %s, updated_at = now() WHERE id = %s",
                        (user_id, _redact_text("rejected: " + (note or ""))[:500], dec["id"]))
            return {"status": "rejected", "decision_id": dec["id"], "charter": charter}
        cur.execute(
            "UPDATE decision_log SET status = 'superseded', updated_at = now() "
            "WHERE tenant_id = %s AND initiative_id = %s AND decision_type IN "
            "('charter_approval', 'charter_item') AND status = 'active'",
            (tenant_id, initiative_id))
        cur.execute("UPDATE decision_log SET status = 'active', decided_by = %s, "
                    "decided_at = now(), outcome = 'approved', updated_at = now() WHERE id = %s",
                    (user_id, dec["id"]))
        items = ch.decision_items(charter)
        for item in items:
            insert_decision(cur, tenant_id=tenant_id, initiative_id=initiative_id,
                            decision_type="charter_item", title=item,
                            source=f"charter:v{charter.get('version')}",
                            snapshot=dec["raci_snapshot"], status="active",
                            decided_by=user_id, outcome="approved")
        nxt = "inventory" if ini.get("kind") == "continuation" else "planning"
        # 2026-10-31 owner: a big / ambiguous project goes through DISCOVERY first
        # (initiatives/discovery.py) — the path above is kept and taken when the
        # Product Brief is approved (or Discovery is skipped)
        from initiatives import discovery_flow  # noqa: PLC0415
        disc = discovery_flow.route(tenant_id, {**dict(ini), "tenant_id": tenant_id}, charter)
        deferred = nxt
        if disc.get("run"):
            nxt = "discovery"
        cur.execute("UPDATE initiatives SET status = %s, goal = COALESCE(NULLIF(%s, ''), goal), "
                    "updated_at = now() WHERE id = %s AND tenant_id = %s",
                    (nxt, charter.get("goal") or "", initiative_id, tenant_id))
    log.info("charter_approved", tenant_id=tenant_id, initiative_id=initiative_id,
             decision_id=dec["id"], items=len(items), next_status=nxt)
    if nxt == "discovery":
        discovery_flow.start(tenant_id, {**dict(ini), "tenant_id": tenant_id}, user_id=user_id,
                             deferred={"next": deferred, "charter_did": int(dec["id"])},
                             classification=disc.get("classification") or {})
        return {"status": "active", "decision_id": dec["id"], "charter": charter,
                "items": items, "next_status": nxt, "waiting_repo": False,
                "inventory_job": None, "discovery": True}
    res = after_sheet(tenant_id, ini, nxt=nxt, charter_did=int(dec["id"]), user_id=user_id)
    return {"status": "active", "decision_id": dec["id"], "charter": charter,
            "items": items, "next_status": nxt, "waiting_repo": res["waiting_repo"],
            "inventory_job": res["inventory_job"]}


def after_sheet(tenant_id: str, ini: dict, *, nxt: str, charter_did: int, user_id: str) -> dict:
    """What follows an approved sheet (and an approved Product Brief / a skipped
    Discovery, initiatives/discovery_flow.continue_deferred): continuation →
    the architecture kickoff + the inventory sweep; new → the plan draft (or
    the empty-repo wait). {inventory_job, waiting_repo}."""
    initiative_id = ini["id"]
    job = None
    waiting_repo = False
    if nxt == "inventory":  # Phase 2a: the sweep starts right after approval (R4.1)
        # 2026-10-26 owner: architecture (stack, database, where the module
        # lives) is decided NOW — before the inventory checks and the plan
        from initiatives import architecture  # noqa: PLC0415
        architecture.schedule_kickoff(tenant_id, {**ini, "tenant_id": tenant_id},
                                      int(charter_did))
        from initiatives import inventory, kind_switch  # noqa: PLC0415
        scope = kind_switch.inventory_scope({**ini, "tenant_id": tenant_id})
        job = inventory.schedule(tenant_id=tenant_id, initiative_id=initiative_id,
                                 trigger="auto", requested_by=user_id,
                                 **({"project_ids": scope} if scope else {}))
    else:  # Phase 3a: a NEW project goes straight to the plan draft
        from initiatives import gates, greenfield  # noqa: PLC0415
        if greenfield.needs_repo(tenant_id, ini):
            # Phase 5: no repo yet — the customer creates an empty one (card +
            # poll); the plan draft starts once it is connected
            greenfield.start_wait(tenant_id, {**ini, "tenant_id": tenant_id}, user_id=user_id,
                                  lang=(_load(ini.get("charter_json")) or {}).get(
                                      "kickoff", {}).get("lang") or "en")
            waiting_repo = True
        else:
            gates.schedule_plan(tenant_id, initiative_id, requested_by=user_id)
    return {"waiting_repo": waiting_repo, "inventory_job": (job or {}).get("id")}


def user_templates(tenant_id: str, initiative_id: str, user_id: str) -> set:
    """Template keys a user holds on a project (owner / lead / …)."""
    return {r.template_key for r in raci_rows(tenant_id, "initiative", initiative_id)
            if r.user_id == user_id and r.template_key}


def can_edit(tenant_id: str, initiative_id: str, user: dict) -> bool:
    """R1.3: owner/lead template may rename / edit the project."""
    return bool(user_templates(tenant_id, initiative_id, user["id"]) & {"owner", "lead"})


def open_question(*, tenant_id: str, initiative_id: str, question: str, snapshot: dict,
                  decision_type: str = "open_question", asked_by: str = "squad",
                  subject_kind: Optional[str] = None, subject_key: Optional[str] = None,
                  title: Optional[str] = None) -> int:
    """R3.6 ask, never guess: an open question is a PROPOSED decision routed
    to its RACI A; the answer activates it (answer_question). subject_kind /
    subject_key (Phase 3) = what the question is about (an epic_spec held
    until the answer, a decision whose code went stale)."""
    with _db().get_cursor() as cur:
        _require(cur, tenant_id, initiative_id)
        did = insert_decision(cur, tenant_id=tenant_id, initiative_id=initiative_id,
                              decision_type=decision_type, title=title or question[:300],
                              source=f"question:{asked_by}", snapshot=snapshot,
                              full_title=bool(title))
        if subject_kind:
            cur.execute("UPDATE decision_log SET subject_kind = %s, subject_key = %s "
                        "WHERE id = %s", (subject_kind, (subject_key or "")[:300], did))
        return did


def open_question_once(*, tenant_id: str, initiative_id: str, question: str, snapshot: dict,
                       decision_type: str = "open_question", asked_by: str = "squad",
                       subject_kind: str, subject_key: str, title: Optional[str] = None) -> tuple:
    """2026-10-29 owner audit (the same question twice): ONE open question per
    (project, subject) — a retry, a worker restart, a re-run tick or a second
    process asking about the same step / topic gets the OPEN one back instead
    of a second decision + a second card. (id, created). Serialised per subject
    by a transaction-scoped advisory lock, so two concurrent askers can't both
    insert."""
    key = f"q1:{initiative_id}:{subject_kind}:{(subject_key or '')[:300]}"
    with _db().get_cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
        # 2026-11-01 (Alex, es94 13:55): a question whose cards were all closed in
        # place («🔁 مكرر» — step_watch.close_cards supersedes the cards but may not
        # touch the owner's decision row, so it stays 'proposed') is DEAD to the
        # owner: deduping into it marked the new step question asked and it never
        # reached anyone. Only a question that still has an open card, or has had
        # no card yet (queued behind the one on screen), absorbs a re-ask.
        cur.execute("SELECT d.id FROM decision_log d WHERE d.tenant_id = %s "
                    "AND d.initiative_id = %s AND d.status = 'proposed' AND " + _sc_open("d") + " "
                    "AND d.subject_kind = %s AND d.subject_key = %s "
                    "AND d.source LIKE 'question:%%' "
                    "AND NOT (EXISTS (SELECT 1 FROM ui_actions u WHERE u.tenant_id = d.tenant_id "
                    "AND u.decision_id = d.id AND u.state = 'superseded') "
                    "AND NOT EXISTS (SELECT 1 FROM ui_actions u WHERE u.tenant_id = d.tenant_id "
                    "AND u.decision_id = d.id AND u.state = 'open')) "
                    "ORDER BY d.id LIMIT 1",
                    (tenant_id, initiative_id, subject_kind, (subject_key or "")[:300]))
        row = cur.fetchone()
        if row:
            return int(row["id"]), False
        _require(cur, tenant_id, initiative_id)
        did = insert_decision(cur, tenant_id=tenant_id, initiative_id=initiative_id,
                              decision_type=decision_type, title=title or question[:300],
                              source=f"question:{asked_by}", snapshot=snapshot,
                              full_title=bool(title))
        cur.execute("UPDATE decision_log SET subject_kind = %s, subject_key = %s "
                    "WHERE id = %s", (subject_kind, (subject_key or "")[:300], did))
        return did, True


def answer_question(*, tenant_id: str, initiative_id: str, decision_id: int, user_id: str,
                    answer: str) -> dict:
    with _db().get_cursor() as cur:
        cur.execute("SELECT * FROM decision_log WHERE id = %s AND tenant_id = %s "
                    "AND initiative_id = %s FOR UPDATE",
                    (int(decision_id), tenant_id, initiative_id))
        dec = cur.fetchone()
        if not dec or not str(dec.get("source") or "").startswith("question:"):
            raise StoreError("no such question")
        dec = dict(dec)
        dec["raci_snapshot"] = _load(dec.get("raci_snapshot")) or {}
        if dec["status"] != "proposed":
            raise StoreError(f"already {dec['status']}")
        if not may_decide(dec, user_id):
            raise StoreError("not_accountable")
        cur.execute("UPDATE decision_log SET status = 'active', decided_by = %s, "
                    "decided_at = now(), outcome = %s, updated_at = now() WHERE id = %s",
                    (user_id, _redact_text("answer: " + (answer or ""))[:2000], dec["id"]))
    log.info("project_question_answered", tenant_id=tenant_id, decision_id=dec["id"])
    # 2026-10-27: an answered question's escalation timers are obsolete — never
    # chase the owner for a decision he already made
    from initiatives import escalation  # noqa: PLC0415
    escalation.cancel_for_decision(tenant_id, int(dec["id"]), reason="answered")
    follow = {}
    if dec.get("subject_kind") in ("epic_spec", "decision_stale"):
        from initiatives import execution  # noqa: PLC0415 — Phase 3 follow-ups
        follow = execution.on_answer(tenant_id=tenant_id, initiative_id=initiative_id,
                                     question=dec, answer=answer, user_id=user_id)
    elif dec.get("subject_kind") == "architecture":
        from initiatives import architecture  # noqa: PLC0415 — never-silent architecture
        follow = architecture.on_answer(tenant_id=tenant_id, initiative_id=initiative_id,
                                        question=dec, answer=answer, user_id=user_id)
    elif dec.get("subject_kind") == "discovery":
        from initiatives import discovery_flow  # noqa: PLC0415 — 2026-10-31 Discovery cards
        follow = discovery_flow.on_answer(tenant_id=tenant_id, initiative_id=initiative_id,
                                          question=dec, answer=answer, user_id=user_id)
    elif dec.get("subject_kind") == "assumption":
        from initiatives import assumption_check  # noqa: PLC0415 — 2026-10-29 plan assumptions
        follow = assumption_check.on_answer(tenant_id=tenant_id, initiative_id=initiative_id,
                                            question=dec, answer=answer, user_id=user_id)
    elif dec.get("subject_kind") == "replan":
        from initiatives import replan_answer  # noqa: PLC0415 — 2026-11-03 plan-diff card
        follow = replan_answer.on_answer(tenant_id=tenant_id, initiative_id=initiative_id,
                                         question=dec, answer=answer, user_id=user_id)
    try:   # 2026-10-27: one question at a time — the answer shows the next one
        from initiatives import question_queue  # noqa: PLC0415
        question_queue.schedule_advance(tenant_id, initiative_id)
    except Exception as e:
        log.warning("project_question_advance_failed", decision_id=dec["id"], error=str(e)[:200])
    return {"status": "active", "decision_id": dec["id"], **follow}


def open_questions_with(snap_key: str, *, tenant_id: str = "", subject_kind: str = "") -> list:
    """PROPOSED decisions whose raci_snapshot holds snap_key (all tenants when
    tenant_id is ''): [{id, tenant_id, initiative_id, subject_key, raci_snapshot}]."""
    sql = ("SELECT id, tenant_id, initiative_id, subject_key, raci_snapshot FROM decision_log "
           "WHERE status = 'proposed' AND raci_snapshot ? %s AND " + _sc_open())
    params: list = [snap_key]
    if tenant_id:
        sql += " AND tenant_id = %s"
        params.append(tenant_id)
    if subject_kind:
        sql += " AND subject_kind = %s"
        params.append(subject_kind)
    return _db().fetch_all(sql + " ORDER BY id", tuple(params)) or []


def update_snapshot(tenant_id: str, decision_id: int, patch: dict) -> None:
    """Merge keys into a decision's raci_snapshot (consulted / informed /
    escalations bookkeeping). Top-level keys are replaced."""
    _db().execute(
        "UPDATE decision_log SET raci_snapshot = COALESCE(raci_snapshot, '{}'::jsonb) || %s, "
        "updated_at = now() WHERE id = %s AND tenant_id = %s",
        (_json(patch), int(decision_id), tenant_id))
