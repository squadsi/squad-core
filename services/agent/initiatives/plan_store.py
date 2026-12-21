"""initiatives/plan_store.py — Projects Phase 3 persistence (tenant-scoped).

Feature = epics (source_kind 'initiative', initiative_id), Milestone =
epic_phases (outcome / acceptance_json / checkin_state), planned spec =
epic_specs (detail_level 'detailed'). NEVER the legacy per-todo milestones
table (R2.5).

Decisions (decision_log, R8.7) written here:
  plan_approval      proposed → active on the A's approval (R3.3); body = plan
  plan_assumption    active, one per explicit assumption (impacted milestones)
  milestone_checkin  proposed check-in (body = the detailed specs) → active on
                     the A's OK; the A's check-in notes are active rows (R3.5)
  milestone_done     proposed after all specs merged (Jev verdict attached,
                     shadow) → active on the A's confirmation
Rows exist in epics* only for an APPROVED plan (drafts live in decision_log).

Every read filters by tenant explicitly (R9.3). Callers gate on
initiatives.flag (R9.2).
"""
from __future__ import annotations

import json
import os
from typing import Any, Iterable, Optional

from initiatives import plan as pl
from initiatives import store
from observability.logging import get_logger
from security.secret_redactor import redact_text as _redact_text

log = get_logger(__name__)

TYPES = ("plan_approval", "milestone_checkin", "milestone_done")
IN_FLIGHT = ("dispatched", "executing")
OPEN_PR = ("pr_open",)


def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


def _json(v: Any):
    from psycopg2.extras import Json  # noqa: PLC0415
    return Json(v)


def _load(v: Any) -> Any:
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            log.debug("plan_store_json_unparsable", chars=len(v))
            return {}
    return v


def budget_cents() -> Optional[int]:
    for k in ("SQ_PROJECTS_BUDGET_CENTS", "SQ_EPICS_BUDGET_CENTS"):
        raw = (os.getenv(k) or "").strip()
        if raw:
            try:
                return int(raw)
            except ValueError:
                log.warning("projects_budget_invalid", key=k)
    return None


# ── decisions ────────────────────────────────────────────────────────────

def insert_decision(cur, *, tenant_id: str, initiative_id: str, decision_type: str, title: str,
                    level: str = "initiative", feature_id: Optional[int] = None,
                    milestone_id: Optional[int] = None, body: Any = None, source: str = "",
                    snapshot: Optional[dict] = None, status: str = "proposed",
                    decided_by: Optional[str] = None, outcome: Optional[str] = None,
                    jev: Optional[dict] = None, subject_kind: Optional[str] = None,
                    subject_key: Optional[str] = None) -> int:
    # Secret redaction (2026-10-26): decision bodies / Jev evidence quote code.
    from security.secret_redactor import redact_obj, redact_text
    jev = redact_obj(jev or {})
    title, outcome = redact_text(title), redact_text(outcome)
    body = redact_text(body) if isinstance(body, str) else redact_obj(body)
    cur.execute(
        "INSERT INTO decision_log (tenant_id, decision_type, level, initiative_id, feature_id, "
        "milestone_id, title, body, source, raci_snapshot, status, decided_by, decided_at, "
        "outcome, jev_verdict, jev_confidence, jev_evidence, subject_kind, subject_key) VALUES "
        "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
        "CASE WHEN %s IS NULL THEN NULL ELSE now() END, %s, %s, %s, %s, %s, %s) RETURNING id",
        (tenant_id, decision_type, level, initiative_id, feature_id, milestone_id,
         (title or "")[:300],
         body if isinstance(body, str) or body is None else json.dumps(body, ensure_ascii=False),
         source, _json(snapshot or {}), status, decided_by, decided_by, outcome,
         jev.get("verdict"), jev.get("confidence"),
         _json(jev.get("evidence")) if jev.get("evidence") else None, subject_kind, subject_key))
    return int(cur.fetchone()["id"])


