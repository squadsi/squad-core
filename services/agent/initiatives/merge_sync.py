"""initiatives/merge_sync.py — a merged PR moves its project NOW.

Gap closed (2026-10-27, live project): GitHub's pull_request closed+merged
webhook arrived within a second (specs.merged_at was stamped) but only the
specs row learned about it. The PROJECT state (epic_specs.status 'pr_open')
waited for the next periodic tick (SQ_PROJECTS_TICK_S, 300 s) to poll GitHub,
and the "✅ Merged" line then waited another 2-minute batch — so for 5-8
minutes after the owner merged, the status card still said "PR waiting for
merge" and nothing advanced.

Every path marks a merged PR through mark_merged() (one CAS 'pr_open' →
'merged', so they never double-count):

  webhook   on_merged(pr_url)       — both GitHub webhooks (repo + App) via
                                      webhooks.github.on_pr_merged; then kicks
                                      an immediate project tick (dispatch the
                                      next step + the owner's progress card)
  poll      reconcile(tenant, iid)  — the periodic tick (every executing
                                      project, ALL milestones) and every status
                                      read (timeline.build) poll GitHub for the
                                      project's open PRs — a missed / rejected
                                      webhook can't leave a project "blocked"
  read      merged_in_db(...)       — DB-only guard for status rendering: a
                                      single-PR step whose spec already has
                                      merged_at is never shown as waiting

Notify (2026-10-27 evening, live project): funnelsback#8 was merged 20:28:53
while its step was still 'executing' (the PR card goes out as soon as the PR
exists; the spec session was still wrapping up) — the webhook arrived 20:28:55
but specs_for_pr only matched 'pr_open' steps, so nothing moved until a status
read flipped it 20:32:19 (3.5 min). A paused project (decision change
auto-pause) was worse: the kicked tick returns at once for a non-executing
project, so its merge was never announced. Now EVERY merged PR of a project
step (pr_open, in flight, multi-PR waiting for siblings, paused project) gets
its own durable job JOB_NOTIFY (one per PR, retried, dead-letter = Ops
Attention): the owner's "✅ Merged" line + the PR card edited to merged,
independent of the tick and of the project's status (initiatives/progress.py
announce_pr_merged).

Never raises; logs ids / counts only.
"""
from __future__ import annotations

import time
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger(__name__)

OPEN_PR = ("pr_open",)
IN_FLIGHT = ("dispatched", "executing")
# a finished spec whose PRs are the step's result (failed / cancelled specs are
# left to the tick's driver policy)
SPEC_DONE = ("completed", "partial_success", "completed_unverified")
ENDED = ("cancelled", "terminated")
JOB_NOTIFY = "initiative.merge_notify"
NOTIFY_ATTEMPTS = 6           # ≈ 15+30+60+120+240 s of backoff, then dead → Ops Attention
READ_POLL_MIN_S = 30          # status reads poll GitHub at most this often per project
READ_TIMEOUT_S = 5.0
_last_read_poll: dict = {}


def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


def pr_key(url: str) -> Optional[tuple]:
    """('owner/repo' lowercased, number) of a GitHub PR url, or None."""
    from v2.epics import merge_watch  # noqa: PLC0415
    p = merge_watch.parse_pr_url(url or "")
    return (p[0].lower(), int(p[1])) if p else None


def _urls(v: Any) -> list:
    if isinstance(v, str):
        import json  # noqa: PLC0415
        try:
            v = json.loads(v or "[]")
        except ValueError as e:
            log.warning("project_merge_pr_urls_unreadable", error=str(e)[:120])
            return []
    return [u for u in (v or []) if isinstance(u, str) and u.strip()]


def specs_for_pr(pr_url: str) -> list[dict]:
    """Open-PR epic-specs (any tenant) that own this PR url, with their
    project ids."""
    k = pr_key(pr_url)
    if not k:
        return []
    rows = _db().fetch_all(
        "SELECT s.id, s.epic_id, s.spec_id, s.pr_urls, s.status, e.tenant_id, "
        "e.initiative_id FROM epic_specs s JOIN epics e ON e.id = s.epic_id "
        "WHERE s.status = ANY(%s) AND s.pr_urls::text ILIKE %s",
        (list(OPEN_PR), f"%{k[0]}/pull/{k[1]}%"))
    out = []
    for r in rows or []:
        urls = _urls(r.get("pr_urls"))
        if any(pr_key(u) == k for u in urls):
            out.append({**r, "pr_urls": urls})
    return out + inflight_for_pr(pr_url, skip={int(r["id"]) for r in out})


