"""v2/orchestration/pr_review_notify.py — ping a human reviewer with the PR link
when a NON-TECHNICAL requester's spec finishes.

The gap (founder, 2026-10-12): a business owner (non-technical) files a request,
Squad opens a PR, and nobody with review authority ever hears about it — the PR
just sits. This pings the project's assigned reviewer(s) with the PR link, and —
when the project has NO reviewer — the super-admin instead, so a human always
reviews before merge.

Reuses `identity.reviewer_assignment.get_pr_notification_targets` (project
reviewers → senior_reviewers → super_admins) — built for exactly this and never
wired until now. Delivery goes through the same `shared.wa_send` the approval
gate uses (WhatsApp/Slack). Best-effort: a send failure NEVER breaks finalize.
(default on).
"""
from __future__ import annotations

from typing import Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.pr_review_notify")

# Roles that review their own PRs — no need to route a reviewer FOR them. Mirrors
# identity.permissions.TECHNICAL_ROLES. A requester outside this set (owner /
# tech_support / unknown) is the "non-technical" case the founder named.
_TECHNICAL_ROLES = {"super_admin", "senior_reviewer", "reviewer", "feature_enabler"}


def enabled() -> bool:
    """pr-review-notify (default on). Never raises."""
    return True


# ── Pure helpers (unit-tested) ────────────────────────────────────────────
def requester_is_non_technical(role: Optional[str]) -> bool:
    """True for a business requester (owner / tech_support / unknown). A technical
    role reviews its own PR, so we don't route a reviewer for it. Pure."""
    return (role or "").strip().lower() not in _TECHNICAL_ROLES


def prs_by_project(rows: Optional[list]) -> dict:
    """{project_id: [pr_url, ...]} from finalize's milestone/PR rows (deduped).
    A PR with no project_id is keyed '' (→ surfaced to the super-admin fallback).
    Pure."""
    out: dict[str, list[str]] = {}
    seen: set[str] = set()
    for r in (rows or []):
        if not isinstance(r, dict):
            continue
        pr = (r.get("pr_url") or "").strip()
        if not pr or pr in seen:
            continue
        seen.add(pr)
        pid = (r.get("project_id") or "").strip()
        out.setdefault(pid, []).append(pr)
    return out


def recipients_for(targets: Optional[list]) -> list[dict]:
    """The founder's rule: notify the PROJECT's reviewers; only when the project
    has NONE, fall back to super-admins (+ senior-reviewer workspace oversight).
    Pure over the `get_pr_notification_targets` output (rows carry `reason`/`role`)."""
    tg = [t for t in (targets or []) if isinstance(t, dict) and (t.get("phone") or "").strip()]
    project_reviewers = [t for t in tg if t.get("reason") == "project_reviewer"]
    if project_reviewers:
        return project_reviewers
    return [t for t in tg if t.get("role") in ("super_admin", "senior_reviewer")]


# Sent at PR creation (2026-11-02, v2/orchestration/pr_ready_early.py) — before
# the finalize checks finish, so the card must not read as verified.
EARLY_NOTE = "⏳ الفحوصات لسا شغّالة — إذا طلعت مشكلة بتوصلك رسالة."
# Only a gate result that changes "may I merge?" becomes a follow-up to an early card.
_FOLLOWUP_HEAD = "⚠️ تحديث على الـ PR:"


def build_review_message(pr_urls: list, *, project_name: str = "",
                         requester_name: str = "", ref_code: str = "") -> str:
    """The reviewer's notification. Pure, bounded."""
    head = "🔔 طلب جديد جاهز لمراجعتك"
    if project_name:
        head += f" — {project_name}"
    if ref_code:
        head += f"  (#{ref_code})"
    lines = [head]
    if requester_name:
        lines.append(f"من: {requester_name}")
    lines.append("انفتح Pull Request للمراجعة قبل الدمج:")
    lines += [f"• {u}" for u in (pr_urls or [])[:10]]
    return "\n".join(lines)


