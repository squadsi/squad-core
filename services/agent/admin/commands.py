"""
Admin command logic — shared between WhatsApp and Web Panel
"""
import os as _os

import requests as _requests

import db
from identity.resolver import load_json, save_json
from workspace.project_init import init_project_workspace
from workspace.repo_manager import add_repo_to_project

# ── Config Management ─────────────────────────────────────────────────

_ENV_FILE = _os.path.expanduser("~/.squadcode/.env")

_CONFIG_ALIASES = {
    "github-token": "GITHUB_TOKEN",
    "github":       "GITHUB_TOKEN",
    "anthropic":    "ANTHROPIC_API_KEY",
    "claude":       "ANTHROPIC_API_KEY",
    "admin-pw":     "ADMIN_WEB_TOKEN",
    "admin-token":  "ADMIN_WEB_TOKEN",
    "admin":        "ADMIN_WEB_TOKEN",
}

_CONFIG_LABELS = {
    "GITHUB_TOKEN":      "🔑 GitHub Token",
    "ANTHROPIC_API_KEY": "🤖 Anthropic Key",
    "ADMIN_WEB_TOKEN":   "🔐 Admin Password",
    "PORT":              "🌐 Port",
    "ADMIN_PHONES":      "📱 Admin Phones",
}

def _read_env_file() -> dict:
    if not _os.path.exists(_ENV_FILE):
        return {}
    result = {}
    with open(_ENV_FILE) as f:
        for line in f.read().splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                k, v = line.split('=', 1)
                result[k.strip()] = v.strip()
    return result

def _write_env_file(data: dict):
    lines = [f"{k}={v}" for k, v in data.items()]
    with open(_ENV_FILE, 'w') as f:
        f.write('\n'.join(lines) + '\n')

def _mask(v: str) -> str:
    if not v:
        return '(empty)'
    if len(v) <= 8:
        return '••••••••'
    return v[:4] + '••••••' + v[-4:]

def get_config() -> str:
    data = _read_env_file()
    if not data:
        return "⚠️ No settings saved yet."
    lines = ["⚙️ *Current settings:*\n"]
    for k, v in data.items():
        label = _CONFIG_LABELS.get(k, k)
        sensitive = any(x in k for x in ('_KEY', '_TOKEN', 'PASSWORD', 'SECRET'))
        lines.append(f"• {label}: `{_mask(v) if sensitive else v}`")
    lines.append("\n_To change: /set github-token TOKEN_")
    return '\n'.join(lines)

def set_config(key_alias: str, value: str) -> str:
    key = _CONFIG_ALIASES.get(key_alias.lower(), key_alias.upper())
    data = _read_env_file()
    data[key] = value
    _write_env_file(data)
    _os.environ[key] = value
    label = _CONFIG_LABELS.get(key, key)
    return f"✅ {label} updated\nValue: `{_mask(value)}`"


def list_workspaces() -> str:
    workspaces = load_json("workspaces")
    projects   = load_json("projects")
    if not workspaces:
        return "No workspaces yet."
    lines = ["🗂️ *Workspaces & Projects:*\n"]
    for wid, w in workspaces.items():
        ws_projects = {pid: p for pid, p in projects.items() if p.get("workspace_id", "default") == wid}
        lines.append(f"🗂️ *{w['name']}*")
        if not ws_projects:
            lines.append("  _(no projects)_")
        else:
            for pid, p in ws_projects.items():
                repos_count = len(p.get("repos", {}))
                lines.append(f"  • *{p['name']}* — {repos_count} repo(s)")
    lines.append("\n_To switch workspace: /switch_")
    return "\n".join(lines)


def add_workspace(wid: str, name: str, tenant_id: str = None) -> str:
    workspaces = load_json("workspaces")
    if wid in workspaces:
        return f"❌ Workspace `{wid}` already exists"
    from datetime import datetime, timezone
    ws_data = {
        "id": wid,
        "name": name,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    }
    if tenant_id:
        ws_data["tenant_id"] = tenant_id
    workspaces[wid] = ws_data
    save_json("workspaces", workspaces)
    return f"✅ Workspace *{name}* created!"


