"""initiatives/step_bounds_held.py — a RUNNING step whose PR its bounds held.

Incident 2026-10-31 (es84 / spec_ed6a1fe18e404ba4): finalize held the step's only
PR (gate_guard.pr_hold → step_bounds.pr_hold: the change was in a repo the step is
not assigned to) and parked "awaiting the customer"; the step stayed 'dispatched',
so step_bounds.on_finished (pr_open only) never ran and no card was ever shown.
"""
from __future__ import annotations

from typing import Optional

from initiatives import step_bounds as sb
from observability.logging import get_logger

log = get_logger(__name__)


def refinalize(tenant_id: str, sid: str, qid) -> None:
    """The A accepted a held PR: finalize again (re-entrant) — pr_hold now sees the
    exception and opens the PR. Never raises."""
    try:
        from job_queue import durable as _dq  # noqa: PLC0415
        if _dq.mode_for(tenant_id) != "on" or not sid:
            return
        _dq.enqueue("spec.finalize", {"sid": sid}, idempotency_key=f"bounds_accept:{sid}:{qid}",
                    tenant_id=tenant_id)
        log.info("step_bounds_refinalize", sid=sid[:12], decision_id=qid)
    except Exception as e:  # noqa: BLE001
        log.warning("step_bounds_refinalize_failed", sid=str(sid)[:12], error=str(e)[:200])


def held_violations(es: dict, events: list, exceptions: set, *, now=None,
                    min_age_s: float = 180.0, projects: Optional[set] = None) -> list:
    """PURE: the repo violations of THIS spec's held PRs, once the hold is min_age_s old
    (the finalize that held it has moved on) and no exception covers the repo."""
    from datetime import datetime, timezone  # noqa: PLC0415
    now = now or datetime.now(timezone.utc)
    out, seen = [], set()
    for ev in events:
        if int(ev.get("epic_spec") or 0) != int(es.get("id") or 0):
            continue
        if not es.get("spec_id") or ev.get("spec_id") != es.get("spec_id"):
            continue
        if projects is not None and ev.get("project_id") not in projects:
            continue     # a PR retry of an EARLIER spec's branch, not this spec's work
        repo = str(ev.get("repo") or "")
        ts = ev.get("_ts")
        if not repo or repo.lower() in seen or f"repo:{repo.lower()}" in exceptions \
                or "accept" in exceptions:
            continue
        if isinstance(ts, datetime):
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if (now - ts).total_seconds() < min_age_s:
                continue
        seen.add(repo.lower())
        allowed = ev.get("allowed") or []
        out.append({"check": "repo", "pr": "", "repo": repo,
                    "en": f"wanted to open a PR in {repo} — held (not opened): this step may "
                          f"only change {', '.join(allowed)}",
                    "ar": f"كانت بدها تفتح PR بـ{repo} — وقّفه Squad (ما انفتح): هالخطوة "
                          f"مسموحلها {'، '.join(allowed)} بس"})
    return out


async def on_held(tenant_id: str, ini: dict, es: dict, *, ask: bool = True) -> dict:
    """A RUNNING step whose PR was held by its bounds (gate_guard.pr_hold) never reaches
    'pr_open', so on_finished never runs and nobody is asked: the step sat 'dispatched'
    with finalize parked on a customer who had no card (es84, 2026-10-31). ONE card per
    spec; ✅ accept → exception + finalize again (the PR opens); 🔧 / ✏️ → the default
    path. Never raises."""
    out: dict = {"asked": False}
    if es.get("status") != "dispatched" or not es.get("spec_id"):
        return out
    try:
        eid = es.get("epic_id")
        if any(ev.get("spec_id") == es.get("spec_id") and int(ev.get("epic_spec") or 0) == int(es["id"])
               for ev in sb._events([eid], sb.EV_HELD_ASKED)):
            return out
        import db  # noqa: PLC0415
        mine = {r.get("project_id") for r in db.fetch_all(
            "SELECT DISTINCT m.project_id FROM milestones m JOIN todos t ON t.id = m.todo_id "
            "WHERE t.spec_id = %s", (es["spec_id"],)) or []}
        viol = held_violations(es, sb._events([eid], sb.EV_PR_HELD), sb._exceptions(es),
                               projects=mine)
        if not viol:
            return out
        row = db.fetch_one("SELECT session_id FROM specs WHERE id = %s", (es["spec_id"],)) or {}
        # NOT done: 'blocked' so the A's answer takes the normal paths (🔁 retry / ⏭️ skip /
        # ✏️ change) — on a 'dispatched' step they were no-ops (es84, decision #388)
        db.execute("UPDATE epic_specs SET status = 'blocked', updated_at = now() "
                   "WHERE id = %s AND status = 'dispatched'", (int(es["id"]),))
        en, ar = sb.bounds_card(str(es.get("title") or ""), viol)
        from initiatives import plan_store  # noqa: PLC0415
        did = None
        if ask:
            from initiatives import approvals  # noqa: PLC0415
            did = await approvals.ask_open_question(
                tenant_id=tenant_id, initiative=ini, question=en, question_ar=ar,
                asked_by="squad", subject_kind="epic_spec", subject_key=str(es["id"]),
                snapshot_extra={sb.SNAP_KEY: {"violations": viol[:10], "prs": [],
                                           "held_spec": es.get("spec_id"),
                                           "finalize_sid": str(row.get("session_id") or "")}})
        plan_store.event(eid, sb.EV_HELD_ASKED, {"epic_spec": int(es["id"]), "spec_id": es.get("spec_id"),
                                             "decision_id": did})
        log.warning("project_step_pr_held_asked", initiative_id=ini.get("id"), epic_spec=int(es["id"]),
                    repos=[v["repo"] for v in viol], decision_id=did)
        out.update(asked=True, question=did)
    except Exception as e:  # noqa: BLE001
        log.warning("step_bounds_on_held_failed", epic_spec=es.get("id"), error=str(e)[:300])
    return out

def close_parked_session(es: dict, *, reason: str) -> bool:
    """A blocked / failed step is redone, skipped or re-planned: its old pipeline
    session (parked in finalize on a held PR) is cancelled so it is not a zombie that
    keeps the step 'running' (deploy guard, recovery sweep). PRs untouched. Never raises."""
    try:
        if not es.get("spec_id"):
            return False
        import db  # noqa: PLC0415
        from initiatives.control import SESSION_TERMINAL  # noqa: PLC0415
        row = db.fetch_one("SELECT s.id, s.state, s.data FROM v2_sessions s JOIN specs p "
                           "ON p.session_id = s.id WHERE p.id = %s", (es["spec_id"],)) or {}
        if not row or (row.get("state") or "") in SESSION_TERMINAL:
            return False
        from initiatives import control  # noqa: PLC0415
        control.cancel_session(dict(row), reason=reason)
        log.info("step_bounds_parked_session_closed", epic_spec=es.get("id"),
                 session_id=str(row.get("id"))[:12])
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("step_bounds_close_session_failed", epic_spec=es.get("id"), error=str(e)[:200])
        return False
