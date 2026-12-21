"""initiatives/done_refresh.py — the "Goal N done?" card text, and its in-place refresh.

2026-11-01 (owner): the goal-1 card of Acme said "this goal isn't
clean yet — 21 open Squad PR(s) not linked to a live step" about old PRs from
June–October that have nothing to do with the project. The cleanliness check
now counts only the project's own PRs or PRs touching the goal's files
(step_bounds.zombies); a waiting card is RE-WRITTEN on the same message with
the recomputed hygiene (refresh) — same decision, nothing approved, the
escalation timers untouched. It also runs after a stray PR is closed from the
triage card (initiatives/pr_triage.py).

gates.done_texts is the one place the card text is built (ensure_done + refresh).
"""
from __future__ import annotations

import asyncio
import json
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)


def texts(ini: dict, m: dict, *, run_on: bool, run: Optional[dict], hy: dict) -> dict:
    """{en, ar, card_en, card_ar} of the goal-done question (gates.done_texts)."""
    from initiatives import gates  # noqa: PLC0415
    en, ar, cen, car = gates.done_texts(ini, m, run_on=run_on, run=run, hy=hy)
    return {"en": en, "ar": ar, "card_en": cen, "card_ar": car}


def hygiene_body(hy: dict) -> dict:
    """The decision body's hygiene block (what confirm_done checks)."""
    if not hy.get("report"):
        return {}
    rep = hy["report"]
    return {**(hy.get("verdict") or {}), "zombies": [z["url"] for z in rep["zombies"]][:20],
            "duplicates": [{"system": d["system"], "clients": [c["class"] for c in d["clients"]]}
                           for d in rep["duplicates"]][:10],
            "dead_files": len(rep["dead"]),
            # 2026-11-02: the listed files themselves (🗑️ احذفهم / 📌 مش ميت act on them)
            "dead": [{k: d.get(k) for k in ("repo", "file", "lines", "why")}
                     for d in rep["dead"]][:30]}


def _body(dec: dict) -> dict:
    b = dec.get("body")
    if isinstance(b, str):
        try:
            b = json.loads(b)
        except ValueError as e:
            log.debug("goal_done_body_not_json", error=str(e)[:80])
            return {}
    return dict(b) if isinstance(b, dict) else {}


async def refresh(tenant_id: str, decision_id: int, *, send: bool = True, jev=None) -> dict:
    """Recompute the hygiene (+ Jev's verdict) of a WAITING goal-done decision and
    re-write its open cards in place. Nothing is approved / sent anew."""
    from chat import actions, cards, repo  # noqa: PLC0415
    from initiatives import gates, goal_run, notify, plan_store, step_bounds, store  # noqa: PLC0415
    dec = store.get_decision(tenant_id, int(decision_id)) or {}
    if dec.get("decision_type") != "milestone_done" or dec.get("status") != "proposed":
        return {"skipped": "not_waiting"}
    iid = dec.get("initiative_id") or ""
    ini = store.get(tenant_id, iid)
    ms = plan_store.tree(tenant_id, iid) if ini else []
    m = next((x for x in ms if int(x["id"]) == int(dec.get("milestone_id") or 0)), None)
    if not ini or not m:
        return {"skipped": "no_goal"}
    run_on = goal_run.enabled()
    run = goal_run.latest(m) if run_on else None
    before = (_body(dec).get("hygiene") or {})
    hy = await step_bounds.goal_hygiene(tenant_id, ini, m, ms)
    if not hy.get("report"):
        return {"skipped": "hygiene_unavailable"}
    verdict = await asyncio.to_thread(gates.judge_done, tenant_id, iid, m, jev, run, hy)
    newb = {**_body(dec), "hygiene": hygiene_body(hy)}
    out = {"decision_id": int(decision_id), "before": {k: before.get(k) for k in ("ok", "reasons")},
           "after": {k: newb["hygiene"].get(k) for k in ("ok", "reasons")},
           "zombies": newb["hygiene"].get("zombies") or [], "jev": verdict.get("verdict"),
           "cards": 0}
    if not send:
        return out
    from security.secret_redactor import redact_obj  # noqa: PLC0415
    store._db().execute(
        "UPDATE decision_log SET body = %s, jev_verdict = %s, jev_confidence = %s, "
        "updated_at = now() WHERE id = %s AND tenant_id = %s AND status = 'proposed'",
        (json.dumps(redact_obj(newb), ensure_ascii=False), verdict.get("verdict"),
         verdict.get("confidence"), int(decision_id), tenant_id))
    tx = texts(ini, m, run_on=run_on, run=run, hy=hy)
    en, ar, card, _g = notify._guided(tenant_id, iid, tx["en"], tx["ar"],
                                      {"en": tx["card_en"], "ar": tx["card_ar"]})
    snap = dec.get("raci_snapshot") or {}
    if isinstance(snap.get("gate_msg"), dict):      # queued behind a question: its turn shows it
        store.update_snapshot(tenant_id, int(decision_id), {"gate_msg": {
            **snap["gate_msg"], "en": tx["en"], "ar": tx["ar"], "card_en": tx["card_en"],
            "card_ar": tx["card_ar"]}})
    for a in repo.open_for_decision(tenant_id, int(decision_id)):
        if a.get("kind") == "consult":
            continue
        alang = (a.get("subject_json") or {}).get("lang") or "en"
        text = (card or {}).get("ar" if alang.startswith("ar") else "en") or (
            ar if alang.startswith("ar") else en)
        c = cards.build(a.get("kind") or "milestone_done", text, iid=iid, did=int(decision_id),
                        lang=alang)
        if c is None or not repo.refresh_card(a["id"], body=c.text, options=c.options(),
                                              footer=c.footer):
            continue
        out["cards"] += await actions.update_copies(tenant_id, [repo.get_action(a["id"]) or a],
                                                    status="")
    log.info("goal_done_card_refreshed", tenant_id=tenant_id, initiative_id=iid,
             decision_id=int(decision_id), ok_before=before.get("ok"),
             ok_after=newb["hygiene"].get("ok"), zombies=len(out["zombies"]), cards=out["cards"],
             jev=verdict.get("verdict"), actor="system")
    return out


async def refresh_open(tenant_id: str) -> list:
    """Every waiting goal-done card of the workspace whose hygiene was not clean."""
    rows = await asyncio.to_thread(
        __import__("db").fetch_all,
        "SELECT id, body FROM decision_log WHERE tenant_id = %s AND decision_type = "
        "'milestone_done' AND status = 'proposed'", (tenant_id,)) or []
    out = []
    for r in rows:
        if (_body(r).get("hygiene") or {}).get("ok") is False:
            try:
                out.append(await refresh(tenant_id, int(r["id"])))
            except Exception as e:  # noqa: BLE001 — one card never blocks the others
                log.warning("goal_done_card_refresh_failed", decision_id=r.get("id"),
                            error=str(e)[:200])
    return out
