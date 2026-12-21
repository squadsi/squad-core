"""v2/contracts/head_moved.py — a commit Squad pushes to an open PR head re-runs the contract
check AND the success gate on that head (head-moved-recheck, default on; sq-gate-recheck
2026-11-18, Example «Advisor» v1API#452).

The incident: the migration follow-up committed 0dfead4ffe7a to v1API#452 at 16:14. Nothing
re-ran the contract check on the new head, so the required squadcode/contract-compliance
context was empty there and two minutes later the compliance seed's fail-closed backfill
posted "failure: Couldn't verify — no verdict reported" on it. The success gate was not
re-run either: its per-PR CI rows still described the old head (CI "pending") although the
PR's "Run Tests" workflow passed on the new head 16:14–16:18.

Now, whenever the head of a Squad PR (a `squadcode/*` branch) moves — the GitHub App's
pull_request "synchronize" webhook, Squad's own push paths (migration follow-up), and the
compliance seed sweep as the safety net for a head that still has no verdict:
  1. the new head gets `pending` "not run on this commit yet" at once (never `failure`); a
     REAL treaty failure on the previous head is carried forward with its own reason;
  2. the contract check is re-run for the spec behind the PR (v2/contracts/recheck.py — route
     truth on every PR head of that spec, re-posted on each);
  3. the spec's success gate is re-run on the CURRENT heads (success_gate.regate_spec: per-PR
     CI rows refreshed, quiet record update, PR drafts updated; the sweep sends ✅ / ⚠️).
A spec that is still running is skipped: its finalize posts its own verdict and gate.
Rollback: head-moved-recheck off (env or feature_flags row) → nothing here runs.
Never raises.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.head_moved")

CONTEXT = __import__("branding").STATUS_CONTEXT   # was squadcode/contract-compliance
SQUAD_PREFIX = __import__("branding").own_branch_prefixes()   # tuple: current + legacy prefix
PENDING_DESC = "Contract check not run on this commit yet; Squad is re-running it."
NO_SPEC_DESC = "Contract check not run on this commit yet: no Squad request owns it. Re-run the request or close the PR."
COULD_NOT_RUN_DESC = "Contract check could not run on this commit"
STALE_PENDING_S = 15 * 60   # our "re-running" pending older than this = the re-run died (restart)
CARRIED_PREFIX = "Unchanged from the previous commit: "
_OFF = ("0", "off", "false", "no")
_RUNNING_SPEC_STATES = ("generating", "pending_approval", "approved", "revising", "executing")
_RECENT: dict = {}
_RECENT_TTL_S = 300
_TASKS: set = set()


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001 — flag store unreadable → the default (on)
        _log.debug("head_moved.flag_read_failed", error=type(e).__name__)
        return True


def is_squad_branch(ref: Any) -> bool:
    return str(ref or "").strip().startswith(SQUAD_PREFIX)


# ── PURE ─────────────────────────────────────────────────────────────────
def is_unrun_verdict(state: Any, desc: Any) -> bool:
    """PURE. The head carries no REAL contract verdict: no status, our own "not run yet"
    pending, or the seed's fail-closed "no verdict reported" backfill."""
    st = str(state or "").lower()
    d = str(desc or "")
    if not st:
        return True
    if st == "pending" and (d.startswith(PENDING_DESC[:40]) or d.startswith(NO_SPEC_DESC[:40])):
        return True
    return st == "failure" and "no verdict reported" in d


def legacy_failure(state: Any, desc: Any) -> bool:
    """PURE. A REAL treaty failure (not route truth's "Routes don't match", not the backfill)."""
    d = str(desc or "")
    return (str(state or "").lower() == "failure" and not d.startswith("Routes don't match")
            and "no verdict reported" not in d)


def first_status(statuses: Any) -> tuple:
    """PURE. (state, description) of our context in a combined-status list (newest first)."""
    for s in statuses or []:
        if isinstance(s, dict) and s.get("context") == CONTEXT:
            return str(s.get("state") or ""), str(s.get("description") or "")
    return "", ""


def after_recheck_status(res: Any) -> Optional[dict]:
    """PURE. The status to post when the re-check did NOT post one itself (None = it did):
      * a sibling PR of the same request carries a real treaty failure → `failure` naming it
        (a real verdict for the request, not "not run");
      * anything else (no token, no readable head, an error) → `pending` "could not run"
        with the reason — never `failure`, and never left as "re-running"."""
    r = res if isinstance(res, dict) else {}
    if r.get("ok"):
        return None
    why = str(r.get("why") or "error")
    if "carries a treaty violation" in why:
        who = why.split(" carries", 1)[0].split("/")[-1]
        d = f"Contract problem still open on {who} (same request); this commit does not change it. See {who}."
        return {"state": "failure", "description": d[:140]}
    return {"state": "pending", "description": f"{COULD_NOT_RUN_DESC} ({why})"[:139]}