def pending(tenant_id: str, initiative_id: str,
            types: Iterable[str] = TYPES) -> Optional[dict]:
    """The oldest PROPOSED plan / check-in / milestone-done decision."""
    row = _db().fetch_one(
        "SELECT * FROM decision_log WHERE tenant_id = %s AND initiative_id = %s "
        "AND decision_type = ANY(%s) AND status = 'proposed' ORDER BY id LIMIT 1",
        (tenant_id, initiative_id, list(types)))
    if row:
        row["raci_snapshot"] = _load(row.get("raci_snapshot")) or {}
        row["body_json"] = _load(row.get("body")) if row.get("body") else {}
    return row


def _lock_decision(cur, tenant_id: str, initiative_id: str, decision_id: int,
                   dtype: str, user_id: str) -> dict:
    cur.execute("SELECT * FROM decision_log WHERE id = %s AND tenant_id = %s "
                "AND initiative_id = %s FOR UPDATE", (int(decision_id), tenant_id, initiative_id))
    dec = cur.fetchone()
    if not dec or dec["decision_type"] != dtype:
        raise store.StoreError("nothing like that is waiting")
    dec = dict(dec)
    dec["raci_snapshot"] = _load(dec.get("raci_snapshot")) or {}
    if dec["status"] != "proposed":
        raise store.StoreError(f"already {dec['status']}")
    if not store.may_decide(dec, user_id):
        raise store.StoreError("not_accountable")
    dec["body_json"] = _load(dec.get("body")) or {}
    return dec


def _activate(cur, decision_id: int, user_id: str, outcome: str) -> None:
    cur.execute("UPDATE decision_log SET status = 'active', decided_by = %s, decided_at = now(), "
                "outcome = %s, updated_at = now() WHERE id = %s",
                (user_id, _redact_text(outcome or "")[:2000], int(decision_id)))


def reject(tenant_id: str, initiative_id: str, decision_id: int, user_id: str, dtype: str,
           note: str = "") -> None:
    with _db().get_cursor() as cur:
        dec = _lock_decision(cur, tenant_id, initiative_id, decision_id, dtype, user_id)
        cur.execute("UPDATE decision_log SET status = 'rejected', decided_by = %s, "
                    "decided_at = now(), outcome = %s, updated_at = now() WHERE id = %s",
                    (user_id, _redact_text("changes requested: " + (note or ""))[:2000], dec["id"]))


def withdraw(tenant_id: str, initiative_id: str, decision_id: int, reason: str) -> bool:
    """SYSTEM withdrawal of a PROPOSED plan (2026-10-27: drafted before the
    blocking questions were answered). status superseded, decided_by stays
    NULL — nobody approved or rejected it. True = it was withdrawn now."""
    n = _db().execute(
        "UPDATE decision_log SET status = 'superseded', outcome = %s, updated_at = now() "
        "WHERE id = %s AND tenant_id = %s AND initiative_id = %s AND "
        "decision_type = 'plan_approval' AND status = 'proposed'",
        (_redact_text("withdrawn by system: " + (reason or ""))[:500], int(decision_id),
         tenant_id, initiative_id))
    return bool(n)


def record_note(*, tenant_id: str, initiative_id: str, title: str, user_id: str,
                level: str = "initiative", feature_id: Optional[int] = None,
                milestone_id: Optional[int] = None, source: str = "",
                decision_type: str = "milestone_checkin") -> int:
    """An A's own words at a gate = an ACTIVE decision (R3.5 / R6.2)."""
    with _db().get_cursor() as cur:
        return insert_decision(cur, tenant_id=tenant_id, initiative_id=initiative_id,
                               decision_type=decision_type, title=title, level=level,
                               feature_id=feature_id, milestone_id=milestone_id, source=source,
                               status="active", decided_by=user_id, outcome="stated by A",
                               snapshot={"A": user_id})


# ── plan ─────────────────────────────────────────────────────────────────

