"""initiatives/owner_request.py — an owner's explicit order executed by Squad as the system.

2026-11-03 (Alex, Acme, funnels project):
  08:30 «ال pr 6 شيلهم» — remove the tests Squad added without being asked
        (acmeAI#23, acmev1#65/#68/#73, acmeapp#61/#63) → ONE removal step per
        repo, built and opened as a normal project step PR (card in the project thread),
        for the owner's review and merge.
  08:34 «2 شيلها» — drop planned step 123 from the plan.

Both are recorded as the SYSTEM acting on the owner's behalf with his own words quoted
(never as the owner): a decision_log row (decided_by='system', snapshot.on_behalf_of +
quote) and an epic event. Removal steps carry test_policy.MARK_REMOVE: dispatch never skips
them, they never stack on another step's open PR, the builder may delete / undo test files
but not create one, and step_bounds accepts deletions only (no new test file, no non-test
code).
"""
from __future__ import annotations

import json
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

EV_ADDED = "owner_request_steps_added"
EV_DROPPED = "owner_request_step_dropped"
DROPPABLE = ("planned", "blocked", "failed")


def _db():
    from initiatives import store  # noqa: PLC0415
    return store._db()


def actor(owner_user_id: str, quote: str, at: str = "") -> dict:
    """PURE. The system actor executing the owner's explicit order (never the owner)."""
    return {"id": "system:ops", "system": True, "on_behalf_of": owner_user_id or "",
            "quote": str(quote or "")[:500], "at": at or ""}


def removal_brief(brief: str, quote: str, owner_label: str = "the decision-maker") -> str:
    """PURE. A removal step's brief: the work + the owner's words + the removal mark."""
    from v2 import test_policy as tp  # noqa: PLC0415
    body = str(brief or "").strip()
    if tp.MARK_REMOVE in body:
        return body
    return (f"{body}\n\nRequested explicitly by {owner_label} (his words: «{quote}»). "
            "Squad executes it as the system on his behalf. Delete / undo only — no new tests, "
            f"no production-code change.\n{tp.MARK_REMOVE}").strip()


def _record(cur, tenant_id: str, iid: str, title: str, act: dict, body: dict) -> int:
    from initiatives import store  # noqa: PLC0415
    return store.insert_decision(
        cur, tenant_id=tenant_id, initiative_id=iid, decision_type="milestone_checkin",
        title=title[:300], body=body, source="owner_request", status="active",
        decided_by="system", outcome="executed by Squad (system) on the owner's explicit request",
        snapshot={"actor": "system", "on_behalf_of": act.get("on_behalf_of"),
                  "quote": act.get("quote"), "at": act.get("at")})


def add_removal_steps(tenant_id: str, initiative_id: str, *, phase_id: int, steps: list,
                      owner_user_id: str, quote: str, at: str = "",
                      tick: bool = True) -> dict:
    """Append one planned removal step per item ({title, repo, brief}) to milestone
    phase_id (no other step touched), record the decision, kick a tick."""
    from initiatives import plan_store  # noqa: PLC0415
    act = actor(owner_user_id, quote, at)
    with _db().get_cursor() as cur:
        cur.execute("SELECT p.id, p.epic_id FROM epic_phases p JOIN epics e ON e.id = p.epic_id "
                    "WHERE p.id = %s AND e.tenant_id = %s AND e.initiative_id = %s",
                    (int(phase_id), tenant_id, initiative_id))
        ph = cur.fetchone()
        if not ph:
            return {"ok": False, "error": "milestone not in this project"}
        epic_id = int(ph["epic_id"])
        cur.execute("SELECT COALESCE(MAX(order_idx), -1) + 1 AS n FROM epic_specs "
                    "WHERE phase_id = %s", (int(phase_id),))
        start = int((cur.fetchone() or {}).get("n") or 0)
        cur.execute("SELECT title FROM epic_specs WHERE phase_id = %s", (int(phase_id),))
        have = {str(r["title"]) for r in cur.fetchall() or []}
        rows = [{"title": str(s["title"])[:200], "repo": s.get("repo"), "depends_on": [],
                 "files": s.get("files") or [],
                 "brief": removal_brief(s.get("brief") or "", quote)}
                for s in steps if str(s.get("title") or "")[:200] not in have]
        if not rows:
            return {"ok": True, "added": [], "note": "already added"}
        plan_store._spec_rows(cur, epic_id=epic_id, phase_id=int(phase_id), specs=rows,
                              start=start)
        cur.execute("SELECT id, title FROM epic_specs WHERE phase_id = %s AND order_idx >= %s "
                    "ORDER BY order_idx", (int(phase_id), start))
        added = [{"id": int(r["id"]), "title": r["title"]} for r in cur.fetchall() or []]
        did = _record(cur, tenant_id, initiative_id,
                      f"Owner request «{quote}»: remove the tests Squad added — "
                      + "; ".join(r["title"] for r in rows), act,
                      {"steps": added, "kind": "tests_removal"})
    plan_store.event(epic_id, EV_ADDED, {"steps": added, "decision": did, **act})
    if tick:
        from initiatives import execution  # noqa: PLC0415
        execution.schedule_tick(tenant_id, initiative_id, key=f"owner_request:{did}",
                                kick="owner_request")
    log.info("owner_request_steps_added", tenant_id=tenant_id, initiative_id=initiative_id,
             steps=[a["id"] for a in added], decision=did)
    return {"ok": True, "added": added, "decision": did}


