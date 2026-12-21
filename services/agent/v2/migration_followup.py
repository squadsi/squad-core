"""v2/migration_followup.py — migration-followup (default on; migfix2, owner 2026-11-10
13:02 UTC).

Add the missing database change file to the EXISTING open pull request of a FINISHED request, on
the same branch — the product path for "the PR shipped without its migration" (Example v1API
PR #431, S-3T1YSE). Before this there was none: a finished spec can't get a new todo, and the
thread follow-up starts a NEW spec (spec card, approval wait, a PR comment quoting the requester,
a same-PR notice) — i.e. it impersonates the requester and prompts her again.

This path:
  * no new spec, no spec card, no approval, no PR comment, no PR description edit;
  * the generator first (v2/migration_owner.regenerate: the PR branch, restore, the repo's own
    tool, the design-time fallback, additive only, the integrity gate on the result), then — only
    when the tool can't — ONE executor pass that writes the migration by hand on the same branch
    (only migration / designer / snapshot files may change; anything else → nothing is pushed);
  * on success the needs_migration blocker is lifted, a PR the gate kept as draft is marked ready;
  * exactly ONE concise completion message, in the request's own thread and language.

Triggers: the owner card's 🔁 Generate again (from_card) and the system / owner admin path
(POST /api/admin/specs/{spec_id}/migration-followup → run(trigger="admin")).
Every run is recorded (spec.analysis 'mig_followup:<project>', audit_log). Never raises.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.migration_followup")

REC_PREFIX = "mig_followup:"
_OFF = {"off", "0", "false", "no"}
_RUNNING: set = set()
TOOL_FAILURES = ("design_time_context", "no_dbcontext", "multiple_contexts", "name_taken",
                 "sdk_mismatch", "db_connection", "migration_conflict", "tool_error", "other",
                 "build_failed", "not_restored", "tool_missing", "timeout", "not_sound")


def enabled() -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_followup.flag_failed", error=type(e).__name__)
        return True


# ── which project / PR / branch (from the request's own records) ─────────────

def items_for(spec: dict, project_id: str = "") -> list:
    """PURE. One item per project of the finished request whose migration is owed / broken:
    {project_id, pr_url, branch, stack, entity, warnings, owed} (the M4 card's item shape)."""
    from v2 import migration_check as mc  # noqa: PLC0415
    an = spec.get("analysis") if isinstance(spec.get("analysis"), dict) else {}
    gate = an.get("success_gate") if isinstance(an.get("success_gate"), dict) else {}
    pr_of = {str(p.get("project_id") or ""): str(p.get("url") or "")
             for p in gate.get("prs") or [] if isinstance(p, dict)}
    pids = sorted({str(r.get("project_id") or "") for r in mc.records_of(an)} - {""})
    out = []
    for pid in pids:
        if project_id and pid != project_id:
            continue
        recs = mc.records_of(an, pid)
        ev = mc.evaluate_request(recs)
        if not ev.get("needs_card"):
            continue
        out.append({**ev, "project_id": pid, "pr_url": pr_of.get(pid, ""),
                    "branch": next((r.get("branch") for r in reversed(recs) if r.get("branch")), ""),
                    "whole_diff": any(r.get("kind") == "whole_diff" for r in recs)})
    return out


def _designer_only(item: dict) -> dict:
    """PURE. the item reduced to its designer problems (a Designer file missing / with an
    empty BuildTargetModel) — the generator never rewrites those, the one hand-write pass does. {} when none."""
    ws = [w for w in item.get("warnings") or [] if w.get("kind") in ("designer_empty", "designer_missing")]
    return {**item, "warnings": ws, "entity": item.get("entity") or [], "designer_only": True} if ws else {}


async def _whole_diff_after(spec_id: str, item: dict, tenant_id: str, res: dict) -> dict:
    """migration-whole-diff after the generator: designer problems → the hand-write pass; an empty generation for
    an item only the whole-diff check raised → the model is consistent (record + blocker follow). Never raises."""
    try:
        from v2 import migration_whole_diff as mwd  # noqa: PLC0415
        if not item.get("whole_diff") or not mwd.on(tenant_id):
            return res
        des = _designer_only(item)
        if des and (res.get("ok") or res.get("why") == "empty"):
            hw = await _handwrite(spec_id, des, tenant_id, "not_sound")
            if res.get("ok"):
                return {**res, "designer_fixed": bool(hw.get("ok")),
                        "files": (res.get("files") or []) + (hw.get("files") or [])}
            return {**hw, "tool_why": "empty"}
        if res.get("why") == "empty" and not des:
            mwd.apply_sandbox(spec_id, str(item.get("project_id") or ""), {"verdict": "clean", "how": "generator"})
            return {**res, "ok": True, "how": "nothing_needed", "why": "", "files": []}
        return res
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_followup.whole_diff_after_failed", error=type(e).__name__)
        return res


def _whole_diff_recheck(spec_id: str, item: dict, tenant_id: str) -> None:
    """After Squad pushed: the PR's whole diff again (record + blocker) and the database-update section refreshed."""
    try:
        from v2 import migration_deploy as mdp  # noqa: PLC0415
        from v2 import migration_whole_diff as mwd  # noqa: PLC0415
        pr = {"project_id": str(item.get("project_id") or ""), "url": str(item.get("pr_url") or "")}
        v = mwd.recheck(spec_id, pr["project_id"], pr["url"], tenant_id=tenant_id)
        if v and v.get("migrations"):
            mdp.on_finalize(spec_id, pr, v, tenant_id=tenant_id)
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_followup.whole_diff_recheck_failed", error=type(e).__name__)


# ── the hand-written fallback (ONE executor pass on the PR branch) ───────────

_ALLOWED = ("/Migrations/", "/migrations/", "ModelSnapshot.cs", "schema.prisma", "db/schema.rb",
            "db/structure.sql")


def only_migration_files(paths) -> bool:
    """PURE. Every path is a migration / designer / snapshot / schema file."""
    from v2 import migration_integrity as mi  # noqa: PLC0415
    ps = [str(p or "").replace("\\", "/") for p in paths or [] if p]
    return bool(ps) and all(mi.stack_of(p)[0] or any(a in "/" + p for a in _ALLOWED) for p in ps)


async def _handwrite(spec_id: str, item: dict, tenant_id: str, why: str, *,
                     executor: Optional[Callable] = None, push: Optional[Callable] = None,
                     git: Optional[Callable] = None, get_project: Optional[Callable] = None,
                     workspace: str = "") -> dict:
    """ONE executor pass that writes the migration by hand on the PR branch; pushed only when the
    new commits touch migration files alone AND pass the integrity gate. Never raises."""
    from v2 import migration_check as mc  # noqa: PLC0415
    from v2 import migration_integrity as mi  # noqa: PLC0415
    from v2 import migration_owner as mo  # noqa: PLC0415
    pid = str(item.get("project_id") or "")
    out = {"project_id": pid, "pr_url": item.get("pr_url") or "", "ok": False, "how": "handwrite"}
    try:
        import db  # noqa: PLC0415
        project = (get_project or db.get_project)(pid) or {}
        branch = str(item.get("branch") or "")
        if not project or not branch:
            return {**out, "why": "no_project"}
        project = {**project, "tenant_id": project.get("tenant_id") or tenant_id}
        from v2 import workspace_pool  # noqa: PLC0415
        ws = workspace or workspace_pool.workspace_path(spec_id, pid)
        g = git or (lambda *a, **k: mo._git(ws, *a, **k))
        head0 = (g("rev-parse", "HEAD").stdout or "").strip()
        probs = [{"kind": "migration_missing", "path": (item.get("entity") or [{}])[0].get("path") or "",
                  "detail": f"the generator could not run: {mc.REASON_EN.get(why, mc.REASON_EN['other'])}"}]
        probs += [{"kind": w.get("kind"), "path": ", ".join(w.get("paths") or []), "detail": w.get("detail") or ""}
                  for w in item.get("warnings") or []]
        if item.get("designer_only"):   # the migrations exist, their metadata is empty
            task = ("Complete the metadata of the database migrations already on this branch: each listed migration "
                    "needs its .Designer.cs with [DbContext(...)], [Migration(\"<id>\")] and a full BuildTargetModel "
                    "(the model as it is after that migration, taken from the model snapshot). Write ONLY those "
                    "designer files."
                    + mi.repair_directive(probs[1:], str(item.get("stack") or "ef"), item.get("entity")))
        else:
            task = ("Add the missing database migration for the data-model changes already on this branch. "
                    "Write ONLY migration files (and the designer / model snapshot files the repo keeps)."
                    + mi.repair_directive(probs, str(item.get("stack") or "ef"), item.get("entity")))
        if executor is None:
            from claude_runner import run_claude_code as executor  # noqa: PLC0415
        res = await executor(task=task, project_id=pid, project=project, task_id=spec_id,
                             base_branch=branch, open_pr=False, persistent_workspace_path=ws,
                             defer_push_and_pr=True,
                             pr_meta={"tenant_id": project["tenant_id"], "spec_id": spec_id,
                                      "todo_id": "mig_followup", "todo_index": 999})
        head1 = (g("rev-parse", "HEAD").stdout or "").strip()
        cur = (g("rev-parse", "--abbrev-ref", "HEAD").stdout or "").strip()
        changed = [ln.strip() for ln in (g("diff", "--name-only", f"{head0}..{head1}").stdout or "").splitlines()
                   if ln.strip()] if head0 and head1 and head0 != head1 else []

        def _drop():
            if head0:
                g("reset", "-q", "--hard", head0)
        if not (isinstance(res, dict) and res.get("ok")) or not changed:
            _drop()
            return {**out, "why": why}
        if cur != branch or not only_migration_files(changed):
            _drop()
            _log.error("migration_followup.handwrite_rejected", spec_id=spec_id[:16], branch_ok=cur == branch,
                       files=changed[:8])
            return {**out, "why": "not_sound"}
        if res.get("migration_integrity"):
            _drop()
            return {**out, "why": "not_sound", "integrity": res.get("migration_integrity")}
        if push is None:
            from v2.orchestration import spec_pipeline_v2 as sp2  # noqa: PLC0415
            push = sp2._lheavy_push_branch
        ok, err = await push(spec_id=spec_id, project_id=pid, project=project, branch=branch,
                             expected_commit_sha=head1)
        if not ok:
            _log.warning("migration_followup.push_failed", spec_id=spec_id[:16], error=str(err)[:200])
            return {**out, "why": "push_failed"}
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        sg.clear_blocker(spec_id, mc.NEEDS_MIGRATION, pid)
        return {**out, "ok": True, "sha": head1[:12], "paths": changed[:12],
                "files": [os.path.basename(c) for c in changed if mi.stack_of(c)[0]][:4]}
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_followup.handwrite_failed", error=type(e).__name__)
        return {**out, "why": "other"}


# ── the run ──────────────────────────────────────────────────────────────────

async def run(spec_id: str, project_id: str = "", *, actor: str = "system", trigger: str = "admin",
              notify: bool = True, regenerate: Optional[Callable] = None,
              handwrite: Optional[Callable] = None, get_spec: Optional[Callable] = None,
              update_spec: Optional[Callable] = None, post: Optional[Callable] = None,
              mark_ready: Optional[Callable] = None) -> dict:
    """Add the database change file to the request's open PR(s). Returns
    {spec_id, results:[{project_id, pr_url, ok, why?, files?, how}], message}. Never raises."""
    out: dict = {"spec_id": spec_id, "results": [], "message": "", "trigger": trigger}
    if not enabled():
        return {**out, "error": "disabled"}
    if spec_id in _RUNNING:
        return {**out, "error": "already_running"}
    _RUNNING.add(spec_id)
    try:
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        spec = await asyncio.to_thread(get_spec, spec_id) or {}
        if not spec:
            return {**out, "error": "no_spec"}
        tenant_id = str(spec.get("tenant_id") or "")
        items = items_for(spec, project_id)
        if not items:
            return {**out, "error": "nothing_owed"}
        from v2 import migration_owner as mo  # noqa: PLC0415
        for item in items:
            if not item.get("pr_url") or not item.get("branch"):
                out["results"].append({"project_id": item["project_id"], "ok": False, "why": "no_workspace",
                                       "pr_url": item.get("pr_url") or ""})
                continue
            if regenerate is None:
                note = "owner: generate again" if trigger == "card" else "Squad migration follow-up"
                res = await mo.regenerate(spec_id, item, tenant_id, commit_note=note)
            else:
                res = await regenerate(spec_id, item, tenant_id)
            res = {**res, "how": res.get("how") or "generator"}
            if regenerate is None and handwrite is None:   # migration-whole-diff
                res = await _whole_diff_after(spec_id, item, tenant_id, res)
            if not res.get("ok") and res.get("why") in TOOL_FAILURES:
                res = {**await (handwrite or _handwrite)(spec_id, item, tenant_id, res.get("why") or "other"),
                       "tool_why": res.get("why"), "error_line": res.get("error_line", "")}
            if res.get("ok"):
                res["ready"] = bool(await asyncio.to_thread(mark_ready or _mark_ready, spec, item))
            out["results"].append(res)
            await asyncio.to_thread(update_spec, spec_id, analysis={REC_PREFIX + item["project_id"]: {
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "trigger": trigger,
                "actor": actor[:40], "ok": bool(res.get("ok")), "how": res.get("how"),
                "why": res.get("why") or "", "files": res.get("files") or [], "sha": res.get("sha") or "",
                "created_tables": res.get("created_tables") or [], "up_ops": res.get("up_ops") or [],
                "trimmed_ops": res.get("trimmed_ops") or [], "destructive_ops": res.get("destructive_ops") or [],
                "designtime": res.get("designtime") or "", "ready": bool(res.get("ready"))}})
            if res.get("ok") and regenerate is None and handwrite is None:
                # Squad moved the PR head → contract check + gate on it
                from v2.contracts import head_moved as _hm  # noqa: PLC0415
                res["recheck"] = await _hm.after_squad_push(item["pr_url"])
                if item.get("whole_diff") and res.get("how") != "nothing_needed":
                    await asyncio.to_thread(_whole_diff_recheck, spec_id, item, tenant_id)
            _log.warning("migration_followup.result", spec_id=spec_id[:16], project=item["project_id"][:20],
                         trigger=trigger, ok=bool(res.get("ok")), how=res.get("how"), why=res.get("why") or "",
                         files=res.get("files") or [], sha=res.get("sha") or "",
                         tables=res.get("created_tables") or [], ops=res.get("up_ops") or [])
        _audit(tenant_id, actor, spec_id, trigger, out["results"])
        out["message"] = mo.result_text(out["results"])
        if notify:
            out["delivered"] = await (post or _post_in_request_thread)(spec_id, out["results"])
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_followup.failed", error=type(e).__name__)
        return {**out, "error": type(e).__name__}
    finally:
        _RUNNING.discard(spec_id)


def _gate_allows_ready(spec: dict, item: dict) -> bool:
    """mig-ready-gated (default on): the migration was the integrity gate's reason for the draft, but the PR leaves
    draft only when pr_ready_gate has no OTHER reason left (acmev1#156, 2026-11-24: it went ready while its own
    body said «❌ متوقف» — the journey and a step were still red). Never raises (False on error)."""
    try:
        from v2.orchestration import pr_ready_gate as prg  # noqa: PLC0415
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        from v2.spec import get_spec  # noqa: PLC0415
        fresh = get_spec(str(spec.get("id") or "")) or spec
        d = prg.decide(sg._analysis(fresh), pr_url=str(item.get("pr_url") or ""),
                       project_id=str(item.get("project_id") or ""))
        left = [r.get("kind") for r in d.get("reasons") or [] if r.get("kind") not in ("needs_migration", "migration")]
        if left:
            _log.info("migration_followup.ready_held", pr=str(item.get("pr_url") or "")[-40:], reasons=left[:6])
        return not left
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_followup.ready_gate_failed", error=type(e).__name__)
        return False


def _mark_ready(spec: dict, item: dict) -> bool:
    """A PR the integrity gate kept as draft leaves draft once its migration is in (sync, best-effort)."""
    try:
        from v2 import migration_integrity as mi  # noqa: PLC0415
        an = spec.get("analysis") if isinstance(spec.get("analysis"), dict) else {}
        if not mi.drafted(an, item.get("project_id")):
            return False
        from v2.orchestration import success_gate as sg  # noqa: PLC0415
        parsed = sg.parse_pr(item.get("pr_url"))
        if not parsed:
            return False
        import httpx  # noqa: PLC0415

        from v2.epics.merge_watch import _token_for  # noqa: PLC0415
        tok = _token_for(parsed[0])
        if not tok:
            return False
        hdr = {"Authorization": "token " + tok, "Accept": "application/vnd.github+json"}
        pr = httpx.get(f"https://api.github.com/repos/{parsed[0]}/pulls/{parsed[1]}", headers=hdr,
                       timeout=20).json() or {}
        if pr.get("draft") and pr.get("node_id"):
            if not _gate_allows_ready(spec, item):
                return False
            sg._mark_ready(pr["node_id"], hdr)
            return True
    except Exception as e:  # noqa: BLE001
        _log.debug("migration_followup.ready_failed", error=type(e).__name__)
    return False


def _audit(tenant_id: str, actor: str, spec_id: str, trigger: str, results: list) -> None:
    try:
        from security import audit  # noqa: PLC0415
        audit.record("migration.followup", tenant_id=tenant_id, actor=actor or "system",
                     actor_name=actor or "system", target=spec_id, channel=trigger,
                     details={"results": [{k: r.get(k) for k in ("project_id", "ok", "why", "how", "files", "sha")}
                                          for r in results]})
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_followup.audit_failed", error=type(e).__name__)


def completion_text(results: list) -> str:
    """PURE. The ONE completion line(s), English (rendered once into the request's language)."""
    from v2 import migration_owner as mo  # noqa: PLC0415
    return mo.result_text(results)


async def _post_in_request_thread(spec_id: str, results: list) -> bool:
    """ONE message in the request's own thread (its stored language). Never raises."""
    try:
        from chat import ui  # noqa: PLC0415
        from v2 import migration_owner as mo  # noqa: PLC0415
        o = await asyncio.to_thread(mo.origin_for, spec_id, "en")
        if not o:
            _log.warning("migration_followup.no_origin", spec_id=spec_id[:16])
            return False
        here = ui.Origin.of(o["origin"])
        files = [f for r in results for f in r.get("files") or []]
        text = mo.finish(await mo.render(mo._code(completion_text(results), files), here.lang), here.lang)
        await mo._post(here, text, o.get("thread_ts") or "")
        _log.info("migration_followup.completion_sent", spec_id=spec_id[:16], lang=mo.base_lang(here.lang))
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("migration_followup.post_failed", error=type(e).__name__)
        return False


async def from_card(here, user: dict, data: dict) -> None:
    """🔁 Generate again on the owner card → this path; the ONE result line goes to the card's
    thread (the request's own thread)."""
    from v2 import migration_owner as mo  # noqa: PLC0415
    spec_id = str(data.get("spec_id") or "")
    try:
        async def _post_here(_sid: str, results: list) -> bool:
            files = [f for r in results for f in r.get("files") or []]
            await mo._post(here, mo.finish(await mo.render(mo._code(completion_text(results), files),
                                                           here.lang), here.lang),
                           str(data.get("thread_ts") or ""))
            return True
        pids = [str(i.get("project_id") or "") for i in data.get("items") or []]
        res = await run(spec_id, pids[0] if len(pids) == 1 else "", actor=str((user or {}).get("id") or ""),
                        trigger="card", post=_post_here)
        if res.get("error") and res.get("error") != "already_running":
            await mo._post(here, await mo.render("⚠️ Nothing to add: " + {
                "nothing_owed": "the database change file is already there.",
                "no_spec": "I can't find this request any more."}.get(res["error"], "it couldn't run — nothing "
                                                                     "was changed."), here.lang),
                str(data.get("thread_ts") or ""))
    finally:
        mo._RUNNING.discard(spec_id)


__all__ = ["enabled", "run", "from_card", "items_for", "only_migration_files", "completion_text",
           "REC_PREFIX"]
