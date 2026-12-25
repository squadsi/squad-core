"""
identity/permissions.py
━━━━━━━━━━━━━━━━━━━━━━━
Role system with global, workspace, and project scopes — V2

ROLE MATRIX
───────────────────────────────────────────────────────────────────────────────────────
Permission              owner  super_admin  senior_reviewer  reviewer  feature_enabler  tech_support
─────────────────────── ─────  ───────────  ───────────────  ────────  ───────────────  ────────────
request_task              ✅       ✅             ✅            ✅           ✅              ✅
view_code                 ✅       ✅             ✅            ✅           ✅              ─
search_code               ✅       ✅             ✅            ✅           ✅              ─
approve_plan              ✅       ✅             ✅            ✅           ✅              ─
approve_final             ─        ✅             ✅            ─            ─               ─
approve_project           ─        ─              ─             ✅           ─               ─
approve_own               ─        ─              ─             ─            ✅              ─
push_code                 ─        ✅             ─             ─            ✅              ─
manage_users              ✅       ✅             ─             ─            ─               ─
assign_roles              ✅       ✅             ─             ─            ─               ─
manage_workspace          ✅       ✅             ─             ─            ─               ─
manage_billing            ✅       ─              ─             ─            ─               ─
manage_system             ─        ✅             ─             ─            ─               ─
───────────────────────────────────────────────────────────────────────────────────────

SCOPE:  owner, super_admin = global
        senior_reviewer, feature_enabler, tech_support = workspace-scoped
        reviewer = project-scoped (assigned per-project via memberships table)

PLAN APPROVAL: approve_plan = may start the work on a plan Squad drafted (the ✅ on the plan card).
        tech_support (request-only) asks for work but never starts it: its ✅ hands the plan to an
        approver (owner / super_admin, v2/plan_handoff.py). view_code also gates what the request
        API and the chat show: without it, no diff, file names, branch, commit or PR link
        (security/code_visibility.py).

LANGUAGE:  owner, tech_support = business (plain language)
           super_admin, senior_reviewer, reviewer, feature_enabler = technical (code-level)
"""
from .resolver import get_user_projects, load_json

# ── Roles ────────────────────────────────────────────────────────────────

ROLE_PERMISSIONS: dict[str, list[str]] = {
    "owner": [
        "request_task", "view_code", "search_code", "approve_plan",
        "manage_users", "assign_roles", "manage_workspace", "manage_billing",
    ],
    "super_admin": [
        "request_task", "view_code", "search_code", "approve_plan",
        "approve_final", "push_code",
        "manage_users", "assign_roles", "manage_workspace", "manage_system",
    ],
    "senior_reviewer": [
        "request_task", "view_code", "search_code", "approve_plan",
        "approve_final",
    ],
    "reviewer": [
        "request_task", "view_code", "search_code", "approve_plan",
        "approve_project", "push_code",
    ],
    "feature_enabler": [
        "request_task", "view_code", "search_code", "approve_plan",
        "approve_own", "push_code",
    ],
    "tech_support": [
        "request_task",
    ],
}

VALID_ROLES = list(ROLE_PERMISSIONS.keys())

# Roles that can be assigned via the portal
ASSIGNABLE_ROLES = ["senior_reviewer", "reviewer", "feature_enabler", "tech_support"]

# Who can approve (final stage — workspace-wide)
APPROVAL_ROLES = {"super_admin", "senior_reviewer"}

# Who can approve their assigned projects only
PROJECT_APPROVAL_ROLES = {"reviewer"}

# Scope classification
GLOBAL_ROLES    = {"owner", "super_admin"}
WORKSPACE_ROLES = {"senior_reviewer", "feature_enabler", "tech_support"}
PROJECT_ROLES   = {"reviewer"}

# Language classification
TECHNICAL_ROLES     = {"super_admin", "senior_reviewer", "reviewer", "feature_enabler"}
# Audience (plain-language) roles. Owner decision 2026-10-20: ONLY tech_support
# gets plain language; owner reads technical detail but is NOT added to
# TECHNICAL_ROLES (which also drives technical-approver routing).
NON_TECHNICAL_ROLES = {"tech_support"}

# ── Role descriptions ────────────────────────────────────────────────────

ROLE_DESCRIPTIONS = {
    "owner":            "Owner — manages workspace, users, billing, receives ROI reports",
    "super_admin":      "Super Admin — manages system, approves, full technical control",
    "senior_reviewer":  "Senior Reviewer — final-stage approval, watches workspace activity",
    "reviewer":         "Reviewer — reviews PRs on assigned projects, project-scoped approval",
    "feature_enabler":  "Feature Enabler — executes tasks technically, approves own work",
    "tech_support":     "Technical Support — requests tasks in plain language, notified on completion",
}

ROLE_ICONS = {
    "owner":            "👑",
    "super_admin":      "🔑",
    "senior_reviewer":  "✅",
    "reviewer":         "👁",
    "feature_enabler":  "💻",
    "tech_support":     "🎧",
}

