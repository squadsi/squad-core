"""initiatives/escalation.py — unanswered A question → next level (R8.6).

A durable-queue job (job_queue/durable.py, type "initiative.escalate") is
enqueued with run_after = now + SQ_PROJECTS_ESCALATE_HOURS (default 24) when an
A is asked. When it runs and the decision is still 'proposed', the question is
re-routed to the parent level's A — for a project that is the workspace owner
— both people are told, the hop is appended to raci_snapshot.escalations
(logged), and the next hop is scheduled.
Idempotent per (decision, step). off the job is a no-op.
"""
from __future__ import annotations

import os
from typing import Optional

from initiatives import flag, notify, store
from initiatives.kickoff_state import now_iso
from initiatives.self_close import is_open as _sc_open
from observability.logging import get_logger

log = get_logger(__name__)

JOB_TYPE = "initiative.escalate"


def escalate_hours() -> float:
    try:
        return max(0.01, float(os.getenv("SQ_PROJECTS_ESCALATE_HOURS", "24") or 24))
    except ValueError:
        log.warning("projects_escalate_hours_invalid")
        return 24.0


def max_steps() -> int:
    try:
        return 2
    except ValueError:
        log.warning("projects_escalate_steps_invalid")
        return 2


def schedule(*, tenant_id: str, initiative_id: str, decision_id: int, asked_user: str,
             step: int = 0, key_suffix: str = "") -> Optional[dict]:
    """Enqueue the escalation check. Never raises (logs instead). key_suffix:
    a question shown AGAIN (queued earlier, or re-presented) gets its own
    timer — the first one may already have run (and skipped it as queued)."""
    if step >= max_steps():
        log.info("projects_escalation_chain_end", tenant_id=tenant_id, decision_id=decision_id)
        return None
    try:
        from job_queue import durable as dq  # noqa: PLC0415
        return dq.enqueue(
            JOB_TYPE,
            {"tenant_id": tenant_id, "initiative_id": initiative_id,
             "decision_id": int(decision_id), "asked_user": asked_user, "step": int(step)},
            idempotency_key=f"{JOB_TYPE}:{int(decision_id)}:{int(step)}{key_suffix}",
            tenant_id=tenant_id, max_attempts=3, delay_s=escalate_hours() * 3600)
    except Exception as e:
        log.warning("projects_escalation_enqueue_failed", tenant_id=tenant_id,
                    decision_id=decision_id, error=str(e)[:300])
        return None


def cancel_for_decision(tenant_id: str, decision_id: int, *, reason: str) -> list:
    """A decision left 'proposed' (answered / approved / superseded / withdrawn)
    → its QUEUED escalation timers are obsolete: cancel them, so nobody is
    ever chased for an answered decision. Tenant-scoped; never raises;
    returns the cancelled job ids."""
    if not tenant_id or not decision_id:
        return []
    try:
        from job_queue import durable as dq  # noqa: PLC0415
        with dq._cursor() as cur:
            cur.execute(
                "UPDATE jobs SET status = 'cancelled', error = %s, completed_at = NOW(), "
                "lease_owner = NULL, lease_expires_at = NULL, updated_at = NOW() "
                "WHERE queue = 'agent' AND status = 'queued' AND tenant_id = %s "
                "AND job_type = %s AND payload->>'decision_id' = %s RETURNING id",
                (f"obsolete: {reason}"[:500], tenant_id, JOB_TYPE, str(int(decision_id))))
            ids = [r["id"] for r in cur.fetchall() or []]
    except Exception as e:
        log.warning("projects_escalation_cancel_failed", tenant_id=tenant_id,
                    decision_id=decision_id, error=str(e)[:200])
        return []
    if ids:
        log.info("projects_escalation_obsolete", tenant_id=tenant_id, decision_id=int(decision_id),
                 cancelled=len(ids), reason=reason[:60], actor="system")
    return ids