def propose_plan(*, tenant_id: str, initiative_id: str, plan: dict, validation: dict,
                 snapshot: dict, note: str = "", injected: Optional[dict] = None) -> int:
    """Store a plan draft as a PROPOSED plan_approval (older drafts superseded)."""
    body = {"plan": plan, "validation": validation, "note": note,
            "injected_decisions": (injected or {}).get("ids") or []}
    with _db().get_cursor() as cur:
        # 2026-10-29: never superseded without a reason (plan_guard / plan_diff show it)
        cur.execute("UPDATE decision_log SET status = 'superseded', outcome = COALESCE(outcome, "
                    "'withdrawn by system: replaced by a newer draft'), updated_at = now() "
                    "WHERE tenant_id = %s AND initiative_id = %s AND decision_type = "
                    "'plan_approval' AND status = 'proposed'", (tenant_id, initiative_id))
        st = validation.get("stats") or {}
        did = insert_decision(
            cur, tenant_id=tenant_id, initiative_id=initiative_id,
            decision_type="plan_approval",
            title=f"Plan: {st.get('features', 0)} feature(s), {st.get('milestones', 0)} "
                  f"milestone(s)", body=body, source="plan:draft", snapshot=snapshot)
    log.info("project_plan_proposed", tenant_id=tenant_id, initiative_id=initiative_id,
             decision_id=did, **{k: v for k, v in (validation.get("stats") or {}).items()})
    return did


_SQL_ABANDON_UNSTARTED = (
    "UPDATE epics SET status = 'abandoned', updated_at = now() WHERE tenant_id = %s "
    "AND initiative_id = %s AND status <> 'abandoned' AND NOT EXISTS (SELECT 1 FROM epic_specs s "
    "WHERE s.epic_id = epics.id AND (s.spec_id IS NOT NULL OR s.status <> 'planned')) "
    "RETURNING id")


def abandon_unstarted_epics(cur, tenant_id: str, initiative_id: str) -> list[int]:
    """Features of an OLDER plan that never dispatched a spec → abandoned, so
    a re-plan (kind switch planning → continuation → planning again, or a
    second approval) never leaves stale draft features next to the new ones.
    Features with any real work keep their history."""
    cur.execute(_SQL_ABANDON_UNSTARTED, (tenant_id, initiative_id))
    return [int(r["id"]) for r in cur.fetchall() or []]


def _spec_rows(cur, *, epic_id: int, phase_id: int, specs: list[dict], start: int = 0) -> int:
    n = 0
    for si, sp in enumerate(specs):
        cur.execute(
            "INSERT INTO epic_specs (epic_id, phase_id, order_idx, title, repo, brief, "
            "depends_on, file_scopes, status, detail_level) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'planned', 'detailed') RETURNING id",
            (epic_id, phase_id, start + si, sp["title"][:200], sp.get("repo") or None,
             sp.get("brief") or "", _json(sp.get("depends_on") or []),
             _json(sp.get("files") or [])))
        # 2026-10-29 phase 5: the step's allowed repo(s) + deliverable kinds, recorded at
        # split time — the PR and the finished step are checked against them
        row = cur.fetchone()
        if row:
            from initiatives import step_bounds  # noqa: PLC0415
            step_bounds.record_sql(cur, epic_id, int(row["id"] if isinstance(row, dict)
                                                     else row[0]), sp)
        n += 1
    return n


