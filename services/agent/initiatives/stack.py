"""initiatives/stack.py — stacked project steps (Alex 2026-11-02, slowness fix #1).

Forensics (Acme ini_677e5dfb8a, 2026-11-02): a step whose PR waits for the
owner's merge kept its repo locked — step 101 (its dependency merged at 19:41)
sat 6.4 h behind PR #68's overnight merge wait. The rule now:

  * "never two steps EDITING the same repo at the same time" stays (a
    dispatched / executing step still locks its repo);
  * a repo whose only activity is open PR(s) no longer blocks: the next ready
    step on that repo STARTS ON TOP of the newest open PR's branch (its clone is
    that branch, its PR's base is that branch — a stacked PR that shows only its
    own change);
  * when the lower PR merges, the stacked PR is retargeted to the repo's default
    branch automatically (a conflict right after the retarget → the step is
    redone on the default branch);
  * when the lower PR is closed without a merge, the stacked step is redone on
    the default branch; when it gets change requests, the owner hears once that
    the step on top follows it (re-checked when the lower PR merges).
  The owner is told ONCE per stack event (progress line kind 'stacked').

Records (epic_events): 'stacked_on' {epic_spec, base_epic_spec, base_pr, branch,
base_sha, repo_full} at dispatch; 'stack_state' {epic_spec, state, ...}.
(default on). Rollback: off → the old repo lock.
2026-11-10 (Alex 13:11, v2/same_repo.py): on (default) no
NEW step stacks — every step branches from the default branch and same-repo steps
run side by side; reconcile() still retargets / redoes steps stacked before.
The public helpers never raise.
"""
from __future__ import annotations

import json
import time
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger(__name__)

EV_STACK = "stacked_on"
EV_STATE = "stack_state"
OPEN_PR = ("pr_open",)
IN_FLIGHT = ("dispatched", "executing")
REVIEW_CHECK_S = 600
_review_seen: dict = {}


def enabled() -> bool:
    return True


def _repo(s: dict) -> str:
    return (s.get("repo") or "").strip()


def urls(s: dict) -> list:
    u = (s or {}).get("pr_urls") or []
    if isinstance(u, str):
        try:
            u = json.loads(u or "[]")
        except ValueError as e:
            log.debug("project_stack_bad_pr_urls", error=str(e)[:80])
            u = []
    return [x for x in u if x]


def _data(ev: Any) -> dict:
    d = (ev or {}).get("data_json") if isinstance(ev, dict) and "data_json" in ev else ev
    return d if isinstance(d, dict) else {}


# ── PURE ─────────────────────────────────────────────────────────────────

def top_of_repo(specs: list, repo: str, stacks: Optional[dict] = None) -> Optional[dict]:
    """The open-PR step a new step on `repo` stacks on: the newest pr_open step
    of that repo no other live step is already stacked on (the top of the chain).
    None when the repo has no open PR. PURE."""
    stacks = stacks or {}
    opens = [s for s in specs if s.get("status") in OPEN_PR and _repo(s) == repo and urls(s)]
    if not opens:
        return None
    live = {int(s.get("id") or 0) for s in specs if s.get("status") in OPEN_PR + IN_FLIGHT}
    under = {int(v.get("base_epic_spec") or 0) for k, v in stacks.items() if int(k) in live}
    tops = [s for s in opens if int(s.get("id") or 0) not in under] or opens
    return max(tops, key=lambda s: int(s.get("id") or 0))


def latest_by_step(events: list) -> dict:
    """{epic_spec: newest 'stacked_on' record}. PURE."""
    out: dict = {}
    for ev in events or []:
        d = _data(ev)
        if d.get("epic_spec"):
            out[int(d["epic_spec"])] = d
    return out


def states_by_step(events: list) -> dict:
    """{epic_spec: set(states)} from 'stack_state' records. PURE."""
    out: dict = {}
    for ev in events or []:
        d = _data(ev)
        if d.get("epic_spec"):
            out.setdefault(int(d["epic_spec"]), set()).add(str(d.get("state") or ""))
    return out


