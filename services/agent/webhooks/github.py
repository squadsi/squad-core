"""
webhooks/github.py — GitHub Webhook handler
Events: push, pull_request, check_run, workflow_run, deployment_status, issue_comment
"""
import asyncio
import hashlib
import hmac
import json
import os

import httpx

import channels as _channels
from approval.queue import _load as load_queue
from identity.github_token import get_github_token
from observability.logging import get_logger

WEBHOOK_SECRET  = os.getenv("GITHUB_WEBHOOK_SECRET", "")
GITHUB_TOKEN    = get_github_token()


def _webhook_secret() -> str:
    """GITHUB_WEBHOOK_SECRET, else the GitHub App's GITHUB_APP_WEBHOOK_SECRET
    (read per call; see security.webhook_verify.github_webhook_secret)."""
    from security.webhook_verify import github_webhook_secret
    return WEBHOOK_SECRET or github_webhook_secret()


def verify_signature(payload_bytes: bytes, signature: str) -> bool:
    secret = _webhook_secret()
    if not secret:
        # Secure default: reject when no secret is configured (fail closed).
        # Set SQ_ALLOW_UNSIGNED_WEBHOOKS=true ONLY for local/dev testing.
        return os.getenv("SQ_ALLOW_UNSIGNED_WEBHOOKS", "").lower() in ("1", "true", "yes")
    if not signature:
        return False
    expected = "sha256=" + hmac.new(
        secret.encode(), payload_bytes, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected.encode(), signature.encode())


async def _wa_send(phone: str, message: str):
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            await _channels.legacy_post("send", json={"to": phone, "message": message})
    except Exception as e:
        print(f"[webhook wa_send error] {e}")


def _find_requester_for_branch(branch_name: str, pr_url: str = None) -> str | None:
    """Find requester by branch name or PR URL in the approval queue."""
    try:
        queue = load_queue()
        for req in queue.values():
            # Method 1: match branch_name in changes_json
            payload     = req.get("payload", {})
            changes_raw = payload.get("changes_json", "{}")
            changes     = json.loads(changes_raw) if isinstance(changes_raw, str) else changes_raw
            if changes.get("branch_name") == branch_name:
                return req.get("requester")
            # Method 2: match by PR URL in payload
            if pr_url and payload.get("pr_url") and pr_url in payload.get("pr_url", ""):
                return req.get("requester")
    except Exception:
        pass
    return None


def _repo_matches(raw_repo, full_repo: str) -> bool:
    """projects.repos values are 'owner/repo' strings OR {url|full_repo, branch}
    dicts OR full GitHub URLs — the old `full_repo in repos.values()` matched
    only the first form (dict / URL repos never got a merge re-index)."""
    from v2.atlas_freshness import _extract_full_repo  # noqa: PLC0415
    return bool(full_repo) and _extract_full_repo(raw_repo).lower() == full_repo.strip().lower()


def _projects_for_repo(full_repo: str) -> list[tuple[str, str]]:
    """Every (project_id, alias) whose repos include full_repo (a repo may sit in
    several projects; each has its own index)."""
    out: list[tuple[str, str]] = []
    try:
        from identity.resolver import load_json
        for pid, proj in (load_json("projects") or {}).items():
            for alias, raw in ((proj or {}).get("repos") or {}).items():
                if _repo_matches(raw, full_repo):
                    out.append((pid, alias))
                    break
    except Exception as e:  # noqa: BLE001
        _merge_log.warning("github.webhook.project_lookup_failed", error=str(e)[:160])
    return out


def _find_project_for_repo(full_repo: str) -> str | None:
    found = _projects_for_repo(full_repo)
    return found[0][0] if found else None


def _find_approvers_for_repo(full_repo: str) -> list[str]:
    try:
        from identity.permissions import get_approvers
        from identity.resolver import load_json
        projects = load_json("projects")
        for pid, proj in projects.items():
            if full_repo in proj.get("repos", {}).values():
                return get_approvers(pid)
    except Exception:
        pass
    return []


