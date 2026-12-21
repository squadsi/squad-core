"""initiatives/gate_guard.py — THE gate invariant for project work (2026-10-29).

Owner audit (Acme Funnels, 2026-10-29): "a PR arrives while I have not
answered the questions yet". The rule, enforced HERE and nowhere else:

    No project step starts, and no pull request of a project step is opened,
    while ANY decision of that project is still open (decision_log
    status = 'proposed': a question — shown or queued —, a check-in, a
    goal-done gate, a plan / sheet approval).

"Starts" = every way a step gets work done on its behalf:
  * planned → dispatched (the tick, a transient retry, a re-split, a replayed
    ✅ Go, an ops re-dispatch — they all end in driver.claim_dispatch, whose
    compare-and-set SQL carries CLAIM_BLOCKED_SQL: the DATABASE refuses the
    claim while a decision is open, whatever the caller checked before);
  * an interrupted dispatch resumed (the brief fed again) and a generated spec
    auto-approved into execution (v2/epics/orchestrator.advance_epic_spec);
  * the PR of a finished step: open_pr_gated below wraps
    spec_pipeline._open_pr_after_final_approval for BOTH automatic PR paths —
    the live finalize (spec_pipeline_v2._open_pr_after_final_approval_with_retry)
    and the zombie-PR recovery (finalize_recovery.open_pr_for_zombie_milestone).
    A held PR stays a recoverable "PR pending" milestone; the periodic PR sweep
    opens it once the answer is in. Nothing is lost, nothing fails. (The third
    caller is a HUMAN pressing ✅ on a final preview — never a project step.)

A violation that slips through anyway (a decision committed in the same
instant as a claim, a PR found already open) is logged as
gate_invariant_violated and becomes an Ops Attention incident (log_incidents,
fingerprint gate_invariant:<project>).

The check FAILS CLOSED: when the decision table can't be read, the step waits
(a later tick retries) — never "go because we couldn't look".
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from initiatives import self_close as _sc
from observability.logging import get_logger

log = get_logger(__name__)

HELD_PREFIX = "held_for_decision"
PLATFORM_PROJECT = "_platform"


# the decision row is a question about ANOTHER step (SQL, correlated on epic_specs)
_OTHER_STEP_SQL = (
    " AND NOT (gd.decision_type = 'open_question' AND gd.subject_kind = 'epic_spec' "
    "AND gd.subject_key IS DISTINCT FROM epic_specs.id::text)"
)

CLAIM_BLOCKED_SQL = (
    "EXISTS (SELECT 1 FROM epics ge JOIN decision_log gd "
    "ON gd.initiative_id = ge.initiative_id "
    "WHERE ge.id = epic_specs.epic_id AND ge.initiative_id IS NOT NULL "
    "AND ((gd.status = 'proposed' AND " + _sc.open_sql("gd") + _OTHER_STEP_SQL
    + ") OR EXISTS (SELECT 1 FROM initiatives gi "
    "WHERE gi.id = ge.initiative_id AND gi.status = 'discovery')))"
)


def step_of(row: dict) -> int:
    """The epic_spec a decision is scoped to (0 = the whole project). PURE."""
    if (row or {}).get("decision_type") != "open_question" or row.get("subject_kind") != "epic_spec":
        return 0
    k = str(row.get("subject_key") or "").strip()
    return int(k) if k.isdigit() else 0


def for_step(rows: list, epic_spec_id: int = 0) -> list:
    """The decisions that hold step epic_spec_id: project-level ones + its own
    questions (another step's question doesn't). epic_spec_id 0 = project-level
    only. Flag off → every row (the old project-wide rule). PURE."""
    es = int(epic_spec_id or 0)
    return [r for r in rows or [] if step_of(r) in (0, es)]

_SQL_OPEN_EPIC = (
    "SELECT gd.id, gd.decision_type, gd.subject_kind, gd.subject_key, gd.created_at "
    "FROM epics ge JOIN decision_log gd ON gd.initiative_id = ge.initiative_id "
    "WHERE ge.id = %s AND ge.initiative_id IS NOT NULL AND gd.status = 'proposed' "
    "AND " + _sc.open_sql("gd") + " "
    "ORDER BY gd.id"
)

_SQL_OPEN = (
    "SELECT id, decision_type, subject_kind, subject_key, created_at FROM decision_log "
    "WHERE tenant_id = %s AND initiative_id = %s AND status = 'proposed' AND "
    + _sc.open_sql() + " ORDER BY id"
)

_SQL_EPIC = "SELECT tenant_id, initiative_id FROM epics WHERE id = %s"


class GuardUnavailable(Exception):
    """The decision table could not be read — callers treat it as blocked."""


def _db():
    import db  # noqa: PLC0415
    return db


def blocking(tenant_id: str, initiative_id: str) -> list:
    """Every open decision of the project, oldest first ([] = work may run).
    Raises GuardUnavailable when it can't look."""
    if not tenant_id or not initiative_id:
        return []
    try:
        return list(_db().fetch_all(_SQL_OPEN, (tenant_id, initiative_id)) or [])
    except Exception as e:  # noqa: BLE001
        raise GuardUnavailable(str(e)[:200]) from e