def decide(stacked: dict, base: Optional[dict], done: set, *,
           base_pr: Optional[dict] = None) -> str:
    """What to do for ONE stacked step. PURE. stacked/base = epic_spec rows;
    done = its recorded states; base_pr = the lower PR's GitHub state when read.
    → '' | 'retarget' | 'rerun' | 'changes'."""
    st = stacked.get("status")
    if st not in OPEN_PR + IN_FLIGHT or "rerun" in done:
        return ""
    bst = (base or {}).get("status")
    if bst == "merged" or (base_pr or {}).get("merged"):
        return "retarget" if st in OPEN_PR and urls(stacked) and "retargeted" not in done else ""
    closed = bst in ("skipped", "failed") or (
        (base_pr or {}).get("state") == "closed" and not (base_pr or {}).get("merged"))
    if closed:
        # a running step finishes first (its PR opens on the lower branch), then is redone
        return "rerun" if st in OPEN_PR else ""
    if (base_pr or {}).get("changes_requested") and "changes" not in done:
        return "changes"
    return ""


# ── GitHub (small, injectable http) ──────────────────────────────────────

def _token(repo_full: str) -> str:
    from v2.epics import merge_watch  # noqa: PLC0415
    return merge_watch._token_for(repo_full)


def _gh(method: str, path: str, *, token: str, json_body: Any = None, http: Any = None):
    import httpx  # noqa: PLC0415
    hdr = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        hdr["Authorization"] = f"token {token}"
    client = http or httpx.Client(timeout=20.0)
    try:
        r = client.request(method, f"https://api.github.com{path}", headers=hdr, json=json_body)
        try:
            body = r.json()
        except ValueError as e:
            log.debug("project_stack_gh_non_json", code=r.status_code, error=str(e)[:80])
            body = {}
        return r.status_code, body
    finally:
        if http is None:
            client.close()


def pr_head(url: str, *, http: Any = None) -> dict:
    """{repo_full, number, branch, sha, state, merged, base, mergeable} of a PR; {} on error."""
    try:
        from v2.epics import merge_watch  # noqa: PLC0415
        p = merge_watch.parse_pr_url(url)
        if not p:
            return {}
        code, j = _gh("GET", f"/repos/{p[0]}/pulls/{p[1]}", token=_token(p[0]), http=http)
        if code != 200 or not isinstance(j, dict):
            return {}
        return {"repo_full": p[0], "number": p[1],
                "branch": (j.get("head") or {}).get("ref") or "",
                "sha": (j.get("head") or {}).get("sha") or "", "state": j.get("state") or "",
                "merged": bool(j.get("merged")), "base": (j.get("base") or {}).get("ref") or "",
                "mergeable": j.get("mergeable")}
    except Exception as e:  # noqa: BLE001
        log.warning("project_stack_pr_read_failed", error=str(e)[:200])
        return {}


def changes_requested(repo_full: str, number: int, *, http: Any = None) -> bool:
    """The newest decisive review of some reviewer asks for changes."""
    try:
        code, j = _gh("GET", f"/repos/{repo_full}/pulls/{number}/reviews?per_page=100",
                      token=_token(repo_full), http=http)
        if code != 200 or not isinstance(j, list):
            return False
        last: dict = {}
        for rv in j:
            if rv.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                last[(rv.get("user") or {}).get("login") or ""] = rv.get("state")
        return "CHANGES_REQUESTED" in last.values()
    except Exception as e:  # noqa: BLE001
        log.debug("project_stack_reviews_failed", error=str(e)[:160])
        return False


def retarget(url: str, *, http: Any = None) -> dict:
    """PATCH the stacked PR's base to the repo's default branch → {ok, base, mergeable}."""
    try:
        from v2.epics import merge_watch  # noqa: PLC0415
        from workspace.branch_resolver import github_default_branch  # noqa: PLC0415
        p = merge_watch.parse_pr_url(url)
        if not p:
            return {"ok": False}
        tok = _token(p[0])
        base = github_default_branch(p[0], token=tok, http=http) or ""
        if not base:
            return {"ok": False, "why": "no_default"}
        code, j = _gh("PATCH", f"/repos/{p[0]}/pulls/{p[1]}", token=tok,
                      json_body={"base": base}, http=http)
        ok = code == 200
        return {"ok": ok, "base": base, "code": code,
                "mergeable": (j or {}).get("mergeable") if ok and isinstance(j, dict) else None}
    except Exception as e:  # noqa: BLE001
        log.warning("project_stack_retarget_failed", error=str(e)[:200])
        return {"ok": False}