# ── The wire (best-effort; never raises) ──────────────────────────────────
async def notify_reviewers(*, spec_id: str, ms_rows: Optional[list],
                           projects: Optional[dict] = None,
                           wa_send: Optional[Callable] = None,
                           get_spec: Optional[Callable] = None,
                           build_gate: Optional[dict] = None,
                           early: bool = False, followup: bool = False) -> int:
    """Ping the project reviewer(s) — or the super-admin when none — with the PR
    link, but ONLY when the requester was non-technical and ≥1 PR opened. Loads
    the spec itself so the finalize call site stays a one-liner. Returns the
    number of messages sent. Best-effort; never raises.

    early=True: sent the moment the PR opens (checks still running → EARLY_NOTE).
    followup=True: the finalize gate's verdict for PRs already announced early —
    sent ONLY when it says don't merge (CI red / our checks blocked); otherwise
    nothing (the early card already said "checks still running")."""
    try:
        if followup and not _followup_worthy(build_gate):
            return 0
        by_proj = prs_by_project(ms_rows)
        if not by_proj or not spec_id:
            return 0

        if get_spec is None:
            from v2.spec import get_spec as get_spec  # noqa: PLC0415
        spec = get_spec(spec_id) or {}
        if not spec:
            return 0
        tenant_id = (spec.get("tenant_id") or "")
        workspace_id = (spec.get("workspace_id") or "")
        requester_phone = (spec.get("phone") or "")
        ref_code = (spec.get("ref_code") or "")

        from identity.resolver import get_user  # noqa: PLC0415
        requester = (get_user(requester_phone) or {}) if requester_phone else {}
        if not requester_is_non_technical(requester.get("role")):
            _log.info("pr_review_notify.skip_technical_requester",
                      role=str(requester.get("role"))[:20])
            return 0
        requester_name = requester.get("name") or ""

        if wa_send is None:
            from shared import wa_send as wa_send  # noqa: PLC0415
        from identity.reviewer_assignment import (  # noqa: PLC0415
            get_pr_notification_targets,
        )

        sent = 0
        notified: set[str] = set()
        from v2.orchestration import reviewer_route as _rr  # noqa: PLC0415 — review-notify-fix
        fixed = True
        req_ids = _rr.requester_identities(requester_phone, requester, tenant_id) if fixed else set()
        for pid, pr_urls in by_proj.items():
            pname = ((projects or {}).get(pid) or {}).get("name") or pid
            targets = get_pr_notification_targets(
                pid, workspace_id, tenant_id, exclude_phone=requester_phone)
            recipients = recipients_for(targets)
            if not recipients:
                _log.warning("pr_review_notify.no_recipient", project=pid[:16])
                continue
            msg = build_review_message(
                pr_urls, project_name=pname, requester_name=requester_name, ref_code=ref_code)
            if early:
                msg = msg + "\n" + EARLY_NOTE
            # Success gate (2026-10-29): never let the reviewer card read as a
            # verified result when the build/CI isn't proven.
            try:
                from v2.orchestration.success_gate import reviewer_note  # noqa: PLC0415
                _note = "" if early else reviewer_note(build_gate)
                if followup:
                    if not _followup_worthy(build_gate):
                        continue
                    msg = "\n".join([_FOLLOWUP_HEAD, _note] + [f"• {u}" for u in pr_urls[:10]])
                elif _note:
                    msg = msg + "\n" + _note
            except Exception as e:  # noqa: BLE001
                _log.debug("pr_review_notify.gate_note_skipped", error=type(e).__name__)
                if followup:
                    continue
            for t in recipients:
                ph = (t.get("phone") or "").strip()
                if not ph or ph in notified:
                    continue
                notified.add(ph)
                if fixed:   # the reviewer's real channel; a failed send is NOT counted
                    sent += int(await _rr.deliver(ph, msg, tenant_id=tenant_id, requester_ids=req_ids))
                    continue
                try:
                    await wa_send(ph, msg)
                    sent += 1
                except Exception as e:  # noqa: BLE001 — one bad channel must not stop the rest
                    _log.warning("pr_review_notify.send_failed", error=type(e).__name__)
        _log.info("pr_review_notify.done", spec=str(spec_id)[:16],
                  sent=sent, projects=len(by_proj), early=early, followup=followup)
        return sent
    except Exception as e:  # noqa: BLE001 — notification must never break finalize
        _log.warning("pr_review_notify.failed", error=type(e).__name__)
        return 0


def _followup_worthy(verdict: Optional[dict]) -> bool:
    """A gate verdict worth a follow-up to an early PR card: CI red / blocked."""
    from v2.orchestration import success_gate as _sg  # noqa: PLC0415
    return bool(verdict) and not verdict.get("positive") and \
        verdict.get("status") in (_sg.CI_RED, _sg.BLOCKED)


__all__ = ["enabled", "requester_is_non_technical", "prs_by_project",
           "recipients_for", "build_review_message", "notify_reviewers"]