# ── PR merged: the ONE side-effect path of both GitHub webhooks ───────
# The repo webhook (handle_pull_request below) and the GitHub App webhook
# (api/github_app.py, /api/github/webhook) both call on_pr_merged, so an
# App-only repo gets the same telemetry + atlas freshness as a repo-webhook
# one (sandbox run 2026-10-25: App-only repos relied on the merge-watch poll
# for specs.merged_at and never re-indexed the atlas after a merge).
PR_MERGED_ONCE_TTL_S = 24 * 3600
_merge_log = get_logger("squadcode.webhooks.pr_merged")


def _library_extract_verified(pr_url: str) -> int:
    """Extract a positive spec_library template for every VERIFIED spec owning
    pr_url. Returns how many were extracted (idempotent per spec)."""
    import db as _db  # noqa: PLC0415
    from v2.spec_library import extract_from_spec  # noqa: PLC0415
    rows = _db.fetch_all(
        "SELECT DISTINCT s.id FROM specs s JOIN todos t ON t.spec_id = s.id "
        "JOIN milestones m ON m.todo_id = t.id WHERE m.pr_url = %s AND s.state = 'completed'",
        (pr_url,)) or []
    n = 0
    for r in rows:
        if extract_from_spec(r["id"], pr_url=pr_url, triggered_by="merge_verified"):
            n += 1
    return n


async def on_pr_merged(repo: str, pr_url: str, pr_number=None, *,
                       source: str = "") -> dict:
    """A PR was merged → (1) stamp specs.merged_at of every spec owning it
    (first stamp wins), (2) enqueue ONE atlas delta re-index of the Squad
    project that owns the repo. Idempotent: the stamp keeps the first time
    and the re-index is claimed once per PR url (24 h), so a redelivery or
    BOTH webhooks firing for the same merge never double-enqueue. Never
    raises."""
    out = {"stamped": 0, "reindex": "", "project_id": None, "project_steps": []}
    url = (pr_url or "").strip()
    if not url or not repo:
        out["reindex"] = "no_pr"
        return out
    try:
        from initiatives import timestamps as _spec_ts
        out["stamped"] = await asyncio.to_thread(_spec_ts.stamp_merged_for_pr_url, url)
    except Exception as _st_err:  # noqa: BLE001 — telemetry only
        _merge_log.warning("github.webhook.merged_at_stamp_failed", pr_url=url,
                           error=str(_st_err)[:200])
    # (3) Projects: the step this PR completes is merged NOW and its project
    # ticks at once (next step + the owner's "✅ Merged" card) — not at the
    # next 5-minute poll (initiatives/merge_sync.py; idempotent CAS).
    try:
        from initiatives import merge_sync as _ms
        _sync = await asyncio.to_thread(_ms.on_merged, url, source=source or "webhook")
        out["project_steps"] = _sync.get("steps") or []
        if out["project_steps"]:
            _merge_log.info("github.webhook.project_step_merged", steps=out["project_steps"],
                            pr=pr_number, source=source or "webhook")
    except Exception as _ps_err:  # noqa: BLE001 — the poll is the safety net
        _merge_log.warning("github.webhook.project_merge_sync_failed",
                           error=str(_ps_err)[:200])
    # (4) Spec library (Phase 8): a VERIFIED spec (state 'completed' = positive
    # success gate) whose PR merged becomes a "what worked" template — the
    # write side was only ever called from the legacy claude_runner.
    try:
        await asyncio.to_thread(_library_extract_verified, url)
    except Exception as _sl_err:  # noqa: BLE001 — memory must never break the webhook
        _merge_log.warning("github.webhook.spec_library_extract_failed", error=type(_sl_err).__name__)
    try:        # sa-fixes2: the merged PR's header is rendered from the same state once (never «❌ متوقف» on a merge)
        from v2 import pr_body_v2 as _pb2
        out["header"] = (await asyncio.to_thread(_pb2.rerender_closed, url)).get("patched")
    except Exception as _hb_err:  # noqa: BLE001
        _merge_log.warning("github.webhook.merged_header_failed", error=type(_hb_err).__name__)
    _all = [p for p, _a in _projects_for_repo(repo)]
    project_id = _all[0] if _all else None
    out["project_id"] = project_id
    if not project_id:
        out["reindex"] = "no_project"
        return out
    for _other in _all[1:]:  # the same repo in another project: its index is stale too
        await _enqueue_merge_reindex(_other, url)
    try:
        from utils.once import claim_once, release
        key = f"pr_merged_reindex:{url.rstrip('/').lower()}"
        if not claim_once(key, ttl_s=PR_MERGED_ONCE_TTL_S):
            out["reindex"] = "duplicate"
            return out
        # Atlas indexes once on project add — enqueue a delta re-index
        # whenever ANY PR merges (SquadCode-authored OR developer-authored).
        # scanner._compute_git_delta diffs last_indexed_sha..HEAD, so only
        # changed files re-extract. force_full=False → the delta path.
        from identity.resolver import load_json as _lj
        _proj = (_lj("projects") or {}).get(project_id) or {}
        _admins = list(_proj.get("admins") or []) or ["github-webhook"]
        try:
            from job_queue.enqueue import enqueue_indexing
            await enqueue_indexing(project_id, _proj, _admins, force_full=False)
        except Exception:
            release(key)  # let a redelivery retry the enqueue
            raise
        out["reindex"] = "enqueued"
        _merge_log.info("github.webhook.atlas_reindex_enqueued", project_id=project_id[:14],
                        repo=repo, pr=pr_number, source=source or "webhook")
    except Exception as _re_err:  # noqa: BLE001
        # Non-fatal: a stale atlas is degraded UX, not broken state.
        out["reindex"] = "failed"
        _merge_log.warning("github.webhook.atlas_reindex_enqueue_failed",
                           project_id=project_id[:14], error=str(_re_err)[:200])
    return out