# ── records ──────────────────────────────────────────────────────────────

def _events(epic_ids, kind: str) -> list:
    try:
        from initiatives import plan_store  # noqa: PLC0415
        return plan_store.events_for([int(i) for i in epic_ids if i], kind)
    except Exception as e:  # noqa: BLE001
        log.debug("project_stack_events_failed", error=str(e)[:160])
        return []


def stacks_of(specs: list) -> dict:
    return latest_by_step(_events({s.get("epic_id") for s in specs}, EV_STACK))


def _state(es: dict, state: str, **kw) -> None:
    from initiatives import plan_store  # noqa: PLC0415
    plan_store.event(es["epic_id"], EV_STATE, {"epic_spec": int(es["id"]), "state": state,
                                               "t": time.time(), **kw})


def prepare_dispatch(stacked: dict, base: dict, *, http: Any = None) -> Optional[dict]:
    """Read the lower PR's head branch and record the stack. None → don't start
    the step this tick (GitHub unreadable / the lower PR is no longer open)."""
    try:
        from initiatives import plan_store  # noqa: PLC0415
        url = (urls(base) or [""])[0]
        head = pr_head(url, http=http) if url else {}
        if not head.get("branch") or head.get("state") != "open":
            log.info("project_stack_base_unusable", epic_spec=stacked.get("id"),
                     on=base.get("id"), state=head.get("state"))
            return None
        rec = {"epic_spec": int(stacked["id"]), "base_epic_spec": int(base["id"]),
               "base_pr": url, "branch": head["branch"], "base_sha": head.get("sha") or "",
               "repo_full": head.get("repo_full") or "", "t": time.time()}
        plan_store.event(stacked["epic_id"], EV_STACK, rec)
        log.info("project_step_stacked", epic_spec=rec["epic_spec"], on=rec["base_epic_spec"],
                 pr=url, branch=rec["branch"])
        return rec
    except Exception as e:  # noqa: BLE001
        log.warning("project_stack_prepare_failed", epic_spec=stacked.get("id"),
                    error=str(e)[:200])
        return None


# ── session side: the branch to start from / the PR base ─────────────────

def _step_of_phone(phone: str) -> tuple:
    try:
        from v2.epics import driver  # noqa: PLC0415
        got = driver.parse_epic_phone(phone or "")
        return (int(got[0]), int(got[1])) if got else (0, 0)
    except Exception as e:  # noqa: BLE001
        log.debug("project_stack_phone_failed", error=str(e)[:120])
        return 0, 0


def _status_of(es_id: int) -> str:
    try:
        import db  # noqa: PLC0415
        row = db.fetch_one("SELECT status FROM epic_specs WHERE id = %s", (int(es_id),)) or {}
        return row.get("status") or ""
    except Exception as e:  # noqa: BLE001
        log.debug("project_stack_status_failed", error=str(e)[:160])
        return ""


def base_branch_for(phone: str, repo_full: str = "") -> str:
    """The branch a project step's work starts from and its PR targets: the lower
    PR's branch while that PR is not merged; '' = the default branch. Never raises."""
    try:
        epic_id, es_id = _step_of_phone(phone)
        if not es_id:
            return ""
        rec = latest_by_step(_events([epic_id], EV_STACK)).get(es_id) or {}
        if not rec.get("branch"):
            return ""
        if repo_full and rec.get("repo_full") and \
                str(rec["repo_full"]).lower() != str(repo_full).strip().lower():
            return ""
        if "rerun" in states_by_step(_events([epic_id], EV_STATE)).get(es_id, set()):
            return ""
        if _status_of(int(rec.get("base_epic_spec") or 0)) == "merged":
            return ""
        log.info("project_stack_base_branch", epic_spec=es_id, branch=rec["branch"])
        return str(rec["branch"])
    except Exception as e:  # noqa: BLE001
        log.warning("project_stack_base_branch_failed", error=str(e)[:200])
        return ""