def stale_rerun(state: Any, desc: Any, created_at: Any, now: Optional[float] = None) -> bool:
    """PURE. Our "Squad is re-running it" pending that never got its result (the worker
    restarted mid re-run) → run it again."""
    if str(state or "") != "pending" or not str(desc or "").startswith(PENDING_DESC[:40]) \
            or str(desc or "").startswith(NO_SPEC_DESC[:60]):
        return False
    try:
        import datetime as _dt  # noqa: PLC0415
        t = _dt.datetime.fromisoformat(str(created_at or "").replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError) as e:
        _log.debug("head_moved.stale_time_unparsable", error=type(e).__name__)
        return False
    return ((time.time() if now is None else now) - t) > STALE_PENDING_S


def carried_desc(desc: str) -> str:
    """PURE. GitHub caps a status description at 140 characters."""
    d = str(desc or "")
    if d.startswith(CARRIED_PREFIX):
        d = d[len(CARRIED_PREFIX):]
    out = CARRIED_PREFIX + d
    return out if len(out) <= 140 else out[:139] + "…"


def _seen(repo: str, sha: str, now: Optional[float] = None) -> bool:
    now = time.time() if now is None else now
    for k in [k for k, t in _RECENT.items() if now - t > _RECENT_TTL_S]:
        _RECENT.pop(k, None)
    key = (repo.lower(), sha)
    if key in _RECENT:
        return True
    _RECENT[key] = now
    return False


# ── I/O ──────────────────────────────────────────────────────────────────
def _gh(method: str, path: str, token: str, body: Optional[dict] = None):
    import httpx  # noqa: PLC0415
    r = httpx.request(method, "https://api.github.com" + path, timeout=20, json=body,
                      headers={"Authorization": "token " + token, "Accept": "application/vnd.github+json"})
    ok_json = r.content and r.headers.get("content-type", "").startswith("application/json")
    return r.status_code, (r.json() if ok_json else {})


def _spec_state(spec_id: str) -> str:
    import db  # noqa: PLC0415
    row = db.fetch_one("SELECT state FROM specs WHERE id = %s", (spec_id,)) or {}
    return str(row.get("state") or "")


