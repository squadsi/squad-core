"""initiatives/pr_auto_reopen.py — Squad reopens a step PR that ITS OWN bot closed by
mistake (2026-11-03, owner 11:16: «make Squad do by itself what we did by hand today» —
acmev1#85 was closed by our janitor as "a second PR on the step's branch" and had to be
reopened by hand with bounds_modify.reopen_pr).

Rule:
  * a PR that Squad's bot closed for a step (janitor: superseded / duplicate / zombie — the
    'zombie_pr_closed' epic events), and
  * every PR the step points at was closed by our bot (none of its recorded PRs is open or
    closed by a person), the step is not merged / done / skipped and is not being redone, and
  * on GitHub: the PR is closed, unmerged, closed_by is our app (never a person), its branch
    still exists, and none of the step's other PRs is open or was closed by a person
  → Squad reopens the NEWEST such PR (bounds_modify.reopen_pr: same branch, nothing
    re-created), comments why on the PR, records epic event 'zombie_pr_reopened'
    {how: auto, actor: system} + audit_log 'pr.auto_reopened'.
A PR closed by a human is never reopened; a final verdict (person / merged / branch gone) is
recorded once ('pr_auto_reopen_skipped') so GitHub is not asked again until our bot closes
that PR again. Loop guard: at most MAX_AUTO automatic reopens per PR.
When: the project tick, right after the janitor (initiatives/execution.py) — so also right
after any bot close. Throttled per project (GAP_S). Never raises.
Reads PR metadata only — never the customer's code.
"""
from __future__ import annotations

import re
import time
from typing import Callable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

EV_SKIP = "pr_auto_reopen_skipped"
AUDIT_ACTION = "pr.auto_reopened"
MAX_AUTO = 2
GAP_S = 300
NOT_ELIGIBLE = ("merged", "done", "completed", "skipped", "cancelled", "planned", "dispatched",
                "executing")
FINAL = ("closed by a person", "merged", "branch gone")
_LAST: dict = {}


def enabled(tenant_id: str = "") -> bool:
    raw = ""
    try:
        raw = ""
    except Exception as e:  # noqa: BLE001 — flag store down → env
        log.debug("pr_auto_reopen_flag_read_failed", error=str(e)[:120])
    raw = (raw or "on" or "on").strip().strip('"').lower()
    return raw not in ("off", "false", "0", "no")


def _num(url: str) -> int:
    m = re.search(r"/pull/(\d+)", url or "")
    return int(m.group(1)) if m else 0


def _ts(ev: dict) -> float:
    t = ev.get("_ts")
    try:
        return float(t.timestamp()) if hasattr(t, "timestamp") else float(t or 0)
    except (TypeError, ValueError) as e:
        log.debug("pr_auto_reopen_bad_ts", error=str(e)[:80])
        return 0.0


def is_bot(login: str) -> bool:
    """PURE. Squad's own GitHub app (the closer / author login)."""
    lg = str(login or "").strip().lower()
    return lg.endswith("[bot]") and "squadcode" in lg


# ── PURE: which steps may need a reopen (no GitHub call) ─────────────────

def _last_close(closed: list) -> dict:
    out: dict = {}
    for ev in closed or []:
        u = str(ev.get("url") or "")
        if u:
            out[u] = max(out.get(u, 0.0), _ts(ev))
    return out


def handled(url: str, last_close: float, reopened: list, skipped: list) -> bool:
    """PURE. The latest bot close of url was already answered (reopened / final skip), or the
    loop guard is reached."""
    mine = [e for e in reopened or [] if str(e.get("url") or "") == url]
    if sum(1 for e in mine if e.get("how") == "auto") >= MAX_AUTO:
        return True
    if any(_ts(e) >= last_close for e in mine):
        return True
    return any(str(e.get("url") or "") == url and _ts(e) >= last_close for e in skipped or [])


def prefilter(steps: list, closed: list, reopened: list, skipped: list) -> list:
    """PURE. [(step, [bot-closed urls of the step, newest first])] — only steps whose every
    recorded PR was closed by our bot, not done / not being redone, with an unanswered close."""
    last = _last_close(closed)
    by_step: dict = {}
    for ev in closed or []:
        u = str(ev.get("url") or "")
        if u:
            by_step.setdefault(int(ev.get("step") or 0), set()).add(u)
    out = []
    for s in steps or []:
        bot = by_step.get(int(s.get("id") or 0)) or set()
        if not bot or s.get("status") in NOT_ELIGIBLE:
            continue
        if any(u not in bot for u in s.get("pr_urls") or []):
            continue      # the step points at a PR our bot did not close (open / a person's call)
        if any(not handled(u, last.get(u, 0.0), reopened, skipped) for u in bot):
            out.append((s, sorted(bot, key=_num, reverse=True)))
    return out


