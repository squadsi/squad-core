"""v2/repro_reprove.py — Squad re-proves a bug fix itself after its reproduction missed (sq-repro-gate, owner
2026-11-24, SQ-ca415d2a / v1API#468).

The finalize-time reproduce gate runs once. When it ended «unproven» (green→green: the test never showed the bug) or
«skip», the PR stayed a draft forever with «لم يثبت الإصلاح…» — nothing ever tried again. reprove() runs the improved
gate (v2/test_placement: the test is placed where it compiles, run focused, a non-run is no signal; retries carry the
code-derived failing condition + the data to seed; then ONE targeted test of the changed logic) on the PR head against
its pre-PR base, records the new receipt on the spec (reproduce_verify, with tries / exhausted / reproved_at) and
re-gates QUIETLY, so the PR follows pr_ready_gate (ready, or one honest line). Bounded: once per spec unless force.
Called by build_proof.reverify (the quiet operator re-verify). (default on). Never raises.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Optional

from observability.logging import get_logger

log = get_logger("squadcode.repro_reprove")

_REDO = ("unproven", "skip")
def needs(analysis: Any, force: bool = False) -> bool:
    """PURE. True when the spec's reproduce receipt is unproven / skip and Squad has not re-proved it yet."""
    rv = (analysis or {}).get("reproduce_verify") if isinstance(analysis, dict) else None
    if not isinstance(rv, dict) or str(rv.get("action") or "") not in _REDO:
        return False
    return force or not rv.get("reproved_at")


# sq-pr159-behaviour (acmev1#159, owner 2026-11-25): the «symptom STILL reproduces» receipt that held the
# PRs was taken at 11:37 on head 3d2416ab — a head that did not even compile (CodeBuild 59b19187 red) — and on the
# FIRST PR of the spec (acmev1, C#) although the diagnosed root cause lives in another repo (v2,
# statics_view.profit_of_academy). Squad's self-heal then moved the head to a green build (fba74992), but a «repair»
# receipt is never re-proved, so the stale red held all three PRs. Now: the receipt
# records the PR + head it was proven on; the proof targets the PR of the root-cause project; a red receipt whose PR
# head moved since (or that was proven on a PR other than the root-cause one) is proven again on the current head.
def stale_on(tenant_id: str = "") -> bool:
    return True


def target_pr(prs: list, root_project: str = "") -> dict:
    """PURE. The PR to prove the fix on: the one of the diagnosed root-cause project, else the first."""
    rows = [p for p in prs or [] if isinstance(p, dict) and p.get("url")]
    for p in rows:
        if root_project and str(p.get("project_id") or "") == root_project:
            return p
    return rows[0] if rows else {}


def _same_head(a: str, b: str) -> bool:
    a, b = str(a or "").strip().lower(), str(b or "").strip().lower()
    return bool(a and b) and (a.startswith(b) or b.startswith(a))


def stale_red(analysis: Any, heads: Optional[dict], root_pr: str = "") -> bool:
    """PURE. The receipt says the fix did not work (a «repair» red), but it no longer describes the PR: it was proven
    on another PR than the root-cause one, or the PR's head moved since (no head recorded = an old receipt: stale
    once a current green head is known). heads = {pr_url: current head sha} of PRs whose build is green now."""
    rv = (analysis or {}).get("reproduce_verify") if isinstance(analysis, dict) else None
    if not isinstance(rv, dict) or str(rv.get("action") or "").strip().lower() != "repair":
        return False
    if rv.get("new_passed") is not False:
        return False
    heads = {str(k): str(v or "") for k, v in (heads or {}).items() if v}
    pr = str(rv.get("pr") or "")
    if root_pr and pr and pr != root_pr and root_pr in heads:
        return True
    cur = heads.get(pr) if pr else (heads.get(root_pr) if root_pr else "")
    if not cur:
        return False
    return not _same_head(str(rv.get("head") or ""), cur)


def _git(path: str, *args: str, timeout: int = 120):
    from workspace.child_env import scrubbed_run  # noqa: PLC0415
    return scrubbed_run(["git", *args], cwd=path, capture_output=True, text=True, timeout=timeout)


def _local_pr_meta(pr_url: str) -> dict:
    """The PR of a local git host (local://owner/repo/pull/N) from its record + the bare repo's refs (pytest #14853
    run 3: the re-prove read only GitHub and reported «pr_unreadable» for every local PR)."""
    try:
        import githost  # noqa: PLC0415
        from githost.local import parse_url  # noqa: PLC0415
        parsed = parse_url(pr_url or "")
        host = githost.current()
        if not parsed or not hasattr(host, "list_pull_requests"):
            return {}
        repo, num = parsed
        pr = next((p for p in host.list_pull_requests(repo) if p.number == num), None)
        if pr is None:
            return {}
        return {"num": num, "head": host.branch_sha(repo, pr.head) or pr.head_sha or "", "branch": pr.head,
                "base_ref": pr.base, "base_sha": host.branch_sha(repo, pr.base) or "",
                "state": str(pr.state or ""), "local": True}
    except Exception as e:  # noqa: BLE001
        log.debug("repro_reprove.local_pr_failed", error=type(e).__name__)
        return {}


