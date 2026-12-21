"""v2/epics/driver.py — M3.1: the headless spec driver (fable-corrected).

Drives ONE approved epic-spec through the EXISTING v2 spec pipeline with no human
on the session. The whole design hinges on one fact fable established: on the v2
pipeline the ONLY human gate before a PR is `spec_pending_approval` — todos/plans
batch gates and the per-todo preview gate DO NOT fire (founder pivot 2026-05-10,
spec_pipeline_v2.py:4446). So the driver makes ONE synthetic_approve there and the
pipeline auto-flows to finalize+PR.

Two hard rules from the fable re-review, encoded in `driver_action`:
  • NEVER synthetic_approve anything but `spec_pending_approval` — approving at the
    preview/confirmation state RE-EXECUTES the whole spec from todo 0 (dup PRs/cost,
    the 2026-04-21 loop class). Those states → surface to the founder, never fire.
  • Every OTHER human gate (sensitive-scope awaiting_approval mid-execution,
    discovery dialogue, clarify — which CLOSES the session — continue-or-new) →
    park the epic-spec + ping the founder; the epic must never silently hang.

`driver_action` + `parse_epic_phone` + `claim_dispatch` are pure/thin and tested.
`advance_epic_spec` (the async orchestrator glue) is guarded + best-effort.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from observability.logging import get_logger
from v2.states import SPEC_TERMINAL

_log = get_logger("squadcode.epics.driver")

# The ONE session state the driver may synthetic-approve (v2's only pre-PR gate).
APPROVE_STATE = "spec_pending_approval"

# In-progress states → just wait for the next tick. Includes the *_confirmation
# windows: after our own synthetic_approve the session sits ~7s at
# spec_pending_confirmation before the agent-process sweep fires the pending intent
# (spec_orchestrator.py:6010) — a TRANSIENT self-resolving window, NOT a human gate.
# Treating it as park_ping falsely blocks ~12-25% of specs (fable re-review fix).
WAIT_STATES = frozenset({
    "spec_generating", "generating", "executing",
    "spec_pending_confirmation",
    "spec_todos_pending_confirmation",
    "spec_plans_pending_confirmation",
})

# Human gates the driver must NOT auto-advance — surface to the founder. Includes
# the clarify state that CLOSES + supersedes the session (spec_orchestrator.py:4212),
# so a plain "park" isn't enough — the answer-return path is handled by the caller.
HUMAN_PARK_STATES = frozenset({
    "awaiting_approval",            # sensitive-scope deny-list, fires mid-execution
    "spec_awaiting_dialogue",       # discovery dialogue
    "awaiting_clarification",       # clarify — session closes + supersedes
    "waiting_for_continue_or_new",  # stray-text prompt
    "feature_designing",            # interactive design — must not reach epics
    "project_kickoff",              # Projects kickoff discussion — interactive too
    "project_review",               # Projects inventory review — interactive too
})

# Approval gates that must NEVER be synthetic-approved (the preview re-execution
# landmine + legacy batch-approval gates that should not appear on v2). If one ever
# appears, surface it to the founder — do NOT fire. (The *_confirmation windows are
# transient/self-resolving and live in WAIT_STATES, not here.)
NEVER_APPROVE_GATES = frozenset({
    "spec_awaiting_preview_approval",
    "spec_todos_pending_approval",
    "spec_plans_pending_approval",
})


# A step's planner asked a question mid-execution (planner_park). A headless
# epic session has nobody to read it — the question must be surfaced (project:
# initiatives/step_watch.on_planner_park), never "wait"ed on silently
# (2026-10-31 ini_677e5dfb8a es84: 60+ min silent "executing").
PLANNER_PARK_STATE = "spec_awaiting_planner_answer"


def driver_action(session_state: str, spec_state: str = "") -> str:
    """PURE decision: what should the driver do next?
    → 'done'      the spec reached a terminal state (capture PR outcome)
    → 'approve'   at spec_pending_approval — the ONE allowed synthetic_approve
    → 'wait'      generation/execution in flight; check again next tick
    → 'park_ping' a human gate (or a never-approve gate) — surface to the founder
    → 'planner_ask' a step's planner question is waiting — surface / answer it
    """
    if spec_state and spec_state in SPEC_TERMINAL:
        return "done"
    if session_state == APPROVE_STATE:
        return "approve"
    if session_state in WAIT_STATES:
        return "wait"
    if session_state == PLANNER_PARK_STATE:
        return "planner_ask"
    if session_state in HUMAN_PARK_STATES or session_state in NEVER_APPROVE_GATES:
        return "park_ping"
    return "wait"  # unknown/transient — never auto-approve on uncertainty


_EPIC_PHONE_RE = re.compile(r"^epic:(\d+):(\d+)$")


def epic_phone(epic_id: int, spec_id: int) -> str:
    """The synthetic session identifier for an epic-spec."""
    return f"epic:{epic_id}:{spec_id}"


def parse_epic_phone(phone: str) -> Optional[tuple]:
    """(epic_id, epic_spec_id) from an epic session phone, or None."""
    m = _EPIC_PHONE_RE.match(phone or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def is_epic_phone(phone: str) -> bool:
    return bool(parse_epic_phone(phone))


def epic_lang(phone: str) -> str:
    """The reply language of an epic session: the language of the PROJECT the
    epic belongs to (the language the requester ran the kickoff in — read by
    initiatives/plan_store.epic_project_lang). '' when the epic is not a
    project feature, has no recorded language, or on any error (caller falls
    back to 'en'). Sandbox run 2026-10-25: an English project's pipeline
    messages came out partly in Arabic. Never raises."""
    parsed = parse_epic_phone(phone)
    if not parsed:
        return ""
    try:
        from initiatives import plan_store  # noqa: PLC0415
        return plan_store.epic_project_lang(parsed[0])
    except Exception as e:  # noqa: BLE001
        _log.debug("epics epic_lang skipped: %s", type(e).__name__)
        return ""


def claim_dispatch(epic_spec_id: int) -> bool:
    """Atomically move an epic-spec planned→dispatched (mirror auto_approve._claim).
    Only the first caller wins — prevents the N-min tick from re-dispatching an
    in-flight spec. Best-effort; False on error / already-claimed.

    2026-10-29 gate invariant (initiatives/gate_guard.py): the SAME statement
    refuses the claim while any decision of the step's project is open — every
    dispatch path (tick, retry, re-split, replay, ops) ends here, so the
    database itself enforces "no step starts before the owner answered"."""
    try:
        import db
        from initiatives.gate_guard import CLAIM_BLOCKED_SQL
        with db.get_cursor() as cur:
            cur.execute(
                "UPDATE epic_specs SET status='dispatched', updated_at=now() "
                f"WHERE id=%s AND status='planned' AND NOT {CLAIM_BLOCKED_SQL} RETURNING id",
                (epic_spec_id,))
            return cur.fetchone() is not None
    except Exception as e:  # noqa: BLE001
        _log.warning("epics claim_dispatch failed: %s", type(e).__name__)
        return False


def record_epic_msg(epic_id: int, spec_phone: str, message: str) -> None:
    """The epic 'wa_send' SINK: pipeline messages for an epic session land in
    epic_events (kind='spec_msg') instead of texting a human. Called from the
    channel='epic' branch of shared.wa_send. Best-effort; never raises."""
    try:
        import json

        import db
        from initiatives.halt import epic_halted
        why = epic_halted(epic_id)
        if why:     # 2026-10-29: a paused/cancelled project's step says nothing more
            _log.info("epics spec_msg suppressed (project %s) epic=%s", why, epic_id)
            return
        from v2.prelocalized import strip  # noqa: PLC0415 — sentinels never reach the thread
        message = strip(message or "")
        with db.get_cursor() as cur:
            cur.execute(
                "INSERT INTO epic_events (epic_id, kind, data_json) "
                "VALUES (%s, 'spec_msg', %s)",
                (epic_id, json.dumps({"phone": spec_phone,
                                      "message": (message or "")[:4000]})))
    except Exception as e:  # noqa: BLE001
        _log.debug("epics record_epic_msg skipped: %s", type(e).__name__)


# Spec-flow milestones hang under a todo (milestones.todo_id → todos.spec_id,
# migration 026) — milestones has NO spec_id column. The old
# "WHERE spec_id=%s" raised UndefinedColumn, was swallowed at debug level and
# returned [] → every finished epic-spec was captured as 'failed' (sandbox real
# run 2026-10-25: PR #1 opened, epic-spec 38 marked failed, dependents stuck).
_SQL_PR_URLS = (
    "SELECT DISTINCT m.pr_url FROM milestones m JOIN todos t ON t.id = m.todo_id "
    "WHERE t.spec_id = %s AND m.pr_url IS NOT NULL AND m.pr_url <> ''"
)


def pr_urls_from_spec(spec_id: str) -> list[str]:
    """Collect every PR url a spec opened — one per project (milestone). Thin DB
    read; [] on error (logged loudly: [] means 'no PR' → the spec fails)."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(_SQL_PR_URLS, (spec_id,))
            return sorted({r["pr_url"] for r in (cur.fetchall() or []) if r.get("pr_url")})
    except Exception as e:  # noqa: BLE001
        _log.warning("epics pr_urls_from_spec failed: %s", type(e).__name__)
        return []


