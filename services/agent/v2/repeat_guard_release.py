"""v2/repeat_guard_release.py — close the repeat-guard questions the product no longer asks.

repeat-never-block (Example/Alex 2026-11-03): repeat detection never blocks or asks.
A request that was parked on the OLD «🔁 … send a Network screenshot or reply try» question
before the deploy would stay stuck forever. On service start (agent only, flag on) this sweep
takes every still-pending repeat-guard clarification of the last MAX_AGE_H hours and lets the
request continue through the NORMAL answered path, as actor=system:

  * atomic claim (state awaiting_clarification → active; nothing happens if the customer
    answered in the meantime — their answer already continued it),
  * the open question round is recorded as answered by «[system] <reason>»,
  * a memory telemetry event (repeat / guard_released, actor=system, reason) is written,
  * the ORIGINAL request text is re-run through the orchestrator's fresh-message path with the
    clarification's anchor (same thread) and the thread follow-up context of the parked origin
    session (same open PR) — prior attempts are injected silently, never re-asked.

No extra message is sent: the customer only sees what the normal flow sends (plan / result).
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.repeat_guard_release")

REASON = "bogus repeat card — repeat detection never blocks"


def max_age_h() -> float:
    try:
        return max(0.5, float(os.getenv("SQ_REPEAT_RELEASE_MAX_AGE_H", "6") or 6))
    except ValueError as e:
        _log.debug("repeat_guard_release.bad_max_age", error=type(e).__name__)
        return 6.0


def _data(s: Any) -> dict:
    d = (s or {}).get("data") if isinstance(s, dict) else None
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError as e:
            _log.debug("repeat_guard_release.bad_data", error=type(e).__name__)
            d = {}
    return d if isinstance(d, dict) else {}


def pending_guards(hours: Optional[float] = None) -> list:
    """Still-pending repeat-guard clarifications created in the last hours. Never raises."""
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.execute(
                "SELECT id, phone, tenant_id, workspace_id, channel, chat_id, thread_ts, state, "
                "clarification_round, data FROM v2_sessions "
                "WHERE state = 'awaiting_clarification' AND data ? 'repeat_guard' "
                "AND created_at > now() - make_interval(secs => %s) ORDER BY created_at",
                (float(hours if hours is not None else max_age_h()) * 3600,))
            return [dict(r) for r in (cur.fetchall() or [])]
    except Exception as e:  # noqa: BLE001
        _log.warning("repeat_guard_release.list_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return []


def claim(session_id: str) -> bool:
    """Atomic: only the first caller moves it out of awaiting_clarification."""
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.execute(
                "UPDATE v2_sessions SET state = 'active', clarification_round = 0, updated_at = now() "
                "WHERE id = %s AND state = 'awaiting_clarification' RETURNING id", (session_id,))
            return bool(cur.fetchone())
    except Exception as e:  # noqa: BLE001
        _log.warning("repeat_guard_release.claim_failed", error=f"{type(e).__name__}: {str(e)[:160]}")
        return False


def _origin_followup(origin_sid: str, get_session: Optional[Callable] = None) -> Optional[dict]:
    if not origin_sid:
        return None
    try:
        if get_session is None:
            import db as _db  # noqa: PLC0415
            get_session = _db.get_v2_session_by_id
        from v2.thread_followup import of_session  # noqa: PLC0415
        return of_session(get_session(origin_sid)) or None
    except Exception as e:  # noqa: BLE001
        _log.debug("repeat_guard_release.origin_failed", error=type(e).__name__)
        return None


def _record_answer(pending: dict, reason: str) -> None:
    try:
        from clarification import state as _cst  # noqa: PLC0415
        _cst.record_answer_and_advance(session=pending, answer=f"[system] {reason}", next_questions=None,
                                       new_confidence=float(pending.get("confidence") or 0.0))
    except Exception as e:  # noqa: BLE001
        _log.warning("repeat_guard_release.answer_record_failed", error=type(e).__name__)


async def release_one(orch: Any, pending: dict, *, reason: str = REASON,
                      claim_fn: Callable = claim, get_session: Optional[Callable] = None) -> str:
    """released | skip_not_guard | skip_no_text | skip_already_answered | failed. Never raises."""
    from v2 import memory_health as _mh  # noqa: PLC0415
    from v2 import prior_attempts as _pa  # noqa: PLC0415
    from v2 import request_anchor as _ra  # noqa: PLC0415
    from v2 import thread_followup as _tfu  # noqa: PLC0415
    sid = str(pending.get("id") or "")
    data = _data(pending)
    rg = data.get("repeat_guard")
    if not isinstance(rg, dict):
        return "skip_not_guard"
    text = str(data.get("original_text") or "")
    if not text.strip():
        return "skip_no_text"
    if not claim_fn(sid):
        return "skip_already_answered"
    _record_answer(pending, reason)
    tenant_id = str(pending.get("tenant_id") or "")
    _mh.record("repeat", "guard_released", tenant_id=tenant_id or None, session_id=sid,
               detail={"actor": "system", "reason": reason, "origin": str(rg.get("origin_sid") or "")[:40]})
    _log.info("repeat_guard_released", sid=sid[:20], tenant=tenant_id[:16], actor="system", reason=reason)
    phone = str(pending.get("phone") or "")
    channel = str(pending.get("channel") or "")
    chat_id = str(pending.get("chat_id") or "")
    a = data.get("anchor") if isinstance(data.get("anchor"), dict) else {}
    root = str(a.get("root") or pending.get("thread_ts") or "")
    _ra.bind_inbound(channel, chat_id, str(a.get("msg_id") or root), root)
    if a.get("lang"):
        _ra.set_inbound_lang(str(a.get("lang")))
    _ra.inherit_from(pending)
    _pa.REPEAT_GUARD_ANSWERED.set(True)
    fu = _origin_followup(str(rg.get("origin_sid") or ""), get_session)
    tok = _tfu._pending.set(fu) if fu else None
    try:
        reply = await orch._handle_new_message(phone, text, channel, chat_id, tenant_id,
                                               str(pending.get("workspace_id") or ""))
        if reply:
            await orch.wa_send(phone, reply, channel, chat_id)
        return "released"
    except Exception as e:  # noqa: BLE001
        _log.warning("repeat_guard_release.rerun_failed", sid=sid[:20], error=f"{type(e).__name__}: {str(e)[:200]}")
        return "failed"
    finally:
        if tok is not None:
            _tfu._pending.reset(tok)


async def sweep(get_orch: Any, *, rows: Optional[list] = None, delay_s: float = 0.0) -> dict:
    """Release every pending repeat-guard question (flag on only). Each in its own task so the
    request contexts (anchor / follow-up / answered flag) never leak into each other."""
    if delay_s:
        await asyncio.sleep(delay_s)
    rows = pending_guards() if rows is None else rows
    if not rows:
        return {}
    orch = get_orch() if callable(get_orch) else get_orch
    if orch is None:
        return {}
    out = {}
    for p in rows:
        out[str(p.get("id"))] = await asyncio.create_task(release_one(orch, p))
    _log.info("repeat_guard_release.sweep", n=len(rows), result=out)
    return out


__all__ = ["REASON", "pending_guards", "claim", "release_one", "sweep", "max_age_h"]