async def _enqueue_merge_reindex(project_id: str, url: str) -> None:
    try:
        from identity.resolver import load_json as _lj
        from job_queue.enqueue import enqueue_indexing
        _proj = (_lj("projects") or {}).get(project_id) or {}
        await enqueue_indexing(project_id, _proj, list(_proj.get("admins") or []) or ["github-webhook"],
                               force_full=False)
    except Exception as e:  # noqa: BLE001
        _merge_log.warning("github.webhook.atlas_reindex_enqueue_failed", project_id=project_id[:14],
                           error=str(e)[:200])


def _indexed_branch(project_id: str, alias: str) -> str:
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("SELECT last_indexed_branch FROM index_meta WHERE project_id = %s AND repo_name = %s",
                        (project_id, alias))
            row = cur.fetchone()
        return ((row or {}).get("last_indexed_branch") or "").strip()
    except Exception as e:  # noqa: BLE001
        _merge_log.debug("github.webhook.indexed_branch_failed", error=type(e).__name__)
        return ""


# ── push ──────────────────────────────────────────────────────────────
async def handle_push(payload: dict):
    """
    Handle GitHub push webhook.
    1. Refresh local clone via LocalRepoManager (force pull)
    2. Re-index if push was to main/master
    """
    ref     = payload.get("ref", "")
    branch  = ref.replace("refs/heads/", "")
    repo    = payload.get("repository", {}).get("full_name", "")
    commits = payload.get("commits", [])

    from identity.resolver import load_json
    projects = load_json("projects")

    for pid, proj in projects.items():
        repo_alias = next((k for k, v in (proj.get("repos") or {}).items() if _repo_matches(v, repo)), None)
        if repo_alias:

            # 1. Refresh local clone (auto-sync)
            try:
                from workspace.local_repo import get_manager
                mgr = get_manager(pid, proj.get("repos", {}), GITHUB_TOKEN)
                await asyncio.to_thread(mgr.pull, repo_alias, branch)
                print(f"[webhook] Auto-synced {pid}/{repo_alias} after push to {branch}")
            except Exception as e:
                print(f"[webhook] Auto-sync failed for {pid}/{repo_alias}: {e}")

            # 2. Re-index if push was to main/master.
            # 2026-05-27: route through `enqueue_indexing` (ARQ) for the
            # same reasons handle_pull_request does (idempotent job id
            # via `indexing:{pid[:12]}`, runs in the worker container
            # instead of the API container, visible to ARQ dashboards,
            # in-process fallback baked in). This is also the canonical
            # refresh trigger for the atlas freshness gate — when the
            # webhook fires, the gate sees fresh `last_indexed_sha` and
            # no-ops.
            # 2026-10-29: the branch the index TRACKS counts (acmeapp=review,
            # acmev1=newversion), not only main/master.
            _tracked = await asyncio.to_thread(_indexed_branch, pid, repo_alias)
            if commits and (branch == _tracked or (not _tracked and branch in ("main", "master"))):
                print(
                    f"[webhook] Atlas re-index enqueued for {pid}/{repo_alias} "
                    f"after push to {branch} ({len(commits)} commit(s))",
                    flush=True,
                )
                _admins = list(proj.get("admins") or []) or ["github-webhook"]
                try:
                    from job_queue.enqueue import enqueue_indexing
                    asyncio.create_task(
                        enqueue_indexing(pid, proj, _admins, force_full=False)
                    )
                except Exception as _push_eq:  # noqa: BLE001
                    print(
                        f"[webhook] enqueue_indexing failed for {pid}: "
                        f"{type(_push_eq).__name__}: {_push_eq}",
                        flush=True,
                    )