def inflight_for_pr(pr_url: str, *, skip: set = frozenset()) -> list[dict]:
    """In-flight epic-specs (dispatched / executing — their pr_urls are not
    captured yet) whose spec already opened this PR (milestones.pr_url, the
    same record driver.pr_urls_from_spec reads). The owner can merge the PR
    the moment its card arrives, before the spec session has finished."""
    k = pr_key(pr_url)
    if not k:
        return []
    rows = _db().fetch_all(
        "SELECT DISTINCT s.id, s.epic_id, s.spec_id, s.pr_urls, s.status, e.tenant_id, "
        "e.initiative_id, m.pr_url AS hit FROM epic_specs s JOIN epics e ON e.id = s.epic_id "
        "JOIN todos t ON t.spec_id = s.spec_id JOIN milestones m ON m.todo_id = t.id "
        "WHERE s.status = ANY(%s) AND m.pr_url ILIKE %s",
        (list(IN_FLIGHT), f"%{k[0]}/pull/{k[1]}%"))
    out, seen = [], set(skip)
    for r in rows or []:
        if pr_key(r.get("hit") or "") != k or int(r["id"]) in seen:
            continue
        seen.add(int(r["id"]))
        r = {x: v for x, v in r.items() if x != "hit"}
        out.append({**r, "pr_urls": _urls(r.get("pr_urls")), "inflight": True})
    return out


def mark_merged(es: dict, *, source: str, merged_urls: tuple = (),
                tenant_id: str = "", http: Any = None) -> bool:
    """'pr_open' → 'merged' when EVERY PR of the step is merged (urls in
    merged_urls are known merged — the webhook said so; the others are asked
    from GitHub, fail-closed). CAS: True only for the call that flipped it."""
    urls = _urls(es.get("pr_urls"))
    if not urls or es.get("status") not in OPEN_PR:
        return False
    # 2026-10-29: a step whose PR was not yet checked against the project's binding
    # decisions is not done yet — the tick checks it first (initiatives/constraints.py)
    from initiatives import (
        constraints,  # noqa: PLC0415
        step_bounds,  # noqa: PLC0415 — phase 5 bounds check first
    )
    if not constraints.merge_allowed({**es, "pr_urls": urls}) or \
            not step_bounds.merge_allowed({**es, "pr_urls": urls}):
        log.info("project_merge_waits_constraints", epic_spec=int(es["id"]), source=source)
        return False
    known = {pr_key(u) for u in merged_urls if pr_key(u)}
    rest = [u for u in urls if pr_key(u) not in known]
    if rest:
        from v2.epics import merge_watch  # noqa: PLC0415
        st = merge_watch.spec_merge_status(rest, tenant_id=tenant_id, http=http)
        if not st.get("all_merged"):
            return False
    n = _db().execute("UPDATE epic_specs SET status = 'merged', updated_at = NOW() "
                      "WHERE id = %s AND status = ANY(%s)", (int(es["id"]), list(OPEN_PR)))
    if not n:
        return False
    es["status"] = "merged"
    if es.get("spec_id"):
        try:
            from initiatives import timestamps  # noqa: PLC0415
            timestamps.stamp_merged_for_spec(es["spec_id"])
        except Exception as e:  # noqa: BLE001 — telemetry only
            log.debug("project_merge_stamp_failed", error=str(e)[:160])
    try:
        from initiatives import plan_store  # noqa: PLC0415
        plan_store.event(es["epic_id"], "merge_synced",
                         {"epic_spec": int(es["id"]), "source": source, "prs": len(urls)})
    except Exception as e:  # noqa: BLE001
        log.debug("project_merge_event_failed", error=str(e)[:160])
    log.info("project_step_merged", epic_spec=int(es["id"]), source=source, prs=len(urls))
    return True


def kick(tenant_id: str, iid: str, *, why: str) -> Optional[dict]:
    """An immediate project tick (dispatch the next step, send the progress
    card) — one per reason (idempotency key)."""
    from initiatives import execution  # noqa: PLC0415
    return execution.schedule_tick(tenant_id, iid, delay_s=0, key=f"kick:{why}", kick=why)


