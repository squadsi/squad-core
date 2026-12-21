"""v2/journey/resume.py — a journey check killed mid-run is run again (sq-draft 2026-11-20).

The check runs as a background task of the process that finalized the request (run.on_finalize);
a deploy / worker restart mid-run killed it and the record stayed "running" for good — 6 of the 20
checked requests of 11-18/19 (superagent#57, v1API#453, b2bService#48, v1API#456, v1API#457,
mainapp#7). After 90 min pr_ready_gate stops holding on a "running" record, so those PRs stayed
draft with no check result at all and nothing ever ran the check again.

journey_orphan_sweep (worker cron, every 10 min, leader-locked) re-runs such a check once from the
spec's stored success-gate record — the same PRs and reader, through run.finish (record, PR bodies,
pr_ready_gate: ready, or draft + why). journey-resume-orphans (default on; =off → as before).

sq-draft r3: superagent#57 + Studyportal#256 (spec_22aec792) stayed "running" from 11-18 10:15 on — older
than the 24 h window, so the sweep never touched it, and a resumed run killed again would also have
stayed "running" for good (RESUME_MAX). journey-orphan-close (default on): any orphan, whatever its
age, gets a result — resumed once when it was never resumed (within ORPHAN_RESUME_MAX_AGE_S), otherwise
closed as "not run" with the reason (record, PR bodies, pr_ready_gate; no message). =off → as before.
A run started with notify=False stamps the gate quiet (success_gate.mark_quiet) so the 2-min sweep
cannot message the requester about an operator's re-run either.
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Optional

from observability.logging import get_logger
from v2.journey import enabled
from v2.journey import verdict as vd

log = get_logger("squadcode.journey")

ORPHAN_AFTER_S = 70 * 60          # a CodeBuild run holds its stack at most 45 min (plan hold_s 2700)
ORPHAN_MAX_AGE_S = 24 * 3600      # older ones are not resumed by themselves (the request moved on)
RESUME_MAX = 1
ORPHAN_RESUME_MAX_AGE_S = 14 * 24 * 3600   # never resumed and younger → resumed once; else closed with a reason
ORPHAN_LIMIT = 50
CLOSED_REASON = ("every pull request of this request is closed or merged — nothing left to verify, so the "
                 "interrupted check was not run again")


def _pr_state(url: str) -> str:
    """'open' / 'closed' (merged counts as closed) of a GitHub PR URL; '' when it cannot be read."""
    import re  # noqa: PLC0415

    import httpx  # noqa: PLC0415
    m = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", str(url or ""))
    if not m:
        return ""
    try:
        from v2.orchestration import pr_ready_gate as prg  # noqa: PLC0415
        r = httpx.get(f"https://api.github.com/repos/{m.group(1)}/pulls/{m.group(2)}", headers=prg._gh(m.group(1)),
                      timeout=20)
        if r.status_code != 200:
            return ""
        return "closed" if (r.json().get("state") == "closed" or r.json().get("merged")) else "open"
    except Exception as e:  # noqa: BLE001 — unknown → treated as open (the check still runs)
        log.debug("journey.ignored", at="resume._pr_state", error=type(e).__name__)
        return ""


def all_closed(gate: dict, state_of=_pr_state) -> bool:
    """sq-draft r4: every PR of the gate is closed / merged (an unreadable one counts as open)."""
    urls = [p.get("url") for p in (gate or {}).get("prs") or [] if isinstance(p, dict) and p.get("url")]
    return bool(urls) and all(state_of(u) == "closed" for u in urls)


def _skip_closed_on() -> bool:
    return True


def _age_s(at, now: float) -> Optional[float]:
    try:
        return now - datetime.fromisoformat(str(at)).timestamp()
    except (TypeError, ValueError) as e:
        log.debug("journey.ignored", at="resume._age_s", error=type(e).__name__)
        return None


def orphans(rows: list, *, now: Optional[float] = None, active: Optional[set] = None,
            max_age_s: float = ORPHAN_MAX_AGE_S) -> list:
    """PURE. rows: [{"id", "journey": {...}, "gate": {...}}] → the spec ids whose check is "running" but
    no process owns it any more (older than ORPHAN_AFTER_S, younger than max_age_s, resumed fewer than
    RESUME_MAX times, the gate has PRs, not running in this process)."""
    now = now if now is not None else time.time()
    out = []
    for r in rows or []:
        j = r.get("journey") if isinstance(r.get("journey"), dict) else {}
        g = r.get("gate") if isinstance(r.get("gate"), dict) else {}
        if j.get("status") != vd.RUNNING or not (g.get("prs") or []) or r.get("id") in (active or set()):
            continue
        age = _age_s(j.get("at"), now)
        if age is None or age < ORPHAN_AFTER_S or age > max_age_s or int(j.get("resumed") or 0) >= RESUME_MAX:
            continue
        out.append(str(r.get("id")))
    return out


def triage(rows: list, *, now: Optional[float] = None, active: Optional[set] = None,
           resume_max_age_s: float = ORPHAN_RESUME_MAX_AGE_S) -> tuple:
    """PURE. sq-draft r3 — every orphan gets a result, whatever its age: (resume_ids, close) where
    close = [(spec_id, reason)]. A check "running" longer than ORPHAN_AFTER_S that no process owns:
    never resumed and younger than resume_max_age_s → resumed; resumed already (and killed again) or
    older → closed as not run, with why."""
    now = now if now is not None else time.time()
    again, close = [], []
    for r in rows or []:
        j = r.get("journey") if isinstance(r.get("journey"), dict) else {}
        g = r.get("gate") if isinstance(r.get("gate"), dict) else {}
        sid = str(r.get("id") or "")
        if not sid or j.get("status") != vd.RUNNING or sid in (active or set()):
            continue
        age = _age_s(j.get("at"), now)
        if age is not None and age < ORPHAN_AFTER_S:
            continue
        n = int(j.get("resumed") or 0)
        if not (g.get("prs") or []):
            close.append((sid, "the check was interrupted and cannot be run again: the request has no pull request on record"))
        elif age is None:
            close.append((sid, "the check was interrupted (no start time on record) and was not run again"))
        elif n >= RESUME_MAX:
            close.append((sid, f"the check was interrupted again after it was re-run ({n}×: the worker restarted "
                               "mid-run) — it did not finish; ask Squad to re-check the pull request"))
        elif age > resume_max_age_s:
            close.append((sid, f"the check was interrupted {int(age // 86400)} days ago (the worker restarted "
                               "mid-run) and is too old to re-run by itself — ask Squad to re-check the pull request"))
        else:
            again.append(sid)
    return again, close


async def close(spec_id: str, reason: str, *, gate: Optional[dict] = None) -> None:
    """Close an orphaned "running" check as not run, with reason — through run.finish (record, PR bodies,
    pr_ready_gate), never a message."""
    from v2.journey import run as jr  # noqa: PLC0415
    gate = gate or {}
    verdict = {k: gate.get(k) for k in ("status", "positive", "prs", "failing", "reasons")}
    rec = {"status": vd.NOT_RUN, "reason": reason, "rows": [], "at": datetime.now(timezone.utc).isoformat(),
           "orphan_closed": True}
    if verdict.get("prs"):
        await jr.finish(spec_id, rec, verdict, gate, notify=False)
    else:
        await asyncio.to_thread(jr._record, spec_id, rec)
    log.info("journey.orphan_closed", spec_id=spec_id[:16], reason=reason[:120])


def _close_on() -> bool:
    return True


def _loads(v) -> dict:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError as e:
            log.debug("journey.ignored", at="resume._loads", error=type(e).__name__)
            return {}
    return v if isinstance(v, dict) else {}


def _running_rows() -> list:
    from initiatives import store  # noqa: PLC0415
    rows = store._db().fetch_all(
        "SELECT id, tenant_id, analysis->'journey' AS journey, analysis->'success_gate' AS gate FROM specs "
        "WHERE analysis->'journey'->>'status' = 'running' AND (%s OR updated_at >= NOW() - interval '3 days') "
        "ORDER BY updated_at DESC LIMIT %s", (_close_on(), ORPHAN_LIMIT)) or []
    return [{**dict(r), "journey": _loads(r.get("journey")), "gate": _loads(r.get("gate"))} for r in rows]


def _flag_on() -> bool:
    return True


async def resume(spec_id: str, *, notify: bool = True, runner=None, schedule: bool = True,
                 gate: Optional[dict] = None, tenant_id: str = "", resumed: int = 1) -> Optional[dict]:
    """Run the journey check of spec_id again from its stored gate record (same PRs, same reader) —
    the path the killed run would have finished: record, PR bodies, pr_ready_gate."""
    from v2.journey import run as jr  # noqa: PLC0415
    if gate is None:
        from v2.spec import get_spec  # noqa: PLC0415
        sp = get_spec(spec_id) or {}
        gate = _loads(_loads(sp.get("analysis")).get("success_gate"))
        tenant_id = tenant_id or str(sp.get("tenant_id") or "")
    if not gate.get("prs") or not enabled(tenant_id):
        return None
    if not notify:      # sq-draft r3: an operator's quiet re-run — the 2-min sweep may not message either
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        await asyncio.to_thread(sg.mark_quiet, spec_id)
    verdict = {k: gate.get(k) for k in ("status", "positive", "prs", "failing", "reasons")}
    rec = {"status": vd.RUNNING, "reason": "", "rows": [], "at": datetime.now(timezone.utc).isoformat(),
           "resumed": resumed}
    await asyncio.to_thread(jr._record, spec_id, rec)

    async def _go():
        jr._active.add(spec_id)
        try:
            from v2.journey import self_repair as _sr  # noqa: PLC0415 — journey-self-repair
            r = await _sr.run_with_repair(jr._run_for_spec, spec_id, verdict, gate, runner=runner, tenant_id=tenant_id)
            r["resumed"] = resumed
            await jr.finish(spec_id, r, verdict, gate, notify=notify)
        finally:
            jr._active.discard(spec_id)
    log.info("journey.resumed", spec_id=spec_id[:16], resumed=resumed, notify=notify)
    if schedule:
        track(spec_id, asyncio.ensure_future(_go()))
    else:
        await _go()
    return rec


# ── journey-merged-close (audit 2026-11-23) ─────────────────────────────────────────────────────────────────
# spec_3a404cc4 (since 11:03) and spec_3ae77942 (since 12:10) showed «journey running» with every PR already merged
# by the owner: the orphan sweep only looks at a check 70 min after its LAST (re)start, and a check this process
# still owns was never looked at at all. Now, every sweep (10 min):
#   * a "running" check whose PRs are ALL merged / closed (and older than MERGED_MIN_AGE_S) is closed as not run
#     at once — there is nothing left to verify; a run of this process is cancelled first;
#   * a "running" check THIS process still runs past the hard cap (HARD_CAP_DEFAULT_S, 90 min; a CodeBuild stack
#     holds at most 45) is cancelled and closed as not run with the reason (orphans keep the resume-once rule);
#   * after ANY close by Squad (these two + the orphan closes) the request gets the single verdict follow-up line
#     of final_no_wait — or nothing when the verdict did not change since the final.
MERGED_MIN_AGE_S = 5 * 60
HARD_CAP_DEFAULT_S = 90 * 60
FOLLOWUP_MAX_AGE_S = 24 * 3600
CAP_REASON = ("the check ran longer than its time limit ({m} min) and was stopped — it did not finish; ask Squad to "
              "re-check the pull request")


def _merged_on() -> bool:
    return True


def hard_cap_s() -> int:
    return max(ORPHAN_AFTER_S, HARD_CAP_DEFAULT_S)


def overdue(rows: list, *, now: Optional[float] = None, cap_s: Optional[float] = None) -> list:
    """PURE. [(spec_id, age_s)] of the "running" checks older than the hard cap — owned by this process or not."""
    now = now if now is not None else time.time()
    cap = hard_cap_s() if cap_s is None else cap_s
    out = []
    for r in rows or []:
        j = r.get("journey") if isinstance(r.get("journey"), dict) else {}
        if j.get("status") != vd.RUNNING or not r.get("id"):
            continue
        age = _age_s(j.get("at"), now)
        if age is not None and age >= cap:
            out.append((str(r["id"]), age))
    return out


_task_of: dict = {}       # spec id -> its running check task in this process (cancelled by the hard cap)


def track(spec_id: str, t) -> None:
    """Keep a check task alive (run._tasks) and findable by spec id."""
    from v2.journey import run as jr  # noqa: PLC0415
    jr._tasks.add(t)
    _task_of[spec_id] = t

    def _done(x) -> None:
        jr._tasks.discard(x)
        if _task_of.get(spec_id) is x:
            _task_of.pop(spec_id, None)
    t.add_done_callback(_done)


async def after_not_run(spec_id: str) -> str:
    """run.finish: a check that ended without a verdict still ends the request's wait — the ONE follow-up line
    (or none when the verdict did not change since the final). Before, nothing ever came. Never raises."""
    if not _merged_on():
        return ""
    try:
        from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415
        return await _fnw.followup(spec_id)
    except Exception as e:  # noqa: BLE001
        log.warning("journey.after_not_run_failed", spec_id=spec_id[:16], error=type(e).__name__)
        return ""


def _cancel_own(spec_id: str) -> bool:
    """Cancel this process's run of spec_id's check (if any). True = one was cancelled."""
    from v2.journey import run as jr  # noqa: PLC0415
    t = _task_of.pop(spec_id, None)
    jr._active.discard(spec_id)
    if t is not None and not t.done():
        t.cancel()
        log.info("journey.run_cancelled", spec_id=spec_id[:16])
        return True
    return False


async def _after_close(spec_id: str) -> str:
    """The single verdict follow-up after Squad closed the check itself ('' = none: no final yet / too old)."""
    try:
        from v2.orchestration import final_no_wait as _fnw  # noqa: PLC0415
        from v2.spec import get_spec  # noqa: PLC0415
        sp = await asyncio.to_thread(get_spec, spec_id) or {}
        st = _fnw._state(_fnw._an(sp))
        sent = float(st.get("final_at") or st.get("sent_at") or 0)
        if not sent or time.time() - sent > FOLLOWUP_MAX_AGE_S:
            return ""
        return await _fnw.followup(spec_id, ignore_quiet=True)
    except Exception as e:  # noqa: BLE001
        log.warning("journey.after_close_failed", spec_id=spec_id[:16], error=type(e).__name__)
        return ""


async def close_done_or_overdue(rows: list, *, state_of=None, now: Optional[float] = None) -> dict:
    """close every running check whose PRs are all merged / closed, or that passed the hard
    cap; then the follow-up. Returns {"merged": [...], "capped": [...]}; never raises."""
    out: dict = {"merged": [], "capped": []}
    if not _merged_on():
        return out
    from v2.journey import run as jr  # noqa: PLC0415
    now = now if now is not None else time.time()
    st = state_of or _pr_state
    cap = hard_cap_s()
    for r in rows or []:
        try:
            j = r.get("journey") if isinstance(r.get("journey"), dict) else {}
            sid = str(r.get("id") or "")
            if not sid or j.get("status") != vd.RUNNING:
                continue
            age = _age_s(j.get("at"), now)
            gate = r.get("gate") if isinstance(r.get("gate"), dict) else {}
            if age is not None and age >= MERGED_MIN_AGE_S and gate.get("prs") and _skip_closed_on() \
                    and await asyncio.to_thread(all_closed, gate, st):
                _cancel_own(sid)
                await asyncio.to_thread(_record_closed, sid)
                log.info("journey.closed_prs_merged", spec_id=sid[:16], age_s=int(age))
                out["merged"].append(sid)
            elif age is not None and age >= cap and (sid in _task_of or sid in jr._active):   # orphans: triage below
                _cancel_own(sid)
                await close(sid, CAP_REASON.format(m=int(cap // 60)), gate=gate)
                log.info("journey.closed_time_cap", spec_id=sid[:16], age_s=int(age))
                out["capped"].append(sid)
            else:
                continue
            fu = await _after_close(sid)
            log.info("journey.close_followup", spec_id=sid[:16], followup=fu or "-")
        except Exception as e:  # noqa: BLE001 — one spec never stops the others
            log.warning("journey.close_failed", spec_id=str(r.get("id") or "")[:16], error=type(e).__name__)
    return out


def _record_closed(spec_id: str) -> None:
    from v2.journey import run as jr  # noqa: PLC0415
    jr._record(spec_id, {"status": vd.NOT_RUN, "reason": CLOSED_REASON, "rows": [],
                         "at": datetime.now(timezone.utc).isoformat(), "orphan_closed": True, "prs_closed": True})


async def resume_orphans(*, limit: int = 2, rows: Optional[list] = None, state_of=None) -> dict:
    """Re-run at most limit orphaned checks per pass, each once. sq-draft r4 (journey-orphan-skip-closed,
    default on): an orphan whose PRs are all closed / merged is closed as not run — no build is spent on it
    (spec_f87c28f8: v1API#453 + Studyportal#257 were closed, the sweep still re-ran it)."""
    if not _flag_on():
        return {"off": True}
    from v2.journey import run as jr  # noqa: PLC0415
    rows = await asyncio.to_thread(_running_rows) if rows is None else rows
    done = await close_done_or_overdue(rows, state_of=state_of)        # journey-merged-close
    gone = set(done["merged"]) | set(done["capped"])
    rows = [r for r in rows if str(r.get("id")) not in gone]
    by = {str(r.get("id")): r for r in rows}
    if _close_on():
        ids, closing = triage(rows, active=jr._active)
    else:
        ids, closing = orphans(rows, active=jr._active), []
    shut = []
    if ids and _skip_closed_on():
        st = state_of or _pr_state
        for sid in list(ids):
            if await asyncio.to_thread(all_closed, (by.get(sid) or {}).get("gate") or {}, st):
                ids.remove(sid)
                shut.append(sid)
        for sid in shut:            # nothing to verify: the record gets its reason, the closed PRs are left alone
            await asyncio.to_thread(jr._record, sid, {"status": vd.NOT_RUN, "reason": CLOSED_REASON, "rows": [],
                                                     "at": datetime.now(timezone.utc).isoformat(),
                                                     "orphan_closed": True, "prs_closed": True})
            log.info("journey.orphan_prs_closed", spec_id=sid[:16])
            if _merged_on():
                await _after_close(sid)
    ids = ids[:limit]
    if _close_on():
        for sid, why in closing[:10]:
            await close(sid, why, gate=(by.get(sid) or {}).get("gate") or {})
            if _merged_on():
                await _after_close(sid)
    now = time.time()
    for sid in ids:
        r = by.get(sid) or {}
        age = _age_s((r.get("journey") or {}).get("at"), now)
        # older than a day: the requester moved on — the PR gets its result, no late chat card
        await resume(sid, gate=r.get("gate") or {}, tenant_id=str(r.get("tenant_id") or ""),
                     resumed=int((r.get("journey") or {}).get("resumed") or 0) + 1,
                     notify=age is not None and age <= ORPHAN_MAX_AGE_S)
    return {"running": len(rows) + len(gone), "resumed": len(ids), "closed": len(closing[:10]) + len(shut) + len(gone),
            **({"prs_closed": len(shut) + len(done["merged"])} if shut or done["merged"] else {}),
            **({"capped": len(done["capped"])} if done["capped"] else {})}


async def journey_orphan_sweep(ctx):  # noqa: ARG001 — arq cron signature
    """Worker cron (every 10 min): leader-locked resume_orphans. Never raises."""
    try:
        from job_queue.cron_lock import try_acquire_cron_lock  # noqa: PLC0415
        if not try_acquire_cron_lock("journey_orphan_sweep", ttl_seconds=300):
            return {"skipped": "leader_lock"}
        return await resume_orphans()
    except Exception as e:  # noqa: BLE001
        log.warning("journey.orphan_sweep_failed", error=type(e).__name__)
        return {"error": type(e).__name__}


__all__ = ["orphans", "triage", "close", "resume", "resume_orphans", "journey_orphan_sweep", "all_closed"]
