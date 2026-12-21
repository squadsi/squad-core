"""initiatives/control.py — pause / resume / cancel a whole project
(owner request 2026-10-26: "stop my project now" had no first-class path —
ops had to flip SQ_PROJECTS_DISPATCH for the whole tenant).

  pause   any live status -> 'paused'. The tick sees a non-executing project and
          stops (no dispatch, no auto-approve, no driver step). In-flight
          epic-specs are wound down gracefully (stop_in_flight):
            * a live pipeline session -> cancelled through the cooperative
              cancel primitives (session + spec 'cancelled', milestones
              cascaded, auto-approve timer disarmed). PRs and branches are
              NEVER touched (no pr_lifecycle close — customer repos stay as-is);
              the epic-spec goes back to 'planned' (spec_id cleared -> a fresh
              spec on resume);
            * a session that already finished with PR(s) -> captured as
              'pr_open' (its true state — the merge watch resumes with the
              project);
            * a session that ended without a PR -> back to 'planned'.
          A running inventory sweep is cancelled.
  resume  'paused' -> the status it was paused from. An executing project is
          re-checked first (architecture.resume_check): architectural
          assumptions of the active plan that the decision-maker never decided
          explicitly are asked as decision cards and the project stays paused
          until they are answered (initiatives/architecture.py).
          'resume ... replan' = start a new plan: the old plan's features are
          abandoned (history kept), status -> planning, a plan draft is queued
          with the decision-maker's architecture answers.
  cancel  (= /project terminate) any live or paused status -> 'cancelled'
          (alembic 101; before it, 'archived' — still read as cancelled). Final:
          never resumed (a later project can be cloned from it). In-flight work
          wound down as for pause; open decisions withdrawn; features
          abandoned; every queued job of the project (escalations, reminders,
          ticks, plan drafts, repo polls) cancelled. Decision log, costs and
          history are kept. Idempotent: an ended project answers
          {already: True} and nothing is written.
  archive any NOT-executing project -> archived_at set (alembic 101; status is
          untouched): hidden from /projects, the portal list, the chat
          resolver / router, the watcher (touch alerts, attach checks), progress
          updates / digests, reminders and escalations; read-only (only
          show / status / timeline / unarchive answer). Its queued jobs are
          cancelled and its open decision cards closed. An executing (or
          inventory-sweeping) project is refused -> stop or terminate first.
  unarchive archived_at cleared; the project is back where it was (a
          'planning' project without a pending plan gets its plan draft
          queued again; a new build waiting for its repo polls again).

Who: the project's A (plan_approval cell, else charter_approval) or a
workspace owner / super_admin. A system actor (ops acting on the owner's
explicit request, system_actor()) is recorded as such — never as the owner.
Every action is a decision_log row (project_pause / project_resume /
project_cancel, status active, decided_by = the actor) and the A + I (+ C)
are notified.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from initiatives import store
from observability.logging import get_logger
from v2.states import SESSION_TERMINAL as _SESSION_TERMINAL

log = get_logger(__name__)

LIVE = ("draft", "kickoff", "inventory", "inventory_review", "correction", "planning",
        "executing", "discovery")
ENDED = ("cancelled", "archived")       # 'archived' = legacy cancelled (before alembic 101)
TERMINAL = ("done",) + ENDED
BUSY = ("executing", "inventory")      # archive refused: work is running
GLOBAL_CONTROLLERS = ("owner", "super_admin")
IN_FLIGHT = ("dispatched", "executing")
SESSION_TERMINAL = frozenset(_SESSION_TERMINAL) | {"closed"}  # get_active_v2_session skips it


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


# ── who may ──────────────────────────────────────────────────────────────

def may_control(tenant_id: str, ini: dict, user: dict) -> bool:
    if not user or not ini or user.get("tenant_id") != tenant_id:
        return False
    role = (user.get("role") or "").strip()
    if role in GLOBAL_CONTROLLERS:
        return True
    try:
        from initiatives import raci  # noqa: PLC0415
        for dtype in ("plan_approval", "charter_approval"):
            cell = store.resolve_cell(tenant_id, "initiative", ini["id"], dtype)
            if cell.get("A") == user.get("id") and raci.role_allows(role, "A", dtype):
                return True
    except Exception as e:
        log.warning("project_control_auth_failed", initiative_id=ini.get("id"),
                    error=str(e)[:200])
    return False


def is_archived(ini: Optional[dict]) -> bool:
    return bool((ini or {}).get("archived_at"))


def is_ended(ini: Optional[dict]) -> bool:
    """Terminated (cancelled; legacy 'archived' status)."""
    return ((ini or {}).get("status") or "") in ENDED


def hidden(ini: Optional[dict]) -> bool:
    """No reminders / escalations / watcher / progress for this project."""
    return is_archived(ini) or ((ini or {}).get("status") or "") in TERMINAL


def actions_for(ini: dict) -> list:
    """PURE: the control actions that make sense for the project's status.
    stop = pause, terminate = cancel (the command / button names since
    2026-10-26; the old verbs still work)."""
    st = (ini or {}).get("status") or ""
    if is_archived(ini):
        return ["unarchive"]
    if st == "paused":
        return ["resume", "cancel", "archive"]
    if st in BUSY:
        return ["pause", "cancel"]
    if st in LIVE:
        return ["pause", "cancel", "archive"]
    if st in TERMINAL:
        return ["archive"]
    return []


# ── winding down in-flight work (no PR is ever touched) ──────────────────

def _latest_session(phone: str, tenant_id: str) -> Optional[dict]:
    row = store._db().fetch_one(
        "SELECT id, state, data FROM v2_sessions WHERE tenant_id = %s AND "
        "(phone = %s OR chat_id = %s) ORDER BY created_at DESC LIMIT 1",
        (tenant_id, phone, phone))
    if row and isinstance(row.get("data"), str):
        try:
            row["data"] = json.loads(row["data"])
        except ValueError:
            log.warning("project_control_session_data_unparsable", session_id=str(row.get("id"))[:12])
            row["data"] = {}
    return row


def decide_wind_down(*, session_state: str, prs: list) -> str:
    """PURE: what to do with one in-flight epic-spec.
    'cancel'  a live session -> cancel it gracefully, epic-spec -> planned
    'capture' finished with PR(s) -> pr_open (PRs untouched)
    'replan'  finished / gone without a PR -> planned (fresh spec on resume)"""
    if session_state and session_state not in SESSION_TERMINAL:
        return "cancel"
    if prs:
        return "capture"
    return "replan"


def cancel_session(session: dict, *, reason: str) -> dict:
    """Cooperative cancel of ONE pipeline session WITHOUT the customer cancel
    hook's PR cleanup (spec_orchestrator._cancel_execution closes the draft PR
    and deletes the branch when single_pr_lifecycle is on — a project pause
    must never touch customer PRs). Same primitives otherwise: spec ->
    cancelled, session -> cancelled, milestones cascaded (parked included),
    per-process cancel cache invalidated, auto-approve timer disarmed."""
    out: dict[str, Any] = {"session": session["id"], "spec_cancelled": False, "milestones": 0}
    data = session.get("data") or {}
    spec_id = data.get("spec_id") or ""
    from v2.orchestration import session_manager  # noqa: PLC0415
    try:
        from v2.orchestration import auto_approve  # noqa: PLC0415
        auto_approve.disarm(session["id"], reason="project_paused")
    except Exception as e:
        log.debug("project_control_disarm_failed", error=str(e)[:160])
    if spec_id:
        try:
            from v2.spec import get_spec, update_spec  # noqa: PLC0415
            from v2.states import SPEC_TERMINAL  # noqa: PLC0415
            srow = get_spec(spec_id) or {}
            if (srow.get("state") or "") not in SPEC_TERMINAL:
                update_spec(spec_id, state="cancelled")
                out["spec_cancelled"] = True
        except Exception as e:
            log.warning("project_control_spec_cancel_failed", spec_id=spec_id[:24],
                        error=str(e)[:200])
    session_manager.update(session["id"], state="cancelled")
    try:
        from v2.cancellation import cascade_cancel_to_milestones, invalidate_cache  # noqa: PLC0415
        if spec_id:
            out["milestones"] = cascade_cancel_to_milestones(spec_id, reason=reason[:150],
                                                             protect_parked=False)
        invalidate_cache(session["id"])
    except Exception as e:
        log.warning("project_control_cascade_failed", error=str(e)[:200])
    log.info("project_session_cancelled", session_id=session["id"][:12], spec_id=spec_id[:24],
             reason=reason[:120])
    return out


def stop_in_flight(tenant_id: str, initiative_id: str, *, reason: str) -> list:
    """Wind down every dispatched / executing epic-spec of the project.
    Never raises; returns one report row per epic-spec."""
    from initiatives import plan_store  # noqa: PLC0415
    report: list = []
    try:
        from v2.epics import driver  # noqa: PLC0415
        from v2.epics import orchestrator as eo  # noqa: PLC0415
        tree = plan_store.tree(tenant_id, initiative_id)
    except Exception as e:
        log.warning("project_stop_in_flight_tree_failed", initiative_id=initiative_id,
                    error=str(e)[:300])
        return report
    for m in tree:
        for es in m.get("specs") or []:
            if es.get("status") not in IN_FLIGHT:
                continue
            row: dict[str, Any] = {"epic_spec": es["id"], "before": es["status"]}
            try:
                phone = driver.epic_phone(es["epic_id"], es["id"])
                sess = _latest_session(phone, tenant_id)
                state = (sess or {}).get("state") or ""
                spec_id = es.get("spec_id") or ((sess or {}).get("data") or {}).get("spec_id") or ""
                prs = (driver.pr_urls_from_spec(spec_id)
                       if spec_id and state in SESSION_TERMINAL else [])
                action = decide_wind_down(session_state=state, prs=prs)
                row.update(session=(sess or {}).get("id"), session_state=state, action=action)
                if action == "cancel":
                    row["cancel"] = cancel_session(sess, reason=reason)
                    eo._update_spec(es["id"], status="planned", spec_id=None)
                    row["after"] = "planned"
                elif action == "capture":
                    eo._update_spec(es["id"], status="pr_open", pr_urls=prs, spec_id=spec_id)
                    row.update(after="pr_open", prs=prs)
                else:
                    eo._update_spec(es["id"], status="planned", spec_id=None)
                    row["after"] = "planned"
                plan_store.event(es["epic_id"], "project_paused_spec",
                                 {k: v for k, v in row.items() if k != "cancel"})
            except Exception as e:
                row.update(action="error", error=str(e)[:200])
                log.warning("project_stop_in_flight_failed", epic_spec=es.get("id"),
                            error=str(e)[:300])
            report.append(row)
    return report


# ── notifications ────────────────────────────────────────────────────────

async def _notify(tenant_id: str, ini: dict, actor: dict, en: str, ar: str, kind: str) -> list:
    """The A, then I and C of the plan — never the actor themself. Never raises."""
    from initiatives import notify  # noqa: PLC0415
    sent: list = []
    try:
        cell = store.resolve_cell(tenant_id, "initiative", ini["id"], "plan_approval")
        targets = [cell.get("A")] + list(cell.get("I") or []) + list(cell.get("C") or [])
        seen: set = set()
        for uid in targets:
            if not uid or uid in seen or uid == actor.get("id"):
                continue
            seen.add(uid)
            res = await notify.send(tenant_id, store.get_user(uid, tenant_id), en, ar,
                                    kind=kind, initiative_id=ini["id"])
            sent.append(notify.record(res))
    except Exception as e:
        log.warning("project_control_notify_failed", initiative_id=ini.get("id"),
                    error=str(e)[:200])
    return sent


def _actor_label(actor: dict) -> str:
    return actor.get("name") or actor.get("id") or "someone"


# ── the actions ──────────────────────────────────────────────────────────

def _record(cur, *, tenant_id: str, iid: str, dtype: str, title: str, body: dict,
            actor: dict, source: str) -> int:
    return store.insert_decision(
        cur, tenant_id=tenant_id, initiative_id=iid, decision_type=dtype, title=title[:300],
        body=body, source=f"project_control:{source}",
        snapshot={"actor": actor.get("id"), "role": actor.get("role") or "",
                  "system": bool(actor.get("system")),
                  "on_behalf_of": actor.get("on_behalf_of") or ""},
        status="active", decided_by=actor.get("id"), outcome=body.get("outcome") or dtype)


def _withdraw_open(cur, tenant_id: str, iid: str, why: str) -> list:
    from security.secret_redactor import redact_text  # noqa: PLC0415
    why = redact_text(why or "")
    cur.execute("UPDATE decision_log SET status = 'superseded', outcome = %s, updated_at = now() "
                "WHERE tenant_id = %s AND initiative_id = %s AND status = 'proposed' "
                "RETURNING id", (why[:300], tenant_id, iid))
    return [int(r["id"]) for r in cur.fetchall() or []]


async def pause(*, tenant_id: str, initiative_id: str, actor: dict, reason: str = "",
                source: str = "command", notify: bool = True) -> dict:
    """Raises store.StoreError (already_paused / not_pausable:<status> /
    not_accountable). notify=False: an ops action whose requester is already
    being told by the operator (no duplicate message from Squad)."""
    with store._db().get_cursor() as cur:
        ini = store._require(cur, tenant_id, initiative_id)
        status = ini.get("status") or ""
        if is_archived(ini):
            raise store.StoreError("project_archived")
        if status == "paused":
            raise store.StoreError("already_paused")
        if status not in LIVE:
            raise store.StoreError(f"not_pausable:{status}")
        if not may_control(tenant_id, ini, actor):
            raise store.StoreError("not_accountable")
        cur.execute("UPDATE initiatives SET status = 'paused', updated_at = now() "
                    "WHERE id = %s AND tenant_id = %s", (initiative_id, tenant_id))
        did = _record(cur, tenant_id=tenant_id, iid=initiative_id, dtype="project_pause",
                      title=f"Project paused: {reason or 'no reason given'}",
                      body={"status_before": status, "reason": reason, "source": source,
                            "outcome": f"paused (was {status})"},
                      actor=actor, source=source)
    # the status flip above already stops every tick; now wind down what runs
    wound = stop_in_flight(tenant_id, initiative_id, reason=f"project paused: {reason}"[:200])
    inv = None
    if status in ("inventory", "inventory_review", "correction"):
        from initiatives import inventory  # noqa: PLC0415
        inv = inventory.cancel_for(tenant_id, initiative_id, reason=f"project paused: {reason}")
    name = ini.get("name") or initiative_id
    who = _actor_label(actor)
    why = f" Reason: {reason}" if reason else ""
    why_ar = f" السبب: {reason}" if reason else ""
    notified = [] if not notify else await _notify(
        tenant_id, ini, actor,
        f"⏸️ Project '{name}' is paused by {who}.{why} No new work starts; work in progress was "
        f"stopped (open pull requests stay as they are). Resume: /project resume {initiative_id}",
        f"⏸️ مشروع «{name}» توقّف من {who}.{why_ar} ما في شغل جديد؛ الشغل الماشي وقف (الـPRs "
        f"المفتوحة بتضل متل ما هي). للمتابعة: /project resume {initiative_id}",
        "project_paused")
    store.update_snapshot(tenant_id, did, {"wound_down": wound, "inventory_cancelled": inv,
                                           "informed": notified})
    log.info("project_paused", tenant_id=tenant_id, initiative_id=initiative_id,
             status_before=status, decision_id=did, actor=actor.get("id"),
             wound=len(wound), source=source)
    return {"decision_id": did, "status_before": status, "wound_down": wound,
            "inventory_cancelled": inv, "informed": len(notified)}


def last_pause(tenant_id: str, iid: str) -> dict:
    row = store._db().fetch_one(
        "SELECT id, body FROM decision_log WHERE tenant_id = %s AND initiative_id = %s AND "
        "decision_type = 'project_pause' ORDER BY id DESC LIMIT 1", (tenant_id, iid)) or {}
    body = store._load(row.get("body")) or {}
    return {"id": row.get("id"), **(body if isinstance(body, dict) else {})}


async def resume(*, tenant_id: str, initiative_id: str, actor: dict, replan: bool = False,
                 source: str = "command", note: str = "") -> dict:
    """Paused -> back. {resumed, status_after, held: [question ids], ...}.
    Raises store.StoreError (not_paused / not_accountable)."""
    from initiatives import architecture  # noqa: PLC0415
    ini = store.get(tenant_id, initiative_id)
    if not ini:
        raise store.StoreError("project not found")
    if is_archived(ini):
        raise store.StoreError("project_archived")
    if ini.get("status") != "paused":
        raise store.StoreError(f"not_paused:{ini.get('status')}")
    if not may_control(tenant_id, ini, actor):
        raise store.StoreError("not_accountable")
    before = last_pause(tenant_id, initiative_id).get("status_before") or "planning"
    if replan:
        if before != "executing":
            raise store.StoreError("replan_needs_executing")
        return await _replan(tenant_id, ini, actor, source=source, extra_note=note)
    if before == "executing":
        chk = await architecture.resume_check(tenant_id, ini)
        if chk.get("open"):
            log.info("project_resume_held", tenant_id=tenant_id, initiative_id=initiative_id,
                     open=chk["open"], asked=chk.get("asked"))
            return {"resumed": False, "status_after": "paused", "held": chk["open"],
                    "asked": chk.get("asked") or [], "changed": chk.get("changed") or []}
        if chk.get("changed"):
            return {"resumed": False, "status_after": "paused", "held": [],
                    "changed": chk["changed"], "needs_replan": True}
    return await _do_resume(tenant_id, ini, actor, before, source=source)


async def _do_resume(tenant_id: str, ini: dict, actor: dict, before: str, *,
                     source: str) -> dict:
    iid = ini["id"]
    with store._db().get_cursor() as cur:
        cur.execute("UPDATE initiatives SET status = %s, updated_at = now() WHERE id = %s AND "
                    "tenant_id = %s AND status = 'paused' RETURNING id", (before, iid, tenant_id))
        if not cur.fetchone():
            raise store.StoreError("not_paused")
        did = _record(cur, tenant_id=tenant_id, iid=iid, dtype="project_resume",
                      title=f"Project resumed ({before})",
                      body={"status_after": before, "source": source,
                            "outcome": f"resumed -> {before}"}, actor=actor, source=source)
    jobs: dict = {}
    try:
        if before == "executing":
            from initiatives import execution  # noqa: PLC0415
            jobs["tick"] = (execution.schedule_tick(tenant_id, iid, key=f"resume:{did}")
                            or {}).get("id")
        elif before == "planning":
            from initiatives import gates, plan_store  # noqa: PLC0415
            if not plan_store.pending(tenant_id, iid, ("plan_approval",)):
                jobs["plan"] = (gates.schedule_plan(tenant_id, iid,
                                                    requested_by=actor.get("id") or "",
                                                    key=f"resume:{did}") or {}).get("id")
        elif before == "discovery":   # 2026-10-31: the Discovery step that was waiting
            from initiatives import discovery, discovery_flow  # noqa: PLC0415
            st = discovery.state_of(store.get(tenant_id, iid) or ini)
            step = {"intent": "intent", "research": "research"}.get(st.get("stage") or "", "")
            if step or (st.get("stage") == "brief" and not discovery_flow.pending_brief(
                    tenant_id, iid)):
                jobs["discovery"] = (discovery_flow.schedule(
                    tenant_id, iid, step or "brief", key=f"resume:{did}") or {}).get("id")
        elif before == "inventory":
            from initiatives import inventory, kind_switch  # noqa: PLC0415
            job = inventory.schedule(tenant_id=tenant_id, initiative_id=iid, trigger="auto",
                                     requested_by=actor.get("id") or "",
                                     project_ids=kind_switch.linked_project_ids(tenant_id, iid))
            jobs["inventory"] = (job or {}).get("id")
    except Exception as e:
        log.warning("project_resume_jobs_failed", initiative_id=iid, error=str(e)[:300])
    name = ini.get("name") or iid
    notified = await _notify(tenant_id, ini, actor,
                             f"▶️ Project '{name}' is resumed by {_actor_label(actor)}.",
                             f"▶️ مشروع «{name}» رجع يشتغل ({_actor_label(actor)}).",
                             "project_resumed")
    store.update_snapshot(tenant_id, did, {"informed": notified, "jobs": jobs})
    log.info("project_resumed", tenant_id=tenant_id, initiative_id=iid, status_after=before,
             decision_id=did, actor=actor.get("id"), jobs=jobs)
    return {"resumed": True, "status_after": before, "decision_id": did, "jobs": jobs}


async def _replan(tenant_id: str, ini: dict, actor: dict, *, source: str,
                  extra_note: str = "") -> dict:
    """Paused executing project -> a NEW plan: the old plan's features are
    abandoned (their merged work and history stay), the old plan decisions
    are superseded, status -> planning, a plan draft is queued with the A's
    architecture answers and what is already merged."""
    from initiatives import architecture, gates, plan_store  # noqa: PLC0415
    iid = ini["id"]
    merged = plan_store.merged_titles(plan_store.tree(tenant_id, iid))
    answers = architecture.answered(tenant_id, iid)
    with store._db().get_cursor() as cur:
        cur.execute("UPDATE epics SET status = 'abandoned', updated_at = now() WHERE "
                    "tenant_id = %s AND initiative_id = %s AND status NOT IN "
                    "('abandoned', 'complete') RETURNING id", (tenant_id, iid))
        abandoned = [int(r["id"]) for r in cur.fetchall() or []]
        cur.execute("UPDATE decision_log SET status = 'superseded', outcome = 'superseded: "
                    "replanned after pause', updated_at = now() WHERE tenant_id = %s AND "
                    "initiative_id = %s AND decision_type IN ('plan_approval', "
                    "'plan_assumption', 'milestone_checkin', 'milestone_done') AND status IN "
                    "('active', 'proposed') RETURNING id", (tenant_id, iid))
        superseded = [int(r["id"]) for r in cur.fetchall() or []]
        cur.execute("UPDATE initiatives SET status = 'planning', updated_at = now() "
                    "WHERE id = %s AND tenant_id = %s", (iid, tenant_id))
        did = _record(cur, tenant_id=tenant_id, iid=iid, dtype="project_resume",
                      title="Project resumed with a new plan",
                      body={"status_after": "planning", "replan": True,
                            "abandoned_epics": abandoned, "superseded": superseded,
                            "source": source, "outcome": "resumed -> planning (replan)"},
                      actor=actor, source=source)
    note = "Re-plan after a pause."
    if answers:
        note += (" Architecture decided by the decision-maker (binding): "
                 + "; ".join(a["text"] for a in answers)[:1200])
    if merged:
        note += (" Already merged in the repos from the old plan (build on it or replace it "
                 "explicitly): " + "; ".join(merged)[:600])
    if extra_note:   # 2026-10-27: a changed decision (initiatives/decision_change.py)
        note += " " + extra_note[:1500]
    job = gates.schedule_plan(tenant_id, iid, requested_by=actor.get("id") or "", note=note,
                              key=f"replan:{did}")
    name = ini.get("name") or iid
    notified = await _notify(tenant_id, ini, actor,
                             f"🗺️ Project '{name}': resumed with a NEW plan — I'm drafting it "
                             f"now with the architecture you decided.",
                             f"🗺️ مشروع «{name}»: رجع يشتغل بخطة جديدة — عم جهّزها هلّق "
                             f"بالمعمارية اللي قررتها.", "project_resumed")
    store.update_snapshot(tenant_id, did, {"informed": notified})
    log.info("project_replanned", tenant_id=tenant_id, initiative_id=iid, decision_id=did,
             abandoned=abandoned, superseded=len(superseded))
    return {"resumed": True, "status_after": "planning", "decision_id": did, "replan": True,
            "abandoned_epics": abandoned, "plan_job": (job or {}).get("id")}


def cancel_jobs(tenant_id: str, initiative_id: str, *, reason: str) -> list:
    """Every queued job of the project (escalations, reminders, ticks, plan
    drafts, repo polls, progress flushes) -> cancelled. Never raises."""
    try:
        from job_queue import durable as dq  # noqa: PLC0415
        return dq.cancel_for_initiative(tenant_id, initiative_id, reason=reason)
    except Exception as e:
        log.warning("project_cancel_jobs_failed", initiative_id=initiative_id,
                    error=str(e)[:200])
        return []


async def cancel(*, tenant_id: str, initiative_id: str, actor: dict, reason: str = "",
                 source: str = "command", verb: str = "cancel") -> dict:
    """/project terminate (= cancel): the project ends for good. Idempotent:
    an already ended project -> {already: True, status_before}, nothing
    written. Raises store.StoreError (not_cancellable:done / project_archived /
    not_accountable)."""
    with store._db().get_cursor() as cur:
        ini = store._require(cur, tenant_id, initiative_id)
        status = ini.get("status") or ""
        if is_archived(ini):
            raise store.StoreError("project_archived")
        if status in ENDED:
            if not may_control(tenant_id, ini, actor):
                raise store.StoreError("not_accountable")
            return {"already": True, "status_before": status, "decision_id": None,
                    "wound_down": [], "withdrawn": [], "jobs_cancelled": []}
        if status in TERMINAL:
            raise store.StoreError(f"not_cancellable:{status}")
        if not may_control(tenant_id, ini, actor):
            raise store.StoreError("not_accountable")
        withdrawn = _withdraw_open(cur, tenant_id, initiative_id,
                                   "withdrawn: project terminated")
        cur.execute("UPDATE initiatives SET status = 'cancelled', updated_at = now() "
                    "WHERE id = %s AND tenant_id = %s", (initiative_id, tenant_id))
        did = _record(cur, tenant_id=tenant_id, iid=initiative_id, dtype="project_cancel",
                      title=f"Project terminated: {reason or 'no reason given'}",
                      body={"status_before": status, "reason": reason, "source": source,
                            "verb": verb, "withdrawn": withdrawn, "final": True,
                            "outcome": f"terminated (was {status})"},
                      actor=actor, source=source)
    wound = stop_in_flight(tenant_id, initiative_id, reason=f"project terminated: {reason}"[:200])
    jobs = cancel_jobs(tenant_id, initiative_id, reason=f"project terminated (decision #{did})")
    from initiatives import inventory  # noqa: PLC0415
    inv = inventory.cancel_for(tenant_id, initiative_id, reason=f"project cancelled: {reason}")
    store._db().execute("UPDATE epics SET status = 'abandoned', updated_at = now() WHERE "
                        "tenant_id = %s AND initiative_id = %s AND status NOT IN "
                        "('abandoned', 'complete')", (tenant_id, initiative_id))
    name = ini.get("name") or initiative_id
    why = f" Reason: {reason}" if reason else ""
    why_ar = f" السبب: {reason}" if reason else ""
    notified = await _notify(
        tenant_id, ini, actor,
        f"🛑 Project '{name}' is terminated by {_actor_label(actor)}.{why} It has ended for "
        f"good — no more work will run (open pull requests stay open until you decide; I'll ask "
        f"you once what to do with them). Its decisions, "
        f"costs and history are kept.",
        f"🛑 مشروع «{name}» انتهى نهائياً ({_actor_label(actor)}).{why_ar} ما في شغل زيادة "
        f"(الـPRs المفتوحة بتضل مفتوحة لحتى تقرّر — رح إسألك مرة وحدة شو نعمل فيهن). القرارات "
        f"والتكاليف والتاريخ محفوظين.",
        "project_cancelled")
    from initiatives import pr_triage  # noqa: PLC0415 — 2026-11-01: ask ONCE about its open PRs
    pr_triage.schedule_project_end(tenant_id, initiative_id, actor)
    store.update_snapshot(tenant_id, did, {"wound_down": wound, "informed": notified,
                                           "inventory_cancelled": inv,
                                           "jobs_cancelled": [j.get("id") for j in jobs]})
    log.info("project_cancelled", tenant_id=tenant_id, initiative_id=initiative_id,
             status_before=status, decision_id=did, actor=actor.get("id"), wound=len(wound),
             jobs=len(jobs), verb=verb)
    return {"decision_id": did, "status_before": status, "wound_down": wound,
            "withdrawn": withdrawn, "jobs_cancelled": jobs}


# ── archive / unarchive (alembic 101: archived_at, orthogonal to status) ──

def _in_flight(tenant_id: str, initiative_id: str) -> int:
    """Epic-specs still dispatched / executing (a paused project has none)."""
    try:
        from initiatives import plan_store  # noqa: PLC0415
        return sum(1 for m in plan_store.tree(tenant_id, initiative_id)
                   for es in m.get("specs") or [] if es.get("status") in IN_FLIGHT)
    except Exception as e:
        log.warning("project_archive_in_flight_check_failed", initiative_id=initiative_id,
                    error=str(e)[:200])
        return 0


async def archive(*, tenant_id: str, initiative_id: str, actor: dict, reason: str = "",
                  source: str = "command") -> dict:
    """Hide + freeze a project that is not executing. Idempotent (already
    archived -> {already: True}). Raises store.StoreError (archive_executing:
    <status> / not_accountable)."""
    with store._db().get_cursor() as cur:
        ini = store._require(cur, tenant_id, initiative_id)
        status = ini.get("status") or ""
        if not may_control(tenant_id, ini, actor):
            raise store.StoreError("not_accountable")
        if is_archived(ini):
            return {"already": True, "decision_id": None, "status": status,
                    "jobs_cancelled": []}
        if status in BUSY:
            raise store.StoreError(f"archive_executing:{status}")
        busy = _in_flight(tenant_id, initiative_id)
        if busy:
            raise store.StoreError(f"archive_executing:{busy} step(s) running")
        cur.execute("UPDATE initiatives SET archived_at = now(), archived_by = %s, "
                    "updated_at = now() WHERE id = %s AND tenant_id = %s AND archived_at IS NULL "
                    "RETURNING id", (actor.get("id"), initiative_id, tenant_id))
        if not cur.fetchone():
            return {"already": True, "decision_id": None, "status": status,
                    "jobs_cancelled": []}
        did = _record(cur, tenant_id=tenant_id, iid=initiative_id, dtype="project_archive",
                      title=f"Project archived: {reason or 'no reason given'}",
                      body={"status": status, "reason": reason, "source": source,
                            "outcome": f"archived (status stays {status})"},
                      actor=actor, source=source)
    jobs = cancel_jobs(tenant_id, initiative_id, reason=f"project archived (decision #{did})")
    store.update_snapshot(tenant_id, did, {"jobs_cancelled": [j.get("id") for j in jobs]})
    log.info("project_archived", tenant_id=tenant_id, initiative_id=initiative_id,
             status=status, decision_id=did, actor=actor.get("id"), jobs=len(jobs),
             source=source)
    return {"decision_id": did, "status": status, "jobs_cancelled": jobs}


async def unarchive(*, tenant_id: str, initiative_id: str, actor: dict,
                    source: str = "command") -> dict:
    """Back to the lists, exactly where it was. Idempotent (not archived ->
    {already: True}). Raises store.StoreError (not_accountable)."""
    with store._db().get_cursor() as cur:
        ini = store._require(cur, tenant_id, initiative_id)
        status = ini.get("status") or ""
        if not may_control(tenant_id, ini, actor):
            raise store.StoreError("not_accountable")
        if not is_archived(ini):
            return {"already": True, "decision_id": None, "status": status, "jobs": {}}
        cur.execute("UPDATE initiatives SET archived_at = NULL, archived_by = NULL, "
                    "updated_at = now() WHERE id = %s AND tenant_id = %s AND archived_at IS NOT "
                    "NULL RETURNING id", (initiative_id, tenant_id))
        if not cur.fetchone():
            return {"already": True, "decision_id": None, "status": status, "jobs": {}}
        did = _record(cur, tenant_id=tenant_id, iid=initiative_id, dtype="project_unarchive",
                      title="Project restored from the archive",
                      body={"status": status, "source": source,
                            "outcome": f"unarchived ({status})"}, actor=actor, source=source)
    jobs: dict = {}
    try:
        if status == "planning":
            from initiatives import gates, plan_store  # noqa: PLC0415
            if not plan_store.pending(tenant_id, initiative_id, ("plan_approval",)):
                jobs["plan"] = (gates.schedule_plan(tenant_id, initiative_id,
                                                    requested_by=actor.get("id") or "",
                                                    key=f"unarchive:{did}") or {}).get("id")
        elif status in LIVE or status == "paused":
            from initiatives import greenfield  # noqa: PLC0415
            if greenfield.waiting(ini):
                jobs["repo_wait"] = (greenfield.schedule_poll(
                    tenant_id, initiative_id, greenfield.wait_state(ini), delay_s=60) or {}
                ).get("id")
    except Exception as e:
        log.warning("project_unarchive_jobs_failed", initiative_id=initiative_id,
                    error=str(e)[:300])
    store.update_snapshot(tenant_id, did, {"jobs": jobs})
    log.info("project_unarchived", tenant_id=tenant_id, initiative_id=initiative_id,
             status=status, decision_id=did, actor=actor.get("id"), jobs=jobs)
    return {"decision_id": did, "status": status, "jobs": jobs}


def system_actor(tenant_id: str, *, on_behalf_of: str = "", label: str = "Squad ops") -> dict:
    """An ops/system actor (never impersonates a person): role super_admin,
    system=True, plus whose explicit request it executes."""
    return {"id": "system:ops", "tenant_id": tenant_id, "role": "super_admin",
            "name": label, "system": True, "on_behalf_of": on_behalf_of}