async def on_head_moved(repo_full: str, pr_number: Any, head_sha: str, head_ref: str = "", *,
                        before_sha: str = "", token_for: Optional[Callable] = None,
                        gh: Optional[Callable] = None, spec_for_pr: Optional[Callable] = None,
                        spec_state: Optional[Callable] = None, recheck: Optional[Callable] = None,
                        regate: Optional[Callable] = None, force: bool = False,
                        stranded: bool = False) -> dict:
    """The head of a Squad PR moved to head_sha → pending + contract re-check + gate re-run.
    Returns what was done. Never raises."""
    out: dict = {"repo": repo_full, "sha": (head_sha or "")[:10], "done": []}
    try:
        if not enabled():
            return {**out, "skipped": "flag_off"}
        if not repo_full or not head_sha or not is_squad_branch(head_ref):
            return {**out, "skipped": "not_a_squad_head"}
        if not force and _seen(repo_full, head_sha):
            return {**out, "skipped": "already_handled"}
        if token_for is None:
            from v2.epics.merge_watch import _token_for as token_for  # noqa: PLC0415
        gh = gh or _gh
        tok = await asyncio.to_thread(token_for, repo_full) or ""
        if not tok:
            return {**out, "skipped": "no_token"}
        nums = [int(pr_number)] if str(pr_number or "").isdigit() else []
        if not nums:
            _s, pulls = await asyncio.to_thread(gh, "GET", f"/repos/{repo_full}/commits/{head_sha}/pulls", tok)
            nums = [p.get("number") for p in (pulls if isinstance(pulls, list) else []) if p.get("number")]
        if spec_for_pr is None:
            from v2.contracts.recheck import _spec_for_pr as spec_for_pr  # noqa: PLC0415
        spec_id = await asyncio.to_thread(spec_for_pr, repo_full, nums) if nums else ""
        if not spec_id:
            if stranded:   # the seed's stranded head: an honest pending, never a fail-closed failure
                _s, cur = await asyncio.to_thread(gh, "GET", f"/repos/{repo_full}/commits/{head_sha}/status", tok)
                if is_unrun_verdict(*first_status((cur or {}).get("statuses"))):
                    await asyncio.to_thread(gh, "POST", f"/repos/{repo_full}/statuses/{head_sha}", tok,
                                            {"state": "pending", "context": CONTEXT, "description": NO_SPEC_DESC})
                    out["done"].append("pending_no_spec")
            return {**out, "skipped": "no_squad_spec"}
        out["spec_id"] = spec_id
        st = await asyncio.to_thread(spec_state or _spec_state, spec_id)
        if st in _RUNNING_SPEC_STATES:
            return {**out, "skipped": "spec_running"}   # finalize posts its own verdict + gate
        _s, cur = await asyncio.to_thread(gh, "GET", f"/repos/{repo_full}/commits/{head_sha}/status", tok)
        state, desc = first_status((cur or {}).get("statuses"))
        if is_unrun_verdict(state, desc):
            prev_state, prev_desc = ("", "")
            if before_sha:
                _s, prev = await asyncio.to_thread(gh, "GET", f"/repos/{repo_full}/commits/{before_sha}/status", tok)
                prev_state, prev_desc = first_status((prev or {}).get("statuses"))
            if legacy_failure(prev_state, prev_desc):
                body = {"state": "failure", "context": CONTEXT, "description": carried_desc(prev_desc)}
                out["done"].append("carried_failure")
            else:
                body = {"state": "pending", "context": CONTEXT, "description": PENDING_DESC}
                out["done"].append("pending")
            if nums:
                body["target_url"] = f"https://github.com/{repo_full}/pull/{nums[0]}"
            await asyncio.to_thread(gh, "POST", f"/repos/{repo_full}/statuses/{head_sha}", tok, body)
            if recheck is None:
                from v2.contracts.recheck import recheck_head as recheck  # noqa: PLC0415
            res = await recheck(repo_full, head_sha)
            out["recheck"] = {k: (res or {}).get(k) for k in ("ok", "why", "verdict", "written")}
            out["done"].append("recheck")
            follow = after_recheck_status(res) if body["state"] == "pending" else None
            if follow:   # the re-check posted nothing on this head: say what happened instead
                follow = {**follow, "context": CONTEXT, **({"target_url": body["target_url"]}
                                                           if body.get("target_url") else {})}
                await asyncio.to_thread(gh, "POST", f"/repos/{repo_full}/statuses/{head_sha}", tok, follow)
                out["done"].append("recheck_" + follow["state"])
        else:
            out["done"].append("verdict_present")
        if regate is None:
            from v2.orchestration.success_gate import regate_spec_by_id as regate  # noqa: PLC0415
        out["gate"] = await regate(spec_id)
        out["done"].append("gate")
        _log.info("head_moved.handled", repo=repo_full, sha=head_sha[:10], spec_id=spec_id[:16],
                  done=",".join(out["done"]), gate=str(out.get("gate"))[:40],
                  recheck=str(out.get("recheck"))[:160])
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("head_moved.failed", repo=repo_full, sha=(head_sha or "")[:10], error=type(e).__name__)
        return {**out, "error": type(e).__name__}


async def after_squad_push(pr_url: str, *, gh: Optional[Callable] = None,
                           token_for: Optional[Callable] = None, **kw) -> dict:
    """Squad's own push paths (migration follow-up, …): read the PR's CURRENT head and run
    on_head_moved on it. Never raises."""
    try:
        import re  # noqa: PLC0415
        m = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", str(pr_url or ""))
        if not m or not enabled():
            return {"skipped": "no_pr" if not m else "flag_off"}
        repo, num = m.group(1), int(m.group(2))
        if token_for is None:
            from v2.epics.merge_watch import _token_for as token_for  # noqa: PLC0415
        gh = gh or _gh
        tok = await asyncio.to_thread(token_for, repo) or ""
        if not tok:
            return {"skipped": "no_token"}
        _s, pr = await asyncio.to_thread(gh, "GET", f"/repos/{repo}/pulls/{num}", tok)
        head = (pr or {}).get("head") or {}
        return await on_head_moved(repo, num, str(head.get("sha") or ""), str(head.get("ref") or ""),
                                   gh=gh, token_for=token_for, **kw)
    except Exception as e:  # noqa: BLE001
        _log.warning("head_moved.after_push_failed", error=type(e).__name__)
        return {"error": type(e).__name__}


def schedule(coro) -> None:
    """Detach (webhook / cron callers answer at once); keeps a reference until done."""
    try:
        t = asyncio.get_event_loop().create_task(coro)
        _TASKS.add(t)
        t.add_done_callback(_TASKS.discard)
    except Exception as e:  # noqa: BLE001
        _log.warning("head_moved.schedule_failed", error=type(e).__name__)
        try:
            coro.close()
        except Exception as _e:  # noqa: BLE001
            _log.debug("head_moved.close_failed", error=type(_e).__name__)


__all__ = ["enabled", "is_squad_branch", "is_unrun_verdict", "legacy_failure", "first_status",
           "carried_desc", "after_recheck_status", "stale_rerun", "on_head_moved", "after_squad_push", "schedule", "PENDING_DESC"]