def remove_workspace(wid: str) -> str:
    workspace = db.get_workspace(wid)
    if not workspace:
        return "❌ Workspace not found"
    projects = load_json("projects")
    proj_in_ws = [p["name"] for pid, p in projects.items() if p.get("workspace_id", "default") == wid]
    if proj_in_ws:
        proj_names = ", ".join(proj_in_ws)
        return f"❌ Cannot delete — workspace has projects: {proj_names}\nMove or delete them first."
    name = workspace.get("name", wid)
    db.delete_workspace(wid)
    return f"✅ Workspace *{name}* deleted"


def get_workspace_projects(wid: str) -> dict:
    """Returns projects associated with a specific workspace."""
    projects = load_json("projects")
    return {pid: p for pid, p in projects.items() if p.get("workspace_id", "default") == wid}


def list_workspace_projects(wid: str) -> str:
    workspaces = load_json("workspaces")
    ws = workspaces.get(wid)
    if not ws:
        return "❌ Workspace not found"
    projects = get_workspace_projects(wid)
    if not projects:
        return f"📭 No projects in *{ws['name']}* yet."
    lines = [f"📁 *{ws['name']}:*"]
    for i, (pid, p) in enumerate(projects.items(), 1):
        repos_count = len(p.get("repos", {}))
        lines.append(f"{i}. *{p['name']}* — {repos_count} repo(s)")
    return "\n".join(lines)


def list_projects() -> str:
    """Displays projects grouped under workspaces — without IDs."""
    workspaces = load_json("workspaces")
    projects   = load_json("projects")
    if not projects:
        return "No projects yet."
    if not workspaces:
        lines = ["📁 *Projects:*"]
        for i, (pid, p) in enumerate(projects.items(), 1):
            repos_count = len(p.get("repos", {}))
            lines.append(f"{i}. *{p['name']}* — {repos_count} repo(s)")
        return "\n".join(lines)
    lines = []
    for wid, w in workspaces.items():
        ws_projects = {pid: p for pid, p in projects.items() if p.get("workspace_id", "default") == wid}
        lines.append(f"🗂️ *{w['name']}*")
        if not ws_projects:
            lines.append("  _(no projects)_")
        for i, (pid, p) in enumerate(ws_projects.items(), 1):
            repos_count = len(p.get("repos", {}))
            lines.append(f"  {i}. *{p['name']}* — {repos_count} repo(s)")
    return "\n".join(lines)


def list_users() -> str:
    users       = load_json("users")
    memberships = load_json("memberships")
    projects    = load_json("projects")
    if not users:
        return "No users yet."
    lines = ["👥 *Users:*"]
    for i, (phone, u) in enumerate(users.items(), 1):
        proj_map = memberships.get(phone, {}).get("projects", {})
        if "*" in proj_map:
            proj_str = "All projects"
        else:
            # Display project name instead of ID
            proj_names = [projects.get(pid, {}).get("name", pid) for pid in proj_map if pid != "*"]
            proj_str = ", ".join(proj_names) if proj_names else "None"
        role = u.get("role", "member")
        lines.append(f"{i}. *{u['name']}* — {role}\n   Projects: {proj_str}")
    return "\n".join(lines)