# ── Auto-update CLAUDE.md after merge ────────────────────────────────
async def _close_jira_issue_bg(issue_key: str, project_id: str, pr_url: str):
    """Closes Jira ticket after PR merge — fire and forget"""
    try:
        from webhooks.integrations import _load as load_integrations
        integrations = load_integrations()
        jira_cfg = None
        for key, cfg in integrations.items():
            if key.startswith("jira:") and cfg.get("project_id") == project_id:
                jira_cfg = cfg
                break
        if not jira_cfg:
            return
        import httpx
        base  = jira_cfg.get("jira_url", "").rstrip("/")
        email = jira_cfg.get("jira_email", "")
        token = jira_cfg.get("jira_token", "")
        if not (base and email and token):
            return
        async with httpx.AsyncClient(timeout=10) as client:
            # Transition to Done (typical done transition ID = 31)
            transitions_resp = await client.get(
                f"{base}/rest/api/3/issue/{issue_key}/transitions",
                auth=(email, token)
            )
            transitions = transitions_resp.json().get("transitions", [])
            done_id = None
            for t in transitions:
                if t.get("name", "").lower() in ("done", "closed", "resolved", "complete"):
                    done_id = t["id"]
                    break
            if done_id:
                await client.post(
                    f"{base}/rest/api/3/issue/{issue_key}/transitions",
                    json={"transition": {"id": done_id}},
                    auth=(email, token)
                )
                await client.post(
                    f"{base}/rest/api/3/issue/{issue_key}/comment",
                    json={"body": {"type": "doc", "version": 1, "content": [
                        {"type": "paragraph", "content": [
                            {"type": "text", "text": f"✅ Fixed via Squad — PR merged: {pr_url}"}
                        ]}
                    ]}},
                    auth=(email, token)
                )
                print(f"[jira] closed {issue_key} after merge")
    except Exception as e:
        print(f"[jira] close_issue failed: {e}")


async def _update_claude_md_bg(repo_full: str):
    """Auto-updates CLAUDE.md after each merge — fire and forget"""
    if not repo_full:
        return
    try:
        from data.projects import load_json
        projects = load_json("projects")
        for pid, proj in projects.items():
            repos = proj.get("repos", {})
            if repo_full in repos.values():
                from agent.learner import learn_project
                await asyncio.get_event_loop().run_in_executor(None, learn_project, pid)
                print(f"[learner] CLAUDE.md updated for {pid} after merge")
                break
    except Exception as e:
        print(f"[learner] Auto-update failed: {e}")


