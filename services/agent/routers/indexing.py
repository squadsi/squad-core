"""
routers/indexing.py — Indexing API endpoints.
  POST /api/index/{project_id}
  GET  /api/index/{project_id}/status
Extracted from api/admin.py — logic unchanged.
"""
import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request

from api.github_app import get_token_for_tenant
from identity.permissions import get_approvers
from identity.resolver import load_json


def _require_project_in_caller_tenant(request: Request, project_id: str) -> dict:
    """Load a project by ID and verify it belongs to the caller's tenant.

    Returns the project dict on success. Raises:
      404 — project not found
      403 — project exists but is owned by a different tenant
    Used by every endpoint that takes a project_id from the URL/body, so
    a logged-in user from tenant A can NEVER trigger work against tenant
    B's project even if they correctly guess the ID. 2026-05-11.
    """
    from api.admin import get_tenant_id_from_session
    projects = load_json("projects") or {}
    project = projects.get(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    caller_tenant = get_tenant_id_from_session(request)
    project_tenant = (project.get("tenant_id") or "").strip()
    if caller_tenant and project_tenant and caller_tenant != project_tenant:
        raise HTTPException(
            status_code=403,
            detail="This project belongs to a different tenant",
        )
    return project
from api.ops_audit import audited
from indexer.context_builder import update_project_context_files
from indexer.scanner import get_index_status
from routers.auth import verify_admin_token
from shared import wa_send
from workspace.child_env import scrubbed_run as _scrubbed_run
from workspace.status import (
    ContextFileStatus,
    complete_project_indexing,
    complete_repo_indexing,
    get_project_status_summary,
    get_workspace_status_summary,
    start_project_indexing,
    start_repo_indexing,
    update_context_file_status,
    update_repo_progress,
)
from workspace.workspace_updater import regenerate_workspace_files

router = APIRouter()


@router.post("/api/index/{project_id}", dependencies=[Depends(verify_admin_token), Depends(audited("index.reindex"))])
async def api_index_project(project_id: str, request: Request, force_full: bool = False):
    """Kick off indexing in background — returns immediately, notifies admins when done.

    Query param force_full=true bypasses the delta optimizer and re-indexes
    every file. Use it when the index is suspected corrupt; default delta
    mode handles normal commits.
    """
    from identity.resolver import invalidate_cache
    invalidate_cache("load_json:projects")
    invalidate_cache("load_json")  # Clear all cached data
    # 2026-05-11 SECURITY: tenant-check before kicking off indexing —
    # otherwise a caller in tenant A could re-index tenant B's repos.
    try:
        project = _require_project_in_caller_tenant(request, project_id)
    except HTTPException as _he:
        if _he.status_code == 404:
            # Retry once — project may have just been created.
            import time
            time.sleep(1)
            invalidate_cache("load_json:projects")
            project = _require_project_in_caller_tenant(request, project_id)
        else:
            raise
    if not project.get("repos"):
        # Don't error — repos might still be saving. Return OK, indexing will be triggered later.
        return {"ok": True, "message": "No repos yet — indexing will start when repos are added"}

    admins = get_approvers(project_id)
    workspace_id = project.get("workspace_id", "default")
    tenant_id = project.get("tenant_id")
    repo_names = list(project.get("repos", {}).keys())

    # Concurrency guard: if a healthy indexing run is already in flight,
    # refuse to start another one. Without this, double-clicks (or the
    # cron + a manual click hitting the same moment) spawn parallel
    # ARQ jobs that clobber each other's `clear_repo` writes. Stale
    # runs older than 5 min are treated as crashed and reset.
    try:
        current_status = get_project_status_summary(project_id)
        if current_status.get("status") == "indexing":
            started = current_status.get("indexing_started_at")
            stale = False
            if started:
                from datetime import datetime, timezone
                try:
                    started_dt = datetime.fromisoformat(started.replace("Z", "+00:00"))
                    age_s = (datetime.now(timezone.utc) - started_dt).total_seconds()
                    if age_s > 600:  # 10 min — vectors phase can legitimately take 8-9 min on big repos
                        print(f"[indexing] Clearing stale indexing status for {project_id} (stuck {int(age_s)}s)", flush=True)
                        complete_project_indexing(project_id, 0, error=None)
                        stale = True
                except Exception:
                    pass
            if not stale:
                # Live indexing run — refuse the duplicate.
                try:
                    from workspace.index_events import emit as _ev
                    _ev(project_id, "trigger.deduped", level="warn",
                        message="Re-index requested while another run is in flight — ignored",
                        details={"existing_started_at": started})
                except Exception:
                    pass
                return {
                    "ok": True,
                    "message": "Indexing already in progress",
                    "project_id": project_id,
                    "deduplicated": True,
                }
    except Exception:
        pass

    # Mark project as indexing started (updates status in DB)
    start_project_indexing(
        project_id=project_id,
        workspace_id=workspace_id,
        tenant_id=tenant_id,
        repos=repo_names
    )

    try:
        from workspace.index_events import emit as _ev
        _ev(project_id, "project.start",
            message=f"Indexing started for project {project.get('name', project_id)}",
            details={"repos": repo_names, "tenant_id": tenant_id,
                     "workspace_id": workspace_id})
    except Exception:
        pass

    async def _do_index():
        print(f"[indexing] starting: {project_id}", flush=True)
        try:
            loop = asyncio.get_event_loop()
            total_files = 0
            has_error = False

            # Get GitHub token for this tenant (GitHub App or PAT)
            github_token = None
            if tenant_id:
                try:
                    github_token = await get_token_for_tenant(tenant_id)
                    if github_token:
                        print(f"[indexing] Got GitHub token for tenant {tenant_id}")
                except Exception as token_err:
                    print(f"[indexing] Warning: Could not get token for tenant: {token_err}")

            try:
                # Index each repo with status updates
                results = []
                repos = project.get("repos", {})

                for repo_name, repo_info in repos.items():
                    # Get full repo URL and optional branch
                    if isinstance(repo_info, dict):
                        full_repo = repo_info.get("url", "").replace("https://github.com/", "").replace(".git", "")
                        repo_branch = repo_info.get("branch")
                    else:
                        full_repo = str(repo_info).replace("https://github.com/", "").replace(".git", "")
                        repo_branch = None

                    # Mark repo as indexing started
                    start_repo_indexing(project_id, repo_name, full_repo)

                    try:
                        # Define progress callback
                        def progress_callback(msg):
                            # Extract progress from message if possible
                            if "fetched" in msg.lower() or "cloned" in msg.lower():
                                parts = msg.split("/")
                                if len(parts) >= 2:
                                    try:
                                        current = int(parts[0].split()[-1])
                                        total = int(parts[1].split()[0])
                                        progress = int((current / total) * 80)
                                        update_repo_progress(project_id, repo_name, progress, msg)
                                    except:
                                        pass

                        # Import and call index_repo with progress
                        from indexer.scanner import index_repo
                        # Capture token and branch in closure
                        _token = github_token
                        _branch = repo_branch
                        from job_queue.heavy_parse import aindex_repo  # child process + hard kill (freezefix)
                        result = await aindex_repo(index_repo, project_id, repo_name, full_repo, token=_token,
                                                   branch=_branch, progress_callback=progress_callback)
                        result["repo"] = repo_name
                        results.append(result)

                        # Mark repo as complete
                        files = result.get("files_indexed", 0)
                        is_ok = result.get("ok", False)
                        error_type = result.get("error_type")
                        permission_errors = result.get("permission_errors", 0)

                        # Determine error message
                        if not is_ok:
                            error = result.get("message", "Unknown error")
                        elif permission_errors > 0:
                            error = f"Partial: {permission_errors} files skipped (permission denied)"
                        else:
                            error = None

                        complete_repo_indexing(project_id, repo_name, files, error)

                        if not is_ok or error_type == "permission_denied":
                            has_error = True

                    except Exception as repo_err:
                        complete_repo_indexing(project_id, repo_name, 0, str(repo_err))
                        results.append({"repo": repo_name, "ok": False, "message": str(repo_err)})
                        has_error = True

                total_files = sum(r.get("files_indexed", 0) for r in results if isinstance(r, dict))

                # Build notification message
                msg = (
                    f"✅ *{project.get('name', project_id)} indexing complete!*\n"
                    f"📂 {total_files} files indexed\n"
                )
                for res in results:
                    if isinstance(res, dict):
                        repo = res.get("repo", "")
                        if res.get("ok") or res.get("files_indexed", 0) > 0:
                            msg += f"  • {repo}: {res.get('files_indexed', 0)} files ✅\n"
                        else:
                            msg += f"  • {repo}: ❌ {res.get('message', 'failed')}\n"
                print(f"[indexing] complete: {project_id} — {total_files} files")

                # Generate context files after successful indexing
                try:
                    if total_files == 0:
                        # 0 files indexed THIS RUN (empty repo, or a soft scan-fail /
                        # delete-only or unsupported-only delta): nothing to summarize.
                        # The per-project + workspace LLM context regeneration below
                        # otherwise runs UNCONDITIONALLY — measured ~135-161s on a
                        # literally-empty repo in prod (Example-Academy/superagent,
                        # proj_706). Mark context files READY so the UI doesn't sit on
                        # "generating"; the next index that DOES find files regenerates
                        # them. The project is still registered (complete_project_indexing
                        # below). (fable: the truly-empty repo returns ok=False too, so we
                        # gate on total_files, not on has_error, and keep the message true
                        # for every 0-file case — no false "empty repo" claim.)
                        for _ef in ("claude", "readme", "agents"):
                            update_context_file_status("project", project_id, _ef, ContextFileStatus.READY)
                        for _ef in ("claude", "agents", "skills", "reasoning"):
                            update_context_file_status("workspace", workspace_id, _ef, ContextFileStatus.READY)
                        msg += "📭 No files indexed — context generation skipped (it'll generate once files are indexed)\n"
                    else:
                        # Update project context file status to "generating"
                        update_context_file_status("project", project_id, "claude", ContextFileStatus.GENERATING)
                        update_context_file_status("project", project_id, "readme", ContextFileStatus.GENERATING)
                        update_context_file_status("project", project_id, "agents", ContextFileStatus.GENERATING)

                        # 1. Update project-level context files (CLAUDE.md, README.md, AGENTS.md)
                        ctx_result = await asyncio.wait_for(
                            loop.run_in_executor(None, update_project_context_files, project_id, project),
                            timeout=120,
                        )
                        print(f"[indexing] context files updated: {ctx_result.get('updated', [])}")

                        # Update project context file status to "ready"
                        for f in ctx_result.get("updated", []):
                            fname = f.lower().replace(".md", "")
                            update_context_file_status("project", project_id, fname, ContextFileStatus.READY)

                        # 2. Update workspace-level context files
                        update_context_file_status("workspace", workspace_id, "claude", ContextFileStatus.GENERATING)
                        update_context_file_status("workspace", workspace_id, "agents", ContextFileStatus.GENERATING)
                        update_context_file_status("workspace", workspace_id, "skills", ContextFileStatus.GENERATING)
                        update_context_file_status("workspace", workspace_id, "reasoning", ContextFileStatus.GENERATING)

                        all_projects = load_json("projects")
                        # 2026-05-11 SECURITY: workspace_id alone can collide
                        # across tenants ("default" is the common case). Scope
                        # by tenant_id too so a workspace regen pulls only this
                        # tenant's projects.
                        ws_projects = {
                            pid: p for pid, p in all_projects.items()
                            if p.get("workspace_id", "default") == workspace_id
                               and (not tenant_id or p.get("tenant_id") == tenant_id)
                        }

                        # Regenerate all workspace files (CLAUDE.md, SKILLS.md, AGENTS.md, REASONING.md)
                        await asyncio.wait_for(
                            loop.run_in_executor(None, regenerate_workspace_files, workspace_id, tenant_id),
                            timeout=120,
                        )
                        print(f"[indexing] workspace files regenerated for: {workspace_id}")

                        # Update workspace context file status to "ready"
                        update_context_file_status("workspace", workspace_id, "claude", ContextFileStatus.READY)
                        update_context_file_status("workspace", workspace_id, "agents", ContextFileStatus.READY)
                        update_context_file_status("workspace", workspace_id, "skills", ContextFileStatus.READY)
                        update_context_file_status("workspace", workspace_id, "reasoning", ContextFileStatus.READY)

                        msg += "🧠 Context files updated\n"
                except Exception as ctx_err:
                    print(f"[indexing] context generation warning: {ctx_err}")
                    msg += "⚠️ Context files may need manual refresh\n"
                    # Mark context files as error
                    update_context_file_status("project", project_id, "claude", ContextFileStatus.ERROR)

                # Mark project indexing as complete
                complete_project_indexing(
                    project_id,
                    total_files,
                    error=None if not has_error else "Some repos had errors"
                )
                try:
                    from workspace.index_events import emit as _ev
                    if has_error:
                        _ev(project_id, "project.complete_with_errors", level="warn",
                            message=f"Project finished with errors — {total_files} files indexed",
                            details={"total_files": total_files,
                                     "repo_results": [
                                         {"repo": r.get("repo"), "ok": r.get("ok"),
                                          "files": r.get("files_indexed", 0)}
                                         for r in results if isinstance(r, dict)
                                     ]})
                    else:
                        _ev(project_id, "project.complete",
                            message=f"All repos indexed — {total_files} files total",
                            details={"total_files": total_files,
                                     "repos_indexed": len(results)})
                except Exception:
                    pass

            except Exception as e:
                import traceback
                print(f"[indexing] ERROR: {project_id} — {e}")
                print(traceback.format_exc())
                msg = f"❌ Indexing failed for *{project.get('name', project_id)}*: {str(e)[:150]}"

                # Mark project as error
                complete_project_indexing(project_id, 0, error=str(e)[:200])
                try:
                    from workspace.index_events import emit as _ev
                    _ev(project_id, "project.crashed", level="error",
                        message=f"Indexing pipeline crashed: {str(e)[:200]}",
                        details={"exception_type": type(e).__name__},
                        error=str(e)[:500])
                except Exception:
                    pass

            for phone in admins:
                try:
                    await wa_send(phone, msg)
                    print(f"[indexing] notified {phone}")
                except Exception as we:
                    print(f"[indexing] WA notify FAILED for {phone}: {we}")
        finally:
            print(f"[indexing] done: {project_id}", flush=True)

    def _on_index_done(task):
        exc = task.exception() if not task.cancelled() else None
        if exc:
            print(f"[indexing] TASK CRASHED for {project_id}: {exc}", flush=True)
            try:
                complete_project_indexing(project_id, 0, error=str(exc)[:200])
            except Exception:
                pass

    # Try ARQ worker (survives API restart), fall back to in-process
    async def _dispatch_indexing():
        try:
            from job_queue.enqueue import enqueue_indexing
            await enqueue_indexing(project_id, project, admins, force_full=force_full)
        except Exception as _eq_err:
            print(f"[indexing] ARQ enqueue failed, running in-process: {_eq_err}", flush=True)
            _task = asyncio.create_task(_do_index())
            _task.add_done_callback(_on_index_done)
    asyncio.create_task(_dispatch_indexing())

    return {
        "ok": True,
        "message": f"Indexing started for {project.get('name', project_id)}. You'll get a WhatsApp notification when done.",
        "project_id": project_id,
    }


@router.get("/api/index/{project_id}/status", dependencies=[Depends(verify_admin_token)])
def api_index_status(project_id: str, request: Request):
    """Returns detailed indexing status for a project from database."""
    _require_project_in_caller_tenant(request, project_id)  # Day-0 hotfix: tenant guard
    # Get status from database (accurate, real-time)
    status = get_project_status_summary(project_id)

    # Also include legacy index_meta data for backward compatibility
    legacy_repos = get_index_status(project_id)

    # Extract business role from CLAUDE.md if available
    business_role = ""
    try:
        from identity.resolver import load_json as _load_json
        from workspace.store import read_file as _store_read
        _proj = _load_json("projects").get(project_id, {})
        _tid = _proj.get("tenant_id", "")
        if _tid:
            _claude = _store_read(_tid, "project", project_id, "CLAUDE.md") or ""
            import re as _br_re
            _role_match = _br_re.search(r'\*\*Purpose:\*\*\s*(.+)', _claude)
            if _role_match:
                business_role = _role_match.group(1).strip()
    except Exception:
        pass

    # Calculate overall progress from per-repo progress
    _repos = status.get("repos", {})
    _details = _repos.get("details", [])
    _overall_progress = None
    if _details:
        _total_p = sum(r.get("progress", 0) for r in _details)
        _overall_progress = int(_total_p / len(_details))

    return {
        **status,
        "overall_progress": _overall_progress,
        "business_role": business_role,
        "legacy_repos": legacy_repos,
    }


@router.get("/api/index/{project_id}/events", dependencies=[Depends(verify_admin_token)])
def api_index_events(project_id: str, request: Request, since_id: int = 0, repo: str = None, limit: int = 200):
    """Live tail of indexing events for a project.

    Returns oldest-first within the slice so the UI can append rows. Pass
    `since_id` (highest id from the previous tick) to fetch only new events.
    Optional `repo` filter scopes to one repo within the project.
    """
    _require_project_in_caller_tenant(request, project_id)  # Day-0 hotfix: tenant guard
    from workspace.index_events import list_events as _list
    events = _list(project_id, since_id=since_id or None, repo_name=repo, limit=limit)
    return {
        "project_id": project_id,
        "count": len(events),
        "max_id": max((e.get("id") or 0) for e in events) if events else (since_id or 0),
        "events": events,
    }


@router.get("/api/workspaces/{workspace_id}/status", dependencies=[Depends(verify_admin_token)])
def api_workspace_status(workspace_id: str, request: Request):
    """Returns detailed status for a workspace from database."""
    from api.admin import require_workspace_in_tenant
    require_workspace_in_tenant(request, workspace_id)  # Day-0 hotfix: tenant guard
    return get_workspace_status_summary(workspace_id)


@router.get("/api/projects/{project_id}/ci-status", dependencies=[Depends(verify_admin_token)])
def api_ci_status(project_id: str, request: Request):
    """Check if project has a CI workflow."""
    import asyncio

    from ci_generator import detect_stack, has_ci_workflow
    from workspace.local_repo import LocalRepoManager

    project = _require_project_in_caller_tenant(request, project_id)

    repos = project.get("repos", {})
    results = {}
    for repo_name in repos:
        try:
            github_token = None
            tenant_id = project.get("tenant_id")
            if tenant_id:
                try:
                    from api.github_app import get_token_for_tenant
                    loop = asyncio.new_event_loop()
                    github_token = loop.run_until_complete(get_token_for_tenant(tenant_id))
                    loop.close()
                except Exception:
                    pass
            if not github_token:
                from identity.github_token import get_github_token
                github_token = get_github_token()

            mgr = LocalRepoManager(project_id, {repo_name: repos[repo_name]}, github_token or "")
            repo_path = mgr.ensure_repo(repo_name)
            has_ci = has_ci_workflow(str(repo_path))
            stack = detect_stack(str(repo_path))
            results[repo_name] = {"has_ci": has_ci, "stack": stack}
        except Exception as e:
            results[repo_name] = {"has_ci": False, "stack": None, "error": str(e)[:200]}

    return {"project_id": project_id, "repos": results}


@router.post("/api/projects/{project_id}/setup-ci", dependencies=[Depends(verify_admin_token)])
async def api_setup_ci(project_id: str, request: Request):
    """Generate CI workflow and push as a PR."""
    import subprocess
    import tempfile

    from ci_generator import ensure_ci_workflow
    from workspace.local_repo import LocalRepoManager

    project = _require_project_in_caller_tenant(request, project_id)

    repos = project.get("repos", {})
    if not repos:
        raise HTTPException(status_code=400, detail="No repos in project")

    # Get GitHub token
    github_token = None
    tenant_id = project.get("tenant_id")
    if tenant_id:
        try:
            from api.github_app import get_token_for_tenant
            github_token = await get_token_for_tenant(tenant_id)
        except Exception:
            pass
    if not github_token:
        from identity.github_token import get_github_token
        github_token = get_github_token()
    if not github_token:
        raise HTTPException(status_code=400, detail="No GitHub token available")

    created = []
    for repo_name, repo_val in repos.items():
        if isinstance(repo_val, dict):
            full_repo = repo_val.get("url", "").replace("https://github.com/", "").replace(".git", "")
        else:
            full_repo = str(repo_val).replace("https://github.com/", "").replace(".git", "")

        try:
            mgr = LocalRepoManager(project_id, {repo_name: full_repo}, github_token)
            repo_path = mgr.ensure_repo(repo_name, force_pull=True)

            ci_result = ensure_ci_workflow(str(repo_path))
            if not ci_result["created"]:
                continue

            # Create branch, commit, push, PR.
            # Phase D: D7 — was a raw subprocess.run chain with no
            # askpass, no retry, no PR dedupe, and `base="main"`
            # hardcoded (broke on Acme/acmev1 whose default
            # is master). Now:
            #   - resolve the actual default branch (cached via
            #     pr_lifecycle.resolve_default_branch);
            #   - dedupe PR via pr_lifecycle._find_open_pr;
            #   - retry on 422 'head ref' (read-replica lag).
            branch = __import__("branding").branch("setup-ci")
            _scrubbed_run(["git", "checkout", "-b", branch], cwd=str(repo_path), capture_output=True)
            _scrubbed_run(["git", "add", ".github/"], cwd=str(repo_path), capture_output=True)
            _scrubbed_run(["git", "commit", "-m", "ci: add GitHub Actions build + test workflow\n\nGenerated by Squad"],
                          cwd=str(repo_path), capture_output=True)

            remote_url = f"https://x-access-token:{github_token}@github.com/{full_repo}.git"
            _scrubbed_run(["git", "remote", "set-url", "origin", remote_url], cwd=str(repo_path), capture_output=True)
            push_r = _scrubbed_run(["git", "push", "-u", "origin", branch, "--force"],
                                   cwd=str(repo_path), capture_output=True, text=True, timeout=60)

            if push_r.returncode == 0:
                from pr_lifecycle.pr import (  # noqa: PLC0415
                    _find_open_pr,
                    resolve_default_branch,
                )
                # Resolve the real default branch — never hardcode "main".
                try:
                    _base_branch_real = await resolve_default_branch(full_repo, github_token)
                except Exception:
                    _base_branch_real = "main"

                pr_url = ""
                # Dedupe: if a PR for this branch is already open, use it.
                try:
                    _existing_pr = await _find_open_pr(full_repo, branch, github_token)
                    if _existing_pr and _existing_pr.url:
                        pr_url = _existing_pr.url
                except Exception:
                    pass

                if not pr_url:
                    import httpx as _httpx
                    async with _httpx.AsyncClient(timeout=30) as _pr_cli:
                        for _attempt in range(3):
                            try:
                                _pr_resp = await _pr_cli.post(
                                    f"https://api.github.com/repos/{full_repo}/pulls",
                                    headers={
                                        "Authorization": f"token {github_token}",
                                        "Accept": "application/vnd.github+json",
                                    },
                                    json={
                                        "title": "ci: add GitHub Actions build + test workflow",
                                        "body": f"## Generated by Squad\n\nAdds CI workflow for **{ci_result['stack']}** project.\n\n- Runs on every PR to main/master\n- Build step verifies compilation\n- Test step runs project tests",
                                        "head": branch,
                                        "base": _base_branch_real,
                                    },
                                )
                                if _pr_resp.status_code in (200, 201):
                                    pr_url = _pr_resp.json().get("html_url", "")
                                    break
                                _body_lower = (_pr_resp.text or "").lower()
                                if (
                                    _pr_resp.status_code == 422
                                    and "head ref" in _body_lower
                                    and _attempt < 2
                                ):
                                    await asyncio.sleep(5)
                                    continue
                                break
                            except Exception as _pr_err:
                                print(
                                    f"[indexing] setup-CI PR-create attempt "
                                    f"{_attempt + 1} failed: {_pr_err}",
                                    flush=True,
                                )
                                if _attempt < 2:
                                    await asyncio.sleep(5)
                                    continue
                                break
                created.append({"repo": repo_name, "stack": ci_result["stack"], "pr_url": pr_url})
            else:
                created.append({"repo": repo_name, "stack": ci_result["stack"], "error": push_r.stderr[:200]})

            # Return to default branch (was hardcoded "main" — same bug class).
            try:
                from pr_lifecycle.pr import resolve_default_branch as _rdb
                _back = await _rdb(full_repo, github_token)
            except Exception:
                _back = "main"
            _scrubbed_run(["git", "checkout", _back], cwd=str(repo_path), capture_output=True)

        except Exception as e:
            created.append({"repo": repo_name, "error": str(e)[:200]})

    return {"ok": True, "created": created}
