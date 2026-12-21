"""
identity/reviewer_assignment.py — Reviewer assignment for task approval.

Determines WHO should review a task based on:
- Role of the task creator
- Available reviewers in the workspace
- Cross-project threshold settings
- Tenant execution mode

Returns the reviewer(s) to notify and the message format.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class ReviewAssignment:
    """Result of reviewer assignment."""
    needs_review: bool
    reviewer_phones: list[str]     # Who to send the plan for approval
    reviewer_names: list[str]      # Display names (for notification)
    requester_message: str          # What to tell the task owner
    reviewer_message_prefix: str    # Prefix for the reviewer's approval message
    is_auto_pilot: bool = False     # Skip all approvals


def assign_reviewer(
    requester_phone: str,
    requester_role: str,
    workspace_id: str,
    tenant_id: str,
    project_count: int = 1,
) -> ReviewAssignment:
    """
    Determine who should review this task.

    Rules:
    - super_admin → self-approves (no review)
    - senior_reviewer → self-approves (no review)
    - owner → reviewed by super_admin only; if none → no review
    - feature_enabler → reviewed by first available senior_reviewer; fallback super_admin
    - tech_support → reviewed by first available senior_reviewer; fallback super_admin

    Cross-project threshold: if project_count > threshold → requires senior_reviewer OR super_admin
    Auto-pilot mode: if enabled + transparency on → no review at all
    """
    settings = _get_tenant_settings(tenant_id)
    execution_mode = settings.get("execution_mode", "collaborative")
    reveal_identity = settings.get("reveal_reviewer_identity", True)
    cross_threshold = settings.get("cross_project_approval_threshold", 3)

    # Auto-pilot: skip all reviews
    if execution_mode == "auto_pilot" and reveal_identity:
        # Only if within cross-project threshold
        if project_count <= cross_threshold:
            return ReviewAssignment(
                needs_review=False,
                reviewer_phones=[],
                reviewer_names=[],
                requester_message="Auto-pilot mode. Executing immediately.",
                reviewer_message_prefix="",
                is_auto_pilot=True,
            )

    role = (requester_role or "").lower().strip()

    # Super admin and senior reviewer self-approve
    if role in ("super_admin", "senior_reviewer"):
        return ReviewAssignment(
            needs_review=False,
            reviewer_phones=[],
            reviewer_names=[],
            requester_message="",
            reviewer_message_prefix="",
        )

    # Cross-project threshold: send to ALL senior reviewers + super admins
    if project_count > cross_threshold:
        # C3: exclude the requester so they can never self-approve
        # their own cross-project task, even if they hold a
        # senior_reviewer or super_admin role as a secondary.
        reviewers = _get_all_approvers(workspace_id, tenant_id, exclude=requester_phone)
        if reviewers:
            names = [r["name"] for r in reviewers]
            phones = [r["phone"] for r in reviewers]
            return ReviewAssignment(
                needs_review=True,
                reviewer_phones=phones,
                reviewer_names=names,
                requester_message=_format_requester_msg(names, reveal_identity, cross_project=True),
                reviewer_message_prefix=f"*Cross-project task ({project_count} projects) — approval required*\n\n",
            )

    # Owner → super_admin only
    if role == "owner":
        # C3: exclude the requester — an owner who is also tagged
        # super_admin (common dual-role setup) must not be returned
        # as their own reviewer.
        admins = _get_super_admins(workspace_id, tenant_id, exclude=requester_phone)
        if not admins:
            # No super admin → no review for owner
            return ReviewAssignment(
                needs_review=False,
                reviewer_phones=[],
                reviewer_names=[],
                requester_message="",
                reviewer_message_prefix="",
            )
        first = admins[0]
        return ReviewAssignment(
            needs_review=True,
            reviewer_phones=[first["phone"]],
            reviewer_names=[first["name"]],
            requester_message=_format_requester_msg([first["name"]], reveal_identity),
            reviewer_message_prefix="*Task from the account owner — review required*\n\n",
        )

    # Feature enabler / tech_support → senior reviewer, fallback to super_admin
    reviewers = _get_available_senior_reviewers(workspace_id, tenant_id, exclude=requester_phone)
    if not reviewers:
        reviewers = _get_super_admins(workspace_id, tenant_id, exclude=requester_phone)

    if not reviewers:
        # Nobody available → no review (shouldn't block the user)
        return ReviewAssignment(
            needs_review=False,
            reviewer_phones=[],
            reviewer_names=[],
            requester_message="No reviewers available. Proceeding without review.",
            reviewer_message_prefix="",
        )

    first = reviewers[0]
    return ReviewAssignment(
        needs_review=True,
        reviewer_phones=[first["phone"]],
        reviewer_names=[first["name"]],
        requester_message=_format_requester_msg([first["name"]], reveal_identity),
        reviewer_message_prefix="",
    )


# ── Helpers ──────────────────────────────────────────────────────────

def _get_tenant_settings(tenant_id: str) -> dict:
    """Get tenant settings from DB."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("SELECT settings FROM tenants WHERE id = %s", (tenant_id,))
            row = cur.fetchone()
            return (row.get("settings") or {}) if row else {}
    except Exception:
        return {}