def add_project(pid: str, name: str, repos: dict, allowed_tools: list, requires_approval: list, workspace_id: str = "default", tenant_id: str = None, domain_urls: list = None) -> str:
    """
    Creates a new project:
    1. Saves to projects.json
    2. Creates project folder + base structure files
    """
    if db.get_project(pid):
        return f"❌ A project named *{name}* already exists"
    from entitlements import check as _ent_check  # Option B: codebase cap
    _d = _ent_check(tenant_id or "", "codebases", adding=len(repos or {}))
    if repos and not _d.allowed:
        return _d.message

    proj_data = {
        "id": pid,
        "name": name,
        "repos": repos,
        "allowed_tools": allowed_tools,
        "requires_approval": requires_approval,
        "workspace_id": workspace_id,
    }
    if tenant_id:
        proj_data["tenant_id"] = tenant_id
    # Insert ONLY the new project: writing the whole (possibly stale, cached) projects dict back re-created a project
    # deleted a moment earlier (pytest #14853 runs 3/4).
    db.create_project(proj_data)
    from identity.resolver import invalidate_cache  # noqa: PLC0415
    invalidate_cache("load_json:projects")

    # domain_urls is TEXT[] — save separately (generic update wraps lists as JSONB)
    if domain_urls:
        try:
            with db.get_cursor() as cur:
                cur.execute("UPDATE projects SET domain_urls = %s WHERE id = %s", (domain_urls, pid))
        except Exception as _d_err:
            print(f"[add_project] domain_urls save failed: {_d_err}", flush=True)

    # ── Create project folder and files ──────────────────────────
    try:
        init_project_workspace(pid, name, tenant_id)
        workspace_msg = "\n📁 Project folder created"
    except Exception as e:
        workspace_msg = f"\n⚠️ Could not create project folder: {e}"

    # ── Auto-create memberships ──────────────────────────────────
    try:
        added = set()

        # 1. Global roles (owner/super_admin) — always added to every project
        with db.get_cursor() as cur:
            cur.execute("""
                SELECT id, role FROM users
                WHERE tenant_id = %s AND role IN ('owner', 'super_admin')
            """, (tenant_id,))
            for row in cur.fetchall():
                uid = row["id"]
                if uid not in added:
                    try:
                        db.add_membership(uid, pid, tenant_id, role=row["role"])
                        added.add(uid)
                    except Exception:
                        pass

        # 2. Wildcard members (role on all projects)
        with db.get_cursor() as cur:
            cur.execute("SELECT user_id, role FROM memberships WHERE project_id = '*'")
            for row in cur.fetchall():
                uid = row["user_id"]
                if uid not in added:
                    try:
                        db.add_membership(uid, pid, tenant_id, role=row["role"])
                        added.add(uid)
                    except Exception:
                        pass

        # 3. Existing workspace members (copy from sibling projects)
        with db.get_cursor() as cur:
            cur.execute("""
                SELECT DISTINCT m.user_id, m.role
                FROM memberships m
                JOIN projects p ON m.project_id = p.id
                WHERE p.workspace_id = %s AND m.project_id != %s
            """, (workspace_id, pid))
            for row in cur.fetchall():
                uid = row["user_id"]
                if uid not in added:
                    try:
                        db.add_membership(uid, pid, tenant_id, role=row["role"])
                        added.add(uid)
                    except Exception:
                        pass

        print(f"[add_project] Auto-added {len(added)} memberships for {pid}")
    except Exception as e:
        print(f"[add_project] Auto-membership failed (non-blocking): {e}")

    return f"✅ Project *{name}* created!{workspace_msg}"


def remove_project(pid: str) -> str:
    project = db.get_project(pid)
    if not project:
        return "❌ Project not found"
    name = project.get("name", pid)
    if not db.delete_project(pid) or db.get_by_id("projects", pid):
        # never «deleted» while the row stays (pytest #14853 run 2 → reindex_stuck re-indexed the «deleted» project)
        return f"❌ Project *{name}* could not be deleted — nothing was removed. Please try again."
    return f"✅ Project *{name}* deleted"


def move_project(pid: str, target_wid: str) -> str:
    """Moves a project from one workspace to another."""
    projects   = load_json("projects")
    workspaces = load_json("workspaces")
    if pid not in projects:
        return "❌ Project not found"
    if target_wid not in workspaces:
        return "❌ Target workspace not found"
    proj_name = projects[pid]["name"]
    ws_name   = workspaces[target_wid]["name"]
    projects[pid]["workspace_id"] = target_wid
    save_json("projects", projects)
    return f"✅ *{proj_name}* moved to *{ws_name}*"