def approve_plan(*, tenant_id: str, initiative_id: str, decision_id: int,
                 user_id: str) -> dict:
    """The A approves the plan: features/milestones/specs are written, the plan
    and its assumptions become ACTIVE decisions, milestone 1 counts as checked
    in (the A just approved its split), the project → executing."""
    with _db().get_cursor() as cur:
        ini = store._require(cur, tenant_id, initiative_id)
        if ini.get("status") == "paused":
            raise store.StoreError("project_paused")
        dec = _lock_decision(cur, tenant_id, initiative_id, decision_id, "plan_approval", user_id)
        from initiatives import architecture  # noqa: PLC0415 — never-silent architecture
        blockers = architecture.plan_blockers(tenant_id, initiative_id, int(decision_id))
        if blockers:   # 2026-10-27: a friendly refusal (no ids / typed command)
            raise store.StoreError("questions_open")
        plan = pl.normalize_plan((dec["body_json"] or {}).get("plan") or {})
        v = pl.validate_plan(plan)
        if not v["ok"]:
            raise store.StoreError("the plan has problems: " + "; ".join(v["errors"][:3]))
        # 2026-10-29: the start decisions (♻️ what exists, 📏 customer rules) bind the plan
        from initiatives import start_check  # noqa: PLC0415
        st_err = start_check.approval_problems(tenant_id, initiative_id, plan)
        if st_err:
            raise store.StoreError("the plan has problems: " + "; ".join(st_err[:3]))
        # 2026-10-29 (forensics §1.3): nothing the plan dropped is approved silently,
        # and every binding decision holds (initiatives/plan_diff.py, constraints.py)
        from initiatives import constraints, plan_diff  # noqa: PLC0415
        pd_err = plan_diff.approval_problems(tenant_id, initiative_id, int(decision_id), plan)
        if "plan_drops_open" in pd_err:
            raise store.StoreError("plan_drops_open")
        c_err = pd_err + constraints.plan_problems(plan, constraints.collect(tenant_id,
                                                                            initiative_id))
        if c_err:
            raise store.StoreError("the plan has problems: " + "; ".join(c_err[:3]))
        a_id = (dec["raci_snapshot"] or {}).get("A") or user_id
        stale_epics = abandon_unstarted_epics(cur, tenant_id, initiative_id)
        epic_ids, phase_ids, n_specs = [], [], 0
        first_phase = None
        for fi, f in enumerate(plan["features"]):
            repos = sorted({sp.get("repo") for m in f["milestones"] for sp in m.get("specs") or []
                            if sp.get("repo")})
            cur.execute(
                "INSERT INTO epics (slug, title, source_kind, source_ref, tenant_id, repos, "
                "status, understanding_json, acceptance_json, budget_cents, created_by, "
                "initiative_id, initiator_user_id) VALUES (%s, %s, 'initiative', %s, %s, %s, "
                "'executing', %s, %s, %s, %s, %s, %s) RETURNING id",
                (f"{initiative_id}-d{int(decision_id)}-f{fi + 1}", f["title"][:200],
                 f"decision:{int(decision_id)}", tenant_id, _json(repos),
                 _json({"feature": {"title": f["title"], "goal": f.get("goal")},
                        "feature_idx": fi, "plan_decision_id": int(decision_id)}),
                 _json([a for m in f["milestones"] for a in m.get("acceptance") or []][:40]),
                 budget_cents(), user_id, initiative_id, a_id))
            eid = int(cur.fetchone()["id"])
            epic_ids.append(eid)
            for mi, m in enumerate(f["milestones"]):
                first = first_phase is None
                cur.execute(
                    "INSERT INTO epic_phases (epic_id, order_idx, title, goal, status, "
                    "acceptance_json, outcome, checkin_state, checkin_at) VALUES (%s, %s, %s, %s, "
                    "%s, %s, %s, %s, CASE WHEN %s THEN now() ELSE NULL END) RETURNING id",
                    (eid, mi, m["title"][:200], m.get("outcome") or "",
                     "active" if first else "planned",
                     _json({"acceptance": m.get("acceptance") or [],
                            "spec_estimate": m.get("spec_estimate") or 0,
                            "n": None}),
                     m.get("outcome") or "", "confirmed" if first else "pending", first))
                pid = int(cur.fetchone()["id"])
                phase_ids.append(pid)
                if first:
                    first_phase = (eid, pid, m)
                    n_specs += _spec_rows(cur, epic_id=eid, phase_id=pid, specs=m["specs"])
        _activate(cur, dec["id"], user_id, f"approved: {len(epic_ids)} feature(s), "
                                           f"{len(phase_ids)} milestone(s), {n_specs} spec(s)")
        ms = pl.milestones(plan)
        # 2026-10-29 (forensics §5.5): an assumption is never approved with the plan —
        # each one is checked automatically (🔎) or asked (❓) before the first step that
        # depends on it (initiatives/assumption_check.py)
        from initiatives import assumption_check  # noqa: PLC0415
        names = [r.get("name") or "" for r in store.tenant_repos(tenant_id)]
        for title, body, extra, outcome in assumption_check.rows_for_plan(plan, phase_ids, names):
            insert_decision(cur, tenant_id=tenant_id, initiative_id=initiative_id,
                            decision_type="plan_assumption", title=title, body=body,
                            source=f"plan:{int(decision_id)}",
                            snapshot={**(dec["raci_snapshot"] or {}), **extra},
                            status="active", decided_by=None, outcome=outcome)
        if first_phase:
            insert_decision(cur, tenant_id=tenant_id, initiative_id=initiative_id,
                            decision_type="milestone_checkin", level="milestone",
                            feature_id=first_phase[0], milestone_id=first_phase[1],
                            title=f"Start goal 1: {first_phase[2].get('outcome') or ''}"[:300],
                            source=f"plan:{int(decision_id)}", snapshot=dec["raci_snapshot"],
                            status="active", decided_by=user_id,
                            outcome="covered by the plan approval")
        cur.execute("UPDATE initiatives SET status = 'executing', updated_at = now() "
                    "WHERE id = %s AND tenant_id = %s", (initiative_id, tenant_id))
    log.info("project_plan_approved", tenant_id=tenant_id, initiative_id=initiative_id,
             decision_id=decision_id, epics=epic_ids, milestones=len(phase_ids), specs=n_specs,
             was=ini.get("status"), abandoned_stale_epics=stale_epics)
    return {"epics": epic_ids, "milestones": len(phase_ids), "specs": n_specs,
            "first_milestone": first_phase[1] if first_phase else None, "plan": plan,
            "total_milestones": len(ms)}