# ── pull_request ──────────────────────────────────────────────────────
async def handle_pull_request(payload: dict):
    action = payload.get("action")
    pr     = payload.get("pull_request", {})
    repo   = payload.get("repository", {}).get("full_name", "")
    branch = pr.get("head", {}).get("ref", "")
    title  = pr.get("title", "")
    url    = pr.get("html_url", "")
    author = pr.get("user", {}).get("login", "")

    # Learning memory (M0): a PR closed WITHOUT merging = work that didn't land
    # (rejected / abandoned / superseded) — a negative signal. Best-effort +
    # flag-gated (SQ_LESSONS_ENABLED, default OFF); never affects webhook flow.
    if action == "closed" and not pr.get("merged"):
        try:
            from identity.resolver import load_json as _lj
            from v2 import lessons as _lessons
            _pid = _find_project_for_repo(repo)
            _proj = (_lj("projects") or {}).get(_pid) or {}
            _tid = (_proj.get("tenant_id") or "").strip()
            if _tid and _lessons.lessons_enabled(_tid):
                if _tid:
                    _lessons.record_event(
                        tenant_id=_tid, project_id=_pid or "",
                        kind="pr_revert",
                        situation=f"PR closed without merging: {title}",
                    )
        except Exception:  # noqa: BLE001
            pass

    if action == "opened":
        # squadcode/* branches: claude_runner already notified everyone — skip duplicate
        if __import__("branding").is_own_branch(branch):
            return

        requester = _find_requester_for_branch(branch)
        approvers = _find_approvers_for_repo(repo)

        if requester:
            await _wa_send(requester,
                f"🔔 *PR opened for your fix*\n"
                f"Title: {title}\n"
                f"Branch: `{branch}`\n"
                f"🔗 {url}"
            )
        for phone in approvers:
            if phone != requester:
                await _wa_send(phone,
                    f"📋 *New PR needs review*\n"
                    f"By: {author}\n"
                    f"Title: {title}\n"
                    f"🔗 {url}"
                )

    elif action == "closed" and pr.get("merged"):
        from approval.queue import find_by_pr_url, update_status
        from audit.logger import PR_MERGED, audit_log
        from stats.tracker import track

        project_id = _find_project_for_repo(repo)

        # R5.5 merged_at stamp + Phase 3B atlas re-index — the SAME path the
        # GitHub App webhook uses (on_pr_merged; idempotent across both).
        await on_pr_merged(repo, url, pr.get("number"), source="repo_webhook")
        req        = find_by_pr_url(url)
        # Try branch lookup first, then fall back to PR URL match
        requester  = _find_requester_for_branch(branch, pr_url=url)
        # If still not found, try from req directly
        if not requester and req:
            requester = req.get("requester")
        approvers  = _find_approvers_for_repo(repo)
        if req and req["status"] != "merged":
            update_status(req["id"], "merged", approver="github", result={"pr_url": url, "merged": True})

        # 2. Track stats — ROI + reports
        if project_id:
            track(project_id, requester or "github", "merged", url)
            audit_log(PR_MERGED, project_id=project_id, actor=requester or "github",
                      target=url, details={"title": title, "repo": repo, "branch": branch})

        # 3. Close linked Jira ticket if any
        if req:
            jira_issue_key = req.get("payload", {}).get("jira_issue_key")
            if jira_issue_key:
                asyncio.create_task(_close_jira_issue_bg(jira_issue_key, project_id, url))

        # 4. Notify requester + trigger rating flow. a Squad request's PR gets its ONE merge
        # line from v2/merged_final_state — no second notice / rating prompt / approver ping from this webhook.
        from v2 import owner_minimal as _om
        _om_skip = _om.legacy_skip(branch, url)
        if requester and not _om_skip:
            from identity.permissions import NON_TECHNICAL_ROLES as _NT_ROLES
            from identity.permissions import get_role as _get_role
            _requester_role = _get_role(requester, project_id) if project_id else None
            if _requester_role in _NT_ROLES:
                # Non-technical reporter: plain language, no PR links or technical details
                _merged_msg = (
                    "✅ Great news! The issue you reported has been resolved. "
                    "Everything should be back to normal. "
                    "Feel free to send a message if anything else comes up!"
                )
            else:
                try:
                    from i18n.strings import t as _t_merge
                    from identity.resolver import load_json as _lj_merge
                    _u_merge = _lj_merge("users")
                    _lang_merge = _u_merge.get(requester, {}).get("lang", "en")
                    _merged_msg = _t_merge("pr_merged_notify", _lang_merge, title=title, url=url)
                except Exception:
                    _merged_msg = f"✅ *Fix merged to main!*\n_{title}_\n🔗 {url}"
            await _wa_send(requester, _merged_msg)
            # Mark session for rating — only for technical users
            if _requester_role not in _NT_ROLES:
                try:
                    import os
                    import sys
                    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
                    from agent import session as _sess
                    task_id = req.get("id", "") if req else ""
                    _sess.set_meta(requester, "pending_rating_task", task_id or url)
                    try:
                        from i18n.strings import t as _t
                        from identity.resolver import load_json as _lj
                        _users = _lj("users")
                        _req_lang = _users.get(requester, {}).get("lang", "en")
                        _rating_prompt = _t("rating_prompt", _req_lang)
                    except Exception:
                        _rating_prompt = "⭐ *How was your experience with this fix?*\nRate from 1 to 5"
                    await _wa_send(requester,
                        f"━━━━━━━━━━━━━━━\n{_rating_prompt}"
                    )
                except Exception as _re:
                    print(f"[webhook] rating setup error: {_re}")

        # 5. Notify other approvers (not the requester)
        for phone in approvers:
            if phone != requester and not _om_skip:
                try:
                    from identity.resolver import load_json as _lj_appr
                    _u_appr = _lj_appr("users")
                    _lang_appr = _u_appr.get(phone, {}).get("lang", "en")
                    _appr_msg = f"🔀 *PR merged — {repo.split('/')[-1]}*\n_{title}_\n🔗 {url}"
                except Exception:
                    _appr_msg = f"🔀 *PR merged — {repo.split('/')[-1]}*\n_{title}_\n🔗 {url}"
                await _wa_send(phone, _appr_msg)

        # 6. Auto-update CLAUDE.md in background after merge
        asyncio.create_task(_update_claude_md_bg(repo))