# ── Notification matrix ──────────────────────────────────────────────────

NOTIFICATION_MATRIX: dict[str, list[str]] = {
    "owner":            ["roi_report", "task_completed_summary"],
    "super_admin":      ["task_requested", "task_completed_technical", "pr_created", "pr_merged", "approval_needed", "system_health", "errors"],
    "senior_reviewer":  ["task_requested_workspace", "task_completed_workspace", "pr_created_workspace", "pr_merged_workspace", "approval_needed_workspace"],
    "reviewer":         ["pr_created_project", "pr_merged_project", "approval_needed_project", "task_completed_project"],
    "feature_enabler":  ["task_requested_own", "task_completed_own", "pr_created_own", "pr_merged_own", "errors_own"],
    "tech_support":     ["task_completed_own", "pr_merged_own"],
}

# ── Core functions ───────────────────────────────────────────────────────

def get_permissions(phone: str, project_id: str) -> list[str]:
    """Get permissions for a user on a project."""
    user_projects = get_user_projects(phone)
    role = user_projects.get(project_id) or user_projects.get("*")
    if not role:
        return []
    return ROLE_PERMISSIONS.get(role, [])


def can(phone: str, project_id: str, action: str) -> bool:
    """Check if user can perform an action on a project."""
    return action in get_permissions(phone, project_id)


def get_role(phone: str, project_id: str = "") -> str | None:
    """Get user's role. Single source of truth: users.role."""
    from .resolver import get_user
    user = get_user(phone)
    if user:
        return user.get("role")
    return None


def is_technical(phone: str, project_id: str = "") -> bool:
    """Returns True if user has a technical role."""
    return get_role(phone) in TECHNICAL_ROLES


def is_global_role(role: str) -> bool:
    """Returns True if role is global (not workspace-scoped)."""
    return role in GLOBAL_ROLES


def get_language(phone: str, project_id: str) -> str:
    """Returns 'technical' or 'business' based on user's role."""
    role = get_role(phone, project_id)
    if role in NON_TECHNICAL_ROLES:  # no role / unknown → technical (owner 2026-10-20)
        return "business"
    return "technical"


def requires_approval(project_id: str, action: str) -> bool:
    """Check if an action requires approval on a project."""
    projects = load_json("projects")
    project = projects.get(project_id, {})
    return action in project.get("requires_approval", [])


# ── Approval routing ────────────────────────────────────────────────────

def get_approvers(project_id: str) -> list[str]:
    """
    Returns phone numbers that can approve final stage.
    Includes: super_admin, senior_reviewer (workspace-wide) + reviewer (project-scoped)
    """
    memberships = load_json("memberships")
    approvers = []
    for phone, data in memberships.items():
        if isinstance(data, dict):
            projects = data.get("projects", {})
        else:
            projects = {pid: "feature_enabler" for pid in (data if isinstance(data, list) else [])}
        role = projects.get(project_id) or projects.get("*")
        if role in APPROVAL_ROLES or (role in PROJECT_APPROVAL_ROLES and project_id in projects):
            approvers.append(phone)
    return approvers


def get_project_reviewers(project_id: str) -> list[str]:
    """
    Returns phone numbers assigned as 'reviewer' on a specific project.
    Project-scoped — only returns reviewers for THIS project.
    """
    memberships = load_json("memberships")
    reviewers = []
    for phone, data in memberships.items():
        if isinstance(data, dict):
            projects = data.get("projects", {})
        else:
            continue
        if projects.get(project_id) == "reviewer":
            reviewers.append(phone)
    return reviewers


def get_technical_members(project_id: str) -> list[str]:
    """
    Returns phone numbers of technical users who have access to a project.
    Role comes from users.role (single source of truth), not memberships.
    """
    from .resolver import get_user
    memberships = load_json("memberships")
    result = []
    for phone, data in memberships.items():
        # Check user has access to this project
        if isinstance(data, dict):
            projects = data.get("projects", {})
        else:
            projects = {pid: "member" for pid in (data if isinstance(data, list) else [])}
        if project_id not in projects and "*" not in projects:
            continue
        # Check user exists and has a technical global role
        user = get_user(phone)
        if not user:
            continue
        if user.get("role") in TECHNICAL_ROLES:
            result.append(phone)
    return result


# ── Notification routing ────────────────────────────────────────────────

def get_notification_recipients(project_id: str, event: str) -> list[dict]:
    """
    Returns list of {phone, role, language} for users who should receive
    a notification for the given event on the given project.
    """
    memberships = load_json("memberships")
    recipients = []

    for phone, data in memberships.items():
        if isinstance(data, dict):
            projects = data.get("projects", {})
        else:
            projects = {pid: "feature_enabler" for pid in (data if isinstance(data, list) else [])}

        role = projects.get(project_id) or projects.get("*")
        if not role or role not in NOTIFICATION_MATRIX:
            continue

        subscribed_events = NOTIFICATION_MATRIX[role]

        # Check exact match or workspace/own variant
        should_notify = (
            event in subscribed_events
            or f"{event}_workspace" in subscribed_events
            or f"{event}_own" in subscribed_events
        )

        if should_notify:
            recipients.append({
                "phone": phone,
                "role": role,
                "language": "business" if role in NON_TECHNICAL_ROLES else "technical",
            })

    return recipients