def save_project_repo(pid: str, repo_name: str, full_repo: str,
                      default_branch: str = None) -> dict:
    """Immediately saves the repo to project without analysis.

    When `default_branch` is supplied (or can be resolved from GitHub),
    the entry is stored as `{"url": full_repo, "branch": default_branch}`
    so the indexer + runner never have to guess `main`. Pre-2026-05-11,
    repos were stored as bare strings and the cloner hard-coded `-b main`
    — that silently bricked indexing for any repo whose default branch
    wasn't `main` (e.g. `newversion`, `alex-ai-testing-lab`).
    """
    from shared_utils import normalize_repo_url
    try:
        full_repo = normalize_repo_url(full_repo)
    except ValueError as e:
        return {"ok": False, "message": f"❌ {e}"}

    # Resolve default branch from GitHub when caller didn't provide one.
    # Best-effort: if the API call fails (no token, rate-limit, network)
    # we fall through with default_branch=None — clone will use its
    # branch-not-found retry as a safety net, but we lose the speed win.
    if not default_branch:
        try:
            default_branch = _resolve_default_branch(pid, full_repo)
        except Exception as _be:
            print(f"[save_project_repo] default_branch lookup failed for {full_repo}: {_be}", flush=True)
            default_branch = None

    project = db.get_project(pid)
    if not project:
        # Retry once — project may have just been created
        import time
        time.sleep(0.5)
        from identity.resolver import invalidate_cache
        invalidate_cache("load_json:projects")
        project = db.get_project(pid)
    if not project:
        return {"ok": False, "message": f"❌ Project `{pid}` not found"}
    repos = project.get("repos") or {}
    if isinstance(repos, str):
        import json
        try:
            repos = json.loads(repos)
        except Exception:
            repos = {}
    if repo_name in repos:
        return {"ok": False, "message": f"❌ Repo `{repo_name}` already added"}
    if default_branch:
        repos[repo_name] = {"url": full_repo, "branch": default_branch}
    else:
        repos[repo_name] = full_repo
    db.update_project(pid, {"repos": repos})
    from identity.resolver import invalidate_cache
    invalidate_cache("load_json:projects")
    suffix = f" (branch: {default_branch})" if default_branch else ""
    return {"ok": True, "message": f"✅ Repo `{repo_name}` saved{suffix}"}


def _resolve_default_branch(pid: str, full_repo: str) -> str | None:
    """Look up a repo's default_branch via GitHub. Uses the project's
    tenant token if available, falls back to the global token.
    Returns the branch name or None if it cannot be determined.
    """
    project = db.get_project(pid) or {}
    tenant_id = project.get("tenant_id")
    token = None
    if tenant_id:
        try:
            tenants = load_json("tenants") or {}
            token = (tenants.get(tenant_id) or {}).get("github_token")
        except Exception:
            token = None
    if not token:
        try:
            from workspace.repo_manager import get_github_token
            token = get_github_token()
        except Exception:
            token = None
    if not token:
        return None
    import json as _j
    import urllib.error
    import urllib.request
    req = urllib.request.Request(
        f"https://api.github.com/repos/{full_repo}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = _j.loads(resp.read().decode("utf-8"))
            return data.get("default_branch") or None
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 404):
            return None
        raise