# ── check_run ────────────────────────────────────────────────────────
async def handle_check_run(payload: dict):
    check      = payload.get("check_run", {})
    conclusion = check.get("conclusion")
    status     = check.get("status")
    check_name = check.get("name", "CI")
    repo       = payload.get("repository", {}).get("full_name", "")

    # "Re-run" on our own "SquadCode contracts" check run (2026-11-01): re-run the
    # contract check on that head and re-post it.
    if payload.get("action") == "rerequested":
        try:
            from v2.contracts import check_runs as _crn  # noqa: PLC0415
            if check_name in (_crn.NAME, "SquadCode contracts") and repo and check.get("head_sha"):
                from v2.contracts.recheck import recheck_head as _recheck  # noqa: PLC0415
                asyncio.create_task(_recheck(repo, check["head_sha"]))
        except Exception as _rq_e:  # noqa: BLE001
            print(f"[check_run] contract re-check skipped: {_rq_e}")
        return

    if status != "completed":
        return

    pull_requests = check.get("pull_requests", [])
    # Success gate (2026-10-29): a finished check on a watched PR re-evaluates its
    # spec NOW (green → ✅ + 'completed'; red → ⚠️ card / Ops Attention).
    try:
        _sg_nums = [p.get("number") for p in pull_requests if p.get("number")]
        if repo and _sg_nums:
            from v2.orchestration.success_gate import on_check_run as _sg_on_check
            asyncio.create_task(_sg_on_check(repo, _sg_nums))
    except Exception as _sg_e:  # noqa: BLE001
        print(f"[check_run] success-gate hook skipped: {_sg_e}")
    pr_branch = pull_requests[0].get("head", {}).get("ref") if pull_requests else None
    if not pr_branch:
        return

    # squadcode/add-ci-workflow: skip all — it's a setup PR, not a fix
    if __import__("branding").strip_own_prefix(pr_branch) == "add-ci-workflow" and __import__("branding").is_own_branch(pr_branch):
        return

    # squadcode/* branches: the success gate owns green/red for these PRs now
    # (one ⚠️/✅ verdict per spec, not one message per check run).
    is_squadcode_branch = __import__("branding").is_own_branch(pr_branch)
    if is_squadcode_branch and conclusion == "success":
        return

    requester   = _find_requester_for_branch(pr_branch)

    # Ignore external branches (not squadcode/* and no known requester)
    if not is_squadcode_branch and not requester:
        print(f"[check_run] Ignoring external branch '{pr_branch}' — not a Squad branch")
        return

    approvers   = _find_approvers_for_repo(repo)
    details_url = check.get("details_url", "")

    if conclusion == "success":
        if requester:
            # ── L2 Proof: extract test summary if it's a test run ────
            output      = check.get("output", {})
            summary     = output.get("summary", "") or output.get("text", "") or ""
            is_test_run = any(w in check_name.lower() for w in ["test", "squadcode"])

            if is_test_run and summary:
                # Try to extract pass/fail counts from summary
                import re
                passed = re.search(r'(\d+)\s+passed', summary, re.IGNORECASE)
                failed = re.search(r'(\d+)\s+failed', summary, re.IGNORECASE)
                skipped = re.search(r'(\d+)\s+skipped', summary, re.IGNORECASE)

                p = passed.group(1)  if passed  else "?"
                f_count = failed.group(1)  if failed  else "0"
                s = skipped.group(1) if skipped else "0"

                msg = (
                    f"🧪 *L2 Proof — Tests passed after fix*\n\n"
                    f"Check: {check_name}\n"
                    f"Branch: `{pr_branch}`\n\n"
                    f"✅ Passed:  {p}\n"
                    f"❌ Failed:  {f_count}\n"
                    f"⏭️ Skipped: {s}\n\n"
                    f"_Automated test evidence — verified by GitHub Actions_"
                )
            else:
                msg = (
                    f"✅ *CI passed!*\n"
                    f"Check: {check_name}\n"
                    f"Branch: `{pr_branch}`"
                )
            from approval.legacy_ready import check_run_notice  # legacy-ready-via-gate
            await _wa_send(requester, await check_run_notice(repo, pull_requests, msg))

    elif conclusion in ("failure", "cancelled"):
        fail_msg = (
            f"❌ *CI failed!*\n"
            f"Check: {check_name}\n"
            f"Branch: `{pr_branch}`\n"
            f"{'🔗 ' + details_url if details_url else ''}\n\n"
            f"🤖 Squad is analyzing the failure..."
        )
        from v2 import owner_minimal as _om  # CI of a Squad PR lives on the PR
        if requester and not _om.legacy_skip(pr_branch):
            await _wa_send(requester, fail_msg)

        try:
            from identity.resolver import load_json
            from proactive.monitor import handle_ci_failure
            projects = load_json("projects")
            for pid, proj in projects.items():
                if repo in proj.get("repos", {}).values():
                    repo_alias = next((k for k, v in proj["repos"].items() if v == repo), repo)
                    asyncio.create_task(handle_ci_failure(
                        project_id=pid, repo_name=repo_alias, full_repo=repo,
                        branch=pr_branch, check_name=check_name,
                        error_log=f"CI '{check_name}' failed. See: {details_url}",
                        details_url=details_url,
                    ))
                    break
        except Exception as e:
            print(f"[webhook] proactive trigger error: {e}")


