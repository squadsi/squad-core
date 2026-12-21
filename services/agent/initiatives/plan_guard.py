"""initiatives/plan_guard.py — one plan at a time.

Owner audit 2026-10-29 (Acme Funnels forensics §1.3 / §5.2): after three
pause / change / resume rounds (19:20:45–19:22:16) Squad ran THREE plan drafts at
once — #193 19:22:28, #196 19:22:35, #198 19:22:57 — each one superseding or
withdrawing the previous one ("drafted before the architecture answers"), the owner
never saw any of them, and #199 was approved 2 min 14 s after it was drafted.

The rules (every plan draft job goes through admit / done):

  * single flight   one draft per project at a time (a lease in
                    charter_json.plan_guard.running, CAS, 15 min expiry). A request
                    that arrives while a draft runs is COALESCED: kept once (notes
                    merged) and run right after — only if it was asked AFTER the
                    running draft started (otherwise that draft already covers it).
  * covered         an automatic request asked before the newest draft was
                    written is skipped (that draft already saw everything).
  * redraft only    the first plan, an explicit owner request (trigger 'owner':
                    /project plan, ✏️ change, 🔄 retry, replan, «رجّع …» on the diff
                    card) or a validation failure / answered questions ('answers').
  * rate limit      automatic redrafts ('auto' / 'answers') at most one per
                    MIN_GAP_S and MAX_PER_HOUR per hour — the rest are deferred
                    (re-queued), never dropped; the owner's own requests are not
                    rate-limited (still single flight).
  * never silent    every withdrawal keeps its reason in decision_log.outcome
                    ("withdrawn by system: …") and the NEXT plan card / diff card
                    says how many drafts were withdrawn and why
                    (plan_diff.withdrawn_lines). propose_plan no longer supersedes
                    an older draft without a reason.

Env: SQ_PLAN_MIN_GAP_S (60), SQ_PLAN_MAX_PER_HOUR (4), SQ_PLAN_LEASE_S (900).
PURE decide() is unit-tested; DB helpers never raise (fail open = run).
"""
from __future__ import annotations

import os
import time
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

STATE_KEY = "plan_guard"
OWNER_KEYS = ("retry:", "change:", "replan:", "kind_switch:", "keep:", "owner:")
ANSWER_KEYS = ("arch:", "arch-kickoff:", "start:", "deferred:")


def _int_env(name: str, default: int) -> int:
    try:
        return int((os.getenv(name) or "").strip() or default)
    except ValueError:
        log.warning("project_plan_guard_env_invalid", key=name)
        return default


def min_gap_s() -> int:
    return _int_env("SQ_PLAN_MIN_GAP_S", 60)


def max_per_hour() -> int:
    return _int_env("SQ_PLAN_MAX_PER_HOUR", 4)


def lease_s() -> int:
    return _int_env("SQ_PLAN_LEASE_S", 900)


def trigger_of(key: str, explicit: str = "") -> str:
    """owner | answers | auto from the job key (explicit wins). PURE."""
    if explicit in ("owner", "answers", "auto"):
        return explicit
    k = key or ""
    if k.startswith(OWNER_KEYS):
        return "owner"
    if k.startswith(ANSWER_KEYS):
        return "answers"
    return "auto"


def decide(*, now: float, trigger: str, asked_at: float, running: Optional[dict],
           drafts: list, lease: float = 900, gap: float = 60, per_hour: int = 4) -> dict:
    """PURE. drafts = created_at epochs of this project's plan drafts (any status).
    → {action: run | coalesce | skip | defer, delay, why}."""
    if running and now - float(running.get("at") or 0) < lease:
        return {"action": "coalesce", "delay": 0, "why": "a draft is running"}
    last = max(drafts) if drafts else 0.0
    if trigger != "owner" and last and asked_at and last >= asked_at:
        return {"action": "skip", "delay": 0, "why": "a newer draft already covers it"}
    if trigger == "owner" or not drafts:
        return {"action": "run", "delay": 0, "why": trigger if drafts else "first plan"}
    if now - last < gap:
        return {"action": "defer", "delay": round(gap - (now - last), 1), "why": "min gap"}
    recent = sorted(t for t in drafts if now - t < 3600)
    if len(recent) >= per_hour:
        return {"action": "defer", "delay": round(3600 - (now - recent[0]) + 1, 1),
                "why": "hourly cap"}
    return {"action": "run", "delay": 0, "why": trigger}


# ── DB (never raise) ─────────────────────────────────────────────────────

def _db():
    from initiatives import store  # noqa: PLC0415
    return store._db()


def _json(v):
    from psycopg2.extras import Json  # noqa: PLC0415
    return Json(v)


def _load(v):
    from initiatives import store  # noqa: PLC0415
    return store._load(v)