def on_merged(pr_url: str, *, source: str = "webhook") -> dict:
    """GitHub said this PR was merged → mark every project step it completes,
    kick those projects, and queue the owner's merge notice for EVERY step
    the PR belongs to (flipped or not). Never raises."""
    out: dict = {"steps": [], "kicked": [], "notify": []}
    try:
        for es in specs_for_pr(pr_url):
            t, i = es.get("tenant_id") or "", es.get("initiative_id") or ""
            if es.get("inflight"):
                # its spec session is still wrapping up: the notice goes now;
                # the step is captured + flipped by the notify job / the tick
                why = f"inflight:{es['id']}"
            elif mark_merged(es, source=source, merged_urls=(pr_url,), tenant_id=t):
                out["steps"].append(int(es["id"]))
                why = f"merge:{es['id']}"
            else:
                why = ""     # multi-PR step waiting for its siblings
            if t and i and why and i not in out["kicked"]:
                kick(t, i, why=why)
                out["kicked"].append(i)
            if t and i and schedule_notify(t, i, int(es["id"]), pr_url, source=source):
                out["notify"].append(int(es["id"]))
        if not out["notify"]:
            # a project PR no step owns (a repair / follow-up spec attached to
            # the project): the owner still hears it was merged
            for r in project_specs_for_pr(pr_url):
                if schedule_notify(r["tenant_id"], r["initiative_id"], 0, pr_url, source=source):
                    out.setdefault("notify_unmapped", []).append(r["initiative_id"])
    except Exception as e:  # noqa: BLE001
        log.warning("project_merge_sync_failed", source=source, error=str(e)[:200])
        out["error"] = str(e)[:200]
    return out


def project_specs_for_pr(pr_url: str) -> list[dict]:
    """[{tenant_id, initiative_id}] of projects whose specs (specs.
    initiative_id, stamped at dispatch / attach) opened this PR — one per
    project (ended / archived projects are skipped by the notify job)."""
    k = pr_key(pr_url)
    if not k:
        return []
    rows = _db().fetch_all(
        "SELECT DISTINCT sp.tenant_id, sp.initiative_id, m.pr_url AS hit FROM specs sp "
        "JOIN todos t ON t.spec_id = sp.id JOIN milestones m ON m.todo_id = t.id "
        "WHERE sp.initiative_id IS NOT NULL AND sp.initiative_id <> '' AND m.pr_url ILIKE %s",
        (f"%{k[0]}/pull/{k[1]}%",))
    out, seen = [], set()
    for r in rows or []:
        key = (r.get("tenant_id"), r.get("initiative_id"))
        if pr_key(r.get("hit") or "") == k and all(key) and key not in seen:
            seen.add(key)
            out.append({"tenant_id": key[0], "initiative_id": key[1]})
    return out


def schedule_notify(tenant_id: str, iid: str, es_id: int, pr_url: str, *,
                    source: str = "", delay_s: float = 0) -> Optional[dict]:
    """One durable merge-notice job per PR (both GitHub webhooks + redeliveries
    dedupe on the key). Retried with backoff; dead-letter shows in Ops
    Attention. Never raises."""
    k = pr_key(pr_url)
    if not k:
        return None
    try:
        from job_queue import durable as dq  # noqa: PLC0415
        return dq.enqueue(JOB_NOTIFY, {"tenant_id": tenant_id, "initiative_id": iid,
                                       "epic_spec": int(es_id), "pr_url": pr_url,
                                       "source": source, "at": time.time()},
                          idempotency_key=f"{JOB_NOTIFY}:{k[0]}#{k[1]}:{int(es_id)}",
                          tenant_id=tenant_id, max_attempts=NOTIFY_ATTEMPTS, delay_s=delay_s)
    except Exception as e:  # noqa: BLE001 — the tick still announces the step
        log.warning("project_merge_notify_enqueue_failed", initiative_id=iid,
                    epic_spec=int(es_id), error=str(e)[:200])
        return None


def capture_inflight(es: dict, *, tenant_id: str = "", http: Any = None) -> bool:
    """An in-flight step whose spec has finished (terminal state) → 'pr_open'
    with its PR urls (CAS from dispatched / executing), then mark_merged. The
    same capture the tick's advance does — just not 5 minutes later. False
    (and nothing changed) while the spec is still running."""
    if es.get("status") not in IN_FLIGHT or not es.get("spec_id"):
        return False
    from v2.spec import get_spec  # noqa: PLC0415
    if ((get_spec(es["spec_id"]) or {}).get("state") or "") not in SPEC_DONE:
        return False
    from v2.epics import driver  # noqa: PLC0415
    prs = driver.pr_urls_from_spec(es["spec_id"])
    if not prs:
        return False
    import json  # noqa: PLC0415
    n = _db().execute("UPDATE epic_specs SET status = 'pr_open', pr_urls = %s, updated_at = NOW() "
                      "WHERE id = %s AND status = ANY(%s)",
                      (json.dumps(prs), int(es["id"]), list(IN_FLIGHT)))
    if not n:
        return False
    es.update(status="pr_open", pr_urls=prs)
    log.info("project_step_captured_on_merge", epic_spec=int(es["id"]), prs=len(prs))
    return mark_merged(es, source="merge_capture", tenant_id=tenant_id, http=http)


def open_steps(milestones: list[dict]) -> list[dict]:
    return [s for m in milestones or [] for s in m.get("specs") or []
            if s.get("status") in OPEN_PR and _urls(s.get("pr_urls"))]