_SQL_PR_PENDING = (
    "SELECT 1 FROM milestones m JOIN todos t ON t.id = m.todo_id "
    "WHERE t.spec_id = %s AND m.status = 'complete' "
    "AND COALESCE(m.pr_url, '') = '' AND COALESCE(m.pr_branch, '') <> '' "
    "AND COALESCE(m.commit_sha, '') <> '' "
    "AND COALESCE(m.data->>'finalize_pr_retired', '') = '' LIMIT 1"
)


def pr_pending_for_spec(spec_id: str) -> bool:
    """The spec's work is pushed (branch + commit) but its PR is not open yet —
    held for an open decision (initiatives/gate_guard.py) or a transient
    PR-open failure. The periodic PR sweep opens it; until then the step is
    NOT 'ended without a PR'. False on error."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(_SQL_PR_PENDING, (spec_id,))
            return cur.fetchone() is not None
    except Exception as e:  # noqa: BLE001
        _log.warning("epics pr_pending_for_spec failed: %s", type(e).__name__)
        return False


__all__ = ["driver_action", "APPROVE_STATE", "HUMAN_PARK_STATES",
           "NEVER_APPROVE_GATES", "epic_phone", "parse_epic_phone",
           "is_epic_phone", "claim_dispatch", "record_epic_msg",
           "pr_urls_from_spec", "pr_pending_for_spec"]