# ── tree (features ▸ milestones ▸ specs) ─────────────────────────────────

def epics_of(tenant_id: str, initiative_id: str) -> list[dict]:
    return _db().fetch_all(
        "SELECT id, title, status, budget_cents, initiator_user_id, created_by, repos "
        "FROM epics WHERE tenant_id = %s AND initiative_id = %s AND status <> 'abandoned' "
        "ORDER BY id", (tenant_id, initiative_id))


def tree(tenant_id: str, initiative_id: str) -> list[dict]:
    """Milestones in project order with their specs: [{id, epic_id,
    feature_title, n, title, outcome, acceptance, status, checkin_state,
    specs:[...]}]."""
    eps = epics_of(tenant_id, initiative_id)
    if not eps:
        return []
    ids = [e["id"] for e in eps]
    phases = _db().fetch_all(
        "SELECT p.id, p.epic_id, p.order_idx, p.title, p.goal, p.outcome, p.status, "
        "p.acceptance_json, p.checkin_state, p.checkin_at FROM epic_phases p "
        "JOIN epics e ON e.id = p.epic_id WHERE e.tenant_id = %s AND p.epic_id = ANY(%s) "
        "ORDER BY p.epic_id, p.order_idx", (tenant_id, ids))
    specs = _db().fetch_all(
        "SELECT s.id, s.epic_id, s.phase_id, s.order_idx, s.title, s.repo, s.brief, "
        "s.depends_on, s.file_scopes, s.spec_id, s.pr_urls, s.status, s.detail_level "
        "FROM epic_specs s JOIN epics e ON e.id = s.epic_id WHERE e.tenant_id = %s "
        "AND s.epic_id = ANY(%s) ORDER BY s.phase_id, s.order_idx", (tenant_id, ids))
    by_phase: dict = {}
    for s in specs:
        s["depends_on"] = _load(s.get("depends_on")) or []
        s["file_scopes"] = _load(s.get("file_scopes")) or []
        s["pr_urls"] = _load(s.get("pr_urls")) or []
        by_phase.setdefault(s["phase_id"], []).append(s)
    titles = {e["id"]: e["title"] for e in eps}
    out = []
    for p in phases:
        acc = _load(p.get("acceptance_json")) or {}
        out.append({**p, "feature_title": titles.get(p["epic_id"]), "n": len(out) + 1,
                    "acceptance": acc.get("acceptance") or [] if isinstance(acc, dict) else acc,
                    "spec_estimate": acc.get("spec_estimate") if isinstance(acc, dict) else 0,
                    "specs": by_phase.get(p["id"], [])})
    return out