def reconcile(tenant_id: str, iid: str, *, source: str = "poll",
              milestones: Optional[list] = None, kick_tick: bool = True,
              http: Any = None) -> list[int]:
    """Poll GitHub for every open PR of one project (ALL milestones); mark the
    merged ones. Returns the epic-spec ids that flipped. Never raises."""
    flipped: list[int] = []
    try:
        if milestones is None:
            from initiatives import plan_store  # noqa: PLC0415
            milestones = plan_store.tree(tenant_id, iid)
        for es in open_steps(milestones):
            if mark_merged(es, source=source, tenant_id=tenant_id, http=http):
                flipped.append(int(es["id"]))
                # a merge the webhook never told us about (lost in a deploy
                # restart, rejected delivery): the owner hears it all the same
                # — same job key as the webhook's, so never twice
                for u in _urls(es.get("pr_urls")):
                    schedule_notify(tenant_id, iid, int(es["id"]), u, source=source)
        if flipped and kick_tick:
            kick(tenant_id, iid, why=f"merge:{flipped[0]}")
    except Exception as e:  # noqa: BLE001
        log.warning("project_merge_reconcile_failed", initiative_id=iid, source=source,
                    error=str(e)[:200])
    return flipped


JOB_SWEEP = "initiative.merge_sweep"
SWEEP_DELAY_S = 15


def schedule_sweep(*, delay_s: float = SWEEP_DELAY_S) -> Optional[dict]:
    """At worker boot: one sweep of every live project's open PRs. A deploy
    restarts the agent (GitHub webhooks hit a closed port for ~30-60 s and are
    not re-sent) and the tick chain resumes only at its next 5-minute bucket —
    funnelsback#9 merged 20:55:22 during the 20:55 deploy was announced
    20:57:09. Idempotent per minute (several workers → one sweep). Never raises."""
    try:
        from job_queue import durable as dq  # noqa: PLC0415
        return dq.enqueue(JOB_SWEEP, {"at": time.time()},
                          idempotency_key=f"{JOB_SWEEP}:{int(time.time() // 60)}",
                          max_attempts=2, delay_s=delay_s)
    except Exception as e:  # noqa: BLE001 — the periodic tick is the safety net
        log.warning("project_merge_sweep_enqueue_failed", error=str(e)[:200])
        return None


def sweep() -> dict:
    """Poll GitHub for the open PRs of every live project (executing AND
    paused); flips → merged + notify jobs + a tick kick. Never raises."""
    out: dict = {"projects": 0, "flipped": 0}
    try:
        from initiatives import flag, store  # noqa: PLC0415
        for ini in store.list_with_open_steps():
            t, i = ini.get("tenant_id") or "", ini.get("id") or ""
            if not t or not i or not flag.is_active(t):
                continue
            out["projects"] += 1
            out["flipped"] += len(reconcile(t, i, source="sweep",
                                            kick_tick=ini.get("status") == "executing"))
    except Exception as e:  # noqa: BLE001
        log.warning("project_merge_sweep_failed", error=str(e)[:200])
        out["error"] = str(e)[:200]
    log.info("project_merge_sweep_done", projects=out["projects"], flipped=out["flipped"])
    return out


async def run_sweep(job: dict, ctx) -> None:
    """durable_runner entry for initiative.merge_sweep."""
    import asyncio  # noqa: PLC0415
    await asyncio.to_thread(sweep)


def reconcile_for_read(tenant_id: str, iid: str, *, now: Optional[float] = None) -> list[int]:
    """reconcile() before a status is shown — at most every READ_POLL_MIN_S
    per project (a burst of status views never hammers GitHub)."""
    now = time.time() if now is None else now
    if now - _last_read_poll.get(iid, 0.0) < READ_POLL_MIN_S:
        return []
    _last_read_poll[iid] = now
    http = None
    try:  # a status view never hangs on GitHub: short timeout, fail-closed
        import httpx  # noqa: PLC0415
        http = httpx.Client(timeout=READ_TIMEOUT_S)
    except Exception as e:  # noqa: BLE001
        log.warning("project_merge_read_http_failed", error=str(e)[:120])
        http = None
    try:
        return reconcile(tenant_id, iid, source="status_read", http=http)
    finally:
        if http is not None:
            http.close()


def merged_in_db(es: dict, spec_row: Optional[dict]) -> bool:
    """DB-only: a single-PR step whose spec carries merged_at (stamped by the
    merge webhook for that PR) is merged, whatever epic_specs says yet."""
    return (es.get("status") in OPEN_PR and len(_urls(es.get("pr_urls"))) == 1
            and bool((spec_row or {}).get("merged_at")))