def project_of_epic(epic_id) -> tuple:
    """(tenant_id, initiative_id) of a feature epic; ('', '') for a classic
    epic (not a project) — those have no project gates."""
    try:
        row = _db().fetch_one(_SQL_EPIC, (int(epic_id),)) or {}
    except Exception as e:  # noqa: BLE001
        raise GuardUnavailable(str(e)[:200]) from e
    return (row.get("tenant_id") or "", row.get("initiative_id") or "")


def blocking_for_epic(epic_id, epic_spec_id: Optional[int] = None) -> list:
    """Open decisions of the project an epic belongs to — with epic_spec_id, only
    those that hold THAT step (for_step). A DB failure counts as ONE synthetic
    blocker (fail closed)."""
    try:
        rows = list(_db().fetch_all(_SQL_OPEN_EPIC, (int(epic_id),)) or [])
        return for_step(rows, int(epic_spec_id)) if epic_spec_id else rows
    except Exception as e:  # noqa: BLE001
        log.warning("gate_guard_unavailable", epic_id=epic_id, error=str(e)[:200])
        return [{"id": 0, "decision_type": "unavailable"}]


def discovery_open(epic_id) -> bool:
    """The epic's project is still in Discovery. A DB error answers False: pr_hold
    asks blocking_for_epic FIRST, which already holds the PR when the DB can't be
    read (fail closed there), and the claim SQL carries the same check."""
    try:
        row = _db().fetch_one("SELECT gi.status FROM epics ge JOIN initiatives gi ON "
                              "gi.id = ge.initiative_id WHERE ge.id = %s", (int(epic_id),)) or {}
        return row.get("status") == "discovery"
    except Exception as e:  # noqa: BLE001
        log.warning("gate_guard_discovery_check_failed", epic_id=epic_id, error=str(e)[:200])
        return False


def ids(rows: list) -> list:
    return [int(r.get("id") or 0) for r in rows or []]


def held_error(rows: list) -> str:
    """The PR-open 'error' of a held PR (recognised by is_held)."""
    return f"{HELD_PREFIX}: waiting for the decision-maker's answer (decision(s) {ids(rows)[:5]})"


def is_held(err: Optional[str]) -> bool:
    return str(err or "").startswith(HELD_PREFIX)


def epic_spec_of_session(session: Optional[dict]) -> tuple:
    """(epic_id, epic_spec_id) of a project-step session (phone 'epic:<e>:<s>'),
    (0, 0) for anything else."""
    phone = str((session or {}).get("phone") or "")
    try:
        from v2.epics import driver  # noqa: PLC0415
        if not driver.is_epic_phone(phone):
            return 0, 0
        got = driver.parse_epic_phone(phone)
        if not got:
            return 0, 0
        return int(got[0]), int(got[1])
    except Exception as e:  # noqa: BLE001
        log.debug("gate_guard_session_parse_failed", error=str(e)[:120])
        return 0, 0


