"""initiatives/dead_review.py — the dead files on a "Goal N done?" card (2026-11-02).

Owner (Alex, Acme goal 1, decision 417): "⚠️ this goal isn't clean yet — 158 dead
lines" without saying WHICH files — and one of the two was a MediatR handler the
framework calls (initiatives/dead_conventions.convention_use now knows those). The card now
lists every dead file (path · lines · why + link) and offers:

  🗑️ احذفهم (خطوة تنظيف)  — the goal gets a follow-up cleanup step that deletes them
                             (same path as ✏️ في شي ناقص: gates.change → _add_followup)
  📌 مش ميت، خلّيه        — recorded on the project (epic_events 'dead_code_kept');
                             those files never count as dead in this project's hygiene
                             again; the SAME card is re-computed in place
                             (done_refresh.refresh) — nothing approved.
"""
from __future__ import annotations

from observability.logging import get_logger

log = get_logger(__name__)


def kept_dead(steps: list) -> set:
    """'repo:path' the owner marked «📌 مش ميت، خلّيه» anywhere in this project."""
    from initiatives import step_bounds  # noqa: PLC0415
    return {str(f).lower() for ev in step_bounds._events({s.get("epic_id") for s in steps}, step_bounds.EV_DEAD_KEPT)
            for f in ev.get("files") or []}


def record_kept(epic_id: int, files: list, *, user_id: str, decision_id: int) -> None:
    """«📌 مش ميت» — recorded on the project. Raises: the click never claims a save it
    didn't make."""
    import json  # noqa: PLC0415

    from initiatives import step_bounds  # noqa: PLC0415
    step_bounds._db().execute("INSERT INTO epic_events (epic_id, kind, data_json) VALUES (%s, %s, %s)",
                  (int(epic_id), step_bounds.EV_DEAD_KEPT, json.dumps(
                      {"files": [str(f) for f in files], "by": user_id,
                       "decision_id": int(decision_id)}, ensure_ascii=False)))


def listed(tenant_id: str, a: dict) -> list:
    """The dead files the card's decision lists ([] = none / not a waiting goal card)."""
    from initiatives import done_refresh, store  # noqa: PLC0415
    dec = store.get_decision(tenant_id, int(a.get("decision_id") or 0)) or {}
    if dec.get("decision_type") != "milestone_done" or dec.get("status") != "proposed":
        return []
    return [d for d in (done_refresh._body(dec).get("hygiene") or {}).get("dead") or []
            if d.get("repo") and d.get("file")]


def cleanup_note(dead: list) -> str:
    """PURE. The follow-up step's text (the executor reads it as the brief)."""
    if not dead:
        return ""
    files = "; ".join(f"{d['repo']}: {d['file']} ({d.get('lines')} lines — {d.get('why')})"
                      for d in dead)
    return ("Cleanup: delete the dead code this project added — " + files + ". Remove these "
            "files and their tests (only those that test them), and anything only they use; "
            "keep the build and the remaining tests green. (خطوة تنظيف: احذف الكود الميت)")[:2900]


async def keep(tenant_id: str, a: dict, user: dict, lang: str):
    """📌 مش ميت، خلّيه — record, then refresh the same card in place."""
    from chat import cards  # noqa: PLC0415
    from chat.actions import ClickResult  # noqa: PLC0415
    from initiatives import done_refresh, store  # noqa: PLC0415
    dead = listed(tenant_id, a)
    did = int(a.get("decision_id") or 0)
    dec = store.get_decision(tenant_id, did) or {}
    if not dead or not dec.get("feature_id"):
        return ClickResult(False, cards.superseded_line(lang), "invalid", ephemeral=True)
    files = [f"{d['repo']}:{d['file']}" for d in dead]
    record_kept(int(dec["feature_id"]), files, user_id=user["id"], decision_id=did)
    log.info("goal_dead_code_kept", tenant_id=tenant_id, initiative_id=a.get("initiative_id"),
             decision_id=did, files=len(files), user_id=user["id"])
    try:
        res = await done_refresh.refresh(tenant_id, did)
    except Exception as e:  # noqa: BLE001 — recorded already; the next refresh shows it
        log.warning("goal_dead_code_kept_refresh_failed", decision_id=did, error=str(e)[:200])
        res = {}
    ok = (res.get("after") or {}).get("ok")
    names = ", ".join(d["file"].rsplit("/", 1)[-1] for d in dead)[:300]
    tail = (cards.t(" The goal is clean now — ✅ Done works.", " الهدف نضيف هلّق — ✅ خلص بيمشي.",
                    lang) if ok else "")
    return ClickResult(True, cards.t(
        f"📌 Kept — {names} won't count as dead code in this project again. I updated the "
        "card." + tail,
        f"📌 خلّيناه — {names} ما رح ينحسب كود ميت بهالمشروع بعد هيك. حدّثت البطاقة." + tail,
        lang), "kept", ephemeral=True)
