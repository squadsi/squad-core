"""initiatives/attach.py — Projects Phase 3d: the spec attach seam (R2.6).

Any NEW spec in a tenant with active projects (status planning / executing)
gets a durable job "initiative.attach_check": Jev (decision type
spec_assignment, seam "attach.spec", choice) is asked which project / feature
/ next goal the spec belongs to — or none — with evidence (the request text,
the candidates' outcomes, code-map overlap of the files the request names).

Shadow-first: Jev only SUGGESTS. A suggestion (verdict ≠ none, confidence ≥
0.5) is logged as a PROPOSED decision (decision_type 'spec_attach', subject
= the spec) and the project's A is told (notify, flag-gated: shadow = opted
users only) with the one-line command to attach it: /project attach <id>
<spec ref> [goal #]. NEVER auto-attached in shadow (the ≥ 0.85 announced
auto-attach of R2.6 waits for enforce, Phase 4).

Specs created by a project itself (epic sessions, or already carrying an
initiative_id) are skipped. Hot path cost: one flag read + one enqueue.
"""
from __future__ import annotations

import asyncio
import re
from typing import Any, Optional

from initiatives import flag
from observability.logging import get_logger

log = get_logger(__name__)

JOB_TYPE = "initiative.attach_check"
SEAM = "attach.spec"
DECISION_TYPE = "spec_attach"
ACTIVE = ("planning", "executing")
_PATH = re.compile(r"[\w./-]+\.[a-zA-Z]{1,5}\b")


def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


# ── hot-path hook (never raises) ─────────────────────────────────────────

def schedule_for_spec(row: Optional[dict]) -> Optional[dict]:
    try:
        if not row or not row.get("id"):
            return None
        tenant_id = (row.get("tenant_id") or "").strip()
        if not tenant_id or not flag.is_active(tenant_id):
            return None
        if row.get("initiative_id") or str(row.get("phone") or "").startswith("epic:") \
                or (row.get("channel") or "") == "epic":
            return None
        from job_queue import durable as dq  # noqa: PLC0415
        return dq.enqueue(JOB_TYPE, {"tenant_id": tenant_id, "spec_id": row["id"]},
                          idempotency_key=f"{JOB_TYPE}:{row['id']}", tenant_id=tenant_id,
                          max_attempts=2)
    except Exception as e:
        log.warning("attach_schedule_failed", error=str(e)[:300])
        return None


# ── candidates + evidence (pure helpers) ─────────────────────────────────

def candidates(projects: list[dict], milestones: list[dict]) -> dict:
    """{key: (label, target)} — one per project's next/active goal (or the
    project itself while planning) + 'none'."""
    out: dict = {}
    by_ini: dict = {}
    for m in milestones:
        by_ini.setdefault(m["initiative_id"], []).append(m)
    for p in projects:
        ms = [m for m in by_ini.get(p["id"], []) if m.get("status") != "complete"]
        if ms:
            for m in ms[:3]:
                key = f"m{m['id']}"
                out[key] = (f"Project '{p['name']}' — goal: {m.get('outcome') or m.get('title')}",
                            {"initiative_id": p["id"], "feature_id": m["epic_id"],
                             "milestone_id": m["id"]})
        else:
            out[f"p_{p['id']}"] = (f"Project '{p['name']}' — {p.get('goal') or ''}"[:300],
                                   {"initiative_id": p["id"]})
    out["none"] = ("None of these — an unrelated request", None)
    return out


def mentioned_paths(text: str) -> list[str]:
    return sorted({m.group(0).lstrip("./") for m in _PATH.finditer(text or "")})[:30]


def evidence(text: str, cands: dict, overlap: dict) -> list:
    ev = [f"request: {(text or '')[:800]}"]
    for k, (label, _t) in cands.items():
        if k == "none":
            continue
        n = overlap.get(k) or 0
        ev.append(f"{k}: {label}" + (f" (request names {n} file(s) of this project's code)"
                                     if n else ""))
    return ev


# ── job ───────────────────────────────────────────────────────────────────

def _load(tenant_id: str, spec_id: str) -> tuple:
    spec = _db().fetch_one("SELECT id, tenant_id, user_message, initiative_id, ref_code, phone, "
                           "channel FROM specs WHERE id = %s AND tenant_id = %s",
                           (spec_id, tenant_id))
    projects = _db().fetch_all("SELECT id, name, goal, status FROM initiatives WHERE "
                               "tenant_id = %s AND status = ANY(%s) AND archived_at IS NULL ORDER BY id",
                               (tenant_id, list(ACTIVE)))
    ms = []
    if projects:
        ms = _db().fetch_all(
            "SELECT p.id, p.epic_id, p.title, p.outcome, p.status, e.initiative_id "
            "FROM epic_phases p JOIN epics e ON e.id = p.epic_id WHERE e.tenant_id = %s "
            "AND e.initiative_id = ANY(%s) ORDER BY e.id, p.order_idx",
            (tenant_id, [p["id"] for p in projects]))
    return spec, projects, ms


