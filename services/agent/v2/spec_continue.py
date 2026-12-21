"""v2/spec_continue.py — finish what a request left undone, through the normal follow-up path.

Owner 2026-11-24, spec_6c22aa7fa587461c: her funnel-checkout request ended partial_success — the plan had been
written from 499 of her 1730 characters (coupon screen, coupon numbers in the funnel reports, VAT as an academy
setting never planned) and one step («create the payment only when the buyer presses Pay») failed. There was no
product path to finish it without her writing the request again: a finished spec gets no new todo, and the thread
follow-up only starts from a message she sends.

start(spec_id, text) runs the SAME thread follow-up the owner's own reply would start (v2/thread_followup):
  * a new follow-up session of the request, in the request's own thread and language, linked to its tracked PRs (an
    open PR → new commits on the SAME branch / PR; duplicates the gate does not track are left out);
  * the text the plan is written from = the missing parts (text) + the owner's FULL original request;
  * the plan card goes to the request's thread and waits for the owner's approval like any plan (never approved here);
  * marked actor=system: the PR comment says Squad continued the request, it never quotes the text as the owner's.
Idempotent per spec (analysis "spec_continue"; force=True to start again). Never raises: returns {"ok", "why", …}.
Trigger: POST /api/admin/specs/{spec_id}/continue (super admin, audited).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.spec_continue")

KEY = "spec_continue"
_OFF = ("0", "off", "false", "no")
FINISHED = ("partial_success", "completed")


def enabled(tenant_id: str = "") -> bool:
    try:
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("spec_continue.flag_read_failed", error=type(e).__name__)
        return True


def _an(spec: dict) -> dict:
    import json  # noqa: PLC0415
    a = (spec or {}).get("analysis")
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError as e:
            _log.debug("analysis_unreadable", error=type(e).__name__)
            a = {}
    return a if isinstance(a, dict) else {}


def tracked_prs(prs: list, spec: dict) -> list:
    """PURE. The parent's PRs the success gate tracks (all of them when the gate tracked none)."""
    from v2.pr_dup_close import _norm  # noqa: PLC0415
    g = {_norm(p.get("url")) for p in ((_an(spec).get("success_gate") or {}).get("prs") or []) if isinstance(p, dict)}
    g.discard("")
    return [p for p in prs or [] if not g or _norm(p.get("pr_url")) in g]


async def start(spec_id: str, text: str, *, orch: Any = None, force: bool = False,
                get_spec: Optional[Callable] = None, get_session: Optional[Callable] = None,
                update_spec: Optional[Callable] = None, pr_state: Optional[Callable] = None) -> dict:
    out: dict = {"ok": False, "why": "", "spec_id": spec_id}
    try:
        import asyncio  # noqa: PLC0415

        from v2 import request_anchor as _ra  # noqa: PLC0415
        from v2 import thread_followup as _tfu  # noqa: PLC0415
        if get_spec is None:
            from v2.spec import get_spec  # noqa: PLC0415
        if update_spec is None:
            from v2.spec import update_spec  # noqa: PLC0415
        if get_session is None:
            import db  # noqa: PLC0415
            get_session = db.get_v2_session_by_id
        spec = get_spec(spec_id) or {}
        tenant_id = str(spec.get("tenant_id") or "")
        if not spec:
            out["why"] = "no_spec"
            return out
        if not enabled(tenant_id):
            out["why"] = "flag_off"
            return out
        if str(spec.get("state") or "") not in FINISHED:
            out["why"] = f"state:{spec.get('state')}"
            return out
        if (_an(spec).get(KEY) or {}).get("session_id") and not force:
            out.update(why="already_started", session_id=(_an(spec).get(KEY) or {}).get("session_id"))
            return out
        text = str(text or "").strip()
        if len(text) < 20:
            out["why"] = "no_text"
            return out
        parent = get_session(str(spec.get("session_id") or "")) or {}
        if not parent:
            out["why"] = "no_session"
            return out
        if orch is None:
            from main import _get_spec_orchestrator  # noqa: PLC0415
            orch = _get_spec_orchestrator()
        if orch is None:
            out["why"] = "no_orchestrator"
            return out
        prs = tracked_prs(_tfu.parent_prs(parent), spec)
        states = {}
        for p in prs:
            states[p["pr_url"]] = await asyncio.to_thread(pr_state or _tfu.pr_state, p["pr_url"])
        fu = _tfu.build_context(parent, prs, states)
        fu.update(reply_text=text[:4000], actor="system", continue_of=spec_id)
        d = _tfu._data(parent)
        a = d.get("anchor") if isinstance(d.get("anchor"), dict) else {}
        channel = str(parent.get("channel") or a.get("channel") or "")
        chat_id = str(parent.get("chat_id") or a.get("chat_id") or "")
        root = str(a.get("root") or parent.get("thread_ts") or "")
        if not (channel and chat_id and root):
            out["why"] = "no_thread"
            return out
        update_spec(spec_id, analysis={KEY: {"at": datetime.now(timezone.utc).isoformat(), "actor": "system",
                                             "chars": len(text), "prs": [p["pr_url"] for p in prs],
                                             "session_id": "starting"}})
        _ra.bind_inbound(channel, chat_id, str(a.get("msg_id") or root), root)
        if a.get("lang"):
            _ra.set_inbound_lang(str(a.get("lang")))
        _ra.inherit_from(parent)
        tok = _tfu._pending.set(fu)
        try:
            body = _tfu.augment_text(text, parent, fu)
            reply = await orch._handle_new_message(str(parent.get("phone") or ""), body, channel, chat_id, tenant_id,
                                                   str(parent.get("workspace_id") or ""))
            if reply:
                await orch.wa_send(str(parent.get("phone") or ""), reply, channel, chat_id)
        finally:
            _tfu._pending.reset(tok)
        sid = _new_session(str(parent.get("id") or ""))
        update_spec(spec_id, analysis={KEY: {"at": datetime.now(timezone.utc).isoformat(), "actor": "system",
                                             "chars": len(text), "prs": [p["pr_url"] for p in prs],
                                             "session_id": sid or "unknown"}})
        out.update(ok=True, why="started", session_id=sid, prs=[p["pr_url"] for p in prs], text_chars=len(body))
        _log.info("spec_continue.started", spec_id=spec_id[:16], session=str(sid)[:20], prs=len(prs))
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("spec_continue.failed", spec_id=str(spec_id)[:16], error=f"{type(e).__name__}: {str(e)[:200]}")
        out["why"] = f"error:{type(e).__name__}"
        return out


def _new_session(parent_id: str) -> str:
    try:
        import db  # noqa: PLC0415
        r = db.fetch_one("SELECT id FROM v2_sessions WHERE data->'followup'->>'parent_session_id' = %s "
                         "ORDER BY created_at DESC LIMIT 1", (parent_id,))
        return str((r or {}).get("id") or "")
    except Exception as e:  # noqa: BLE001
        _log.debug("spec_continue.session_lookup_failed", error=type(e).__name__)
        return ""


__all__ = ["KEY", "enabled", "start", "tracked_prs"]
