"""v2/contracts/recheck.py — re-run the contract check on a PR head on demand
(2026-11-01). GitHub's "Re-run" on the "Squad contracts" check run sends
check_run.rerequested to the App; webhooks/github.handle_check_run routes it
here. Also callable by ops: 'await recheck_head("Org/repo", sha)'.

What it does: find the spec that opened this PR, collect the CURRENT heads of
every PR that spec opened, re-run route truth (v2/contracts/route_truth.py) and
re-post squadcode/contract-compliance + the "Squad contracts" check run on
each head (any conclusion, so a now-verified head stops showing grey).

The legacy treaty verdict is not recomputed (its inputs are finalize-time only):
a head whose current status is a LEGACY failure (anything but a route-truth
"Routes don't match") is left alone; otherwise the legacy side is taken as holding
(a non-failure status already says the treaty saw no proven drift). Never raises.
"""
from __future__ import annotations

import asyncio
import re

from observability.logging import get_logger

_log = get_logger("squadcode.contract_recheck")

_PR_URL = re.compile(r"github\.com/([^/]+/[^/]+)/pull/(\d+)")


def _gh(path: str, token: str, method: str = "GET"):
    import httpx  # noqa: PLC0415
    r = httpx.request(method, "https://api.github.com" + path, timeout=20,
                      headers={"Authorization": "token " + token,
                               "Accept": "application/vnd.github+json"})
    return r.status_code, (r.json() if r.content and r.headers.get("content-type", "").startswith(
        "application/json") else {})


def _spec_for_pr(repo_full: str, numbers: list) -> str:
    import db  # noqa: PLC0415
    for n in numbers:
        row = db.fetch_one(
            "SELECT t.spec_id FROM milestones m JOIN todos t ON t.id = m.todo_id "
            "WHERE m.pr_url ILIKE %s ORDER BY m.added_at DESC NULLS LAST LIMIT 1",
            (f"%github.com/{repo_full}/pull/{n}",))
        if row and row.get("spec_id"):
            return row["spec_id"]
    return ""


def _spec_prs(spec_id: str) -> tuple:
    """(tenant_id, [(repo_full, number)]) of every PR the spec opened."""
    import db  # noqa: PLC0415
    s = db.fetch_one("SELECT tenant_id FROM specs WHERE id = %s", (spec_id,)) or {}
    rows = db.fetch_all(
        "SELECT DISTINCT m.pr_url FROM milestones m JOIN todos t ON t.id = m.todo_id "
        "WHERE t.spec_id = %s AND m.pr_url IS NOT NULL", (spec_id,)) or []
    prs = []
    for r in rows:
        m = _PR_URL.search(r.get("pr_url") or "")
        if m and (m.group(1), int(m.group(2))) not in prs:
            prs.append((m.group(1), int(m.group(2))))
    return s.get("tenant_id") or "", prs


def _project_for_repo(tenant_id: str, repo_full: str) -> str:
    import db  # noqa: PLC0415
    from v2.contracts.route_truth import _repo_of  # noqa: PLC0415
    for row in db.fetch_all("SELECT id, repos FROM projects WHERE tenant_id = %s",
                            (tenant_id,)) or []:
        if _repo_of(dict(row)).lower() == (repo_full or "").lower():
            return row["id"]
    return ""


def _legacy_blocks(status_json: dict) -> bool:
    for s in (status_json or {}).get("statuses") or []:
        if s.get("context") in (__import__("branding").STATUS_CONTEXT, "squadcode/contract-compliance"):
            from v2.contracts import pr_scope as _ps  # noqa: PLC0415 — our own route verdict is re-checkable
            return (s.get("state") == "failure"
                    and not (s.get("description") or "").startswith("Routes don't match")
                    and not _ps.is_route_status(s.get("description") or ""))
    return False


async def recheck_head(repo_full: str, head_sha: str, *, token_for=None, log=None) -> dict:
    """Re-run + re-post the contract check for the spec behind this head."""
    try:
        if token_for is None:
            from v2.epics.merge_watch import _token_for as token_for  # noqa: PLC0415
        tok = await asyncio.to_thread(token_for, repo_full) or ""
        if not tok:
            return {"ok": False, "why": "no GitHub token for " + repo_full}
        st, pulls = await asyncio.to_thread(_gh, f"/repos/{repo_full}/commits/{head_sha}/pulls", tok)
        nums = [p.get("number") for p in (pulls if isinstance(pulls, list) else []) if p.get("number")]
        spec_id = await asyncio.to_thread(_spec_for_pr, repo_full, nums) if nums else ""
        if not spec_id:
            return {"ok": False, "why": f"no Squad spec opened a PR at {head_sha[:10]}"}
        tenant_id, prs = await asyncio.to_thread(_spec_prs, spec_id)
        targets = []
        for repo, n in prs:
            t2 = tok if repo == repo_full else (await asyncio.to_thread(token_for, repo) or "")
            if not t2:
                continue
            _s, pr = await asyncio.to_thread(_gh, f"/repos/{repo}/pulls/{n}", t2)
            sha = ((pr or {}).get("head") or {}).get("sha") or ""
            if not sha:
                continue
            _s, status = await asyncio.to_thread(_gh, f"/repos/{repo}/commits/{sha}/status", t2)
            if _legacy_blocks(status):
                return {"ok": False, "spec_id": spec_id,
                        "why": f"{repo}#{n} carries a treaty violation; re-check leaves it"}
            pid = await asyncio.to_thread(_project_for_repo, tenant_id, repo)
            targets.append({"project_id": pid, "sha": sha, "repo_full": repo, "github_token": t2,
                            "target_url": pr.get("html_url") or ""})
        if not targets:
            return {"ok": False, "spec_id": spec_id, "why": "no PR head readable"}
        from v2.contracts import contract_status as cs  # noqa: PLC0415
        res = await cs.publish_spec_contract_statuses(
            pr_targets=targets, enforce_result={"resolved": True, "residual": []},
            audit_catches=[], resolve_repo_token=None, log=log, spec_id=spec_id,
            all_check_runs=True)
        _log.info("contract_recheck.done", repo=repo_full, sha=head_sha[:10], spec_id=spec_id,
                  verdict=res.get("verdict"), written=res.get("written"))
        return {"ok": True, "spec_id": spec_id,
                "targets": [(t["repo_full"], t["sha"][:10]) for t in targets], **res}
    except Exception as e:  # noqa: BLE001
        _log.warning("contract_recheck.failed", repo=repo_full, error=f"{type(e).__name__}: {str(e)[:160]}")
        return {"ok": False, "why": type(e).__name__}


__all__ = ["recheck_head"]