def deps_without(depends_on: list, title: str) -> list:
    """PURE. A dependency list without the dropped step's title."""
    t = str(title or "").strip().lower()
    return [d for d in depends_on or [] if str(d).strip().lower() != t]


def drop_step(tenant_id: str, initiative_id: str, epic_spec_id: int, *, owner_user_id: str,
              quote: str, at: str = "") -> dict:
    """The owner removes a not-started step from the plan: skipped (no PR, no card), its
    dependants no longer wait on it, decision + event recorded as the system on his behalf."""
    from initiatives import execution, plan_store, step_bounds  # noqa: PLC0415
    es = plan_store.epic_spec(tenant_id, int(epic_spec_id))
    if not es or es.get("initiative_id") != initiative_id:
        return {"ok": False, "error": "step not in this project"}
    if es.get("status") not in DROPPABLE:
        return {"ok": False, "error": f"step is {es.get('status')} — only a step that has not "
                                      "started (or is blocked / failed) can be dropped"}
    act = actor(owner_user_id, quote, at)
    step_bounds.record_superseded(es, f"dropped on the owner's request «{quote}»", dropped=True)
    execution.mark_skipped(tenant_id, int(es["id"]), (es.get("brief") or "") + (
        f"\n\nRemoved from the plan on the decision-maker's explicit request (his words: "
        f"«{quote}»); executed by Squad as the system on his behalf."))
    plan_store.event(es["epic_id"], step_bounds.EV_RELEASED, {
        "epic_spec": int(es["id"]), "question": "", "by": "system", "how": "owner_request",
        "spec_id": es.get("spec_id")})
    repointed: list = []
    rows = _db().fetch_all(
        "SELECT s.id, s.depends_on, s.status FROM epic_specs s JOIN epics e ON e.id = s.epic_id "
        "WHERE e.tenant_id = %s AND e.initiative_id = %s", (tenant_id, initiative_id)) or []
    for r in rows:
        deps = r.get("depends_on") or []
        if isinstance(deps, str):
            try:
                deps = json.loads(deps or "[]")
            except ValueError as e:
                log.debug("owner_request_deps_unreadable", epic_spec=r.get("id"), error=str(e)[:80])
                deps = []
        nd = deps_without(deps, es.get("title") or "")
        if nd != deps and r.get("status") not in execution.DONE:
            _db().execute("UPDATE epic_specs SET depends_on = %s, updated_at = now() "
                          "WHERE id = %s", (json.dumps(nd, ensure_ascii=False), int(r["id"])))
            repointed.append(int(r["id"]))
    with _db().get_cursor() as cur:
        did = _record(cur, tenant_id, initiative_id,
                      f"Owner request «{quote}»: step {es['id']} «{es.get('title')}» removed "
                      "from the plan", act, {"epic_spec": int(es["id"]), "repointed": repointed,
                                             "kind": "step_drop"})
    plan_store.event(es["epic_id"], EV_DROPPED, {"epic_spec": int(es["id"]),
                                                 "repointed": repointed, "decision": did, **act})
    execution.schedule_tick(tenant_id, initiative_id, key=f"owner_drop:{did}",
                            kick="owner_request")
    log.info("owner_request_step_dropped", tenant_id=tenant_id, initiative_id=initiative_id,
             epic_spec=int(es["id"]), repointed=repointed, decision=did)
    return {"ok": True, "epic_spec": int(es["id"]), "repointed": repointed, "decision": did}


def summary(res: Optional[dict]) -> str:
    """PURE. One log line."""
    r = res or {}
    return json.dumps({k: r.get(k) for k in ("ok", "added", "epic_spec", "repointed",
                                             "decision", "error") if k in r},
                      ensure_ascii=False)