def decide(step: dict, bot_urls: list, states: dict) -> tuple:
    """PURE. (url to reopen | '', why). states[url] = {state, merged, closed_by, branch}."""
    if step.get("status") in NOT_ELIGIBLE:
        return "", "step not eligible"
    urls = list(dict.fromkeys(list(step.get("pr_urls") or []) + list(bot_urls or [])))
    for u in urls:
        st = states.get(u) or {}
        if not st:
            return "", "state unknown"
        if st.get("state") == "open":
            return "", "the step has an open PR"
        if st.get("merged"):
            return "", "merged"
        if not is_bot(st.get("closed_by") or ""):
            return "", "closed by a person"
    for u in sorted(bot_urls or [], key=_num, reverse=True):
        if (states.get(u) or {}).get("branch") is False:
            continue
        return u, "closed by Squad's bot; the step has no other open PR"
    return "", "branch gone"


# ── glue (GitHub GET + bounds_modify.reopen_pr) ──────────────────────────

def _state(tenant_id: str, url: str) -> dict:
    from initiatives import bounds_modify as bm  # noqa: PLC0415
    m = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", url or "")
    if not m:
        return {}
    full, num = m.group(1), int(m.group(2))
    httpx, h, ok = bm._gh(tenant_id, full)
    if not ok:
        return {}
    pj = httpx.get(f"https://api.github.com/repos/{full}/pulls/{num}", headers=h, timeout=15)
    if pj.status_code != 200:
        return {}
    p = pj.json() or {}
    out = {"state": p.get("state"), "merged": bool(p.get("merged")), "closed_by": ""}
    if p.get("state") == "closed" and not p.get("merged"):
        ij = httpx.get(f"https://api.github.com/repos/{full}/issues/{num}", headers=h,
                       timeout=15)
        if ij.status_code == 200:
            out["closed_by"] = ((ij.json() or {}).get("closed_by") or {}).get("login") or ""
        ref = (p.get("head") or {}).get("ref") or ""
        br = httpx.get(f"https://api.github.com/repos/{full}/branches/{ref}", headers=h,
                       timeout=15) if ref else None
        out["branch"] = bool(br is not None and br.status_code == 200)
    return out


def _events(eids, kind: str) -> list:
    from initiatives import step_bounds as sb  # noqa: PLC0415
    return sb._events(eids, kind)


def run(tenant_id: str, ini: dict, steps: list, *, fetch: Optional[Callable] = None,
        reopen: Optional[Callable] = None, now: Optional[float] = None,
        force: bool = False) -> dict:
    """The tick hook. {reopened: [urls], skipped: [{step, why}]}. Never raises."""
    out: dict = {"reopened": [], "skipped": []}
    try:
        iid = (ini or {}).get("id") or ""
        if not steps or not enabled(tenant_id):
            return out
        now = time.time() if now is None else now
        if not force and now - _LAST.get(iid, 0.0) < GAP_S:
            return out
        _LAST[iid] = now
        from initiatives import bounds_modify as bm  # noqa: PLC0415
        from initiatives import plan_store  # noqa: PLC0415
        from initiatives import step_bounds as sb  # noqa: PLC0415
        eids = {s.get("epic_id") for s in steps if s.get("epic_id")}
        closed = _events(eids, sb.EV_CLOSED)
        if not closed:
            return out
        todo = prefilter(steps, closed, _events(eids, bm.EV_REOPENED), _events(eids, EV_SKIP))
        for s, bot_urls in todo:
            urls = list(dict.fromkeys(list(s.get("pr_urls") or []) + bot_urls))
            states = {u: (fetch or _state)(tenant_id, u) for u in urls}
            url, why = decide(s, bot_urls, states)
            if not url:
                if why in FINAL:
                    for u in bot_urls:
                        plan_store.event(s["epic_id"], EV_SKIP, {"epic_spec": int(s["id"]),
                                                                 "url": u, "why": why})
                out["skipped"].append({"step": int(s["id"]), "why": why})
                continue
            res = (reopen or bm.reopen_pr)(
                tenant_id, url, "Squad closed it by mistake and the step has no other open PR")
            if not res.get("reopened"):
                out["skipped"].append({"step": int(s["id"]), "url": url,
                                       "why": res.get("why") or "reopen failed"})
                continue
            if url not in (s.get("pr_urls") or []):    # the step tracks the PR it delivers
                import json  # noqa: PLC0415
                plan_store._db().execute(
                    "UPDATE epic_specs SET pr_urls = COALESCE(pr_urls, '[]'::jsonb) || %s::jsonb, "
                    "updated_at = now() WHERE id = %s", (json.dumps([url]), int(s["id"])))
            plan_store.event(s["epic_id"], bm.EV_REOPENED, {
                "epic_spec": int(s["id"]), "url": url, "actor": "system", "how": "auto",
                "why": why})
            from security import audit  # noqa: PLC0415
            audit.record(AUDIT_ACTION, tenant_id=tenant_id, actor="system", actor_name="squad",
                         target=url[:300], project_id=iid,
                         details={"epic_spec": int(s["id"]), "why": why,
                                  "step": str(s.get("title") or "")[:200]})
            out["reopened"].append(url)
            log.warning("project_pr_auto_reopened", tenant_id=tenant_id, initiative_id=iid,
                        epic_spec=int(s["id"]), pr=url[-80:])
    except Exception as e:  # noqa: BLE001
        log.warning("pr_auto_reopen_failed", initiative_id=(ini or {}).get("id"),
                    error=str(e)[:300])
    return out


__all__ = ["decide", "enabled", "handled", "is_bot", "prefilter", "run"]
