"""v2/followup_blocker.py — followup-clears-parent-blocker (default on; routefix ship,
owner 2026-11-10 17:32).

A same-PR follow-up (v2/thread_followup, mode same_pr) that adds the missing database
migration to the PARENT request's open pull request, and whose migration check passes,
used to leave the parent's `sg_blocker:needs_migration:<project>` standing — so the
parent's success gate kept saying "blocked: the database change file is missing" for a
PR that now has it (S-3T1YSE spec_0793c4aafe7144f8 / v1API PR #431: follow-up
S-BVCD6M added 20261110090000_Add_ORBIT_Activities_Tests_Tables.cs at 14:50, the
parent stayed blocked).

Now, when such a follow-up finishes (success_gate.finalize_gate) — and once per worker
process for the last 14 days (the success-gate sweep: the deploy reconcile) — for each
project the follow-up updated on the SAME PR/branch:
  * the follow-up's own migration records pass (a migration was added, nothing owed,
    no integrity problem), AND
  * parent + follow-up records together owe nothing (every entity the parent changed
    is covered by a migration column),
→ the parent's needs_migration blocker is cleared (recorded: followup_cleared:<pid>) and
the parent's success gate is re-run: still blocked by something else → its record is
updated quietly (no new message); nothing else blocks → it goes back to awaiting_ci and
the normal sweep finishes it (the usual ✅ / ⚠️ path). Never raises; off = no-op.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.followup_blocker")

REC_PREFIX = "followup_cleared:"
_OFF = ("off", "0", "false", "no")
_FINISHED = ("completed", "completed_unverified", "partial_success")
_RECONCILED = {"done": False}
_SQL_RECENT = (
    "SELECT s.id FROM specs s JOIN v2_sessions v ON v.id = s.session_id "
    "WHERE v.data->'followup'->>'parent_session_id' IS NOT NULL "
    "AND s.state IN ('completed','completed_unverified','partial_success') "
    "AND s.updated_at > NOW() - INTERVAL '14 days' ORDER BY s.updated_at DESC LIMIT 100"
)


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("followup_blocker.flag_failed", error=type(e).__name__)
        return True


def _an(spec: Optional[dict]) -> dict:
    from v2.orchestration.success_gate import _analysis  # noqa: PLC0415
    return _analysis(spec)


def _data(session: Optional[dict]) -> dict:
    import json  # noqa: PLC0415
    d = (session or {}).get("data") or {}
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.debug("followup_blocker.bad_session_data", error=str(e)[:80])
            d = {}
    return d if isinstance(d, dict) else {}


def clears(parent_an: dict, fu_an: dict, project_id: str, *, parent_pr: str = "",
           fu_pr: str = "") -> tuple[bool, str]:
    """PURE. (clear?, why) for one project."""
    from v2 import migration_check as mc  # noqa: PLC0415
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    key = sg.blocker_key(mc.NEEDS_MIGRATION, project_id)
    if parent_an.get(key) is None:
        return False, "no_parent_blocker"
    if parent_pr and fu_pr and parent_pr.rstrip("/") != fu_pr.rstrip("/"):
        return False, "different_pr"
    fu_recs = mc.records_of(fu_an, project_id)
    if not fu_recs:
        return False, "no_followup_record"
    ev = mc.evaluate_request(fu_recs)
    if not ev.get("migrations") or ev.get("needs_card") or ev.get("failure"):
        return False, "followup_not_passing"
    p_recs = mc.records_of(parent_an, project_id)
    b1 = {r.get("branch") for r in p_recs if r.get("branch")}
    b2 = {r.get("branch") for r in fu_recs if r.get("branch")}
    if b1 and b2 and not (b1 & b2):
        return False, "different_branch"
    both = mc.evaluate_request(p_recs + fu_recs)
    if both.get("owed") or both.get("needs_card"):
        return False, "still_owed"
    return True, "followup_migration_passes"


def _pr_of(an: dict, project_id: str) -> str:
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    for p in (an.get(sg.GATE_KEY) or {}).get("prs") or []:
        if isinstance(p, dict) and p.get("project_id") == project_id:
            return str(p.get("url") or "")
    return ""


async def regate(parent: dict, *, ci_fetch: Optional[Callable] = None,
                 update_spec: Optional[Callable] = None, now: Optional[float] = None) -> str:
    """Re-run the parent's success gate after a blocker was cleared. Still blocked → record
    updated quietly; otherwise → awaiting_ci (the sweep finishes it on the normal path).
    gate-per-pr-ci on → success_gate.regate_spec (the per-PR CI rows are rewritten from
    the CURRENT heads and the PR drafts follow; sq-gate-recheck 2026-11-18)."""
    from v2.orchestration import success_gate as sg  # noqa: PLC0415
    if sg.per_pr_ci():
        return await sg.regate_spec(parent, ci_fetch=ci_fetch, update_spec=update_spec, now=now)
    if update_spec is None:
        from v2.spec import update_spec  # noqa: PLC0415
    now = time.time() if now is None else now
    an = _an(parent)
    rec = dict(an.get(sg.GATE_KEY) or {})
    prs = [{"url": p.get("url"), "project_id": p.get("project_id")}
           for p in rec.get("prs") or [] if isinstance(p, dict) and p.get("url")]
    if not prs or str(parent.get("state") or "") not in _FINISHED:
        return ""
    fetch = ci_fetch or sg.fetch_ci
    ci = {p["url"]: await fetch(p["url"]) for p in prs}
    v = sg.evaluate(prs=prs, builds=sg.builds_of(an), ci=ci, blockers=sg.blockers_of(an),
                    started_at=now, now=now, redgreen=an.get("redgreen"))
    if v["status"] == sg.BLOCKED:
        rec.update(reasons=v["reasons"][:12], checked_at=now, status=sg.BLOCKED)
        out = sg.BLOCKED
    else:
        rec.update(status=sg.AWAITING_CI, started_at=now, deadline=now + sg.ci_wait_s(),
                   checked_at=now, positive=False, reasons=v["reasons"][:12], verified_at=None)
        out = sg.AWAITING_CI
    update_spec(str(parent.get("id")), analysis={sg.GATE_KEY: rec})
    _log.info("followup_blocker.regated", spec_id=str(parent.get("id"))[:16], status=out,
              reasons=",".join(v["reasons"])[:200])
    return out


async def on_finalized(spec_id: str, *, get_spec: Optional[Callable] = None,
                       update_spec: Optional[Callable] = None, get_session: Optional[Callable] = None,
                       specs_for_session: Optional[Callable] = None,
                       ci_fetch: Optional[Callable] = None, at_finalize: bool = False) -> list:
    """A finished spec: if it is a same-PR follow-up, clear its parent's stale
    needs_migration blocker(s) and re-run the parent's gate. Returns [{parent, project_id,
    gate}]. Never raises."""
    out: list = []
    if not spec_id or not enabled():
        return out
    try:
        from v2 import migration_check as mc  # noqa: PLC0415
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        if get_session is None:
            from v2.orchestration.session_manager import get_session_by_id as get_session  # noqa: PLC0415
        if specs_for_session is None:
            from v2.spec import list_specs_for_session as specs_for_session  # noqa: PLC0415
        fu = get_spec(spec_id) or {}
        if not at_finalize and str(fu.get("state") or "") not in _FINISHED:
            return out   # (at finalize the records are final; the state is written just after)
        fu_data = _data(get_session(str(fu.get("session_id") or "")) or {})
        follow = fu_data.get("followup") if isinstance(fu_data.get("followup"), dict) else {}
        parent_sid = str(follow.get("parent_session_id") or "")
        same = {pid: p for pid, p in (follow.get("prs") or {}).items()
                if isinstance(p, dict) and p.get("mode") == "same_pr" and str(pid).startswith("proj_")}
        if not parent_sid or not same:
            return out
        fu_an = _an(fu)
        for row in specs_for_session(parent_sid) or []:
            parent = get_spec(str((row or {}).get("id") or "")) or {}
            p_an = _an(parent)
            changed = False
            for pid, p in same.items():
                ok, why = clears(p_an, fu_an, pid, parent_pr=_pr_of(p_an, pid),
                                 fu_pr=str(p.get("pr_url") or ""))
                if not ok:
                    _log.info("followup_blocker.kept", parent=str(parent.get("id"))[:16],
                              followup=spec_id[:16], project=pid[:20], why=why)
                    continue
                sg.clear_blocker(parent["id"], mc.NEEDS_MIGRATION, pid, update_spec=update_spec)
                migs = mc.evaluate_request(mc.records_of(fu_an, pid)).get("migrations") or []
                update_spec(parent["id"], analysis={REC_PREFIX + pid: {
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "by_spec": spec_id, "blocker": mc.NEEDS_MIGRATION, "migrations": migs[:4]}})
                _log.warning("followup_blocker.cleared", parent=str(parent["id"])[:16],
                             followup=spec_id[:16], project=pid[:20], migrations=migs[:4])
                out.append({"parent": parent["id"], "project_id": pid})
                changed = True
            if changed:
                gate = await regate(get_spec(parent["id"]) or parent, ci_fetch=ci_fetch,
                                    update_spec=update_spec)
                for o in out:
                    if o["parent"] == parent["id"]:
                        o["gate"] = gate
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_blocker.failed", spec_id=str(spec_id)[:16], error=type(e).__name__)
        return out


async def reconcile_once(*, fetch_ids: Optional[Callable] = None, **kw) -> list:
    """The deploy reconcile: once per worker process (inside the leader-locked success-gate
    sweep), every same-PR follow-up finished in the last 14 days. Idempotent."""
    if _RECONCILED["done"] or not enabled():
        return []
    _RECONCILED["done"] = True
    out: list = []
    try:
        if fetch_ids is None:
            import db  # noqa: PLC0415

            def fetch_ids():
                return [r["id"] for r in db.fetch_all(_SQL_RECENT) or []]
        for sid in fetch_ids() or []:
            out += await on_finalized(str(sid), **kw)
        _log.info("followup_blocker.reconciled", cleared=len(out),
                  parents=sorted({o["parent"] for o in out})[:10])
    except Exception as e:  # noqa: BLE001
        _log.warning("followup_blocker.reconcile_failed", error=type(e).__name__)
    return out
