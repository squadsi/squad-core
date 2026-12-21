"""initiatives/kind_switch.py — change a project's kind after creation
(new <-> continuation), owner request 2026-10-26.

Who: the project's A for the project sheet (charter_approval cell, and the A's
CURRENT global role may hold A — R8.9) or a workspace owner / super_admin.
When: until execution starts (status draft / kickoff / inventory /
inventory_review / correction / planning). Every switch is a decision_log row
(decision_type 'kind_change', status active, decided_by = the switcher).

Status moves (one transaction; jobs are enqueued after commit):
  * draft / kickoff — status unchanged; the kickoff state's kind follows (the
    "what already exists?" question / kind risk); a project sheet waiting for
    approval is superseded and the caller re-drafts it as vN+1 with the new
    kind (reissue=True) — the approval then routes by the NEW kind
    (continuation → inventory over the linked repos, new → planning).
  * → continuation from planning — status → inventory, a pending plan
    approval is superseded, initiative.inventory is enqueued over the linked
    repos (all repos of the workspace when none are linked).
  * → new from inventory / inventory_review / correction — status →
    planning, the plan draft job is enqueued (the inventory is not needed).
"""
from __future__ import annotations

from typing import Optional

from initiatives import store
from observability.logging import get_logger

log = get_logger(__name__)

PRE_EXECUTION = ("draft", "kickoff", "inventory", "inventory_review", "correction", "planning")
GLOBAL_SWITCHERS = ("owner", "super_admin")
WORDS = {"new": "new", "greenfield": "new", "build": "new", "جديد": "new",
         "continuation": "continuation", "continue": "continuation",
         "existing": "continuation", "existing-code": "continuation",
         "استكمال": "continuation", "استمرار": "continuation", "موجود": "continuation"}
TOGGLE_WORDS = ("switch", "toggle", "other", "بدّل", "بدل")

_KIND_RISK = {
    "continuation": ("Existing code may already do part of this",
                     "ممكن يكون في كود موجود"),
    "new": ("New work may clash with existing pages", "الشغل الجديد ممكن يتعارض"),
}


def other(kind: str) -> str:
    return "new" if kind == "continuation" else "continuation"


def parse_target(text: str, current: str) -> Optional[str]:
    """The kind asked for in free text ('continuation', 'existing code',
    'new build', 'switch', Arabic). The LAST kind word wins. None = no kind."""
    toks = [t.strip(".,!?:;«»\"'").lower() for t in (text or "").split()]
    for tok in reversed(toks):
        if tok in WORDS:
            return WORDS[tok]
        if tok in TOGGLE_WORDS:
            return other(current)
    return None


def label(kind: str, lang: str = "en") -> str:
    ar = (lang or "en").startswith("ar")
    if kind == "continuation":
        return "استكمال كود موجود" if ar else "continues existing code"
    return "بناء جديد" if ar else "a new build"


def button_label(current: str) -> str:
    """The switch button for a project whose kind is current."""
    return "🧱 Switch to new build" if current == "continuation" else \
        "🔁 Switch to existing code"


def may_switch(tenant_id: str, ini: dict, user: dict) -> bool:
    if not user or user.get("tenant_id") != tenant_id:
        return False
    role = (user.get("role") or "").strip()
    if role in GLOBAL_SWITCHERS:
        return True
    from initiatives import raci  # noqa: PLC0415
    cell = store.resolve_cell(tenant_id, "initiative", ini["id"], "charter_approval")
    return cell.get("A") == user.get("id") and raci.role_allows(role, "A", "charter_approval")


def can_offer(tenant_id: str, ini: dict, user: dict) -> bool:
    """Show the switch button? (pre-execution AND allowed). Never raises."""
    try:
        return (ini.get("status") or "") in PRE_EXECUTION and may_switch(tenant_id, ini, user)
    except Exception as e:
        log.debug("kind_switch_offer_check_failed", error=str(e)[:200])
        return False


def _swap_kind_risk(kick: dict, to: str) -> None:
    """Drop the old kind's standing risk line; risk_rules adds the new one."""
    from initiatives import kickoff_state as ks  # noqa: PLC0415
    old_prefixes = _KIND_RISK[other(to)]
    kick["risks"] = [r for r in (kick.get("risks") or [])
                     if not any(str(r).startswith(p) for p in old_prefixes)]
    kick["kind"] = to
    ks.risk_rules(kick)


