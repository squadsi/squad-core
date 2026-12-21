"""initiatives/step_bounds_recheck.py — Squad re-runs its OWN bounds check on an open
bounds card (2026-11-02, owner: the «extend the existing endpoint» card was a false
positive). Split from step_bounds.py (god-module ratchet); step_bounds keeps thin wrappers.
Reads only what Squad already reads (the PR diff via constraints.pr_changes) — never the
customer's code by hand."""
from __future__ import annotations

import re
from typing import Optional

from initiatives import step_bounds as sb


def card_ctx(tenant_id: str, es: dict, ini: Optional[dict] = None) -> tuple:
    """(project name, goal number) for the card's context line. Never raises."""
    try:
        from initiatives import plan_store, store  # noqa: PLC0415
        iid = (ini or {}).get("id") or es.get("initiative_id") or ""
        ini = ini or (store.get(tenant_id, iid) if iid else None) or {}
        goal = None
        if es.get("phase_id") and iid:
            goal = next((m.get("n") for m in plan_store.tree(tenant_id, iid) or []
                         if int(m.get("id") or 0) == int(es["phase_id"])), None)
        return str(ini.get("name") or ""), goal
    except Exception as e:  # noqa: BLE001 — the card goes out without it
        sb.log.debug("step_bounds_card_ctx_failed", error=str(e)[:160])
        return "", None


def card_for_decision(tenant_id: str, dec: dict, lang: str) -> str:
    """Today's text of an open bounds card, rebuilt from its stored facts (the
    violations, or the re-check that cleared it). '' = not a bounds card."""
    from initiatives import plan_store  # noqa: PLC0415
    snap = dec.get("raci_snapshot") or {}
    hold = snap.get(sb.SNAP_KEY) if isinstance(snap, dict) else None
    if not isinstance(hold, dict) or dec.get("subject_kind") != "epic_spec":
        return ""
    es = plan_store.epic_spec(tenant_id, int(dec.get("subject_key") or 0)) or {}
    if not es:
        return ""
    proj, goal = card_ctx(tenant_id, es)
    rc = hold.get("recheck") or {}
    title = str(es.get("title") or "")
    if rc.get("ok"):
        en, ar = sb.cleared_card(title, rc.get("files") or [], project=proj, goal=goal)
    else:
        viol = rc.get("violations") or hold.get("violations") or []
        if not viol:
            return ""
        en, ar = sb.bounds_card(title, viol, project=proj, goal=goal)
    return ar if (lang or "en").startswith("ar") else en


def _strip_fix(brief: str) -> str:
    """The brief without the FIX REQUIRED block constraints.block_step appended."""
    return re.split(r"\n\nFIX REQUIRED — ", brief or "", maxsplit=1)[0]


