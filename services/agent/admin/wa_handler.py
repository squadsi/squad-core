"""
Admin command handler via WhatsApp
Simple state machine: conversation state stored in memory
"""
from i18n.strings import t

from .commands import (
    add_project,
    add_user,
    add_workspace,
    assign_user,
    get_config,
    list_users,
    move_project,
    remove_project,
    remove_user,
    remove_workspace,
    set_config,
    sync_user_branches,
    unassign_user,
)

# phones that need a welcome message sent — checked by main.py
_pending_welcomes: list[str] = []

def pop_pending_welcomes() -> list[str]:
    phones = list(_pending_welcomes)
    _pending_welcomes.clear()
    return phones

# { phone: { "step": str, "data": dict, "lang": str } }
_admin_states: dict = {}

_HELP = """🔧 *Admin Panel*

*Workspaces:*
/workspaces — list workspaces & projects
/add-workspace — create new workspace
/remove-workspace — delete workspace
/add-project — add project to workspace
/move-project — move project to another workspace
/remove-project — delete project

*Users:*
/users — list users
/add-user — add user
/remove-user — remove user

*Permissions:*
/assign — assign user to project
/unassign — remove assignment

*Settings:*
/config — view current settings
/set github-token TOKEN — update GitHub Token
/set anthropic KEY — update Anthropic Key
/set admin-pw PASSWORD — update admin password

*Indexing:*
/index — index project code

*Branches:*
/sync-branches — create personal branches for all users

/cancel — cancel current operation"""

def _get_help(lang: str) -> str:
    return _HELP

def _get_lang(phone: str) -> str:
    from identity.resolver import get_user_lang
    return get_user_lang(phone)

HELP_MSG = _HELP  # fallback for legacy imports

async def handle_admin_command(phone: str, text: str) -> str | None:
    """
    Handles admin commands.
    Returns response or None if not an admin command.
    """
    text = text.strip()
    lower = text.lower()
    lang  = _get_lang(phone)

    # Cancel always works
    if lower == "/cancel":
        _admin_states.pop(phone, None)
        return t("admin_cancelled", lang)

    # If in active state — any /command breaks the wizard and runs directly
    if phone in _admin_states:
        if lower.startswith("/") and lower != "/cancel":
            # Clear state and continue processing command (return to normal flow)
            _admin_states.pop(phone, None)
        else:
            return await _continue_wizard(phone, text)

    # Direct commands
    if lower == "/help" or lower == "/admin":
        return _get_help(lang)

    if lower == "/workspaces":
        return None  # pass through to main.py interactive workspace picker

    if lower == "/add-workspace":
        _admin_states[phone] = {"step": "aw_id", "data": {}, "lang": lang}
        return t("admin_add_workspace_prompt", lang)

    if lower == "/remove-workspace":
        from identity.resolver import load_json
        workspaces = load_json("workspaces")
        if not workspaces:
            return t("admin_no_workspaces", lang)
        ws_keys = list(workspaces.keys())
        _admin_states[phone] = {"step": "rw_confirm", "data": {"ws_keys": ws_keys}, "lang": lang}
        lines = [t("admin_delete_workspace_prompt", lang) + "\n"]
        for i, wid in enumerate(ws_keys, 1):
            name = workspaces[wid].get("name", wid)
            lines.append(f"{i}. {name}")
        return "\n".join(lines)

    if lower == "/users":
        return list_users()

    if lower == "/add-project":
        _admin_states[phone] = {"step": "ap_id", "data": {}, "lang": lang}
        return t("admin_add_project_prompt", lang)

    if lower == "/move-project":
        from identity.resolver import load_json
        projects = load_json("projects")
        if not projects:
            return t("admin_no_projects", lang)
        proj_keys = list(projects.keys())
        _admin_states[phone] = {"step": "mp_pick", "data": {"proj_keys": proj_keys}, "lang": lang}
        pick_label = "Move which project?"
        lines = [f"📦 *{pick_label}*\n"]
        workspaces = load_json("workspaces")
        for i, pid in enumerate(proj_keys, 1):
            ws_id   = projects[pid].get("workspace_id", "default")
            ws_name = workspaces.get(ws_id, {}).get("name", ws_id)
            proj_name = projects[pid]["name"]
            in_label = "in"
            lines.append(f"{i}. *{proj_name}* _{in_label} {ws_name}_")
        return "\n".join(lines)

    if lower == "/remove-project":
        from identity.resolver import load_json
        projects = load_json("projects")
        if not projects:
            return t("admin_no_projects", lang)
        proj_keys = list(projects.keys())
        _admin_states[phone] = {"step": "rp_confirm", "data": {"proj_keys": proj_keys}, "lang": lang}
        lines = [t("admin_delete_project_prompt", lang) + "\n"]
        for i, pid in enumerate(proj_keys, 1):
            name = projects[pid].get("name", pid)
            lines.append(f"{i}. {name}")
        return "\n".join(lines)

    if lower == "/add-user":
        _admin_states[phone] = {"step": "au_phone", "data": {}, "lang": lang}
        return t("admin_add_user_prompt", lang)

    if lower == "/remove-user":
        users = list_users()
        _admin_states[phone] = {"step": "ru_confirm", "data": {}, "lang": lang}
        return t("admin_delete_user_prompt", lang, users=users)

    if lower.startswith("/remove-user "):
        target = text.split(" ", 1)[1].strip()
        return remove_user(target)

    if lower == "/assign":
        _admin_states[phone] = {"step": "assign_phone", "data": {}, "lang": lang}
        return t("admin_assign_prompt", lang)

    if lower == "/unassign":
        users_text = list_users()
        _admin_states[phone] = {"step": "unassign_phone", "data": {}, "lang": lang}
        return t("admin_unassign_prompt", lang, users=users_text)

    # ── Config commands ───────────────────────────────────────────
    if lower == "/config":
        return get_config()

    if lower.startswith("/set "):
        parts = text.split(" ", 2)
        if len(parts) < 3:
            return t("admin_set_usage", lang)
        return set_config(parts[1], parts[2])

    # ── Sync personal branches for all users ──────────────────────
    if lower == "/sync-branches":
        return sync_user_branches()

    return None  # Not an admin command


