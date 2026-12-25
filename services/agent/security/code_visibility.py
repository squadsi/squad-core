"""security/code_visibility.py — what a person WITHOUT view_code may see.

Judges' finding (25 Dec 2026, request-only account = tech_support, role matrix in
identity/permissions.py): GET /api/specs listed every request in the company, GET /api/specs/<id>
returned diff lines, file names, branch, commit and the PR link (also for other people's requests),
and the final chat message carried the PR link.

Rules (one place, used by api/specs.py and shared.wa_send):
  * view_code comes from the role matrix. API sessions: the tenant admin role first
    (security.admin_roles: owner / super_admin / platform super-admin), else users.role of the
    session user in the session tenant. No user row, no role or an unknown role → NO view_code
    (the API fails closed).
  * Without view_code a person sees only their OWN requests (specs.phone is one of their identity
    keys) and only plain fields: no diff, files, branch, commit, PR URL, code snippets, events payload.
  * Chat messages to a person whose role lacks view_code lose every code-host link (pull request,
    merge request, commit, branch, file). Messages to a recipient no user row resolves for are left
    unchanged (approver DMs to e-mail / chat handles must keep their links).
"""
from __future__ import annotations

import re
import time
from typing import Any, Optional

from identity.permissions import normalize_role, role_has
from observability.logging import get_logger

_log = get_logger("security.code_visibility")

# Code-host links: pull / merge requests, commits, branches, files, compares — any scheme
# (https://github.com/..., local://sample/x/pull/1, gitlab /-/merge_requests/3, bitbucket /pull-requests/2).
CODE_LINK_RE = re.compile(
    r"<?\b[a-z][a-z0-9+.-]{0,20}://[^\s<>()\[\]]*?/(?:pulls?|merge_requests|pull-requests|commits?|tree|blob|compare|"
    r"branches|diffs?)(?:/[^\s<>()\[\]]*)?>?",
    re.I,
)
_BULLET_RE = re.compile(r"^(?:[•*-]|\d+\.)")


def _is_empty_item(line: str) -> bool:
    """A list line with nothing left but its bullet / number / separator (linear, no backtracking)."""
    t = _BULLET_RE.sub("", line.strip(), count=1)
    return not t.strip().strip(":—-").strip()


def strip_code_links(text: str) -> str:
    """Remove code-host links from a message; drop list lines left empty. Idempotent."""
    if not text or "://" not in text:
        return text
    out = []
    for line in text.split("\n"):
        if not CODE_LINK_RE.search(line):
            out.append(line)
            continue
        new = CODE_LINK_RE.sub("", line).rstrip()
        new = re.sub(r" {2,}", " ", new)
        new = new.replace("()", "").replace("[]", "").rstrip(" :—-")
        if new.strip() and not _is_empty_item(new):
            out.append(new)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip("\n")


# ── API sessions ─────────────────────────────────────────────────────────


def session_role(session: dict) -> str:
    """Matrix role of an API session in its own tenant, "" when none resolves (fails closed)."""
    try:
        from security.admin_roles import session_admin_role
        admin = session_admin_role(session or {})
    except Exception as e:  # noqa: BLE001
        _log.warning("code_visibility.admin_role_failed", error=str(e)[:160])
        admin = None
    if admin == "platform_super_admin":
        return "super_admin"
    if admin:
        return normalize_role(admin)
    uid = ((session or {}).get("user_id") or "").strip()
    tenant_id = ((session or {}).get("tenant_id") or "").strip()
    if not uid or not tenant_id:
        return ""
    try:
        import db
        row = db.get_user(uid)
    except Exception as e:  # noqa: BLE001
        _log.warning("code_visibility.user_lookup_failed", error=str(e)[:160])
        return ""
    if not row or (row.get("tenant_id") or "") != tenant_id:
        return ""
    return normalize_role(row.get("role"))


def session_can_view_code(session: dict) -> bool:
    return role_has(session_role(session), "view_code")


