"""v2/orchestration/gate_send_policy.py — who may receive a LATE success-gate message, and where.

Owner 2026-11-09 12:30 UTC ("stop these messages"), forensic acmeapp#102: the 2-min
success_gate sweep posted "build not verified" (NO_CI) 8m49s AFTER the customer merged the PR,
and into the thread of another running request of the same person (wa_send got no session →
request_anchor fell back to "newest running session in this chat").

Three rollback switches (env > feature_flags row > default ON; value off = rollback, no restart):
- never send the late NO_CI notice (the ONE result card already says
  "not verified", result_card.py).
- never send any success-gate customer message once every PR of the
  spec is merged/closed.
- every success-gate / ci_red_autofix customer send is bound to the
  REQUEST's session, so it resolves to that request's anchor chat + thread; no session or no
  anchor → nothing is sent (logged).
"""
from __future__ import annotations

import contextvars
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger(__name__)
_OFF = ("off", "0", "false", "no")


def _on(name: str) -> bool:
    try:
        from flags import env_or_flag  # noqa: PLC0415 — lazy: no import cycle
        return env_or_flag(name, "on") not in _OFF
    except Exception as e:  # noqa: BLE001 — a flag read never breaks the gate; default ON
        _log.debug("gate_send_policy.flag_read_failed", flag=name, error=type(e).__name__)
        return True


def no_ci_notice_off() -> bool:
    return True


def thread_anchor() -> bool:
    return True


def all_prs_closed(prs: list, ci: dict) -> bool:
    """PURE. True when the spec has ≥1 PR and EVERY one is merged or closed (unknown = open)."""
    if not prs:
        return False
    for p in prs:
        c = (ci or {}).get(p.get("url")) or {}
        if not (c.get("merged") or str(c.get("pr_state") or "").lower() in ("closed", "merged")):
            return False
    return True


def suppress_reason(new_status: Optional[str], *, no_ci_status: str, prs: list, ci: dict) -> str:
    """'' = send; else why the late gate message is NOT sent."""
    if all_prs_closed(prs, ci):
        return "all_prs_merged_or_closed"
    if new_status == no_ci_status:
        return "no_ci_notice_off"
    return ""


def session_of_spec(spec: Optional[dict]) -> Optional[dict]:
    """The v2 session (request) that owns this spec, or None."""
    sid = str((spec or {}).get("session_id") or "")
    try:
        if not sid and (spec or {}).get("id"):
            from v2.spec import get_spec  # noqa: PLC0415
            sid = str((get_spec(str(spec["id"])) or {}).get("session_id") or "")
        if not sid:
            return None
        import db  # noqa: PLC0415
        return db.get_v2_session_by_id(sid)
    except Exception as e:  # noqa: BLE001
        _log.warning("gate_send_policy.session_read_failed", error=type(e).__name__)
        return None


async def anchored_send(spec: Optional[dict], rec: dict, msg: str, send: Callable, *,
                        where: str = "success_gate",
                        session_of: Optional[Callable] = None) -> bool:
    """Send msg about spec to ITS request (anchor chat + thread). False = not sent (logged)."""
    from v2 import request_anchor as ra  # noqa: PLC0415
    sess = (session_of or session_of_spec)(spec)
    spec_id = str((spec or {}).get("id") or "")[:24]
    channel = str((sess or {}).get("channel") or (rec or {}).get("channel") or "web")
    # A threaded channel needs the request's anchor (thread) — never the newest thread of the chat. A channel
    # without threads (web / Admin chat / CLI, log, webhook) has no anchor: the request's OWN session is the
    # address (first live PR 2026-12-21: the CLI requester never got the final verdict — no_anchor_not_sent).
    if not sess or (not ra.anchor_of(sess) and ra._threaded(channel)):
        _log.warning("gate_send_policy.no_anchor_not_sent", where=where, spec_id=spec_id,
                     session=str((sess or {}).get("id") or "")[:12])
        return False
    phone = sess.get("phone") or (rec or {}).get("phone")
    chat = sess.get("chat_id") or (rec or {}).get("chat_id") or phone
    ctx = contextvars.copy_context()

    async def _bound() -> Any:
        ra.bind_session(str(sess.get("id")))
        return await send(phone, msg, channel, chat)

    import asyncio  # noqa: PLC0415 — a task runs IN ctx: the binding never leaks to the sweep loop
    res = await asyncio.get_running_loop().create_task(_bound(), context=ctx)
    if res is False:
        _log.warning("gate_send_policy.send_refused", where=where, spec_id=spec_id, channel=channel)
        return False
    _log.info("gate_send_policy.sent_anchored", where=where, spec_id=spec_id,
              session=str(sess.get("id"))[:12])
    return True


async def gate_say(*args: Any, **kw: Any) -> bool:
    """sa-fixes2: success_gate.resolve_spec's ✅ / ⚠️ line goes through the ONE status
    object (v2/orchestration/spec_status.gate_say) — never a ✅ while the user journey still runs. Here because
    resolve_spec (a frozen module) already holds this one."""
    from v2.orchestration import spec_status as _ss  # noqa: PLC0415
    return await _ss.gate_say(*args, **kw)
