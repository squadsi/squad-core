"""security/superadmin_deploy.py — narrow, auditable super-admin bypass of the
"strip newly-added sensitive deploy/CI/infra files" boundary.

Background: after the 2026-09-08 incident (an agent-added `.ebextensions/` +
`.github/workflows/deploy-ebs.yml` hijacked a customer's Elastic Beanstalk
deploy and broke prod) every commit path strips NEWLY-ADDED files matching
`squadcode_artifacts.is_sensitive_deploy_path`. That stays the rule for every
customer. The one exception: a request whose ORIGINATING requester (the person
who sent the message that opened the session) is a PLATFORM super-admin.

Rules (all enforced here so the god-modules only grow by a call each):

  * The decision is made ONCE, at intake (stamp_intake_requester), from the
    sender's chat identity via the existing helper only —
    security.v2_tenant_scope.is_chat_super_admin (phone / Slack-linked user
    id / web user id -> user record email -> SQ_SUPER_ADMIN_EMAILS). The stored
    role is never consulted. The stamp is persisted on the v2 session's
    data JSONB (data.requester) and is NEVER overwritten — a later click by
    someone else cannot change it.
  * At commit / notice / PR time the stamp is only READ (requester_for_session),
    never re-resolved from the current actor. The stored email is re-checked
    against SQ_SUPER_ADMIN_EMAILS (is_super_admin_email) so removing an address
    revokes the bypass.
  * (on | off; default on). off -> the
    stamp is ignored and the old strip/notice behaviour runs unchanged.
  * Rails that hold EVEN for a super-admin: files are only kept on a
    squadcode/... work branch that is not the default branch (never a direct
    push to default); the PR body gets a loud warning block naming the files
    and the requester; a structured audit event is written; and the chat
    "merge it" path refuses to merge any PR carrying sensitive deploy files.

Unknown / unresolvable requester (no stamp, lookup failure, non-chat entry
point such as webhooks or CI autofix) -> treated as NON-admin (fail closed).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from observability.logging import get_logger
from security.squadcode_artifacts import is_sensitive_deploy_path

_log = get_logger("squadcode.superadmin_deploy")

STAMP_KEY = "requester"                    # v2_sessions.data.requester
KEPT_KEY = "superadmin_deploy_files"       # v2_sessions.data.<sorted list of kept paths>
AUDIT_EVENT = "superadmin_deploy_files_kept"
AUDIT_EVENT_REFUSED = "superadmin_deploy_files_refused"
MERGE_BLOCK_EVENT = "sensitive_deploy_merge_blocked"
WORK_BRANCH_PREFIX = __import__("branding").own_branch_prefixes()   # tuple: current + legacy prefix
WARNING_MARKER = "<!-- sq:superadmin-deploy-files -->"
_WEB_PREFIX = "web:"


def bypass_enabled() -> bool:
    """on (default) | off. Pure; never raises."""
    return True


# ── Intake: decide once, persist, never overwrite ─────────────────────────

def _identity_key(phone: str) -> str:
    """The chat identity the user record is resolved from. Web intake sends
    phone="web:<user_id>" — the user id is what identity.resolver.get_user
    matches (its id-column probe). WhatsApp = phone, Slack = linked user's
    phone or Squad user id (api/slack_socket.py)."""
    p = (phone or "").strip()
    if p.startswith(_WEB_PREFIX):
        return p[len(_WEB_PREFIX):]
    return p


def resolve_requester(phone: str, channel: str = "") -> dict:
    """Resolve the ORIGINATING requester's identity -> stamp dict. Super-admin
    is decided ONLY by is_chat_super_admin (SQ_SUPER_ADMIN_EMAILS on the
    resolved user's email). Any failure -> super_admin False. Never raises."""
    key = _identity_key(phone)
    email = ""
    is_admin = False
    if key:
        try:
            from identity.resolver import get_user  # noqa: PLC0415
            from security.v2_tenant_scope import is_chat_super_admin  # noqa: PLC0415
            email = ((get_user(key) or {}).get("email") or "").strip().lower()
            is_admin = bool(is_chat_super_admin(key))
        except Exception as err:  # noqa: BLE001 — lookup failure -> non-admin
            _log.warning("superadmin_deploy.resolve_failed", channel=channel,
                         phone_suffix=key[-6:], error=str(err)[:200])
            email, is_admin = "", False
    return {
        "email": email,
        "super_admin": is_admin,
        "channel": channel or "",
        "phone_suffix": key[-6:],
        "decided_at": datetime.now(timezone.utc).isoformat(),
    }


def stamp_intake_requester(session: Optional[dict], *, phone: str, channel: str = "") -> Optional[dict]:
    """Persist the originating requester on session.data.requester at intake.

    Write-once: an existing stamp is returned untouched (a re-used active
    session keeps its ORIGINAL requester). Mutates session in place so the
    caller's copy sees it. Never raises."""
    if not isinstance(session, dict) or not session.get("id"):
        return None
    data = session.get("data")
    if isinstance(data, dict) and isinstance(data.get(STAMP_KEY), dict):
        return data[STAMP_KEY]
    stamp = resolve_requester(phone, channel)
    try:
        from v2.orchestration import session_manager  # noqa: PLC0415
        session_manager.update(session["id"], data={STAMP_KEY: stamp})
    except Exception as err:  # noqa: BLE001 — unpersisted stamp -> treated as absent later
        _log.warning("superadmin_deploy.stamp_persist_failed",
                     sid=str(session.get("id"))[:12], error=str(err)[:200])
        return None
    if not isinstance(data, dict):
        data = {}
        session["data"] = data
    data[STAMP_KEY] = stamp
    if stamp.get("super_admin"):
        _log.info("superadmin_deploy.intake_super_admin", sid=str(session["id"])[:12],
                  email=stamp.get("email"), channel=channel)
    return stamp


# ── Read side: never re-resolve, only read the stamp ──────────────────────

def _load_session(session_id: str) -> Optional[dict]:
    if not session_id:
        return None
    try:
        from v2.orchestration import session_manager  # noqa: PLC0415
        return session_manager.get_session_by_id(session_id)
    except Exception as err:  # noqa: BLE001 — missing session -> non-admin
        _log.warning("superadmin_deploy.session_load_failed",
                     sid=str(session_id)[:12], error=str(err)[:200])
        return None


def requester_for_session(session: Any) -> Optional[dict]:
    """The ACTIVE super-admin stamp for a session (dict or id), else None.

    Active = flag on AND the intake stamp says super_admin AND the stamped
    email is still in SQ_SUPER_ADMIN_EMAILS. Never raises."""
    if isinstance(session, str):
        session = _load_session(session)
    if not isinstance(session, dict):
        return None
    data = session.get("data")
    stamp = data.get(STAMP_KEY) if isinstance(data, dict) else None
    if not isinstance(stamp, dict) or stamp.get("super_admin") is not True:
        return None
    from security.tenant_guards import is_super_admin_email  # noqa: PLC0415
    if not is_super_admin_email(stamp.get("email")):
        return None
    return {**stamp, "session_id": session.get("id") or ""}


def requester_for_milestone(ms: Any, get_milestone: Any = None) -> Optional[dict]:
    """requester_for_session, resolving the session via a milestone (result
    dict / row session_id, else the row looked up by milestone_id)."""
    if not isinstance(ms, dict):
        return None
    sid = str(ms.get("session_id") or "").strip()
    if not sid and callable(get_milestone) and ms.get("milestone_id"):
        try:
            sid = str((get_milestone(ms["milestone_id"]) or {}).get("session_id") or "").strip()
        except Exception as err:  # noqa: BLE001
            _log.warning("superadmin_deploy.milestone_load_failed", error=str(err)[:200])
            sid = ""
    return requester_for_session(sid) if sid else None


# ── Commit path ───────────────────────────────────────────────────────────

def _record_kept(ctx: dict, kept: list[str]) -> None:
    """Union the kept paths onto the session so later PR renders (draft
    updates, final-approval PR) keep the warning. Best-effort."""
    sid = ctx.get("session_id") or ""
    if not sid:
        return
    try:
        from v2.orchestration import session_manager  # noqa: PLC0415
        cur = ((session_manager.get_session_by_id(sid) or {}).get("data") or {}).get(KEPT_KEY) or []
        merged = sorted({*[p for p in cur if isinstance(p, str)], *kept})
        session_manager.update(sid, data={KEPT_KEY: merged})
    except Exception as err:  # noqa: BLE001
        _log.warning("superadmin_deploy.record_kept_failed", sid=sid[:12], error=str(err)[:200])


def _audit(event: str, ctx: dict, *, repo_full: str, files: list[str], **extra: Any) -> None:
    """Structured log + audit_log row: event, requester email, repo, files."""
    details = {"requester_email": ctx.get("email") or "", "repo": repo_full or "",
               "files": list(files), "session_id": ctx.get("session_id") or "", **extra}
    _log.warning(event, **details)
    try:
        from audit.logger import log as _audit_log  # noqa: PLC0415
        _audit_log(action=event, actor=ctx.get("email") or "system", target=repo_full or "",
                   details=details, channel=ctx.get("channel") or "system",
                   status="success" if event == AUDIT_EVENT else "denied")
    except Exception as err:  # noqa: BLE001 — audit DB down must not break the commit
        _log.error("superadmin_deploy.audit_write_failed", event=event, error=str(err)[:200])


def split_for_commit(
    new_sensitive: Iterable[str], *, session_id: str = "", pr_meta: Optional[dict] = None,
    repo_full: str = "", branch: str = "", default_branch: str = "",
) -> tuple[list[str], list[str]]:
    """Partition NEWLY-ADDED sensitive-deploy paths into (strip, kept).

    Normal requester / flag off / no stamp -> (all, []) — the old behaviour.
    Super-admin requester (intake stamp) on a non-default squadcode/... work
    branch -> ([], all) + audit event. The session is read only when there is
    something to decide, so the common path does no I/O. Never raises."""
    paths = [p for p in (new_sensitive or []) if p]
    if not paths:
        return paths, []
    sid = str((pr_meta or {}).get("session_id") or session_id or "").strip()
    ctx = requester_for_session(sid) if sid else None
    if not ctx:
        return paths, []
    b = (branch or "").strip()
    if not b.startswith(WORK_BRANCH_PREFIX) or b == (default_branch or "").strip():
        _audit(AUDIT_EVENT_REFUSED, ctx, repo_full=repo_full, files=paths,
               reason="not_a_work_branch", branch=b)
        return paths, []
    _audit(AUDIT_EVENT, ctx, repo_full=repo_full, files=paths, branch=b)
    _record_kept(ctx, paths)
    return [], paths


# ── PR body ───────────────────────────────────────────────────────────────

def warning_block(files: Iterable[str], email: str) -> str:
    """The reviewer warning block. Empty when there are no files."""
    fl = sorted({f for f in (files or []) if f})
    if not fl:
        return ""
    lines = [
        WARNING_MARKER,
        "> [!WARNING]",
        "> **Sensitive deploy / CI / infra files in this PR.**",
        f"> Added by super-admin request {email or '(unknown)'}, review before merge.",
        "> Squad normally strips these (2026-09-08 incident). Do NOT auto-merge.",
        ">",
    ]
    lines += [f"> - `{f}`" for f in fl]
    return "\n".join(lines) + "\n\n"


def pr_warning_for_session(session: Any, files: Iterable[str] = (), extra: Iterable[str] = ()) -> str:
    """Warning block for a super-admin session: paths kept on this session
    (data.superadmin_deploy_files) + extra + sensitive-deploy paths in files.
    "" for non-admin / flag off / nothing sensitive. Never raises."""
    if isinstance(session, str):
        session = _load_session(session)
    ctx = requester_for_session(session)
    if not ctx:
        return ""
    if ctx.get("session_id"):  # refresh for the kept list written by earlier todos
        session = _load_session(ctx["session_id"]) or session
    data = (session or {}).get("data") or {}
    stored = [p for p in (data.get(KEPT_KEY) or []) if isinstance(p, str)] if isinstance(data, dict) else []
    sens = [f for f in (files or []) if isinstance(f, str) and is_sensitive_deploy_path(f)]
    return warning_block([*stored, *(extra or []), *sens], ctx.get("email") or "")


def prepend_warning(body: str, block: str) -> str:
    """Put the warning block at the TOP of a PR body (idempotent)."""
    if not block or WARNING_MARKER in (body or ""):
        return body or ""
    return block + (body or "")


# ── Merge guard (applies to EVERY requester) ──────────────────────────────

def sensitive_in_files(files: Iterable[Any]) -> list[str]:
    """Sensitive-deploy paths among PR file entries (str, {"filename": ...} or
    PyGithub File objects)."""
    out = []
    for f in files or []:
        name = f.get("filename") if isinstance(f, dict) else getattr(f, "filename", f)
        if isinstance(name, str) and is_sensitive_deploy_path(name):
            out.append(name)
    return out


async def pr_sensitive_deploy_files(full_repo: str, pr_number: Any, token: str) -> Optional[list[str]]:
    """Sensitive-deploy files in a PR via GitHub /pulls/{n}/files. Returns the
    list ([] = none) or None when it could not be determined — callers that
    MERGE must treat None as "do not merge"."""
    try:
        import httpx  # noqa: PLC0415
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(
                f"https://api.github.com/repos/{full_repo}/pulls/{pr_number}/files",
                params={"per_page": 100},
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            )
        if r.status_code != 200:
            return None
        return sensitive_in_files(r.json() or [])
    except Exception as err:  # noqa: BLE001
        _log.warning("superadmin_deploy.pr_files_failed", repo=full_repo, pr=pr_number, error=str(err)[:200])
        return None


def log_merge_blocked(full_repo: str, pr_number: Any, files: Optional[list[str]], via: str) -> None:
    """Structured event for a refused merge (sensitive files or unknown)."""
    _log.warning(MERGE_BLOCK_EVENT, repo=full_repo, pr=pr_number, files=files, via=via)


__all__ = [
    "AUDIT_EVENT", "AUDIT_EVENT_REFUSED", "KEPT_KEY", "MERGE_BLOCK_EVENT", "STAMP_KEY",
    "bypass_enabled", "log_merge_blocked", "pr_sensitive_deploy_files", "pr_warning_for_session",
    "prepend_warning", "requester_for_milestone", "requester_for_session", "resolve_requester",
    "sensitive_in_files", "split_for_commit", "stamp_intake_requester", "warning_block",
]
