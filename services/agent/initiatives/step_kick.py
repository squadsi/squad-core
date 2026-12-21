"""initiatives/step_kick.py — a project step moves on when its spec does, not
at the next 5-minute tick.

Measured 2026-11-01 (Acme ini_677e5dfb8a, 53 steps, 7 days): the epic
driver only acts on a step inside a project tick (initiative.tick, every
SQ_PROJECTS_TICK_S = 300 s). Two hand-offs therefore waited for the poll:

  * the generated spec sat at `spec_pending_approval` until the tick made the
    driver's ONE synthetic approve — median 3.1 min per step (0-5 min);
  * a planner question (`spec_awaiting_planner_answer`) reached the owner only
    at the next tick (es93/es94 2026-11-01: parked → card 2.0-4.3 min);
  * a finished spec (PR open) was captured as `pr_open` at the END of a tick
    and the next independent step was dispatched one tick later — 10-20 min.

Merges and answers already kick the tick (merge_sync / execution answers);
these two did not. This module is the same kick at the two missing seams:

  on_session_state  session_manager.update → `spec_pending_approval` /
                    `spec_awaiting_planner_answer`
  on_spec_terminal  v2/spec.update_spec    → a terminal spec state
  on_pr_opened      finalize opened the step's PR (2026-11-02) → the PR card
                    goes out now, not after the finalize checks

Only epic sessions (phone `epic:<epic>:<spec>`) of a PROJECT epic are kicked.
The kicked tick runs the full gate sequence (gate_guard blockers, bounds,
constraints) — nothing is approved or dispatched here. Kick keys are
idempotent per session/spec. Never raises.
"""
from __future__ import annotations

import time
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

APPROVE_STATE = "spec_pending_approval"
PLANNER_PARK_STATE = "spec_awaiting_planner_answer"
KICK_STATES = {APPROVE_STATE: "approve", PLANNER_PARK_STATE: "planner"}


def enabled() -> bool:
    return True


def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


def project_of_phone(phone: str) -> Optional[tuple]:
    """(tenant_id, initiative_id) of a PROJECT epic session phone, else None."""
    from v2.epics import driver  # noqa: PLC0415
    parsed = driver.parse_epic_phone(phone or "")
    if not parsed:
        return None
    row = _db().fetch_one("SELECT tenant_id, initiative_id FROM epics WHERE id = %s",
                          (int(parsed[0]),)) or {}
    if not row.get("initiative_id"):
        return None
    return row.get("tenant_id") or "", row["initiative_id"]


def _kick(phone: str, why: str) -> bool:
    proj = project_of_phone(phone)
    if not proj or not proj[0]:
        return False
    from initiatives import merge_sync  # noqa: PLC0415
    merge_sync.kick(proj[0], proj[1], why=why)
    log.info("project_step_kick", initiative_id=proj[1], why=why)
    return True


def on_session_state(session_id: str, state: str) -> bool:
    """An epic session reached the driver's approve gate or parked on a
    planner question → tick now (approve / surface the question)."""
    seam = KICK_STATES.get(state or "")
    if not seam or not session_id:
        return False
    try:
        row = _db().fetch_one("SELECT phone FROM v2_sessions WHERE id = %s", (session_id,)) or {}
        phone = row.get("phone") or ""
        if not phone.startswith("epic:"):
            return False
        if seam == "planner":   # one kick per park (a todo may park more than once)
            return _kick(phone, f"planner:{session_id}:{int(time.time())}")
        return _kick(phone, f"approve:{session_id}")
    except Exception as e:  # noqa: BLE001 — a missed kick = the 5-min poll
        log.warning("project_step_kick_failed", seam="approve", error=str(e)[:200])
        return False


def on_spec_terminal(spec_row: dict) -> bool:
    """An epic spec reached a terminal state → tick now (capture its PR) and,
    via the tick's follow-up kick, dispatch the next ready step."""
    if not spec_row:
        return False
    phone = str(spec_row.get("phone") or "")
    if not phone.startswith("epic:"):
        return False
    try:
        return _kick(phone, f"done:{spec_row.get('id')}")
    except Exception as e:  # noqa: BLE001
        log.warning("project_step_kick_failed", seam="done", error=str(e)[:200])
        return False


def on_pr_opened(phone: str, pr_url: str) -> bool:
    """Finalize just opened an epic spec's PR → tick now so progress.observe
    sees it (live_prs) and sends the PR card immediately (v2/orchestration/
    pr_ready_early). One kick per PR url."""
    phone = str(phone or "")
    if not (pr_url and phone.startswith("epic:")):
        return False
    try:
        return _kick(phone, f"pr:{pr_url}")
    except Exception as e:  # noqa: BLE001
        log.warning("project_step_kick_failed", seam="pr", error=str(e)[:200])
        return False


def follow_up(res: dict) -> bool:
    """PURE: a tick that captured a finished step only
    acted at its END, after this tick's dispatch selection — run one more tick
    right away so the next ready step is not left for the 5-min poll."""
    return any((s or {}).get("action") == "captured" for s in (res or {}).get("steps") or [])