def _pr_meta(pr_url: str) -> dict:
    if str(pr_url or "").startswith("local://"):
        return _local_pr_meta(pr_url)
    import httpx  # noqa: PLC0415

    from v2.epics.merge_watch import _token_for  # noqa: PLC0415
    from v2.orchestration.success_gate import parse_pr  # noqa: PLC0415
    parsed = parse_pr(pr_url)
    if not parsed:
        return {}
    repo, num = parsed
    tok = _token_for(repo) or ""
    if not tok:
        return {}
    pr = httpx.get(f"https://api.github.com/repos/{repo}/pulls/{num}", timeout=20,
                   headers={"Accept": "application/vnd.github+json", "Authorization": "token " + tok}).json() or {}
    return {"num": num, "head": (pr.get("head") or {}).get("sha") or "", "branch": (pr.get("head") or {}).get("ref") or "",
            "base_ref": (pr.get("base") or {}).get("ref") or "", "base_sha": (pr.get("base") or {}).get("sha") or "",
            "state": "merged" if pr.get("merged_at") else str(pr.get("state") or "")}


def _probe(spec_id: str, project_id: str, meta: dict, session: dict, acceptance: Any) -> Optional[dict]:
    """WORKER THREAD: checkout the PR head in the spec's workspace, run the gate head vs pre-PR base."""
    from v2 import workspace_pool
    from v2.agents.redgreen_framework import normalize_detect
    from v2.orchestration import spec_pipeline_v2 as sp
    from v2.redgreen_generator import generate_focused_test
    from v2.reproduce_verify import result_summary, verify_bug_fix
    path = workspace_pool.workspace_path(spec_id, project_id)
    if not workspace_pool.has_existing_checkout(path):
        return {"action": "skip", "detail": "no_workspace"}
    _head_ref = (f"+refs/heads/{meta['branch']}:refs/remotes/origin/sq-pr-head" if meta.get("local") and meta.get("branch")
                 else f"+refs/pull/{meta['num']}/head:refs/remotes/origin/sq-pr-head")   # local: refs/pull is pinned at open
    _git(path, "fetch", "--quiet", "origin", _head_ref,
         f"+refs/heads/{meta['base_ref']}:refs/remotes/origin/{meta['base_ref']}", timeout=300)
    if _git(path, "checkout", "--quiet", "--force", "--detach", meta["head"]).returncode != 0:
        return {"action": "skip", "detail": "head_unavailable"}
    mb = _git(path, "merge-base", meta["head"], meta["base_sha"])
    parent = (mb.stdout or "").strip() if mb.returncode == 0 else ""
    if not parent or parent == meta["head"]:
        return {"action": "skip", "detail": "no_base"}
    diff = _git(path, "diff", parent, meta["head"]).stdout or ""

    def _detect(repo, project=None):
        from agent.ci.ratchet import detect_test_command as _dtc  # noqa: PLC0415
        from v2.agents.dotnet_target import retarget_dotnet  # noqa: PLC0415
        from v2.behavioral_redgreen import changed_files  # noqa: PLC0415
        return retarget_dotnet(normalize_detect(_dtc(repo, project) or {}), repo, changed_files(diff))

    data = (session.get("data") or {}) if isinstance(session, dict) else {}
    fw = (_detect(path) or {}).get("framework", "")
    res = verify_bug_fix(
        repo_path=path, head_sha=meta["head"], parent_sha=parent,
        signal=data.get("discovery_failure_signal") or {}, root_cause=data.get("discovery_root_cause") or {},
        diff=diff, generate_test=generate_focused_test, detect=_detect,
        make_worktree=sp._rg_make_worktree, remove_worktree=sp._rg_remove_worktree,
        worktree_branch=f"rvr-{spec_id[5:13]}", timeout_s=420 if fw == "dotnet" else 180,
        acceptance_criteria=acceptance,
    )
    return result_summary(res)


def root_project(session: Any) -> str:
    """The diagnosed root-cause project of the spec's session ('' = unknown)."""
    data = (session.get("data") or {}) if isinstance(session, dict) else {}
    rc = data.get("discovery_root_cause") if isinstance(data, dict) else None
    return str((rc or {}).get("project_id") or "") if isinstance(rc, dict) else ""