# ── workflow_run ──────────────────────────────────────────────────────
async def handle_workflow_run(payload: dict):
    action   = payload.get("action")
    workflow = payload.get("workflow_run", {})
    if action != "completed":
        return

    conclusion = workflow.get("conclusion")
    name       = workflow.get("name", "Workflow")
    branch     = workflow.get("head_branch", "")
    repo       = payload.get("repository", {}).get("full_name", "")
    url        = workflow.get("html_url", "")

    requester = _find_requester_for_branch(branch)

    # Only care about SquadCode-initiated branches OR branches we have a requester for.
    # External pushes to main/develop/etc. are NOT SquadCode's business → skip silently.
    is_squadcode_branch = __import__("branding").is_own_branch(branch)
    if not is_squadcode_branch and not requester:
        print(f"[workflow_run] Ignoring external branch '{branch}' — not a Squad branch")
        return

    # QUALITY_PLAN P0.2 — record CI (the independent test authority) onto the
    # milestone whose PR this ran on, for BOTH success and failure, BEFORE the
    # success-notification skip below. Never raises / blocks.
    try:
        from v2.ci_readback import record_ci_result
        record_ci_result(branch, name, conclusion, url)
    except Exception:
        pass

    # SquadCode branches: only notify on failure (skip success noise)
    if is_squadcode_branch and conclusion == "success":
        return

    approvers = _find_approvers_for_repo(repo) if conclusion == "failure" else []

    if conclusion == "success":
        msg = f"✅ *{name} passed on `{branch}`*"
    elif conclusion == "failure":
        msg = f"❌ *{name} failed on `{branch}`*\n🔗 {url}"
    else:
        return

    # Notify requester (always, if known). CI of a Squad PR lives on the PR.
    from v2 import owner_minimal as _om
    _om_skip = _om.legacy_skip(branch)
    if requester and not _om_skip:
        await _wa_send(requester, msg)

    # On failure: also notify admins, but ONLY if this is a SquadCode branch
    # (don't blast admins about external CI failures they can't control via SquadCode)
    if conclusion == "failure" and is_squadcode_branch and not _om_skip:
        for phone in approvers:
            if phone != requester:
                await _wa_send(phone, msg)