def add_repo(pid: str, repo_name: str, full_repo: str, token: str = None) -> dict:
    """
    Adds a new repo to an existing project:
    1. Verify repo validity and access permissions
    2. Analyze codebase with AI
    3. Generate vibe-coding files (CLAUDE.md / AGENTS.md / summary.md)
    4. Index the code
    5. Update project files
    6. Save repo to projects.json

    Returns: {ok, message, steps}
    """
    from shared_utils import normalize_repo_url
    try:
        full_repo = normalize_repo_url(full_repo)
    except ValueError as e:
        return {"ok": False, "message": f"❌ {e}", "steps": []}

    projects = load_json("projects")
    if pid not in projects:
        return {"ok": False, "message": f"❌ Project `{pid}` not found", "steps": []}

    project = projects[pid]

    # Check if repo already exists
    if repo_name in project.get("repos", {}):
        return {"ok": False, "message": f"❌ Repo `{repo_name}` already added", "steps": []}
    from entitlements import check as _ent_check  # Option B: codebase cap, BEFORE indexing
    _d = _ent_check(project.get("tenant_id") or "", "codebases", adding=1)
    if not _d.allowed:
        return {"ok": False, "message": _d.message, "steps": []}

    # Execute full path
    result = add_repo_to_project(
        pid=pid,
        project_name=project["name"],
        repo_name=repo_name,
        full_repo=full_repo,
        token=token,
    )

    if result["ok"]:
        # Save repo to projects.json
        if "repos" not in project:
            project["repos"] = {}
        project["repos"][repo_name] = full_repo
        save_json("projects", projects)

    return result


def remove_repo(pid: str, repo_name: str) -> str:
    """Removes a repo from a project."""
    projects = load_json("projects")
    if pid not in projects:
        return f"❌ Project `{pid}` not found"

    repos = projects[pid].get("repos", {})
    if repo_name not in repos:
        return f"❌ Repo `{repo_name}` not found in project"

    del repos[repo_name]
    save_json("projects", projects)
    return f"✅ Repo `{repo_name}` removed from project"


def add_user(phone: str, name: str, role: str = "tech_support", workspace_id: str = None, id_type: str = "phone", email: str = None, tenant_id: str = None) -> str:
    # ── 2026-06-02 fix ──
    # Pre-fix this minted `user.id = email.lower()` (or `phone` for phone
    # users). That made the email/phone act as both the natural key AND the
    # surrogate id, with two failure modes hit in prod:
    #   1. Slack identity-link path generated its own synthetic `user_<hex>`
    #      for new Slack users instead of matching against the email-keyed
    #      row → orphan slack_user_map.squadcode_user_id pointing at a
    #      non-existent user (a.rawas@example-corp.test couldn't send messages).
    #   2. Same email re-added with a different `id_type` created a DUPLICATE
    #      users row (Alex has both `user_5a446d973911b80c` and
    #      `admin@example.com` — 342 refs hard-wired across the schema).
    # New users now get a stable opaque id `usr_<16 hex>`. email/phone live
    # in their own columns where lookups belong. Existing rows keep their
    # legacy ids — touching 342 references is a separate migration.
    import secrets
    user_id = "usr_" + secrets.token_hex(8)

    # Natural-key normalization for the email/phone columns themselves.
    natural_key = (
        phone.lstrip("+") if id_type == "phone"
        else phone.lower() if id_type == "email"
        else phone
    )

    users = load_json("users")

    # Reject duplicate registration on the natural key. Pre-fix this was
    # `if user_id in users` (same dict-key check); now we have to scan
    # rows because user_id is opaque.
    if id_type == "email":
        existing_email = (email or natural_key or "").strip().lower()
        if existing_email and any(
            (u.get("email") or "").lower() == existing_email
            and u.get("tenant_id") == tenant_id
            for u in users.values()
        ):
            return f"❌ *{name}* is already a user (email match)"
    elif id_type == "phone" and any(
        u.get("phone") == natural_key and u.get("tenant_id") == tenant_id
        for u in users.values()
    ):
        return f"❌ *{name}* is already a user (phone match)"

    user_data = {"name": name, "role": role, "lang": "en", "id_type": id_type}
    if email:
        user_data["email"] = email
    elif id_type == "email":
        user_data["email"] = natural_key
    if tenant_id:
        user_data["tenant_id"] = tenant_id

    if id_type == "phone":
        user_data["phone"] = natural_key  # Always store phone in phone column

    users[user_id] = user_data
    save_json("users", users)

    ws_name   = ""
    ws_projs  = []
    if workspace_id:
        # Assign to all projects in this workspace — role comes from users.role, not duplicated
        projects  = load_json("projects")
        ws_projs  = [pid for pid, p in projects.items()
                     if p.get("workspace_id") == workspace_id]
        memberships = load_json("memberships")
        if user_id not in memberships:
            memberships[user_id] = {"projects": {}}
        for pid in ws_projs:
            memberships[user_id]["projects"][pid] = role
        save_json("memberships", memberships)
        workspaces = load_json("workspaces")
        ws_name = workspaces.get(workspace_id, {}).get("name", workspace_id)

    # ── Create personal branch for each repo in assigned projects ──────────
    if ws_projs:
        try:
            from approval.user_branch import ensure_user_branches_for_projects
            ensure_user_branches_for_projects(user_id, ws_projs)
        except Exception as e:
            print(f"[user_branch] warn: could not create branches for {user_id}: {e}")

    from identity.permissions import ROLE_DESCRIPTIONS, ROLE_ICONS
    role_label = f"{role} {ROLE_ICONS.get(role, '')}"
    suffix = f" in *{ws_name}*" if ws_name else ""
    return f"✅ *{name}* added as {role_label}{suffix}"