async def recheck(tenant_id: str, decision_id: int, *, fetch=None, send: bool = True) -> dict:
    """2026-11-02: re-run Squad's OWN bounds check (sb.check_step — the PR diff Squad reads
    through constraints.pr_changes; nobody opens the customer's code) for an OPEN bounds
    card. Passes now → the step is no longer blocked (recorded as checked), the card is
    re-written in place as «✅ إعادة الفحص: الخطوة سليمة» with ONE button (the owner's
    question is closed only by the owner — alembic 105). Still failing → the card is
    re-written with today's reasons. {decision_id, verdict: pass|fail|unverified|skipped}."""
    import asyncio  # noqa: PLC0415

    from initiatives import plan_store, store  # noqa: PLC0415
    out: dict = {"decision_id": int(decision_id), "verdict": "skipped"}
    dec = store.get_decision(tenant_id, int(decision_id)) or {}
    snap = dec.get("raci_snapshot") or {}
    hold = snap.get(sb.SNAP_KEY) if isinstance(snap, dict) else None
    if dec.get("status") != "proposed" or not isinstance(hold, dict) or \
            dec.get("subject_kind") != "epic_spec":
        out["why"] = "not an open bounds card"
        return out
    es = plan_store.epic_spec(tenant_id, int(dec.get("subject_key") or 0)) or {}
    if not es:
        out["why"] = "step gone"
        return out
    iid = es.get("initiative_id") or dec.get("initiative_id") or ""
    steps = [s for m in plan_store.tree(tenant_id, iid) or [] for s in m.get("specs") or []]
    me = next((s for s in steps if int(s["id"]) == int(es["id"])), None) or es
    me = {**me, "initiative_id": iid, "pr_urls": list(me.get("pr_urls") or hold.get("prs") or [])}
    from initiatives import constraints  # noqa: PLC0415
    base = fetch or (lambda u: constraints.pr_changes(tenant_id, u))
    seen: dict = {}

    def fetch_once(u: str):
        if u not in seen:
            seen[u] = base(u)
        return seen[u]
    res = await asyncio.to_thread(sb.check_step, tenant_id, me, steps, fetch=fetch_once)
    out.update(epic_spec=int(es["id"]), step=str(es.get("title") or "")[:200],
               violations=[{k: v.get(k) for k in ("check", "en", "pr")} for v in res["violations"]],
               extends=sb.extends_existing(me))
    if not res["checked"] and not res["violations"]:
        out["verdict"] = "unverified"
        return out
    ok = not res["violations"]
    from datetime import datetime, timezone  # noqa: PLC0415
    rc = {"ok": ok, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
          "violations": res["violations"][:10]}
    if ok:
        files: list = []
        for u in me["pr_urls"]:
            files += [c["file"] for c in sb.endpoint_changes(fetch_once(u) or [])]
        rc["files"] = files[:6]
        plan_store.event(es["epic_id"], sb.EV_CHECKED, {
            "epic_spec": int(es["id"]), "prs": sorted(me["pr_urls"]), "violations": [],
            "recheck": int(decision_id)})
        sb._db().execute("UPDATE epic_specs SET status = 'pr_open', brief = %s, updated_at = now() "
                      "WHERE id = %s AND status = 'blocked'",
                      (_strip_fix(es.get("brief") or ""), int(es["id"])))
    store.update_snapshot(tenant_id, int(decision_id), {sb.SNAP_KEY: {**hold, "recheck": rc}})
    out["verdict"] = "pass" if ok else "fail"
    if send:
        from chat import actions  # noqa: PLC0415
        rows = await actions.relayout_open(tenant_id, decision_id=int(decision_id))
        out["cards"] = sum(int(r.get("copies") or 0) for r in rows)
        out["card"] = next((r.get("after") for r in rows if (r.get("lang") or "").startswith("ar")),
                           rows[0].get("after") if rows else "")
    sb.log.info("project_bounds_rechecked", tenant_id=tenant_id, decision_id=int(decision_id),
             epic_spec=int(es["id"]), verdict=out["verdict"], cards=out.get("cards"),
             extends=out["extends"])
    return out


async def recheck_open(tenant_id: str = "", *, send: bool = True) -> list:
    """Every OPEN bounds card whose finding was «no endpoint in the PR» (the check fixed
    2026-11-02) — Squad re-runs its own check once."""
    from initiatives import store  # noqa: PLC0415
    out = []
    for row in store.open_questions_with(sb.SNAP_KEY, tenant_id=tenant_id, subject_kind="epic_spec"):
        hold = (store._load(row.get("raci_snapshot")) or {}).get(sb.SNAP_KEY) or {}
        if not any(v.get("check") == "missing" for v in hold.get("violations") or []):
            continue
        if (hold.get("recheck") or {}).get("ok"):
            continue
        try:
            out.append(await recheck(row["tenant_id"], int(row["id"]), send=send))
        except Exception as e:  # noqa: BLE001 — one card never blocks the others
            sb.log.warning("project_bounds_recheck_failed", decision_id=row.get("id"),
                        error=str(e)[:200])
    return out