# ── Role management ─────────────────────────────────────────────────────

def assign_role(phone: str, project_id: str, role: str) -> tuple[bool, str]:
    """Assigns a role to a user on a project. Returns (ok, message)."""
    if role not in VALID_ROLES:
        return False, f"Invalid role: `{role}`\nAvailable: {', '.join(VALID_ROLES)}"

    from .resolver import load_json, norm, save_json
    phone = norm(phone)
    memberships = load_json("memberships")
    if phone not in memberships:
        return False, f"User `{phone}` not found"

    if isinstance(memberships[phone], dict):
        if "projects" not in memberships[phone]:
            memberships[phone]["projects"] = {}
        memberships[phone]["projects"][project_id] = role
    else:
        memberships[phone] = {"projects": {project_id: role}}

    save_json("memberships", memberships)
    desc = ROLE_DESCRIPTIONS.get(role, role)
    icon = ROLE_ICONS.get(role, "")
    return True, f"{icon} Assigned *{role}* to `{phone}` on project `{project_id}`\n_{desc}_"


def list_project_members(project_id: str) -> list[dict]:
    """Returns list of project members with their roles."""
    from .resolver import load_json
    memberships = load_json("memberships")
    users = load_json("users")
    members = []

    for phone, data in memberships.items():
        if isinstance(data, dict):
            projects = data.get("projects", {})
        else:
            projects = {pid: "feature_enabler" for pid in (data if isinstance(data, list) else [])}

        role = projects.get(project_id) or projects.get("*")
        if role:
            clean_role = role.split(" ")[0] if " " in role else role
            members.append({
                "phone": phone,
                "name": users.get(phone, {}).get("name", phone[-6:]),
                "role": clean_role,
                "icon": ROLE_ICONS.get(clean_role, ""),
                "desc": ROLE_DESCRIPTIONS.get(clean_role, ""),
                "language": "business" if clean_role in NON_TECHNICAL_ROLES else "technical",
            })

    return sorted(members, key=lambda x: VALID_ROLES.index(x["role"]) if x["role"] in VALID_ROLES else 99)


def format_role_card(phone: str, project_id: str) -> str:
    """Displays user role card."""
    role = get_role(phone, project_id) or "—"
    perms = get_permissions(phone, project_id)
    desc = ROLE_DESCRIPTIONS.get(role, "")
    icon = ROLE_ICONS.get(role, "")
    lang = "Technical" if role in TECHNICAL_ROLES else "Business"

    perm_labels = {
        "request_task": "Can request tasks",
        "approve_plan": "Can approve plans (start the work)",
        "approve_final": "Can approve (final stage)",
        "approve_own": "Can approve own tasks",
        "push_code": "Can create PRs",
        "manage_users": "Can manage users",
        "manage_workspace": "Can manage workspace",
        "manage_billing": "Can manage billing",
        "manage_system": "Can manage system",
    }
    perm_list = [v for k, v in perm_labels.items() if k in perms]
    scope = "Global" if role in GLOBAL_ROLES else ("Project" if role in PROJECT_ROLES else "Workspace")

    lines = [
        f"{icon} *Your role:* {role}",
        f"_{desc}_",
        f"Scope: {scope} | Language: {lang}",
        "",
        "*Your permissions:*",
    ]
    lines += [f"  ✓ {p}" for p in perm_list]
    if not perm_list:
        lines.append("  (request tasks only)")
    return "\n".join(lines)


# ── Backward compatibility aliases ──────────────────────────────────────
# These map old role names to new ones for code that hasn't been updated yet

_ROLE_MIGRATION = {
    "admin": "super_admin",
    "developer": "feature_enabler",
    # "reviewer" is now a real role (project-scoped). Legacy values migrated in DB migration 016.
    "support": "tech_support",
    "viewer": "tech_support",
}


def migrate_role(old_role: str) -> str:
    """Convert old role name to new. Returns as-is if already new."""
    return _ROLE_MIGRATION.get(old_role, old_role)


def normalize_role(role: str | None) -> str:
    """users.role as stored (any case, legacy names, "tech-support") → a VALID_ROLES name, or ""."""
    r = (role or "").strip().lower().replace("-", "_").replace(" ", "_")
    if r in ("technical_support", "techsupport"):
        r = "tech_support"
    r = migrate_role(r)
    return r if r in ROLE_PERMISSIONS else ""


def role_has(role: str | None, permission: str) -> bool:
    """True when the role (legacy names accepted) holds the permission in ROLE_PERMISSIONS.
    No role / unknown role → False (callers decide their own fallback explicitly)."""
    return permission in ROLE_PERMISSIONS.get(normalize_role(role), ())
