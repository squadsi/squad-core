"""reliability/deploy_guard.py — a deploy never restarts the service under a
running project step or spec unless the owner said so (Phase 6 / 20).

2026-10-29 11:52: a success-gate deploy restarted the service while step 72
(Funnels compose proxy) was running → «Your request was interrupted… send
again» at 11:56 → Alex pressed «skip» → the route never got built.

  readiness()   what is running now: project steps (epic_specs dispatched /
                executing) + spec sessions in a working state updated in the
                last 6 h (older ones are zombies the recovery sweep owns), and
                whether an owner-approved override is active.
  GET  /api/ops/deploy_readiness   (X-Ops-Token) → the Deploy workflow waits
                                   for ok=true (≤ 30 min) and REFUSES to deploy
                                   while anything runs, unless an override is
                                   active;
  POST /api/ops/deploy_forced      (X-Ops-Token) → the workflow records that it
                                   deploys over running work (audit deploy.forced
                                   with the run list).
  after_start() the new version, once up: every unannounced deploy.forced
                → each interrupted run's owner is told which run and that it
                resumes by itself (the recovery sweep / transient retry already
                resume interrupted runs; nothing new is re-dispatched here).

Override: /project deploy-override <minutes> <reason> — platform super-admin
only (SQ_SUPER_ADMIN_EMAILS), from his own chat; audit
deploy_override.approved (the DB trigger sq_override_guard accepts it only
from an owner actor). Max 120 min.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from observability.logging import get_logger

log = get_logger(__name__)

SESSION_RUNNING = ("intake", "analyzing", "executing", "planning", "spec_generating",
                   "spec_analyzing_todos", "spec_planning_milestones", "spec_executing_parallel")
STEP_RUNNING = ("dispatched", "executing")
# 2026-11-01: a step whose session is parked on a person runs nothing (es94 sat
# 'dispatched' on a planner question and refused every deploy for an hour)
STEP_PARKED = ("spec_awaiting_planner_answer", "awaiting_clarification")
OVERRIDE = "deploy_override.approved"
FORCED = "deploy.forced"
MAX_OVERRIDE_MIN = 120


def _db():
    import db  # noqa: PLC0415 — late: tests monkeypatch db
    return db


def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def busy_runs() -> list:
    """Running project steps + spec sessions (ids, owner, title — no content)."""
    out: list = []
    for r in _db().fetch_all(
            "SELECT es.id, es.status, es.spec_id, left(coalesce(es.title, ''), 120) AS title, "
            "e.tenant_id, e.initiative_id, COALESCE(e.initiator_user_id, e.created_by) AS created_by, "
            "i.name AS project, vs.state AS session_state "
            "FROM epic_specs es JOIN epics e ON e.id = es.epic_id "
            "LEFT JOIN initiatives i ON i.id = e.initiative_id "
            "LEFT JOIN specs sp ON sp.id = es.spec_id "
            "LEFT JOIN v2_sessions vs ON vs.id::text = sp.session_id::text "
            "WHERE es.status IN %s ORDER BY es.id", (STEP_RUNNING,)) or []:
        from v2.states import idle_for_gate  # noqa: PLC0415 — parked on a person = idle (11-02, 11-08)
        if r.get("session_state") in STEP_PARKED or idle_for_gate(r.get("session_state")):
            continue
        out.append({"kind": "step", "id": str(r["id"]), "state": r["status"],
                    "tenant_id": r.get("tenant_id") or "", "initiative_id": r.get("initiative_id"),
                    "project": r.get("project") or "", "title": r.get("title") or "",
                    "spec_id": r.get("spec_id") or "", "owner": r.get("created_by") or ""})
    out += inflight_steps(out)
    steps_specs = {x["spec_id"] for x in out if x.get("spec_id")}
    for r in _db().fetch_all(
            "SELECT id, tenant_id, phone, channel, state, updated_at, data->>'spec_id' AS spec_id, "
            "left(coalesce(data->>'spec_title', data->>'title', ''), 120) AS title "
            "FROM v2_sessions WHERE state IN %s AND updated_at > now() - interval '6 hours' "
            "ORDER BY updated_at DESC LIMIT 50", (SESSION_RUNNING,)) or []:
        if r.get("spec_id") and r["spec_id"] in steps_specs:
            continue   # the step above already names it
        from reliability import dead_specgen  # noqa: PLC0415 — 11-09 0ff087be: orphaned spec-gen
        if dead_specgen.enabled() and dead_specgen.is_dead(r):
            continue
        out.append({"kind": "spec", "id": str(r["id"]), "state": r["state"],
                    "tenant_id": r.get("tenant_id") or "", "phone": r.get("phone") or "",
                    "channel": r.get("channel") or "", "title": r.get("title") or "",
                    "spec_id": r.get("spec_id") or ""})
    return out


INFLIGHT = ("planning", "executing")


def inflight_steps(known: list) -> list:
    """sq-final-msg-fix: every todo step between its claim and its finish (planning / executing with a live
    heartbeat / claim in the last 15 min — clone, setup and build included) is busy, whatever its session's
    state says. Never raises (→ [] — the session / epic checks still apply)."""
    try:
        seen = {str(x.get("id")) for x in known}
        rows = _db().fetch_all(
            "SELECT id, session_id, tenant_id, project_id, status, left(coalesce(title, ''), 120) AS title "
            "FROM milestones WHERE status IN %s AND COALESCE(heartbeat_at, claimed_at, updated_at) "
            "> now() - interval '15 minutes' ORDER BY id LIMIT 50", (INFLIGHT,)) or []
        return [{"kind": "todo_step", "id": str(r["id"]), "state": r["status"], "tenant_id": r.get("tenant_id") or "",
                 "project": r.get("project_id") or "", "title": r.get("title") or "",
                 "spec_id": "", "session_id": str(r.get("session_id") or "")}
                for r in rows if str(r["id"]) not in seen]
    except Exception as e:  # noqa: BLE001
        log.warning("deploy_guard_inflight_failed", error=str(e)[:160])
        return []


def override() -> Optional[dict]:
    from security import audit  # noqa: PLC0415
    now = datetime.now(timezone.utc)
    for r in audit.find(OVERRIDE, since_hours=3, limit=10):
        d = r.get("details") or {}
        try:
            exp = datetime.fromisoformat(str(d.get("expires_at")))
        except ValueError as e:
            log.warning("deploy_override_bad_expiry", audit_id=r.get("id"), error=str(e)[:120])
            continue
        if exp > now and str(r.get("actor") or "").startswith("owner:"):
            return {"id": r["id"], "by": r.get("actor_name") or r.get("actor"),
                    "reason": d.get("reason") or "", "expires_at": exp.isoformat()}
    return None


def readiness(reserve: bool = False, sha: str = "") -> dict:
    try:
        runs = busy_runs()
    except Exception as e:  # noqa: BLE001 — can't tell = not ready (the workflow retries)
        log.warning("deploy_guard_busy_failed", error=str(e)[:200])
        return {"ok": False, "busy": [], "override": None, "error": str(e)[:200]}
    if reserve and not runs:   # from this «idle» until the restart no step may start
        from reliability import deploy_drain  # noqa: PLC0415
        deploy_drain.begin(sha)
    ov = override() if runs else None
    return {"ok": not runs or bool(ov), "busy": runs, "override": ov,
            "summary": "; ".join(f"{x['kind']} {x['id']} ({x['state']}) {x.get('project') or ''}"
                                 .strip() for x in runs[:10])}


def record_forced(*, sha: str, actor: str, run_url: str = "") -> dict:
    """The workflow deploys over running work (override active). Recorded with
    the run list so the new version can tell each owner."""
    from security import audit  # noqa: PLC0415
    recent = audit.find(FORCED, since_hours=1, limit=1)
    if recent and (datetime.now(timezone.utc) - recent[0]["timestamp"]).total_seconds() < 1800:
        return {"recorded": None, "runs": 0, "already": True}   # workflow + EB hook: once
    r = readiness()
    rid = audit.record(FORCED, actor=f"deploy:{actor}"[:200], target=str(sha or "")[:40],
                       channel="deploy",
                       details={"runs": r.get("busy") or [], "override": r.get("override"),
                                "run_url": run_url[:300]})
    log.warning("deploy_forced", sha=str(sha)[:12], runs=len(r.get("busy") or []),
                override=bool(r.get("override")))
    return {"recorded": rid, "runs": len(r.get("busy") or [])}


def _claim(row_id: int) -> bool:
    n = _db().execute(
        "UPDATE audit_log SET details = coalesce(details, '{}'::jsonb) || "
        "jsonb_build_object('notified_at', now()::text) WHERE id = %s AND action = %s "
        "AND NOT (coalesce(details, '{}'::jsonb) ? 'notified_at')", (int(row_id), FORCED))
    return bool(n)


def _owner_of(run: dict) -> Optional[dict]:
    from initiatives import store  # noqa: PLC0415
    tid = run.get("tenant_id") or ""
    if run.get("kind") == "step" and run.get("owner"):
        return store.get_user(run["owner"], tid)
    phone = run.get("phone") or ""
    if phone.startswith("epic:"):
        return None
    try:
        from chat import pending  # noqa: PLC0415
        return pending.resolve_user(tid, phone, run.get("channel") or "")
    except Exception as e:  # noqa: BLE001
        log.info("deploy_guard_owner_unresolved", error=str(e)[:160])
        return None


async def after_start() -> int:
    """Tell the owners of runs a forced deploy interrupted. Idempotent across
    processes (one claims the row). Returns how many people were told."""
    from chat import direct  # noqa: PLC0415
    from security import audit  # noqa: PLC0415
    told = 0
    for row in audit.find(FORCED, since_hours=6, limit=10):
        if (row.get("details") or {}).get("notified_at") or not _claim(int(row["id"])):
            continue
        by_user: dict = {}
        for run in (row.get("details") or {}).get("runs") or []:
            u = _owner_of(run)
            if u:
                by_user.setdefault(u["id"], (u, []))[1].append(run)
        for uid, (u, runs) in by_user.items():
            names_en = "\n".join(f"• {(r.get('title') or r['kind'] + ' ' + r['id'])[:100]}"
                                 + (f" — {r['project']}" if r.get("project") else "") for r in runs)
            res = await direct.send_text(
                runs[0].get("tenant_id") or "", u,
                "🔁 A Squad update restarted the service while this was running:\n" + names_en
                + "\nIt resumes by itself from where it stopped — nothing to resend. If it "
                  "doesn't, I'll ask you.",
                "🔁 تحديث لـSquad عمل إعادة تشغيل وهالشغل كان ماشي:\n" + names_en
                + "\nبيكمّل لحاله من مطرح ما وقف — ما في داعي تبعتو مرة تانية. إذا ما كمّل "
                  "رح إسألك.", kind="deploy_interrupted")
            told += 1 if res.get("sent") else 0
        log.info("deploy_forced_announced", audit_id=row["id"], people=len(by_user), told=told)
    return told


def schedule_after_start(delay_s: float = 90.0) -> None:
    """From the API lifespan: once the new version is up, announce. Never raises."""
    import asyncio  # noqa: PLC0415

    try:   # the new version is up — steps may start again
        from reliability import deploy_drain  # noqa: PLC0415
        deploy_drain.end("api_start")
    except Exception as e:  # noqa: BLE001
        log.info("deploy_drain_end_failed", error=str(e)[:120])

    async def _run():
        await asyncio.sleep(delay_s)
        try:
            await after_start()
        except Exception as e:  # noqa: BLE001
            log.warning("deploy_forced_announce_failed", error=str(e)[:300])
    try:
        asyncio.get_running_loop().create_task(_run())
    except RuntimeError as e:
        log.info("deploy_forced_announce_no_loop", error=str(e)[:120])


async def deploy_override_cmd(ctx, user: dict, rest: str, lang: str):
    """/project deploy-override <minutes> <reason> — platform owner only."""
    import db  # noqa: PLC0415
    from commands.result import CommandResult  # noqa: PLC0415
    from security import audit, decision_actor  # noqa: PLC0415
    from security.tenant_guards import is_super_admin_email  # noqa: PLC0415
    if not is_super_admin_email(user.get("email") or ""):
        return CommandResult.ok(_t("Only the platform owner can allow a deploy over running work.",
                                   "بس صاحب المنصّة بيقدر يسمح بتحديث فوق شغل ماشي.", lang))
    parts = (rest or "").split(None, 1)
    if not parts or not parts[0].isdigit() or len(parts) < 2 or not parts[1].strip():
        return CommandResult.ok(_t("Usage: /project deploy-override <minutes> <reason>",
                                   "الاستعمال: /project deploy-override <دقايق> <السبب>", lang))
    mins = max(5, min(MAX_OVERRIDE_MIN, int(parts[0])))
    if not decision_actor.owner_user():
        return CommandResult.ok(_t("This has to come from your own chat.",
                                   "لازم تجي من محادثتك إنت.", lang))
    exp = (datetime.now(timezone.utc) + timedelta(minutes=mins)).isoformat()
    runs = []
    try:
        runs = busy_runs()
    except Exception as e:  # noqa: BLE001
        log.warning("deploy_override_busy_failed", error=str(e)[:200])
    with db.get_cursor() as cur:
        decision_actor.stamp(cur)
        audit.record(OVERRIDE, tenant_id=ctx.tenant_id, actor=decision_actor.current(),
                     actor_name=user.get("name") or user["id"], target="deploy",
                     channel="owner", cur=cur,
                     details={"expires_at": exp, "reason": parts[1][:400], "minutes": mins,
                              "running_now": [f"{r['kind']} {r['id']}" for r in runs][:20],
                              "user_id": user["id"]})
    log.warning("deploy_override_approved", user_id=user["id"], minutes=mins, running=len(runs))
    lst = "\n".join(f"• {r['kind']} {r['id']} — {r.get('title') or r['state']}" for r in runs[:10])
    return CommandResult.ok(_t(
        f"⚠️ OK — deploys may restart the service for the next {mins} min even while work "
        f"runs. Running now ({len(runs)}):\n{lst or '• nothing'}\nTheir owners are told after the "
        "deploy, and the runs resume by themselves.",
        f"⚠️ تمام — التحديثات بتقدر تعيد تشغيل الخدمة خلال {mins} دقيقة حتى لو في شغل ماشي. "
        f"الماشي هلّق ({len(runs)}):\n{lst or '• ولا شي'}\nأصحابهم بيعرفوا بعد التحديث، "
        "والشغل بيكمّل لحاله.", lang))


HANDLERS = {"deploy-override": deploy_override_cmd}


def main(argv: Optional[list] = None) -> int:
    """python -m reliability.deploy_guard check [<sha>] — the EB predeploy hook
    (.platform/hooks/predeploy/00-sq-deploy-guard.sh), run in the CURRENT agent
    container. Exit 0 = deploy (idle, or override → recorded); 3 = refuse (busy)."""
    import json  # noqa: PLC0415
    import sys  # noqa: PLC0415
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] != "check":
        sys.stdout.write("usage: python -m reliability.deploy_guard check [<sha>]\n")
        return 2
    r = readiness()
    if r["ok"] and r.get("busy"):
        record_forced(sha=args[1] if len(args) > 1 else "", actor="eb-predeploy")
    sys.stdout.write(json.dumps({"ok": r["ok"], "summary": r.get("summary"),
                                 "override": r.get("override")}, default=str) + "\n")
    sys.stdout.flush()   # the LAST line — the hook reads it
    return 0 if r["ok"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