def epic_project_lang(epic_id: int) -> str:
    """The language of the project an epic belongs to (charter_json.kickoff.lang),
    sanitised; '' when none. Used to seed the epic session's reply language."""
    import re  # noqa: PLC0415
    row = _db().fetch_one(
        "SELECT i.charter_json->'kickoff'->>'lang' AS lang FROM epics e "
        "JOIN initiatives i ON i.id = e.initiative_id AND i.tenant_id = e.tenant_id "
        "WHERE e.id = %s", (int(epic_id),)) or {}
    return re.sub(r"[^a-zA-Z-]", "", str(row.get("lang") or ""))[:8].lower()


def next_milestone(milestones: list[dict]) -> Optional[dict]:
    """PURE: the first milestone (project order) not complete."""
    for m in milestones:
        if m.get("status") != "complete":
            return m
    return None


DONE = ("merged", "skipped")  # skipped = dropped by the A — done for deps / the goal


def merged_titles(milestones: list[dict]) -> list[str]:
    """Titles of DONE specs (merged, or skipped by the A) — what dependents
    and the next milestone's split may rely on."""
    return [s["title"] for m in milestones for s in m.get("specs") or []
            if s.get("status") in DONE]


# ── mutations used by the tick / gates ───────────────────────────────────

def set_phase(tenant_id: str, phase_id: int, **fields) -> None:
    allowed = {"status", "checkin_state"}
    sets, vals = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k} = %s")
            vals.append(v)
    if fields.get("checkin_state") == "confirmed":
        sets.append("checkin_at = now()")
    if not sets:
        return
    _db().execute(
        f"UPDATE epic_phases SET {', '.join(sets)}, updated_at = now() WHERE id = %s AND "
        "epic_id IN (SELECT id FROM epics WHERE tenant_id = %s)",
        (*vals, int(phase_id), tenant_id))


def set_epic_status(tenant_id: str, epic_id: int, status: str) -> None:
    _db().execute("UPDATE epics SET status = %s, updated_at = now() WHERE id = %s AND "
                  "tenant_id = %s", (status, int(epic_id), tenant_id))


def set_initiator(tenant_id: str, initiative_id: str, user_id: str) -> int:
    """Bind every executing feature of the project to the CURRENT RACI A."""
    if not user_id:
        return 0
    return _db().execute(
        "UPDATE epics SET initiator_user_id = %s WHERE tenant_id = %s AND initiative_id = %s "
        "AND COALESCE(initiator_user_id, '') <> %s", (user_id, tenant_id, initiative_id, user_id))


def set_initiative_status(tenant_id: str, initiative_id: str, status: str) -> None:
    _db().execute("UPDATE initiatives SET status = %s, updated_at = now() WHERE id = %s AND "
                  "tenant_id = %s", (status, initiative_id, tenant_id))


def update_epic_spec(tenant_id: str, epic_spec_id: int, **fields) -> None:
    allowed = {"status", "brief", "spec_id"}
    sets, vals = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k} = %s")
            vals.append(v)
    if not sets:
        return
    _db().execute(
        f"UPDATE epic_specs SET {', '.join(sets)}, updated_at = now() WHERE id = %s AND "
        "epic_id IN (SELECT id FROM epics WHERE tenant_id = %s)",
        (*vals, int(epic_spec_id), tenant_id))


def add_specs(tenant_id: str, *, epic_id: int, phase_id: int, specs: list[dict]) -> int:
    with _db().get_cursor() as cur:
        cur.execute("SELECT 1 FROM epics WHERE id = %s AND tenant_id = %s",
                    (int(epic_id), tenant_id))
        if not cur.fetchone():
            raise store.StoreError("feature not found")
        cur.execute("DELETE FROM epic_specs WHERE phase_id = %s AND status = 'planned' "
                    "AND spec_id IS NULL", (int(phase_id),))
        return _spec_rows(cur, epic_id=epic_id, phase_id=phase_id, specs=specs)


def event(epic_id: int, kind: str, data: dict) -> None:
    try:
        _db().execute("INSERT INTO epic_events (epic_id, kind, data_json) VALUES (%s, %s, %s)",
                      (int(epic_id), kind, _json(data)))
    except Exception as e:  # audit is best-effort
        log.debug("project_epic_event_failed", kind=kind, error=str(e)[:200])