def pr_hold(session: Optional[dict], project: Optional[dict] = None) -> str:
    """'' = the PR may open; else the held error. Only project steps are gated."""
    epic_id, es_id = epic_spec_of_session(session)
    if not epic_id:
        return ""
    # 2026-10-29 phase 5: a step's PR in a repo the step is not assigned to is NOT opened
    # (initiatives/step_bounds.py — Funnels front step 77 opened funnelsback#24)
    from initiatives import step_bounds  # noqa: PLC0415
    out = step_bounds.pr_hold(es_id, project)
    if out:
        return out
    from initiatives.halt import epic_halted  # noqa: PLC0415
    why = epic_halted(epic_id)
    if why:     # 2026-10-29: a paused/cancelled project opens no PR (PR-pending until resume)
        log.info("project_pr_held_project_halted", epic_id=epic_id, epic_spec=es_id, status=why)
        return f"{HELD_PREFIX}: project {why}"
    rows = blocking_for_epic(epic_id, es_id)
    if not rows and discovery_open(epic_id):   # 2026-10-31: the brief isn't approved yet
        log.info("project_pr_held_discovery", epic_id=epic_id, epic_spec=es_id)
        return f"{HELD_PREFIX}: project in discovery (the Product Brief is not approved yet)"
    if not rows:
        return ""
    log.info("project_pr_held_for_decision", epic_id=epic_id, epic_spec=es_id,
             decisions=ids(rows)[:10])
    return held_error(rows)


async def open_pr_gated(open_fn, *, session: Optional[dict], **kw) -> tuple:
    """(pr_url, err) — open_fn(session=…, **kw) only when the step's project
    has no open decision; else ('', held_error). A decision that appeared
    DURING the open (a race) is reported as a violation. Never raises from the
    guard itself (fail closed: a guard error holds the PR)."""
    try:
        held = pr_hold(session, kw.get("project"))
    except Exception as e:  # noqa: BLE001
        log.warning("gate_guard_pr_check_failed", error=str(e)[:200])
        held = f"{HELD_PREFIX}: guard error {type(e).__name__}"
    if held:
        return "", held
    started = datetime.now(timezone.utc)
    pr_url, err = await open_fn(session=session, **kw)
    if pr_url:
        try:
            epic_id, es_id = epic_spec_of_session(session)
            late = [r for r in (blocking_for_epic(epic_id, es_id) if epic_id else [])
                    if not isinstance(r.get("created_at"), datetime)
                    or r["created_at"] <= started]
            if late:
                violated(where="pr_opened_while_decision_open", epic_spec=es_id,
                         decisions=ids(late), detail=f"PR {pr_url}")
        except Exception as e:  # noqa: BLE001
            log.warning("gate_guard_pr_recheck_failed", error=str(e)[:200])
    return pr_url, err


def violated(*, where: str, tenant_id: str = "", initiative_id: str = "",
             epic_spec: int = 0, decisions: Optional[list] = None, detail: str = "",
             upsert=None) -> Optional[str]:
    """Work ran / a PR opened while a decision was open: loud log + an Ops
    Attention incident (one per project; re-violations bump its count).
    Never raises; returns the fingerprint."""
    dids = list(decisions or [])[:10]
    log.error("gate_invariant_violated", where=where, tenant_id=tenant_id,
              initiative_id=initiative_id, epic_spec=epic_spec, decisions=dids,
              detail=detail[:300])
    fp = f"gate_invariant:{initiative_id or '?'}"
    title = ("Gate invariant violated — project work went ahead while a decision was open "
             f"({where})")
    sample = (f"{where}: project {initiative_id or '?'} step {epic_spec or '?'} went ahead "
              f"while decision(s) {dids} were still open (the owner had not answered). "
              f"{detail}").strip()
    try:
        if upsert is None:
            from v2.live_logs.incidents import upsert_incident as upsert  # noqa: PLC0415
        return upsert(tenant_id or PLATFORM_PROJECT, PLATFORM_PROJECT,
                      {"pattern": fp, "sample": sample[:2000], "level": "error", "count": 1},
                      source="app", fingerprint=fp, title=title)
    except Exception as e:  # noqa: BLE001
        log.warning("gate_invariant_incident_failed", error=str(e)[:200])
        return None