def remove_user(phone: str) -> str:
    phone = phone.lstrip("+")
    user = db.get_user(phone)
    if not user:
        return "❌ User not found"
    name = user.get("name", phone)

    # Close all active sessions BEFORE deleting user — prevents in-flight
    # tasks from sending results to a removed phone number.
    try:
        # Capture the (sid, spec_id) pairs FIRST so we can cascade cancel
        # to their milestones + invalidate cancel-state cache before the
        # bulk UPDATE. Without this the in-flight pipeline_v2 tasks
        # would keep running past the user removal (see 2026-05-16 fix).
        closed_pairs: list[tuple[str, str]] = []
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT id, COALESCE(data->>'spec_id', '') AS spec_id
                  FROM v2_sessions
                 WHERE phone = %s
                   AND state NOT IN ('completed', 'expired', 'failed', 'cancelled')
                """,
                (phone,),
            )
            for r in cur.fetchall():
                closed_pairs.append((r.get("id", ""), r.get("spec_id", "")))
            cur.execute("""
                UPDATE v2_sessions SET state = 'cancelled', completed_at = NOW()
                WHERE phone = %s AND state NOT IN ('completed', 'expired', 'failed', 'cancelled')
            """, (phone,))
            closed = cur.rowcount
            cur.execute("DELETE FROM chat_sessions WHERE phone = %s", (phone,))
            if closed:
                print(f"[remove_user] Closed {closed} active sessions for {phone}")
        # Cascade — outside the cursor block so each helper opens its own.
        try:
            from v2.cancellation import (
                cascade_cancel_to_milestones as _cascade_cancel,
            )
            from v2.cancellation import (
                invalidate_cache as _inv_cancel_cache,
            )
            for sid, spec_id in closed_pairs:
                if spec_id:
                    # Operator removing the user → hard cancel everything, parked included.
                    _cascade_cancel(spec_id, reason="user_removed_by_admin",
                                    protect_parked=False)
                if sid:
                    _inv_cancel_cache(sid)
        except Exception as _cascade_err:
            print(f"[remove_user] cancel cascade failed: {_cascade_err}")
    except Exception as e:
        print(f"[remove_user] Session cleanup warning: {e}")

    db.delete_user(phone)
    # Memberships are deleted via CASCADE in PostgreSQL
    # Invalidate ALL resolver caches — user:{phone}, user_projects:{id}, load_json:*
    from identity.resolver import invalidate_cache
    invalidate_cache()  # clear entire cache — user removal affects everything
    return f"✅ *{name}* removed"


def assign_user(phone: str, project_id: str, role: str) -> str:
    """Assign user to project. Reviewer is project-scoped; other roles update global."""
    phone = phone.lstrip("+")
    from identity.permissions import PROJECT_ROLES
    from identity.permissions import VALID_ROLES as valid_roles

    if role not in valid_roles:
        return f"❌ Invalid role. Valid roles: {', '.join(valid_roles)}"
    projects = load_json("projects")
    if project_id != "*" and project_id not in projects:
        return "❌ Project not found"
    users = load_json("users")
    if phone not in users:
        return "❌ User not found — add them first"

    import db
    memberships = load_json("memberships")
    if phone not in memberships:
        memberships[phone] = {"projects": {}}
    if not isinstance(memberships[phone], dict):
        memberships[phone] = {"projects": {}}

    if role in PROJECT_ROLES:
        # Project-scoped: only update THIS project's membership, NOT global role
        memberships[phone]["projects"][project_id] = role
        save_json("memberships", memberships)
    else:
        # Global/workspace role: update global + sync all memberships
        db.update_user(phone, {"role": role})
        memberships[phone]["projects"][project_id] = role
        # Sync non-reviewer memberships to the new role
        for pid in list(memberships[phone].get("projects", {})):
            if memberships[phone]["projects"][pid] != "reviewer":
                memberships[phone]["projects"][pid] = role
        save_json("memberships", memberships)

    from identity.resolver import invalidate_cache
    invalidate_cache()
    proj_name = "All projects" if project_id == "*" else projects[project_id]["name"]

    # ── Create personal branch for each repo in project ──────────────────────
    if project_id != "*":
        try:
            from approval.user_branch import ensure_user_branches_for_projects
            ensure_user_branches_for_projects(phone, [project_id])
        except Exception as e:
            print(f"[user_branch] warn: could not create branches for {phone}/{project_id}: {e}")
    else:
        # * = all projects
        try:
            from approval.user_branch import ensure_user_branches_for_projects
            all_pids = list(projects.keys())
            ensure_user_branches_for_projects(phone, all_pids)
        except Exception as e:
            print(f"[user_branch] warn: could not create branches for {phone}/all: {e}")

    return f"✅ *{users[phone]['name']}* is now `{role}` in *{proj_name}*"


def unassign_user(phone: str, project_id: str) -> str:
    phone = phone.lstrip("+")
    users = load_json("users")
    memberships = load_json("memberships")
    if phone not in memberships:
        return "❌ User has no assignments"
    memberships[phone]["projects"].pop(project_id, None)
    save_json("memberships", memberships)
    user_name = users.get(phone, {}).get("name", "User")
    projects  = load_json("projects")
    proj_name = "All projects" if project_id == "*" else projects.get(project_id, {}).get("name", project_id)
    return f"✅ *{user_name}* unassigned from *{proj_name}*"


def sync_user_branches() -> str:
    """
    Creates personal branches for all existing users based on their permissions.
    Admin command to sync old repos with the new feature.
    """
    from approval.user_branch import ensure_user_branches_for_projects

    memberships = load_json("memberships")
    users       = load_json("users")
    projects    = load_json("projects")

    total_created = 0
    total_skipped = 0
    errors        = []

    for phone, member in memberships.items():
        proj_ids = list(member.get("projects", {}).keys())
        # If they have * = all projects
        if "*" in proj_ids:
            proj_ids = list(projects.keys())
        else:
            proj_ids = [p for p in proj_ids if p in projects]

        if not proj_ids:
            continue

        try:
            results = ensure_user_branches_for_projects(phone, proj_ids)
            for r in results:
                if r.startswith("✅"):
                    total_created += 1
                elif r.startswith("ℹ️"):
                    total_skipped += 1
                else:
                    errors.append(r)
        except Exception as e:
            name = users.get(phone, {}).get("name", phone)
            errors.append(f"⚠️ {name}: {e}")

    lines = ["🔄 Branch sync complete:"]
    lines.append(f"  ✅ Created: {total_created}")
    lines.append(f"  ℹ️ Already existed: {total_skipped}")
    if errors:
        lines.append(f"  ⚠️ Errors ({len(errors)}):")
        for e in errors[:5]:
            lines.append(f"    {e}")
    return "\n".join(lines)