def identity_keys(session: dict) -> list[str]:
    """Lower-cased keys a request of this person can carry in specs.phone: user ids, "web:<id>",
    phones, e-mails, chat handles (v2.orchestration.reviewer_route.linked_identities)."""
    uid = ((session or {}).get("user_id") or "").strip()
    if not uid:
        return []
    keys = {uid.lower()}
    try:
        from v2.orchestration.reviewer_route import linked_identities
        keys |= linked_identities([uid], (session or {}).get("tenant_id") or "")
    except Exception as e:  # noqa: BLE001
        _log.warning("code_visibility.identity_keys_failed", error=str(e)[:160])
    try:
        import db
        row = db.get_user(uid) or {}
        for k in (row.get("phone"), row.get("email"), row.get("wa_lid")):
            if k:
                keys.add(str(k).strip().lstrip("+").lower())
                keys.add(str(k).strip().lower())
    except Exception as e:  # noqa: BLE001
        _log.debug("code_visibility.user_row_failed", error=str(e)[:120])
    from user_lookup import WEB_KEY_PREFIX
    keys |= {WEB_KEY_PREFIX + k for k in list(keys)}   # web chat sessions: "web:<users.id>"
    keys.discard("")
    return sorted(keys)


def _plain(text: Any) -> str:
    t = strip_code_links(str(text or ""))
    try:
        from v2.audience import scrub_technical
        return scrub_technical(t)
    except Exception as e:  # noqa: BLE001
        _log.warning("code_visibility.scrub_failed", error=str(e)[:120])
        return t


def restricted_spec_view(full: dict) -> dict:
    """The GET /api/specs/<id> payload for a person without view_code: allow-listed plain fields only."""
    spec = full.get("spec") or {}
    out_spec = {k: spec.get(k) for k in ("id", "ref_code", "state", "scope_hint", "user_message",
                                         "approved_at", "created_at", "updated_at")}
    out_spec["code_hidden"] = True
    todos = []
    for t in full.get("todos") or []:
        todos.append({
            "id": t.get("id") or "",
            "order_idx": t.get("order_idx") or 0,
            "description": _plain(t.get("description")),
            "state": t.get("state") or "",
            "created_at": t.get("created_at"),
            "updated_at": t.get("updated_at"),
            "milestones": [{
                "id": m.get("id") or "", "ref_code": m.get("ref_code") or "", "spec_seq": m.get("spec_seq"),
                "title": _plain(m.get("title")), "status": m.get("status") or "",
                "added_at": m.get("added_at"), "updated_at": m.get("updated_at"),
            } for m in (t.get("milestones") or [])],
        })
    events = [{"id": e.get("id"), "event_type": e.get("event_type") or "", "ts": e.get("ts")}
              for e in (full.get("events") or [])]
    return {"spec": out_spec, "todos": todos, "events": events}


# ── Chat recipients ──────────────────────────────────────────────────────

_cache: dict[str, tuple[float, Optional[bool]]] = {}
_TTL = 300.0


def recipient_can_view_code(recipient: str) -> Optional[bool]:
    """True / False from the recipient's role; None when no user row resolves (unknown → unchanged)."""
    key = recipient or ""
    hit = _cache.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < _TTL:
        return hit[1]
    verdict: Optional[bool] = None
    try:
        import db
        user = db.get_user_by_phone(recipient) or db.get_user(recipient)
        if user:
            role = normalize_role(user.get("role"))
            verdict = role_has(role, "view_code") if role else None
    except Exception as e:  # noqa: BLE001
        _log.debug("code_visibility.recipient_lookup_failed", error=str(e)[:120])
    _cache[key] = (now, verdict)
    if len(_cache) > 4000:
        _cache.clear()
    return verdict


def redact_for_recipient(recipient: str, message: str) -> str:
    """shared.wa_send hook: no code-host links for a recipient whose role lacks view_code."""
    if not message or "://" not in message:
        return message
    if recipient_can_view_code(recipient) is False:
        out = strip_code_links(message)
        if out != message:
            _log.info("code_visibility.links_removed", chars_before=len(message), chars_after=len(out))
        return out
    return message


def _reset_for_tests() -> None:
    _cache.clear()


__all__ = ["strip_code_links", "session_role", "session_can_view_code", "identity_keys",
           "restricted_spec_view", "recipient_can_view_code", "redact_for_recipient", "CODE_LINK_RE"]
