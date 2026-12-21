"""v2/supervision.py — human-supervision routing for tech_support openers (P1).

Founder spec 2026-07-02 (HUMAN_SUPERVISION_PLAN.md): when a NON-TECHNICAL user
opens a task, Squad does the work and a HUMAN technician supervises at exactly
two checkpoints — plan approval and PR review. The opener sees exactly three
messages (received / assigned+started / done).

This module is the PURE core: role policy, the availability ladder, and the
opener message policy. No I/O, no DB, no imports beyond stdlib — callers inject
candidate users and active-task counts (same discipline as behavioral_redgreen
/ streaming.curate). Wired NOWHERE in this phase; everything is gated behind
SQ_HUMAN_SUPERVISION (off | shadow | apply), default off.
"""
from __future__ import annotations

import os
from typing import Any, Optional

# ── Roles ────────────────────────────────────────────────────────────────
# The escalation ladder, in PRIORITY order (founder D1): assignment starts at
# feature_enabler; a tier is only consulted when every tier before it has no
# free technician. Mirrors the 7-role tenant model in apps/customer users page.
ROLE_LADDER: tuple[str, ...] = (
    "feature_enabler", "reviewer", "senior_reviewer", "super_admin",
)

# Openers whose specs get a human supervisor + the 3-message curated view.
NONTECHNICAL_ROLES: frozenset[str] = frozenset({"tech_support"})


def supervision_mode() -> str:
    """'off' (default) | 'shadow' (pick + log, change nothing) | 'apply'."""
    raw = (os.getenv("SQ_HUMAN_SUPERVISION", "off") or "off").strip().lower()
    return raw if raw in ("shadow", "apply") else "off"


def supervision_enabled() -> bool:
    return supervision_mode() != "off"


def is_nontechnical_opener(user: Any) -> bool:
    """True when the task opener should get the supervised 3-message flow.
    `user` is the db user row (dict) for the opener's phone; unknown/absent
    users are TECHNICAL by default (fail-open to the current behavior)."""
    if not isinstance(user, dict):
        return False
    return (user.get("role") or "").strip().lower() in NONTECHNICAL_ROLES


def pick_assignee(candidates: list[dict],
                  active_counts: dict[str, int]) -> Optional[dict]:
    """Pick the human supervisor for a new supervised spec.

    Rule (founder D1): walk ROLE_LADDER tier by tier; within a tier, a
    candidate is FREE when they have no active assigned spec
    (active_counts.get(user_id, 0) == 0). First free candidate of the first
    tier that has one wins (candidate list order breaks ties → callers pass a
    stable order). If NOBODY on the whole ladder is free, fall back to the
    least-loaded candidate on the LOWEST tier that has anyone at all — a
    customer task never queues on staffing (plan invariant) — and the caller
    logs the overload.

    Returns the chosen user dict, or None when there are no candidates."""
    by_role: dict[str, list[dict]] = {}
    for c in candidates or []:
        if not isinstance(c, dict) or not c.get("id"):
            continue
        role = (c.get("role") or "").strip().lower()
        if role in ROLE_LADDER:
            by_role.setdefault(role, []).append(c)

    for role in ROLE_LADDER:
        for c in by_role.get(role, []):
            if int(active_counts.get(str(c["id"]), 0) or 0) == 0:
                return c

    for role in ROLE_LADDER:  # overload fallback: least-loaded, lowest tier
        tier = by_role.get(role, [])
        if tier:
            return min(
                tier,
                key=lambda c: int(active_counts.get(str(c["id"]), 0) or 0),
            )
    return None


# ── Opener message policy (the "3 messages" contract) ────────────────────
# customer_out.send() kinds the opener is allowed to receive. `progress`
# (milestone stream) is deliberately ABSENT: the opener never sees internal
# narration. `prompt` stays allowed — a BUSINESS-level plan rejection surfaces
# to the opener as a curated plain-language question (founder D3); technical
# rejections re-plan silently and never reach them.
OPENER_ALLOWED_KINDS: frozenset[str] = frozenset({
    "ack",        # 1) تلقينا رسالتك
    "assigned",   # 2) حوّلناها لـ<الاسم> وبلّش الشغل (on assignee plan-approval)
    "done",       # 3) تم إنجاز المهمة (on assignee PR approve/merge)
    "prompt",     # curated business questions only (fail-safe path)
    "error",      # terminal failure must never be silent
})


def opener_allows(kind: str) -> bool:
    return (kind or "").strip().lower() in OPENER_ALLOWED_KINDS


def opener_message(kind: str, *, assignee_name: str = "") -> str:
    """The exact founder-specified texts. Pure; the transport layer owns
    delivery. `assigned` interpolates the technician's display name."""
    k = (kind or "").strip().lower()
    if k == "ack":
        return "✅ تلقينا رسالتك وعم نجهزها"
    if k == "assigned":
        who = (assignee_name or "").strip() or "الفريق التقني"
        return f"🔄 حوّلنا طلبك لـ{who} وبلّش الشغل"
    if k == "done":
        return "🏁 تم إنجاز المهمة"
    return ""


__all__ = [
    "ROLE_LADDER", "NONTECHNICAL_ROLES", "OPENER_ALLOWED_KINDS",
    "supervision_mode", "supervision_enabled",
    "is_nontechnical_opener", "pick_assignee",
    "opener_allows", "opener_message",
]
