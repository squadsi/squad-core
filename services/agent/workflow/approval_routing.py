"""
Approval routing for AWAITING_APPROVAL state — V2

Rules:
- Technical reporter (super_admin/senior_reviewer/feature_enabler) → ask them directly
- Non-technical reporter (owner/tech_support) → route to super_admin or senior_reviewer
- Feature enabler can approve their OWN tasks only
- Final approval always goes to super_admin or senior_reviewer
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from identity.permissions import (
    APPROVAL_ROLES,
    NON_TECHNICAL_ROLES,
    TECHNICAL_ROLES,
)


@dataclass(frozen=True)
class ApprovalTarget:
    phone: str
    role: str
    is_reporter: bool
    reason: str
    language: str              # "technical" or "business"
    metadata: dict[str, Any] = field(default_factory=dict)


def get_approval_target(
    *,
    reporter_phone: str,
    reporter_role: str,
    admin_phones: list[str],
    fallback_phone: str | None = None,
) -> ApprovalTarget:
    """
    Decide who should approve the plan.

    - Technical reporter with approve_final (super_admin, senior_reviewer) → self
    - Feature enabler → can approve own, but final still routes to approver
    - Non-technical reporter (owner, tech_support) → route to approver
    - If no approver found → fallback_phone or reporter as last resort
    """
    role = (reporter_role or "").lower().strip()

    # Technical reporters with final approval power → self-approve
    if role in APPROVAL_ROLES:
        return ApprovalTarget(
            phone=reporter_phone,
            role=role,
            is_reporter=True,
            reason="approver_self_approves",
            language="technical",
        )

    # Feature enabler → can approve own tasks
    if role == "feature_enabler":
        return ApprovalTarget(
            phone=reporter_phone,
            role=role,
            is_reporter=True,
            reason="feature_enabler_approves_own",
            language="technical",
        )

    # Non-technical (owner, tech_support) → route to approver
    approver = _pick_approver(admin_phones, exclude=reporter_phone)
    if approver:
        return ApprovalTarget(
            phone=approver,
            role="super_admin",
            is_reporter=False,
            reason=f"non_technical_{role}_routed_to_approver",
            language="technical",
            metadata={"reporter_phone": reporter_phone, "reporter_role": role},
        )

    # Fallback: no approver available
    target = fallback_phone or reporter_phone
    return ApprovalTarget(
        phone=target,
        role=role,
        is_reporter=(target == reporter_phone),
        reason="no_approver_available_fallback",
        language="business" if role in NON_TECHNICAL_ROLES else "technical",
        metadata={"reporter_phone": reporter_phone, "reporter_role": role},
    )


def is_technical_role(role: str) -> bool:
    return (role or "").lower().strip() in TECHNICAL_ROLES


def is_non_technical_role(role: str) -> bool:
    return (role or "").lower().strip() in NON_TECHNICAL_ROLES


def _pick_approver(approver_phones: list[str], exclude: str) -> str | None:
    for phone in approver_phones:
        if phone != exclude:
            return phone
    return None


def format_approval_msg_for_target(
    *,
    target: ApprovalTarget,
    task_id: str,
    problem_summary: str,
    reporter_phone: str,
    reporter_role: str,
    plan_summary: str | None = None,
) -> str:
    """Build the approval request message appropriate for the target."""
    if target.is_reporter:
        lines = [
            f"*Approval Request* — `{task_id}`",
            "",
            f"{problem_summary}",
        ]
        if plan_summary:
            lines += ["", "*Plan:*", plan_summary]
        lines += [
            "",
            "Reply ✅ to approve or ❌ to reject",
        ]
    else:
        lines = [
            f"*Approval Request* — `{task_id}`",
            "",
            f"Reported by: `{reporter_phone}` ({reporter_role})",
            f"{problem_summary}",
        ]
        if plan_summary:
            lines += ["", "*Proposed Plan:*", plan_summary]
        lines += [
            "",
            "Reply ✅ to approve or ❌ to reject",
        ]

    return "\n".join(lines)