def _get_workspace_members(workspace_id: str, tenant_id: str, role_filter: set) -> list[dict]:
    """Get workspace members with specific roles.

    M6: Skips users whose `status` is not 'active' (disabled /
    deleted / suspended). A membership row can outlive its user
    (soft-delete, admin-disable), so routing approvals via the
    membership alone would send tasks to a disabled WhatsApp
    number where they'd sit unseen.

    Missing status defaults to 'active' for backwards compat
    with older JSON snapshots that predate the status field.
    A completely missing user record is also treated as active
    (data drift — not a disabled user).
    """
    try:
        from identity.resolver import load_json
        memberships = load_json("memberships")
        users = load_json("users")
        projects = load_json("projects")

        # Get project IDs in this workspace
        ws_project_ids = {
            pid for pid, p in projects.items()
            if p.get("workspace_id") == workspace_id
        }

        members = []
        for phone, data in memberships.items():
            if isinstance(data, dict):
                user_projects = data.get("projects", {})
            else:
                continue

            # ── M6: skip inactive users ──
            _user = users.get(phone) or {}
            _user_status = _user.get("status", "active")
            if _user_status != "active":
                continue

            # Check if user has the right role on any project in this workspace (or wildcard)
            for pid, role in user_projects.items():
                if role in role_filter and (pid in ws_project_ids or pid == "*"):
                    members.append({
                        "phone": phone,
                        "name": _user.get("name", phone[-6:]),
                        "role": role,
                    })
                    break

        return members
    except Exception:
        return []


def _get_available_senior_reviewers(workspace_id: str, tenant_id: str, exclude: str = "") -> list[dict]:
    """Get senior reviewers not currently reviewing an active task."""
    reviewers = _get_workspace_members(workspace_id, tenant_id, {"senior_reviewer"})

    # Filter out the requester
    reviewers = [r for r in reviewers if r["phone"] != exclude]

    # Check who's busy (has an active review session)
    available = []
    try:
        import db
        for r in reviewers:
            with db.get_cursor() as cur:
                cur.execute("""
                    SELECT COUNT(*) as cnt FROM v2_sessions
                    WHERE reviewer_phone = %s AND state IN ('pending_review', 'reviewing')
                """, (r["phone"],))
                row = cur.fetchone()
                if not row or row["cnt"] == 0:
                    available.append(r)
        return available if available else reviewers  # If all busy, return all anyway
    except Exception:
        return reviewers  # DB error → return all


def _get_super_admins(workspace_id: str, tenant_id: str, exclude: str = "") -> list[dict]:
    """Get super admins."""
    admins = _get_workspace_members(workspace_id, tenant_id, {"super_admin"})
    return [a for a in admins if a["phone"] != exclude]


def _get_all_approvers(workspace_id: str, tenant_id: str, exclude: str = "") -> list[dict]:
    """Get all senior reviewers + super admins.

    C3: `exclude` prevents the requester from being returned in their
    own reviewer pool. Omitting exclude is retained only for callers
    that genuinely want the unfiltered list (none exist in v2 today).
    """
    reviewers = _get_workspace_members(workspace_id, tenant_id, {"senior_reviewer", "super_admin"})
    return [r for r in reviewers if r["phone"] != exclude]


def _format_requester_msg(reviewer_names: list[str], reveal_identity: bool, cross_project: bool = False) -> str:
    """Format the message sent to the task owner about their review."""
    if cross_project:
        if reveal_identity:
            names = ", ".join(f"*{n}*" for n in reviewer_names[:3])
            return f"This is a cross-project task. It's been sent to {names} for approval. First to approve proceeds."
        return "This is a cross-project task. It's been sent for approval and we'll get back to you when done."

    if reveal_identity and reviewer_names:
        name = reviewer_names[0]
        return f"Your task is now being reviewed by *{name}* (Senior Reviewer). You can follow up with them."

    return "Your task is now being reviewed and we'll get back to you when done."


def get_pr_notification_targets(project_id: str, workspace_id: str, tenant_id: str,
                                 exclude_phone: str = "") -> list[dict]:
    """
    Get all users who should be notified when a PR is created for a project.

    Returns deduplicated list of {phone, name, role, reason}:
    1. Project reviewers (role='reviewer' on this project)
    2. All senior_reviewers (workspace-level oversight)
    3. All super_admins (global oversight)
    """
    from identity.permissions import get_project_reviewers

    seen_phones: set[str] = set()
    targets: list[dict] = []

    def _add(phone, name, role, reason):
        if phone and phone not in seen_phones and phone != exclude_phone:
            seen_phones.add(phone)
            targets.append({"phone": phone, "name": name, "role": role, "reason": reason})

    # 1. Project-scoped reviewers
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("""
                SELECT u.phone, u.name FROM users u
                JOIN memberships m ON m.user_id = u.id
                WHERE m.project_id = %s AND m.role = 'reviewer'
                  AND u.phone IS NOT NULL AND u.phone != ''
            """, (project_id,))
            for row in cur.fetchall():
                _add(row["phone"], row.get("name", ""), "reviewer", "project_reviewer")
    except Exception:
        # Fallback to memberships JSON
        for phone in get_project_reviewers(project_id):
            _add(phone, "", "reviewer", "project_reviewer")

    # 2. Senior reviewers (workspace)
    for r in _get_available_senior_reviewers(workspace_id, tenant_id):
        _add(r["phone"], r["name"], "senior_reviewer", "workspace_oversight")

    # 3. Super admins (global)
    for a in _get_super_admins(workspace_id, tenant_id):
        _add(a["phone"], a["name"], "super_admin", "global_oversight")

    return targets