def session_base_branch(session: Optional[dict], repo_full: str = "") -> str:
    return base_branch_for(str((session or {}).get("phone") or ""), repo_full)


# ── the tick: retarget / redo / tell the owner once ──────────────────────

def progress_event(ms: list, es: dict, why: str, base: dict) -> Optional[dict]:
    from initiatives import progress  # noqa: PLC0415
    loc = progress._locate(ms, int(es["id"]))
    if not loc:
        return None
    m, row, i, n = loc
    return {**progress._base(m, row, i, n), "kind": "stacked", "why": why,
            "key": f"stacked:{why}:{int(es['id'])}:{int(base.get('id') or 0)}",
            "base_title": base.get("title") or "", "base_url": (urls(base) or [""])[0]}


def reconcile(tenant_id: str, ms: list, *, http: Any = None, now: Optional[float] = None) -> dict:
    """Per tick (sync — run it in a thread). → {retargeted, rerun, changes, events}."""
    out: dict = {"retargeted": [], "rerun": [], "changes": [], "events": []}
    try:
        every = [s for m in ms or [] for s in m.get("specs") or []]
        by_id = {int(s["id"]): s for s in every if s.get("id")}
        recs = stacks_of(every)
        if not recs:
            return out
        done = states_by_step(_events({s.get("epic_id") for s in every}, EV_STATE))
        now = time.time() if now is None else now
        for es_id, rec in recs.items():
            es = by_id.get(es_id)
            if not es or es.get("status") not in OPEN_PR + IN_FLIGHT:
                continue
            base = by_id.get(int(rec.get("base_epic_spec") or 0)) or {}
            base_pr = None
            if base.get("status") in OPEN_PR + IN_FLIGHT and rec.get("base_pr"):
                k = (es_id, rec["base_pr"])
                if now - _review_seen.get(k, 0) >= REVIEW_CHECK_S:   # ≤ 1 read / 10 min
                    _review_seen[k] = now
                    base_pr = pr_head(rec["base_pr"], http=http)
                    if base_pr and base_pr.get("state") == "open":
                        base_pr["changes_requested"] = changes_requested(
                            base_pr["repo_full"], base_pr["number"], http=http)
            action = decide(es, base, done.get(es_id, set()), base_pr=base_pr)
            if action == "retarget":
                r = retarget((urls(es) or [""])[0], http=http)
                if not r.get("ok"):
                    continue
                _state(es, "retargeted", base=r.get("base"))
                out["retargeted"].append(es_id)
                if r.get("mergeable") is not False:
                    continue
                action = "rerun"   # conflicts with the default branch after the merge
            if action == "rerun":
                redo(tenant_id, es, base)
                out["rerun"].append(es_id)
            elif action == "changes":
                _state(es, "changes")
                out["changes"].append(es_id)
            if action in ("rerun", "changes"):
                ev = progress_event(ms, es, action, base)
                if ev:
                    out["events"].append(ev)
    except Exception as e:  # noqa: BLE001
        log.warning("project_stack_reconcile_failed", tenant_id=tenant_id, error=str(e)[:300])
    if out["retargeted"] or out["rerun"] or out["changes"]:
        log.info("project_stack_reconciled", tenant_id=tenant_id, retargeted=out["retargeted"],
                 rerun=out["rerun"], changes=out["changes"])
    return out


def redo(tenant_id: str, es: dict, base: dict) -> None:
    """The lower PR was closed (or the retargeted PR conflicts): redo the step on
    the default branch with a fresh spec; its stacked PR is closed by the
    janitor as superseded."""
    from initiatives import plan_store, step_bounds  # noqa: PLC0415
    _state(es, "rerun", base_epic_spec=int(base.get("id") or 0))
    step_bounds.record_superseded(es, "redone on the default branch (the PR it was built on "
                                      "was closed or changed)")
    plan_store.update_epic_spec(tenant_id, int(es["id"]), status="planned", spec_id=None)
    es.update(status="planned", spec_id=None)
    log.info("project_stack_redo", epic_spec=es.get("id"), on=base.get("id"))