def _overlap(tenant_id: str, cands: dict, paths: list[str]) -> dict:
    if not paths:
        return {}
    bases = sorted({p.rsplit("/", 1)[-1] for p in paths})
    rows = _db().fetch_all(
        "SELECT initiative_id, count(*) AS n FROM initiative_code_links WHERE tenant_id = %s "
        "AND status <> 'rejected' AND (file_path = ANY(%s) OR reverse(split_part(reverse("
        "file_path), '/', 1)) = ANY(%s)) GROUP BY initiative_id", (tenant_id, paths, bases))
    per_ini = {r["initiative_id"]: int(r["n"]) for r in rows}
    return {k: per_ini.get((t or {}).get("initiative_id"), 0) for k, (_l, t) in cands.items()
            if t}


async def check(tenant_id: str, spec_id: str, *, jev=None, send: bool = True) -> dict:
    """One attach check. Never raises."""
    out: dict[str, Any] = {"outcome": "skipped"}
    try:
        if not flag.is_active(tenant_id):
            return out
        spec, projects, ms = await asyncio.to_thread(_load, tenant_id, spec_id)
        if not spec or spec.get("initiative_id") or not projects:
            out["outcome"] = "no_candidates" if spec else "no_spec"
            return out
        cands = candidates(projects, ms)
        text = spec.get("user_message") or ""
        ov = await asyncio.to_thread(_overlap, tenant_id, cands, mentioned_paths(text))
        res = await asyncio.to_thread(ask_jev, tenant_id, spec_id, text, cands, ov, jev)
        verdict, conf = res.get("verdict") or "", float(res.get("confidence") or 0)
        out.update(outcome="none", verdict=verdict, confidence=conf, jev=res.get("outcome"))
        target = (cands.get(verdict) or (None, None))[1]
        if not target or conf < 0.5 or res.get("outcome") not in ("confident", "abstain"):
            log.info("attach_no_suggestion", tenant_id=tenant_id, spec_id=spec_id,
                     verdict=verdict, confidence=conf)
            return out
        out.update(await suggest(tenant_id, spec, target, cands[verdict][0], res, send=send))
    except Exception as e:
        log.warning("attach_check_failed", tenant_id=tenant_id, spec_id=spec_id,
                    error=str(e)[:300])
        out["outcome"] = "error"
    return out


def ask_jev(tenant_id: str, spec_id: str, text: str, cands: dict, ov: dict, jev=None) -> dict:
    if jev is None:
        from v2 import jev  # noqa: PLC0415
    return jev.decide("spec_assignment", f"A customer request became a spec:\n{text[:1500]}",
                      evidence(text, cands, ov), kind="choice",
                      criteria={k: v[0] for k, v in cands.items()}, tenant_id=tenant_id,
                      seam=SEAM, spec_id=spec_id, timeout=8.0,
                      question=("Which project goal does this request belong to? Pick 'none' "
                                "unless the request clearly serves that goal."))