# ── deployment_status (Vercel / Netlify / Railway) ────────────────────
async def handle_deployment_status(payload: dict):
    """
    Fires when Vercel/Netlify/Railway finishes deploying a preview.
    Extracts the preview URL and notifies the requester.
    """
    from approval.preview import handle_deployment_status as preview_handler
    await preview_handler(payload)


# ── issue_comment (Vercel/Netlify PR comments) ────────────────────────
async def handle_issue_comment(payload: dict):
    """
    Fires when Vercel/Netlify posts a preview URL comment on a PR.
    """
    from approval.preview import handle_issue_comment as preview_comment_handler
    await preview_comment_handler(payload)


# ── issues opened — GitHub App auto-respond ───────────────────────────
async def handle_issues(payload: dict):
    """
    Fires when a GitHub issue is opened.
    If the issue has a 'squadcode' label OR body mentions '@squadcode',
    post a triage comment and optionally trigger the agent.
    """
    action = payload.get("action", "")
    if action != "opened":
        return

    issue   = payload.get("issue", {})
    repo    = payload.get("repository", {})
    labels  = [l.get("name", "").lower() for l in issue.get("labels", [])]
    body    = (issue.get("body") or "").lower()
    title   = issue.get("title", "")
    number  = issue.get("number")
    repo_full = repo.get("full_name", "")

    # Only act when explicitly tagged
    triggered = "squadcode" in labels or "@squadcode" in body
    if not triggered:
        return

    # Post a triage comment on the issue
    token = GITHUB_TOKEN
    if not token:
        print(f"[github] no GITHUB_TOKEN — cannot comment on issue #{number}", flush=True)
        return

    comment_body = (
        "👋 **Squad is on it.**\n\n"
        f"I'm analyzing issue #{number}: _{title}_\n\n"
        "I'll investigate the codebase, identify the root cause, and open a fix PR shortly. "
        "You'll receive a notification when the PR is ready for review.\n\n"
        "_Squad — AI-powered code fixes_"
    )

    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(
                f"https://api.github.com/repos/{repo_full}/issues/{number}/comments",
                json={"body": comment_body},
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
            if r.status_code not in (200, 201):
                print(f"[github] comment failed: {r.status_code} {r.text[:200]}", flush=True)
                return
            print(f"[github] commented on issue #{number} in {repo_full}", flush=True)
    except Exception as e:
        print(f"[github] issue comment error: {e}", flush=True)
        return

    # Try to map repo to a SquadCode project and trigger the agent
    try:
        from identity.resolver import load_json as _load
        from webhooks.integrations import get_all as get_integrations

        projects = _load("projects")
        project_id = None
        for pid, proj in projects.items():
            for _alias, repo_cfg in (proj.get("repos") or {}).items():
                repo_url = (repo_cfg.get("url") or "").lower()
                if repo_full.lower() in repo_url or repo_url.endswith(repo_full.lower()):
                    project_id = pid
                    break
            if project_id:
                break

        if not project_id:
            print(f"[github] issue #{number}: no Squad project mapped to {repo_full}", flush=True)
            return

        project = projects[project_id]
        project["id"] = project_id

        from claude_runner import run_claude_code
        issue_url = issue.get("html_url", "")
        task = (
            f"## GitHub Issue — Auto-Triage\n\n"
            f"**Repository:** {repo_full}\n"
            f"**Issue #{number}:** {title}\n"
            f"**URL:** {issue_url}\n\n"
            f"**Description:**\n{(issue.get('body') or '')[:2000]}\n\n"
            f"## Task\n"
            f"1. Read and understand the issue\n"
            f"2. Find the relevant code in the repository\n"
            f"3. Implement a fix\n"
            f"4. Open a PR referencing this issue (closes #{number})\n"
        )
        asyncio.create_task(run_claude_code(
            task=task,
            project_id=project_id,
            project=project,
            phone="",
            task_id=f"gh_issue_{repo_full.replace('/', '_')}_{number}",
        ))
        print(f"[github] triggered agent for issue #{number} → project {project_id}", flush=True)
    except Exception as e:
        print(f"[github] agent trigger failed for issue #{number}: {e}", flush=True)