async def _continue_wizard(phone: str, text: str) -> str:
    state = _admin_states[phone]
    step  = state["step"]
    data  = state["data"]
    lang  = state.get("lang", _get_lang(phone))

    # ── Add Workspace Wizard ───────────────────────────────────────
    if step == "aw_id":
        name = text.strip()
        wid  = name.lower().replace(" ", "_")
        data["id"]   = wid
        data["name"] = name
        _admin_states.pop(phone, None)
        return add_workspace(data["id"], data["name"])

    # ── Remove Workspace Wizard ────────────────────────────────────
    if step == "rw_confirm":
        ws_keys = data.get("ws_keys", [])
        if text.strip().isdigit():
            idx = int(text.strip()) - 1
            if 0 <= idx < len(ws_keys):
                wid = ws_keys[idx]
                _admin_states.pop(phone, None)
                return remove_workspace(wid)
        _admin_states.pop(phone, None)
        return t("admin_invalid_number", lang)

    # ── Remove Project Wizard ──────────────────────────────────────
    if step == "rp_confirm":
        proj_keys = data.get("proj_keys", [])
        if text.strip().isdigit():
            idx = int(text.strip()) - 1
            if 0 <= idx < len(proj_keys):
                pid = proj_keys[idx]
                _admin_states.pop(phone, None)
                return remove_project(pid)
        _admin_states.pop(phone, None)
        return t("admin_invalid_number", lang)

    # ── Move Project Wizard ────────────────────────────────────────
    if step == "mp_pick":
        proj_keys = data.get("proj_keys", [])
        if not text.strip().isdigit():
            return t("admin_invalid_number_retry", lang)
        idx = int(text.strip()) - 1
        if not (0 <= idx < len(proj_keys)):
            return t("admin_invalid_number_retry", lang)
        data["pid"] = proj_keys[idx]
        state["step"] = "mp_dest"
        from identity.resolver import load_json
        workspaces = load_json("workspaces")
        ws_keys = list(workspaces.keys())
        data["ws_keys"] = ws_keys
        lines = [t("admin_move_dest_ask", lang) + "\n"]
        for i, wid in enumerate(ws_keys, 1):
            lines.append(f"{i}. {workspaces[wid]['name']}")
        return "\n".join(lines)

    if step == "mp_dest":
        ws_keys = data.get("ws_keys", [])
        if not text.strip().isdigit():
            return t("admin_invalid_number_retry", lang)
        idx = int(text.strip()) - 1
        if not (0 <= idx < len(ws_keys)):
            return t("admin_invalid_number_retry", lang)
        target_wid = ws_keys[idx]
        pid = data["pid"]
        _admin_states.pop(phone, None)
        return move_project(pid, target_wid)

    # ── Add Project Wizard ─────────────────────────────────────────
    if step == "ap_id":
        name = text.strip()
        data["id"]           = name.lower().replace(" ", "_")
        data["name"]         = name
        data["repos"]        = {}
        data["current_repo"] = None
        state["step"]        = "ap_repo_name"
        return t("admin_repo_ask", lang)

    if step == "ap_name":
        data["name"]         = text.strip()
        data["repos"]        = {}
        data["current_repo"] = None
        state["step"]        = "ap_repo_name"
        return t("admin_repo_ask", lang)

    if step == "ap_repo_name":
        if text.strip().lower() in ("skip", "no", "none"):
            state["step"] = "ap_tools"
            return t("admin_tools_ask", lang)
        data["current_repo"] = text.strip()
        state["step"]        = "ap_repo_url"
        return t("admin_repo_url_ask", lang, repo=text.strip())

    if step == "ap_repo_url":
        data["repos"][data["current_repo"]] = text.strip()
        state["step"] = "ap_repo_more"
        return t("admin_repo_added", lang, repo=data["current_repo"])

    if step == "ap_repo_more":
        if text.strip().lower() in ("no", "done", "none"):
            state["step"] = "ap_tools"
            return t("admin_tools_ask", lang)
        data["current_repo"] = text.strip()
        state["step"]        = "ap_repo_url"
        return t("admin_repo_url_ask", lang, repo=text.strip())

    if step == "ap_tools":
        selected = _parse_selection(text, ["push", "create_pr", "deploy", "db_read", "db_write"])
        data["allowed_tools"]     = ["read_code", "search_code"] + selected
        data["requires_approval"] = [t2 for t2 in ["push", "create_pr", "deploy", "db_write"] if t2 in selected]
        from identity.resolver import load_json
        workspaces = load_json("workspaces")
        # ── RED RULE: ALWAYS ask — never auto-assign workspace ──────
        data["ws_keys"] = list(workspaces.keys())
        state["step"]   = "ap_workspace"
        lines = [t("admin_workspace_pick", lang) + "\n"]
        for i, (wid, w) in enumerate(workspaces.items(), 1):
            lines.append(f"{i}. {w['name']}")
        # Option to create new workspace always available
        new_opt = "🆕 Create new workspace"
        lines.append(f"{len(workspaces) + 1}. {new_opt}")
        return "\n".join(lines)

    if step == "ap_workspace":
        ws_keys = data.get("ws_keys", [])
        if text.strip().isdigit():
            idx = int(text.strip()) - 1
            if idx == len(ws_keys):
                # Option to create new workspace
                state["step"] = "ap_new_ws_name"
                return t("admin_new_ws_name_ask", lang)
            elif 0 <= idx < len(ws_keys):
                data["workspace_id"] = ws_keys[idx]
                _admin_states.pop(phone, None)
                return add_project(data["id"], data["name"], data["repos"],
                                   data["allowed_tools"], data["requires_approval"], data["workspace_id"])
        return t("admin_invalid_number_retry", lang)

    if step == "ap_new_ws_name":
        ws_name = text.strip()
        ws_id   = ws_name.lower().replace(" ", "_")
        # Create workspace first
        add_workspace(ws_id, ws_name)
        data["workspace_id"] = ws_id
        _admin_states.pop(phone, None)
        return add_project(data["id"], data["name"], data["repos"],
                           data["allowed_tools"], data["requires_approval"], data["workspace_id"])

    # ── Add User Wizard ────────────────────────────────────────────
    if step == "au_phone":
        data["phone"] = text.strip()
        state["step"] = "au_name"
        return t("admin_user_name_ask", lang)

    if step == "au_name":
        data["name"] = text.strip()
        state["step"] = "au_role"
        return t("admin_au_role_ask", lang)

    if step == "au_role":
        choice = text.strip()
        if choice == "1":
            data["role"] = "feature_enabler"
        elif choice == "2":
            data["role"] = "tech_support"
        else:
            return t("admin_au_role_ask", lang)
        # Build workspace list
        from identity.resolver import load_json as _lj
        workspaces = _lj("workspaces")
        ws_keys = list(workspaces.keys())
        data["ws_keys"] = ws_keys
        ws_lines = "\n".join(
            f"{i}. {workspaces[wid].get('name', wid)}"
            for i, wid in enumerate(ws_keys, 1)
        )
        state["step"] = "au_workspace"
        return t("admin_au_workspace_ask", lang, workspaces=ws_lines)

    if step == "au_workspace":
        inp = text.strip()
        ws_keys = data.get("ws_keys", [])
        if inp.isdigit():
            idx = int(inp) - 1
            if 0 <= idx < len(ws_keys):
                data["workspace_id"] = ws_keys[idx]
            else:
                return t("admin_invalid_number_retry", lang)
        else:
            return t("admin_invalid_number_retry", lang)
        _admin_states.pop(phone, None)
        new_phone = data["phone"]
        result = add_user(new_phone, data["name"], data["role"], data["workspace_id"])
        if result.startswith("✅"):
            _pending_welcomes.append(new_phone)
        return result

    # ── Remove User Wizard ─────────────────────────────────────────
    if step == "ru_confirm":
        target = text.strip()
        _admin_states.pop(phone, None)
        return remove_user(target)

    # ── Assign Wizard ──────────────────────────────────────────────
    if step == "assign_phone":
        data["target_phone"] = text.strip()
        state["step"]        = "assign_project"
        from identity.resolver import load_json
        projects  = load_json("projects")
        proj_keys = list(projects.keys())
        data["proj_keys"] = proj_keys
        proj_lines = "\n".join(f"{i}. {projects[pid].get('name', pid)}" for i, pid in enumerate(proj_keys, 1))
        return t("admin_assign_project_ask", lang, projects=proj_lines)

    if step == "assign_project":
        inp = text.strip()
        if inp == "*":
            data["project_id"] = "*"
        elif inp.isdigit():
            proj_keys = data.get("proj_keys", [])
            idx = int(inp) - 1
            if 0 <= idx < len(proj_keys):
                data["project_id"] = proj_keys[idx]
            else:
                return t("admin_invalid_number_retry", lang)
        else:
            data["project_id"] = inp
        state["step"] = "assign_role"
        return t("admin_assign_role_ask", lang)

    if step == "assign_role":
        roles_map = {"1": "super_admin", "2": "senior_reviewer", "3": "feature_enabler", "4": "tech_support"}
        role = roles_map.get(text.strip(), text.strip().lower())
        _admin_states.pop(phone, None)
        return assign_user(data["target_phone"], data["project_id"], role)

    # ── Unassign Wizard ────────────────────────────────────────────
    if step == "unassign_phone":
        data["target_phone"] = text.strip()
        state["step"]        = "unassign_project"
        from identity.resolver import load_json
        projects  = load_json("projects")
        proj_keys = list(projects.keys())
        data["proj_keys"] = proj_keys
        proj_lines = "\n".join(f"{i}. {projects[pid].get('name', pid)}" for i, pid in enumerate(proj_keys, 1))
        return t("admin_unassign_project_ask", lang, projects=proj_lines)

    if step == "unassign_project":
        proj_keys = data.get("proj_keys", [])
        inp = text.strip()
        if inp.isdigit():
            idx = int(inp) - 1
            if 0 <= idx < len(proj_keys):
                data["project_id"] = proj_keys[idx]
            else:
                return t("admin_invalid_number", lang)
        else:
            data["project_id"] = inp
        _admin_states.pop(phone, None)
        return unassign_user(data["target_phone"], data["project_id"])

    _admin_states.pop(phone, None)
    return t("admin_wizard_error", lang)


def _parse_selection(text: str, options: list) -> list:
    if text.strip().lower() in ("0", "", "none", "no"):
        return []
    nums_map = {str(i + 1): opt for i, opt in enumerate(options)}
    selected = []
    for part in text.replace(" ", "").split(","):
        if part in nums_map:
            selected.append(nums_map[part])
    return selected