async def suggest(tenant_id: str, spec: dict, target: dict, label: str, res: dict, *,
                  send: bool = True) -> dict:
    """PROPOSED spec_attach decision + a note to the project's A (never attaches)."""
    from initiatives import notify, plan_store, raci, store  # noqa: PLC0415
    iid = target["initiative_id"]
    exists = _db().fetch_one(
        "SELECT id FROM decision_log WHERE tenant_id = %s AND initiative_id = %s AND "
        "decision_type = %s AND subject_kind = 'spec' AND subject_key = %s LIMIT 1",
        (tenant_id, iid, DECISION_TYPE, spec["id"]))
    if exists:
        return {"outcome": "already_suggested", "decision_id": exists["id"]}
    cell = store.resolve_cell(tenant_id, "initiative", iid, "plan_approval")
    snap = raci.snapshot(cell, level="initiative", scope_id=iid, decision_type="plan_approval")
    ref = spec.get("ref_code") or spec["id"]
    with _db().get_cursor() as cur:
        did = plan_store.insert_decision(
            cur, tenant_id=tenant_id, initiative_id=iid, decision_type=DECISION_TYPE,
            level="milestone" if target.get("milestone_id") else "initiative",
            feature_id=target.get("feature_id"), milestone_id=target.get("milestone_id"),
            title=f"Spec {ref} may belong here: {label}"[:300], body=target,
            source="attach:jev", snapshot=snap,
            jev={"verdict": res.get("verdict"), "confidence": res.get("confidence"),
                 "evidence": res.get("evidence")},
            subject_kind="spec", subject_key=spec["id"])
    out = {"outcome": "suggested", "decision_id": did, "initiative_id": iid}
    if send:
        ini = store.get(tenant_id, iid) or {}
        name = ini.get("name") or iid
        goal = f" {target['milestone_id']}" if target.get("milestone_id") else ""
        r = await notify.send(
            tenant_id, store.get_user(cell.get("A") or "", tenant_id),
            f"Project '{name}': a new request ({ref}) looks like part of it — {label}. "
            f"Attach it? /project attach {iid} {ref}{goal}",
            f"مشروع «{name}»: في طلب جديد ({ref}) شكله جزء منه — {label}. "
            f"بدك نربطه؟ /project attach {iid} {ref}{goal}",
            kind="attach_suggestion", initiative_id=iid,
            tech_suffix=f"decision #{did} · Jev {res.get('verdict')} {res.get('confidence')}")
        store.update_snapshot(tenant_id, did, {"asked": notify.record(r)})
    log.info("attach_suggested", tenant_id=tenant_id, spec_id=spec["id"], initiative_id=iid,
             decision_id=did, confidence=res.get("confidence"))
    return out


def attach(*, tenant_id: str, initiative_id: str, spec_ref: str, user_id: str,
           milestone_id: Optional[int] = None) -> dict:
    """The A attaches a spec (by id or ref code) to the project (+ goal)."""
    from initiatives import plan_store, store  # noqa: PLC0415
    spec = _db().fetch_one("SELECT id, initiative_id FROM specs WHERE tenant_id = %s AND "
                           "(id = %s OR upper(ref_code) = upper(%s)) LIMIT 1",
                           (tenant_id, spec_ref, spec_ref))
    if not spec:
        raise store.StoreError("spec not found")
    if not store.may_decide({"raci_snapshot": {"A": store.resolve_cell(
            tenant_id, "initiative", initiative_id, "plan_approval").get("A")}}, user_id):
        raise store.StoreError("not_accountable")
    feature_id = None
    if milestone_id:
        row = _db().fetch_one(
            "SELECT p.epic_id FROM epic_phases p JOIN epics e ON e.id = p.epic_id WHERE "
            "p.id = %s AND e.tenant_id = %s AND e.initiative_id = %s",
            (int(milestone_id), tenant_id, initiative_id))
        if not row:
            raise store.StoreError("that goal is not part of this project")
        feature_id = int(row["epic_id"])
    _db().execute("UPDATE specs SET initiative_id = %s, feature_id = %s, milestone_id = %s "
                  "WHERE id = %s AND tenant_id = %s",
                  (initiative_id, feature_id, milestone_id, spec["id"], tenant_id))
    with _db().get_cursor() as cur:
        cur.execute("UPDATE decision_log SET status = 'active', decided_by = %s, "
                    "decided_at = now(), outcome = 'attached by A', updated_at = now() "
                    "WHERE tenant_id = %s AND initiative_id = %s AND decision_type = %s AND "
                    "subject_kind = 'spec' AND subject_key = %s AND status = 'proposed'",
                    (user_id, tenant_id, initiative_id, DECISION_TYPE, spec["id"]))
        if not cur.rowcount:
            plan_store.insert_decision(
                cur, tenant_id=tenant_id, initiative_id=initiative_id,
                decision_type=DECISION_TYPE, title=f"Spec {spec_ref} attached",
                body={"milestone_id": milestone_id}, source="attach:manual",
                snapshot={"A": user_id}, status="active", decided_by=user_id,
                outcome="attached by A", subject_kind="spec", subject_key=spec["id"])
    log.info("spec_attached", tenant_id=tenant_id, initiative_id=initiative_id,
             spec_id=spec["id"], milestone_id=milestone_id)
    return {"spec_id": spec["id"], "milestone_id": milestone_id, "feature_id": feature_id}


async def run(job: dict, ctx) -> None:
    p = dict(getattr(ctx, "payload", None) or job.get("payload") or {})
    res = await check((p.get("tenant_id") or "").strip(), (p.get("spec_id") or "").strip())
    log.info("attach_check_done", job=job.get("id"), outcome=res.get("outcome"))
