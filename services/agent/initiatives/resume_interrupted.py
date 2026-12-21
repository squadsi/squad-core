"""initiatives/resume_interrupted.py — a project step interrupted by OUR restart resumes by itself
(2026-11-02, owner 19:05: «the whole project is stuck waiting on the step»).

What happened (ini_677e5dfb8a, step es115, 18:46-18:48): the deploy restarted the containers; the
worker started the step (session in 'intake', 42 s old); the recovery leader of the NEW agent
container treated that live session as orphaned → cancelled it and told the epic sink «⚠️ Your
request was interrupted before it got going. Please send your task again.»; the project tick then
saw "session ended before a spec was generated" → failed + an owner question (card #438, primary
button ⏭️ skip). A restart of ours became the owner's problem.

Now:
  * recovery (v2/recovery_agent.py): an 'intake' / 'spec_generating' session younger than the
    resume age gate is left alone (it is live on a peer worker); an older one of a PROJECT STEP
    (phone 'epic:…') is cancelled SILENTLY and stamped data.cancel_reason='interrupted_restart'
    (no «send your task again» to anybody);
  * the epic tick (v2/epics/orchestrator.py zombie guard): a step whose last session was
    interrupted by us (stamp above, or the legacy recovery cancel) is re-dispatched by Squad —
    max MAX_ATTEMPTS per step (event 'step_auto_resumed', actor=system); only after that does the
    old "could not start" failure / owner ping happen.
Never raises.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger(__name__)

MAX_ATTEMPTS = 2
EV = "step_auto_resumed"
MARK = "interrupted_restart"
REASON_KEY = "cancel_reason"


def enabled(tenant_id: str = "") -> bool:
    raw = ""
    try:
        raw = ""
    except Exception as e:  # noqa: BLE001 — flag store down → env
        log.debug("resume_interrupted_flag_read_failed", error=str(e)[:120])
    raw = (raw or "on" or "on").strip().lower()
    return raw not in ("off", "false", "0", "no")


def is_step_phone(phone: Any) -> bool:
    """PURE. A project / epic step session (the epic sink, nobody reads it as a chat)."""
    return str(phone or "").startswith("epic:")


def _data(sess: Optional[dict]) -> dict:
    d = (sess or {}).get("data")
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as e:
            log.debug("resume_interrupted_bad_data", error=str(e)[:80])
            d = {}
    return d if isinstance(d, dict) else {}


def was_interrupted(sess: Optional[dict]) -> bool:
    """PURE. The session ended because WE restarted / lost it (not a real close)."""
    if not sess or (sess.get("state") or "") not in ("cancelled", "failed"):
        return False
    return str(_data(sess).get(REASON_KEY) or "").startswith("interrupted")


def decide(last: Optional[dict], attempts: int, on: bool = True) -> str:
    """PURE. 'retry' — Squad re-dispatches the step itself; '' — the old path."""
    if not on or not was_interrupted(last):
        return ""
    return "retry" if int(attempts or 0) < MAX_ATTEMPTS else ""


def last_session(phone: str, tenant_id: str) -> Optional[dict]:
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute("SELECT id, state, data, created_at, updated_at FROM v2_sessions "
                        "WHERE phone = %s AND tenant_id = %s ORDER BY created_at DESC LIMIT 1",
                        (phone, tenant_id))
            return cur.fetchone()
    except Exception as e:  # noqa: BLE001 — unknown → the old path
        log.warning("resume_interrupted_last_failed", error=str(e)[:160])
        return None


def attempts(epic_id: int, row_id: int) -> int:
    try:
        from initiatives import plan_store  # noqa: PLC0415
        n = 0
        for r in plan_store.events_for([int(epic_id)], EV):
            d = r.get("data_json") or {}
            if isinstance(d, str):
                d = json.loads(d)
            if int((d or {}).get("epic_spec") or 0) == int(row_id):
                n += 1
        return n
    except Exception as e:  # noqa: BLE001 — unknown → treat as exhausted (no loop)
        log.warning("resume_interrupted_attempts_failed", error=str(e)[:160])
        return MAX_ATTEMPTS


def record(epic_id: int, row_id: int, *, reason: str, attempt: int, session: str = "",
           tenant_id: str = "", initiative_id: str = "") -> None:
    try:
        from initiatives import plan_store  # noqa: PLC0415
        plan_store.event(int(epic_id), EV, {"epic_spec": int(row_id), "actor": "system",
                                            "reason": reason, "attempt": int(attempt),
                                            "session": session})
        import db  # noqa: PLC0415
        db.execute("INSERT INTO audit_log (project_id, actor, actor_name, action, target, details, "
                   "channel, status) VALUES (%s, 'system', 'system', 'project.step_auto_resumed', "
                   "%s, %s, 'system', 'ok')",
                   (initiative_id or "", str(row_id),
                    json.dumps({"tenant_id": tenant_id, "reason": reason, "attempt": attempt,
                                "session": session})))
    except Exception as e:  # noqa: BLE001
        log.warning("resume_interrupted_record_failed", epic_spec=row_id, error=str(e)[:160])


def plan_retry(tenant_id: str, epic_id: int, row_id: int, phone: str,
               initiative_id: str = "") -> int:
    """The attempt number when Squad should re-dispatch now (recorded), else 0."""
    try:
        if not enabled(tenant_id):
            return 0
        last = last_session(phone, tenant_id)
        n = attempts(epic_id, row_id)
        if decide(last, n) != "retry":
            return 0
        sid = str((last or {}).get("id") or "")
        why = str(_data(last).get(REASON_KEY) or MARK)
        record(epic_id, row_id, reason=why, attempt=n + 1, session=sid, tenant_id=tenant_id,
               initiative_id=initiative_id)
        log.warning("project_step_auto_resumed", tenant_id=tenant_id, epic_spec=int(row_id),
                    attempt=n + 1, session=sid[:8], reason=why)
        return n + 1
    except Exception as e:  # noqa: BLE001
        log.warning("resume_interrupted_plan_failed", epic_spec=row_id, error=str(e)[:200])
        return 0


def stamp_cancel_sql() -> str:
    """SQL used by recovery: cancel + stamp why (params: reason, state, sid)."""
    return ("UPDATE v2_sessions SET state='cancelled', updated_at=NOW(), "
            "data = COALESCE(data,'{}'::jsonb) || jsonb_build_object('cancel_reason', %s::text, "
            "'interrupted_state', %s::text) WHERE id=%s")


def recovery_handled(sess: Optional[dict], sid: str, state: str, age_sec: float, *,
                     min_age: float = 90) -> bool:
    """Recovery hook (v2/recovery_agent) for an interrupted 'intake' / 'spec_generating'
    session. True = handled here: too fresh → left alone (live on a peer worker); a project
    step → cancelled SILENTLY + stamped (the epic tick resumes it). False → the legacy branch
    (cancel + «send your task again») runs. Never raises."""
    try:
        tenant = (sess or {}).get("tenant_id") or ""
        if not enabled(tenant):
            return False
        if age_sec < min_age:
            log.info("recovery_interrupted_too_fresh", session=str(sid)[:8], state=state,
                     age_s=int(age_sec))
            return True
        if not is_step_phone((sess or {}).get("phone")):
            return False
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute(stamp_cancel_sql(), (MARK, state, sid))
        log.warning("recovery_step_interrupted_resumable", session=str(sid)[:8], state=state,
                    tenant_id=tenant)
        return True
    except Exception as e:  # noqa: BLE001 — the legacy branch still runs
        log.warning("recovery_step_interrupt_failed", session=str(sid)[:8], error=str(e)[:160])
        return False