async def reprove(spec_id: str, *, notify: bool = False, force: bool = False,
                  heads: Optional[dict] = None) -> dict:
    """Re-run the bug-fix proof for a spec whose reproduction missed (or whose red receipt went stale: heads = the
    current green heads per PR url); record it; quiet re-gate. Never raises."""
    out: dict = {"spec_id": spec_id, "action": "", "detail": ""}
    try:
        from v2.spec import get_spec, update_spec  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        an = sg._analysis(spec)
        import db  # noqa: PLC0415
        from v2.orchestration.session_manager import get_session_by_id  # noqa: PLC0415
        session = get_session_by_id(str(spec.get("session_id") or "")) or {}
        tid = str(spec.get("tenant_id") or "")
        _stale_on = stale_on(tid)
        prs_all = [p for p in (an.get(sg.GATE_KEY) or {}).get("prs") or [] if isinstance(p, dict) and p.get("url")]
        tgt = target_pr(prs_all, root_project(session) if _stale_on else "")
        stale = _stale_on and heads is not None and stale_red(an, heads, str(tgt.get("url") or ""))
        if not needs(an, force) and not stale:
            out["detail"] = "not_needed"
            return out
        out["stale"] = stale
        from v2.reproduce_verify import signal_is_verifiable  # noqa: PLC0415
        if not signal_is_verifiable(((session.get("data") or {}) if isinstance(session, dict) else {})
                                    .get("discovery_failure_signal")):
            out["detail"] = "signal_not_verifiable"
            return out
        if not prs_all:
            out["detail"] = "no_pr"
            return out
        pr = tgt if _stale_on else prs_all[0]
        meta = await asyncio.to_thread(_pr_meta, str(pr["url"]))
        if not meta.get("head") or not meta.get("base_sha"):
            out["detail"] = "pr_unreadable"
            return out
        pid = str(pr.get("project_id") or "")
        from v2.orchestration import spec_pipeline_v2 as sp  # noqa: PLC0415
        project = db.get_project(pid) or {}
        project = {**project, "tenant_id": project.get("tenant_id") or spec.get("tenant_id")}
        branch = meta["branch"] if meta["state"] == "open" else meta["base_ref"]
        if not await sp._lheavy_ensure_workspace(spec_id=spec_id, project_id=pid, project=project, branch=branch):
            out["detail"] = "no_workspace"
            return out
        summ = await asyncio.to_thread(_probe, spec_id, pid, meta, session, spec.get("acceptance_criteria"))
        summ = dict(summ or {"action": "skip", "detail": "probe_none"})
        summ["reproved_at"] = time.time()
        summ["was"] = {k: (an.get("reproduce_verify") or {}).get(k) for k in ("action", "detail", "test_path", "head")}
        if _stale_on:   # the receipt names what it proved: a later head / another PR makes it stale
            summ["pr"], summ["head"] = str(pr["url"]), str(meta["head"])[:12]
        await asyncio.to_thread(update_spec, spec_id, analysis={"reproduce_verify": summ})
        out.update(action=str(summ.get("action") or ""), detail=str(summ.get("detail") or "")[:200],
                   tries=summ.get("tries"), pr_state=meta["state"])
        out["gate"] = await sg.regate_spec_by_id(spec_id, quiet=not notify)
        return out
    except Exception as e:  # noqa: BLE001
        log.warning("repro_reprove.failed", spec_id=spec_id[:16], error=f"{type(e).__name__}: {str(e)[:160]}")
        out["error"] = f"{type(e).__name__}: {str(e)[:160]}"
        return out
    finally:
        log.info("repro_reprove.done", **{k: str(v)[:200] for k, v in out.items() if v})


def acceptance_of(spec_id: str) -> Any:
    """The spec's acceptance criteria, for the targeted-test fallback. Never raises."""
    try:
        from v2.spec import get_spec  # noqa: PLC0415
        return (get_spec(spec_id) or {}).get("acceptance_criteria") if spec_id else None
    except Exception as e:  # noqa: BLE001
        log.debug("repro_reprove.acceptance_read_failed", error=type(e).__name__)
        return None


def schedule(summary: Optional[dict], session: Any, sid: str, delay_s: float = 120) -> bool:
    """Finalize's reproduction missed (unproven / skip) and the targeted test had no time in its budget → re-prove in
    the background once (after finalize wrote its receipt) and re-gate quietly. True = scheduled. Never raises."""
    try:
        if str((summary or {}).get("action") or "") not in _REDO or (summary or {}).get("exhausted"):
            return False
        data = (session.get("data") or {}) if isinstance(session, dict) else {}
        spec_id = str(data.get("spec_id") or (data.get("todo_pipeline_v2") or {}).get("spec_id") or "").strip()
        if not spec_id:
            return False

        async def _later():
            await asyncio.sleep(delay_s)
            await reprove(spec_id, notify=False)
        asyncio.get_running_loop().create_task(_later())
        log.info("repro_reprove.scheduled", spec_id=spec_id[:16], sid=str(sid or "")[:12])
        return True
    except Exception as e:  # noqa: BLE001
        log.debug("repro_reprove.schedule_skipped", error=type(e).__name__)
        return False


__all__ = ["acceptance_of", "needs", "reprove", "schedule"]