def events_for(epic_ids: Iterable[int], kind: str) -> list[dict]:
    ids = [int(i) for i in epic_ids]
    if not ids:
        return []
    return _db().fetch_all("SELECT epic_id, data_json, ts FROM epic_events WHERE "
                           "epic_id = ANY(%s) AND kind = %s ORDER BY id", (ids, kind))


def stamp_spec(tenant_id: str, spec_id: str, *, initiative_id: str, feature_id: int,
               milestone_id: int) -> int:
    """R2.1: the real spec carries project / feature / milestone ids."""
    return _db().execute(
        "UPDATE specs SET initiative_id = %s, feature_id = %s, milestone_id = %s "
        "WHERE id = %s AND tenant_id = %s AND initiative_id IS NULL",
        (initiative_id, int(feature_id), int(milestone_id), spec_id, tenant_id))


def open_spec_questions(tenant_id: str, initiative_id: str) -> set:
    """epic_spec ids with an unanswered question (contradiction / ambiguity) —
    they are held until the A answers (R3.6)."""
    rows = _db().fetch_all(
        "SELECT subject_key FROM decision_log WHERE tenant_id = %s AND initiative_id = %s "
        "AND subject_kind = 'epic_spec' AND status = 'proposed' AND "
        + __import__("initiatives.self_close", fromlist=["_"]).open_sql(), (tenant_id, initiative_id))
    out = set()
    for r in rows:
        try:
            out.add(int(r["subject_key"]))
        except (TypeError, ValueError):
            log.debug("plan_store_bad_subject_key", key=str(r.get("subject_key"))[:40])
            continue
    return out


def epic_spec(tenant_id: str, epic_spec_id: int) -> Optional[dict]:
    return _db().fetch_one(
        "SELECT s.*, e.initiative_id FROM epic_specs s JOIN epics e ON e.id = s.epic_id "
        "WHERE s.id = %s AND e.tenant_id = %s", (int(epic_spec_id), tenant_id))


def spent_cents(tenant_id: str, initiative_id: str) -> int:
    """The project's TOTAL spend in cents — the budget cap (SQ_PROJECTS_BUDGET_CENTS
    → SQ_EPICS_BUDGET_CENTS) counts the Squad's planning work (kickoff,
    inventory, plan drafts, check-ins, Jev …) AND every spec it ran. Same number
    as Ops ▸ Performance ▸ Projects and the portal (initiatives/costs.py).
    Falls back to the specs-only running total if the rollup fails."""
    try:
        from initiatives import costs  # noqa: PLC0415
        return costs.spent_cents(tenant_id, initiative_id)
    except Exception as e:  # never lose the cap — fall back to the spec totals
        log.warning("project_spent_rollup_failed", initiative_id=initiative_id,
                    error=str(e)[:160])
        return spec_spent_cents(tenant_id, initiative_id)


def spec_spent_cents(tenant_id: str, initiative_id: str) -> int:
    """Specs only (pre-2026-10-26 cap): every spec this project ever ran — the
    ones its epic-specs point at AND the ones stamped with the project at
    dispatch (a retried epic-spec points at its NEW spec — the failed attempt
    still counts against the cap)."""
    row = _db().fetch_one(
        "SELECT COALESCE(SUM(s.cost_cents_running), 0) AS c FROM specs s "
        "WHERE (s.initiative_id = %s AND s.tenant_id = %s) OR s.id IN ("
        " SELECT es.spec_id FROM epic_specs es JOIN epics e ON e.id = es.epic_id"
        " WHERE e.tenant_id = %s AND e.initiative_id = %s AND es.spec_id IS NOT NULL)",
        (initiative_id, tenant_id, tenant_id, initiative_id)) or {}
    return int(row.get("c") or 0)


def executing_initiatives(limit: int = 50) -> list[dict]:
    return _db().fetch_all("SELECT id, tenant_id FROM initiatives WHERE status = 'executing' "
                           "AND archived_at IS NULL "
                           "ORDER BY updated_at LIMIT %s", (int(limit),))