def draft_times(tenant_id: str, iid: str) -> list:
    rows = _db().fetch_all(
        "SELECT EXTRACT(EPOCH FROM created_at) AS t FROM decision_log WHERE tenant_id = %s AND "
        "initiative_id = %s AND decision_type = 'plan_approval' ORDER BY id", (tenant_id, iid))
    return [float(r["t"]) for r in rows or [] if r.get("t") is not None]


def _guard(cur, tenant_id: str, iid: str) -> dict:
    cur.execute("SELECT charter_json->'plan_guard' AS g FROM initiatives WHERE id = %s AND "
                "tenant_id = %s FOR UPDATE", (iid, tenant_id))
    row = cur.fetchone() or {}
    g = _load(row.get("g")) if row else {}
    return dict(g) if isinstance(g, dict) else {}


def _put(cur, tenant_id: str, iid: str, g: dict) -> None:
    cur.execute("UPDATE initiatives SET charter_json = jsonb_set(COALESCE(charter_json, "
                "'{}'::jsonb), '{plan_guard}', %s, true) WHERE id = %s AND tenant_id = %s",
                (_json(g), iid, tenant_id))


def admit(tenant_id: str, iid: str, payload: dict, *, job_id: str = "") -> dict:
    """The plan job asks to draft. {action, delay, why}. run = the lease is taken
    (call done() after). Fail open: on a DB error the draft runs."""
    now = time.time()
    trig = trigger_of(str(payload.get("key") or ""), str(payload.get("trigger") or ""))
    asked = float(payload.get("asked_at") or 0)
    try:
        drafts = draft_times(tenant_id, iid)
        with _db().get_cursor() as cur:
            g = _guard(cur, tenant_id, iid)
            d = decide(now=now, trigger=trig, asked_at=asked, running=g.get("running"),
                       drafts=drafts, lease=lease_s(), gap=min_gap_s(), per_hour=max_per_hour())
            if d["action"] == "run":
                g["running"] = {"at": now, "job": job_id, "trigger": trig}
                g.pop("deferred", None)
            elif d["action"] == "coalesce":
                ag = dict(g.get("again") or {})
                note = " ".join(x for x in (ag.get("note") or "", payload.get("note") or "")
                                if x)[:2000]
                ag.update(note=note, asked_at=max(float(ag.get("asked_at") or 0), asked or now),
                          requested_by=payload.get("requested_by") or ag.get("requested_by")
                          or "squad",
                          trigger="owner" if "owner" in (trig, ag.get("trigger")) else trig,
                          n=int(ag.get("n") or 0) + 1)
                g["again"] = ag
            elif d["action"] == "defer":
                g["deferred"] = {"until": now + d["delay"], "why": d["why"], "trigger": trig}
            _put(cur, tenant_id, iid, g)
        log.info("project_plan_guard", tenant_id=tenant_id, initiative_id=iid, trigger=trig,
                 action=d["action"], why=d["why"], delay=d["delay"], drafts=len(drafts))
        if d["action"] == "defer" and d["why"] == "hourly cap":
            log.warning("project_plan_rate_limited", tenant_id=tenant_id, initiative_id=iid,
                        drafts_last_hour=sum(1 for t in drafts if now - t < 3600))
        return {**d, "trigger": trig}
    except Exception as e:
        log.warning("project_plan_guard_failed", initiative_id=iid, error=str(e)[:300])
        return {"action": "run", "delay": 0, "why": "guard unavailable", "trigger": trig,
                "unguarded": True}


def done(tenant_id: str, iid: str, started_at: float) -> Optional[dict]:
    """Release the lease; a coalesced request asked AFTER this draft started is
    returned (the caller queues it once). Never raises."""
    try:
        with _db().get_cursor() as cur:
            g = _guard(cur, tenant_id, iid)
            again = g.pop("again", None)
            g.pop("running", None)
            _put(cur, tenant_id, iid, g)
        if again and float(again.get("asked_at") or 0) > float(started_at or 0):
            return again
        if again:
            log.info("project_plan_coalesced", tenant_id=tenant_id, initiative_id=iid,
                     requests=again.get("n"))
        return None
    except Exception as e:
        log.warning("project_plan_guard_release_failed", initiative_id=iid, error=str(e)[:200])
        return None


def withdrawn_since_shown(tenant_id: str, iid: str, before_id: int) -> list:
    """Drafts withdrawn after the last plan the owner saw / approved (for the next
    card). [{id, at, reason}]. Never raises."""
    try:
        from initiatives import plan_diff  # noqa: PLC0415
        base = plan_diff.baseline_from(plan_diff.plan_rows(tenant_id, iid), before_id)
        return [{"id": b["id"], "at": b["at"], "reason": b["reason"]} for b in base
                if b["kind"] == "withdrawn"]
    except Exception as e:
        log.debug("project_plan_withdrawn_read_failed", error=str(e)[:160])
        return []