def obsolete_stale(tenant_id: str, initiative_id: str) -> list:
    """Sweep: every QUEUED escalation timer of this project whose decision is
    no longer 'proposed' is cancelled (the timer would only no-op later, but a
    queue full of dead timers hides the live ones). Never raises."""
    if not tenant_id or not initiative_id:
        return []
    try:
        from job_queue import durable as dq  # noqa: PLC0415
        with dq._cursor() as cur:
            cur.execute(
                "SELECT DISTINCT payload->>'decision_id' AS did FROM jobs WHERE queue = 'agent' "
                "AND status = 'queued' AND tenant_id = %s AND job_type = %s "
                "AND payload->>'initiative_id' = %s", (tenant_id, JOB_TYPE, initiative_id))
            dids = [int(r["did"]) for r in cur.fetchall() or [] if str(r.get("did") or "").isdigit()]
    except Exception as e:
        log.warning("projects_escalation_sweep_failed", tenant_id=tenant_id,
                    initiative_id=initiative_id, error=str(e)[:200])
        return []
    ids: list = []
    for did in dids:
        try:
            dec = store.get_decision(tenant_id, did)
        except Exception as e:
            log.warning("projects_escalation_sweep_decision_failed", decision_id=did,
                        error=str(e)[:200])
            continue
        if not _sc_open(dec):
            ids += cancel_for_decision(tenant_id, did,
                                       reason=f"decision {(dec or {}).get('status') or 'gone'}")
    if ids:
        log.info("projects_escalation_swept", tenant_id=tenant_id, initiative_id=initiative_id,
                 cancelled=len(ids), decisions=len(dids), actor="system")
    return ids


def reply_hint(dec: dict, iid: str, did: int) -> tuple[str, str]:
    """(en, ar) "how to answer" line for an escalated decision. Pure.

    2026-10-25 (CHAT-UX P0): this used to say "/project approve" for EVERY
    escalated item — but an open question (spec without a PR, stale
    decision, "I won't guess") is answered with /project answer <id> <#>,
    and a milestone check-in is confirmed with /project go. Mirrors the
    original asks (approvals.ask_open_question, gates.py)."""
    if str(dec.get("source") or "").startswith("question:"):
        return (f"Reply /project answer {iid} {did} <your answer>.",
                f"ردّ /project answer {iid} {did} <جوابك>.")
    if (dec.get("decision_type") or "") == "milestone_checkin":
        return (f"Reply /project show {iid}, then /project go {iid} to start, or "
                f"/project change {iid} <what changed>.",
                f"ردّ /project show {iid}، وبعدها /project go {iid} لنبلّش، أو "
                f"/project change {iid} <شو تغيّر>.")
    if (dec.get("decision_type") or "") == "milestone_done":
        return (f"Reply /project show {iid}, then /project approve {iid} if it's done, or "
                f"/project change {iid} <what's missing>.",
                f"ردّ /project show {iid}، وبعدها /project approve {iid} إذا خلص، أو "
                f"/project change {iid} <شو ناقص>.")
    return (f"Reply /project show {iid}, then /project approve {iid} or "
            f"/project change {iid} <what to change>.",
            f"ردّ /project show {iid}، وبعدها /project approve {iid} "
            f"أو /project change {iid} <شو بدك تغيّر>.")