def switch(*, tenant_id: str, initiative_id: str, to: str, user: dict,
           source: str = "command") -> dict:
    """Change the kind. Raises store.StoreError (not_accountable /
    execution_started / bad kind / kind_unchanged / not found)."""
    if to not in store.KINDS:
        raise store.StoreError("kind must be 'new' or 'continuation'")
    with store._db().get_cursor() as cur:
        ini = store._require(cur, tenant_id, initiative_id)
        frm, status = ini.get("kind") or "", ini.get("status") or ""
        if frm == to:
            raise store.StoreError(f"kind_unchanged:{to}")
        if status not in PRE_EXECUTION:
            raise store.StoreError("execution_started")
        if not may_switch(tenant_id, ini, user):
            raise store.StoreError("not_accountable")
        cj = store._load(ini.get("charter_json")) or {}
        kick = dict(cj.get("kickoff") or {})
        superseded: list = []
        abandoned: list = []
        reissue = False
        new_status = status
        if status in ("draft", "kickoff"):
            cur.execute(
                "UPDATE decision_log SET status = 'superseded', updated_at = now(), "
                "outcome = 'superseded: project kind changed' WHERE tenant_id = %s AND "
                "initiative_id = %s AND decision_type = 'charter_approval' "
                "AND status = 'proposed' RETURNING id", (tenant_id, initiative_id))
            superseded = [int(r["id"]) for r in cur.fetchall()]
            reissue = bool(superseded) and kick.get("stage") == "review"
        elif to == "continuation":   # planning → inventory
            new_status = "inventory"
            cur.execute(
                "UPDATE decision_log SET status = 'superseded', updated_at = now(), "
                "outcome = 'superseded: project kind changed' WHERE tenant_id = %s AND "
                "initiative_id = %s AND decision_type = 'plan_approval' "
                "AND status = 'proposed' RETURNING id", (tenant_id, initiative_id))
            superseded = [int(r["id"]) for r in cur.fetchall()]
            # open item 2026-10-26: draft features of the old plan never linger
            from initiatives import plan_store  # noqa: PLC0415
            abandoned = plan_store.abandon_unstarted_epics(cur, tenant_id, initiative_id)
        else:                        # inventory / inventory_review / correction → planning
            new_status = "planning"
        if kick:
            _swap_kind_risk(kick, to)
            kick["kind_switched"] = {"from": frm, "to": to, "by": user["id"]}
            if reissue:
                kick["pending"] = None
        did = store.insert_decision(
            cur, tenant_id=tenant_id, initiative_id=initiative_id, decision_type="kind_change",
            title=f"Project kind: {frm} → {to}",
            body={"from": frm, "to": to, "status_before": status, "status_after": new_status,
                  "superseded": superseded, "abandoned_epics": abandoned, "source": source},
            source=f"kind_switch:{source}",
            snapshot={"A": user["id"], "role": user.get("role") or ""}, status="active",
            decided_by=user["id"], outcome=f"{frm} → {to}")
        cur.execute(
            "UPDATE initiatives SET kind = %s, status = %s, charter_json = CASE WHEN %s "
            "THEN jsonb_set(COALESCE(charter_json, '{}'::jsonb), '{kickoff}', %s, true) "
            "ELSE charter_json END, updated_at = now() WHERE id = %s AND tenant_id = %s",
            (to, new_status, bool(kick), store._json(kick), initiative_id, tenant_id))
    log.info("initiative_kind_switched", tenant_id=tenant_id, initiative_id=initiative_id,
             frm=frm, to=to, status_before=status, status_after=new_status,
             superseded=len(superseded), reissue=reissue, decision_id=did, user_id=user["id"])
    out = {"from": frm, "to": to, "status_before": status, "status_after": new_status,
           "decision_id": did, "superseded": superseded, "reissue": reissue,
           "inventory_job": None, "plan_job": None, "abandoned_epics": abandoned,
           "inventory_cancelled": None}
    if to == "new" and status in ("inventory", "inventory_review", "correction"):
        # open item 2026-10-26: back to "new" stops a sweep still running
        from initiatives import inventory  # noqa: PLC0415
        out["inventory_cancelled"] = inventory.cancel_for(
            tenant_id, initiative_id, reason=f"project kind changed to new by {user['id']}")
    if new_status == "inventory":
        from initiatives import inventory  # noqa: PLC0415
        job = inventory.schedule(tenant_id=tenant_id, initiative_id=initiative_id,
                                 trigger="auto", requested_by=user["id"],
                                 project_ids=linked_project_ids(tenant_id, initiative_id))
        out["inventory_job"] = (job or {}).get("id")
    elif new_status == "planning" and status != "planning":
        from initiatives import gates  # noqa: PLC0415
        job = gates.schedule_plan(tenant_id, initiative_id, requested_by=user["id"],
                                  key=f"kind_switch:{did}")
        out["plan_job"] = (job or {}).get("id") if isinstance(job, dict) else None
    return out


def linked_project_ids(tenant_id: str, initiative_id: str) -> list:
    """The project's linked repos ([] = none linked → the whole workspace).
    Read-only CONTEXT repos are included: the inventory may read them (they
    are never change targets)."""
    try:
        return sorted({r["project_id"] for r in store.initiative_repos(tenant_id, initiative_id,
                                                                        role=None)
                       if r.get("project_id")})
    except Exception as e:
        log.warning("kind_switch_linked_repos_failed", initiative_id=initiative_id,
                    error=str(e)[:200])
        return []


def inventory_scope(ini: dict) -> Optional[list]:
    """decide_charter: a project switched to continuation sweeps its linked
    repos (None = the default whole-workspace sweep)."""
    cj = ini.get("charter_json")
    cj = cj if isinstance(cj, dict) else (store._load(cj) or {})
    kick = cj.get("kickoff") or {}
    if (kick.get("kind_switched") or {}).get("to") != "continuation":
        return None
    return linked_project_ids(ini["tenant_id"], ini["id"]) or None
