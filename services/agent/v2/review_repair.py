"""v2/review_repair.py — Squad fixes its own open PRs from its review findings,
silently (sq-advisor-root, owner 2026-11-19: «صلح سكواد!»).

The gap: no product path could take the problems found on a FINISHED spec and push
fixes onto its OPEN PRs without messaging anyone. Migration follow-up writes only
migrations; thread follow-up needs a customer thread reply and always sends cards;
CI-red autofix needs a red CI; contract repair runs only inside a live build.

run(spec_id, extra=None, dry=True, notify=False, max_cycles=3):
  1. review_rules_run.evaluate_spec → findings per project (auth contract, step
     security, data grounding, reuse of existing flows, picker source) + any extra
     problem lines the owner/reviewer gives per project (extra={pid: [text]}).
  2. ONE task per PR repo built from those findings (what is wrong, where, the fix;
     a shared request shape for cross-repo items so both sides match).
  3. Squad's own executor (claude_runner.run_claude_code) on the PR's own branch in
     the spec's pool workspace, push deferred; only commits that stayed on that
     branch and touched no test-only or unrelated tree are kept.
  4. dry=True: the diff is saved and the branch reset (nothing pushed, nothing sent).
     dry=False: fast-forward push to the same branch = the same PR. Never merges,
     never opens a PR, never sends a message (notify is accepted for symmetry and
     must stay False here; there is no customer message path in this module).
  5. The checks run again on the new heads; a project whose findings remain gets
     another pass (max_cycles). Every run is recorded on spec.analysis
     "review_repair" and in audit_log.

(default on; explicit trigger only — nothing calls it on its own).
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.review_repair")

SHARED_CONTEXT = ("context: {courses: [{id, name}], employees: [{id, name, departmentId}], "
                  "departments: [{id, name}]}")


def enabled(tenant_id: str = "") -> bool:
    return True


def _shape_for(entities: list) -> str:
    ents = [e for e in entities or [] if e]
    if not ents:
        return SHARED_CONTEXT
    parts = []
    for e in ents:
        extra = ", departmentId" if e == "employee" else ""
        parts.append(f"{e}s: [{{id, name{extra}}}]")
    if "employee" in ents and "department" not in ents:
        parts.append("departments: [{id, name}]")
    return "context: {" + ", ".join(parts) + "}"


def task_for(pid: str, findings: list, extra: list, pr_label: str = "") -> str:
    """PURE. The executor task for one PR repo."""
    lines = [f"Fix these problems on THIS branch ({pr_label or 'the open pull request'}). Change only what each "
             "item needs; keep everything else as it is; do not add test-only changes; do not open a new PR.", ""]
    n = 0
    for f in findings or []:
        n += 1
        role = ""
        if f.get("rule") == "data_grounding":
            shape = _shape_for(f.get("entities") or [])
            if pid == f.get("producer"):
                role = (f" YOUR SIDE (the AI service): accept an optional {shape} in the request of "
                        f"{f.get('route')} and put those records (names + ids) into the AI prompt; tell the model to "
                        "use ONLY those ids ('all employees' = every employee id; a department = its employees).")
            else:
                role = (f" YOUR SIDE (the caller): load the company's records on the server and send {shape} with "
                        f"every call to {f.get('route')} (exact field names). Use the SAME course list the "
                        "dashboard's course picker offers, and all employees (not one page).")
        elif f.get("rule") == "picker_source_mismatch":
            role = (" YOUR SIDE is the form: load its options from the list the saving endpoint checks (through "
                    "the same service/base the form saves with), not from a different service.")
        elif f.get("rule") == "auth_contract":
            role = (" YOUR SIDE serves the route: make it accept the credential the caller sends (a server-to-server "
                    "call from the backend uses the internal key; reuse the repo's existing guard for that). Do not "
                    "add a second, different guard.")
        lines.append(f"{n}. [{f.get('rule')}] {f.get('problem')} FIX: {f.get('fix')}{role}")
    for x in extra or []:
        n += 1
        lines.append(f"{n}. {x}")
    return "\n".join(lines)


PLAN_LEVEL = ("data_grounding",)   # judged on the spec's plan, so a code fix does not clear it


def _key(pid: str, f: dict) -> tuple:
    return (pid, f.get("rule"), f.get("contract") or f.get("route") or f.get("file"), f.get("line"))


def for_project(pid: str, findings: list) -> list:
    """PURE. The findings ONE repo's pass must fix. An auth mismatch is fixed on the route side
    only (the producer accepts the credential the step asked for); the caller is left alone so
    the two passes never 'fix' both sides into a new mismatch."""
    out = []
    for f in findings or []:
        if f.get("severity") not in ("blocker", "major"):
            continue          # minor = could not be proven (e.g. no back-end check found): reported, not repaired
        if f.get("rule") == "auth_contract" and f.get("producer") and pid != f.get("producer"):
            continue
        if f.get("rule") == "picker_source_mismatch" and f.get("project") and pid != f.get("project"):
            continue          # the server's check is the source of truth: the form offers what it accepts
        out.append(f)
    return out


def _git(ws: str, *a) -> str:
    return subprocess.run(["git", *a], cwd=ws, capture_output=True, text=True, timeout=300).stdout.strip()


async def _one(spec_id: str, tenant: str, pid: str, branch: str, task: str, dry: bool) -> dict:
    import db  # noqa: PLC0415
    from claude_runner import run_claude_code  # noqa: PLC0415
    from cost import context as cc  # noqa: PLC0415
    from v2 import workspace_pool as wp  # noqa: PLC0415
    from v2.orchestration import spec_pipeline_v2 as sp2  # noqa: PLC0415
    proj = db.get_project(pid) or {}
    proj = {**proj, "tenant_id": proj.get("tenant_id") or tenant}
    ok = await sp2._lheavy_ensure_workspace(spec_id=spec_id, project_id=pid, project=proj, branch=branch, force=True)
    ws = wp.workspace_path(spec_id, pid)
    if not ok or _git(ws, "rev-parse", "--abbrev-ref", "HEAD") != branch:
        return {"project_id": pid, "ok": False, "why": "workspace_not_on_pr_branch"}
    head0 = _git(ws, "rev-parse", "HEAD")
    tok = cc.update(spec_id=spec_id, tenant_id=tenant or None, project_id=pid)
    try:
        res = await run_claude_code(task=task, project_id=pid, project=proj, task_id=spec_id, base_branch=branch,
                                    open_pr=False, persistent_workspace_path=ws, defer_push_and_pr=True,
                                    pr_meta={"tenant_id": proj["tenant_id"], "spec_id": spec_id,
                                             "todo_id": "review_repair", "todo_index": 997})
    finally:
        cc.reset(tok)
    head1 = _git(ws, "rev-parse", "HEAD")
    cur = _git(ws, "rev-parse", "--abbrev-ref", "HEAD")
    files = _git(ws, "diff", "--name-only", f"{head0}..{head1}").splitlines() if head1 != head0 else []
    out = {"project_id": pid, "branch": branch, "exec_ok": bool(isinstance(res, dict) and res.get("ok")),
           "head0": head0[:12], "head1": head1[:12], "on_branch": cur == branch, "files": files[:30]}
    os.makedirs("/tmp/review_repair", exist_ok=True)
    with open(f"/tmp/review_repair/{spec_id}_{pid}.diff", "w") as fh:
        fh.write(_git(ws, "diff", f"{head0}..{head1}") if head1 != head0 else "")
    if dry or not out["exec_ok"] or cur != branch or head1 == head0:
        _git(ws, "reset", "-q", "--hard", head0)
        _git(ws, "clean", "-qfd")
        return {**out, "ok": False if not dry else out["exec_ok"] and bool(files), "pushed": False,
                "why": "dry_run" if dry else ("no_change" if head1 == head0 else "executor_failed")}
    pushed, err = await sp2._lheavy_push_branch(spec_id=spec_id, project_id=pid, project=proj, branch=branch,
                                                expected_commit_sha=head1)
    return {**out, "ok": bool(pushed), "pushed": bool(pushed), "err": str(err or "")[:200]}


async def run(spec_id: str, *, extra: Optional[dict] = None, dry: bool = True, notify: bool = False,
              max_cycles: int = 3, actor: str = "system", only: Optional[list] = None) -> dict:
    """See the module doc. Never raises; never sends a message."""
    out: dict = {"spec_id": spec_id, "dry": dry, "cycles": [], "notify": False}
    try:
        import db  # noqa: PLC0415
        from v2 import review_rules_run as rrr  # noqa: PLC0415
        from v2.spec import update_spec  # noqa: PLC0415
        from v2.thread_followup import parent_prs  # noqa: PLC0415
        spec = db.fetch_one("SELECT id, tenant_id, session_id FROM specs WHERE id = %s", (spec_id,)) or {}
        tenant = str(spec.get("tenant_id") or "")
        if not enabled(tenant):
            return {**out, "why": "flag_off"}
        prs = {p["project_id"]: p for p in parent_prs({"id": spec.get("session_id"), "tenant_id": tenant})}
        extra = dict(extra or {})
        handed: set = set()      # plan-level findings (not re-checkable on code) already fixed by a pushed pass
        for cycle in range(1, max(1, int(max_cycles)) + 1):
            ev = await rrr.evaluate_spec(spec_id)
            todo = {}
            for pid in prs:
                if only and pid not in only:
                    continue
                fs = [f for f in for_project(pid, ev["by_project"].get(pid) or []) if _key(pid, f) not in handed]
                ex = extra.get(pid) or []
                if fs or ex:
                    todo[pid] = (fs, ex)
            rec = {"cycle": cycle, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                   "findings": len(ev["findings"]), "rules": sorted({f["rule"] for f in ev["findings"]}),
                   "results": []}
            if not todo:
                out["cycles"].append(rec)
                break
            for pid, (fs, ex) in todo.items():
                pr = prs[pid]
                task = task_for(pid, fs, ex, pr.get("pr_url") or "")
                res = await _one(spec_id, tenant, pid, pr.get("branch") or "", task, dry)
                res["task"] = task[:4000]
                rec["results"].append(res)
                _log.warning("review_repair.result", spec_id=spec_id[:16], project=pid[:20], cycle=cycle,
                             ok=res.get("ok"), pushed=res.get("pushed"), files=res.get("files"), why=res.get("why"))
                if res.get("pushed"):
                    extra.pop(pid, None)       # the owner's extra lines were handed over once
                    # a plan-level finding that is re-checked on the code (code_checked) may get another pass
                    handed.update(_key(pid, f) for f in fs if f.get("rule") in PLAN_LEVEL and not f.get("code_checked"))
            out["cycles"].append(rec)
            if dry or not any(r.get("pushed") for r in rec["results"]):
                break
        final = await rrr.evaluate_spec(spec_id, write=not dry)
        out["resolved"] = final.get("resolved") or []
        out["remaining"] = [{**{k: f.get(k) for k in ("rule", "severity", "problem", "fix")},
                             "handed_to_pass": any(k in handed for k in (_key(p, f) for p in prs))}
                            for f in final["findings"]]
        if not dry:
            await asyncio.to_thread(update_spec, spec_id, analysis={"review_repair": json.loads(json.dumps({
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "actor": actor[:40],
                "cycles": [{**c, "results": [{k: r.get(k) for k in ("project_id", "ok", "pushed", "head1", "files",
                                                                     "why")} for r in c["results"]]}
                           for c in out["cycles"]],
                "resolved": out["resolved"][:20],
                "remaining": out["remaining"][:20]}, default=str))})
            try:
                from security import audit  # noqa: PLC0415
                audit.record("review.repair", tenant_id=tenant, actor=actor or "system", actor_name=actor or "system",
                             target=spec_id, channel="admin",
                             details={"cycles": len(out["cycles"]), "remaining": len(out["remaining"])})
            except Exception as e:  # noqa: BLE001
                _log.warning("review_repair.audit_failed", error=type(e).__name__)
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("review_repair.failed", spec_id=(spec_id or "")[:16], error=f"{type(e).__name__}: {str(e)[:200]}")
        return {**out, "error": f"{type(e).__name__}: {str(e)[:200]}"}


__all__ = ["enabled", "task_for", "for_project", "run", "SHARED_CONTEXT"]