async def escalate(payload: dict) -> dict:
    """One escalation check. Returns what happened (also logged)."""
    tenant_id = payload.get("tenant_id") or ""
    did = int(payload.get("decision_id") or 0)
    asked = payload.get("asked_user") or ""
    step = int(payload.get("step") or 0)
    if not tenant_id or not did:
        return {"outcome": "bad_payload"}
    if not flag.is_active(tenant_id):
        log.info("projects_escalation_flag_off", tenant_id=tenant_id, decision_id=did)
        return {"outcome": "flag_off"}
    dec = store.get_decision(tenant_id, did)
    if not _sc_open(dec):
        return {"outcome": "already_decided", "status": (dec or {}).get("status")}
    ini0 = store.get(tenant_id, dec.get("initiative_id") or "") or {}
    if ini0.get("archived_at") or (ini0.get("status") or "") in ("done", "cancelled", "archived"):
        log.info("projects_escalation_project_hidden", tenant_id=tenant_id, decision_id=did,
                 status=ini0.get("status"), archived=bool(ini0.get("archived_at")))
        return {"outcome": "project_hidden", "status": ini0.get("status")}
    snap = dec.get("raci_snapshot") or {}
    if snap.get("queued"):
        # 2026-10-27: one question at a time — a question waiting its turn was
        # never shown, so nobody has kept it waiting; its timer starts when shown
        log.info("projects_escalation_queued_skip", tenant_id=tenant_id, decision_id=did)
        return {"outcome": "queued"}
    if snap.get("escalations") and any(e.get("step") == step for e in snap["escalations"]):
        return {"outcome": "duplicate"}
    target, source = store.escalation_target(
        tenant_id, dec.get("level") or "initiative", dec.get("initiative_id") or "",
        dec.get("decision_type") or "", current_a=asked)
    ini = store.get(tenant_id, dec.get("initiative_id") or "") or {}
    name = ini.get("name") or dec.get("initiative_id")
    iid = dec.get("initiative_id") or ""
    hours = int(round(escalate_hours()))
    entry = {"step": step, "from": asked, "to": target, "source": source, "at": now_iso()}
    if target:
        how_en, how_ar = reply_hint(dec, iid, did)
        res_to = await notify.send(
            tenant_id, store.get_user(target, tenant_id),
            f"Project '{name}': a decision has waited {hours}h without an answer, so it now "
            f"comes to you: '{dec.get('title')}'. {how_en}",
            f"مشروع «{name}»: في قرار مستني {hours} ساعة بدون رد، فصار عندك: "
            f"«{dec.get('title')}». {how_ar}",
            kind="escalation", initiative_id=iid, tech_suffix=f"decision #{did}",
            # CHAT-UX P1: the new A gets the SAME buttons as the original gate
            # (kind from the decision itself); the old A's card stays usable.
            card={"decision_id": did, "role": "A",
                  "en": f"Project '{name}': a decision has waited {hours}h without an answer, "
                        f"so it now comes to you: '{dec.get('title')}'.",
                  "ar": f"مشروع «{name}»: في قرار مستني {hours} ساعة بدون رد، فصار عندك: "
                        f"«{dec.get('title')}»."})
        entry["to_delivery"] = notify.record(res_to)
        if asked:
            res_from = await notify.send(
                tenant_id, store.get_user(asked, tenant_id),
                f"Project '{name}': no answer for {hours}h, so I asked the next person to "
                f"decide '{dec.get('title')}'. You can still answer.",
                f"مشروع «{name}»: ما في رد من {hours} ساعة، فسألت الشخص الأعلى يقرر "
                f"«{dec.get('title')}». لسا فيك ترد.",
                kind="escalation_notice", initiative_id=iid, tech_suffix=f"decision #{did}")
            entry["from_delivery"] = notify.record(res_from)
    escalations = list(snap.get("escalations") or []) + [entry]
    store.update_snapshot(tenant_id, did, {"escalations": escalations})
    log.info("projects_escalated", tenant_id=tenant_id, decision_id=did, step=step,
             to=target, source=source)
    if target:
        schedule(tenant_id=tenant_id, initiative_id=iid, decision_id=did, asked_user=target,
                 step=step + 1)
    return {"outcome": "escalated" if target else "no_target", **entry}


async def run(job: dict, ctx) -> None:
    """durable_runner handler entry."""
    res = await escalate(dict(getattr(ctx, "payload", None) or job.get("payload") or {}))
    log.info("projects_escalation_job_done", job=job.get("id"), outcome=res.get("outcome"))
