"""inbox/ingress.py — /message hooks for the durable inbox.

* track_message — decorator on main.handle_message. When the caller sends an
  `inbound_id` (the whatsapp service: WhatsApp message id; every spool
  redelivery carries the same id) the request is admitted through the inbox
  (one INSERT, status processing, owned by this request):
    - already finished       → duplicate: {"reply": null}, nothing runs twice
    - unfinished, owner live → 409 busy: the sender keeps it and retries
    - unfinished, owner dead → taken over (claim went stale) and processed
  The row is finished when the handler returns; an exception releases it so
  the sender's retry can process it. No inbound_id → untouched (zero change).
* wal_written — called by handle_message right after its own WAL row
  (inbound_messages) exists: the inbox row (a Slack row sent as `inbox_id`,
  or the WhatsApp row above) is done — from here the WAL owns replay, so the
  two logs never both replay one message.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import hmac
import inspect
import os
from typing import Any

from observability.logging import get_logger

from . import core

log = get_logger("inbox.ingress")

_GATE: contextvars.ContextVar = contextvars.ContextVar("inbox_gate", default=None)


def _authorized(request: Any) -> bool:
    want = os.getenv("INTERNAL_WA_SECRET", "")
    got = ""
    try:
        got = request.headers.get("x-wa-secret", "") or ""
    except Exception as e:  # noqa: BLE001
        log.warning("inbox.ingress_header_read_failed", error=type(e).__name__)
    return bool(want) and hmac.compare_digest(got.encode(), want.encode())


async def _gate(msg: Any, request: Any) -> core.Ticket | None:
    inbound_id = (getattr(msg, "inbound_id", None) or "").strip()
    if not inbound_id or not core.enabled() or not _authorized(request):
        return None
    channel = (getattr(msg, "channel", None) or "web").lower()
    chat = core.chat_key(channel, getattr(msg, "group_id", None) or getattr(msg, "phone", ""))
    return await core.admit(channel, "message", inbound_id[:200], chat=chat,
                            status="processing", takeover=True)


def track_message(fn):
    @functools.wraps(fn)
    async def wrapper(msg, request):
        t = await _gate(msg, request)
        if t is not None and t.duplicate:
            return {"reply": None}
        if t is not None and t.busy:
            from fastapi.responses import JSONResponse  # noqa: PLC0415
            return JSONResponse({"reply": None, "busy": True}, status_code=409)
        if t is None or not t.tracked:
            return await fn(msg, request)
        tok = _GATE.set(t)
        hb = asyncio.get_running_loop().create_task(core._heartbeat(t.id, core.cfg()["heartbeat"]))
        try:
            out = await fn(msg, request)
        except asyncio.CancelledError:
            core.release_quiet(t)      # shutdown: the sender's retry takes it over at once
            raise
        except Exception:
            await asyncio.to_thread(core.release_quiet, t)
            raise
        finally:
            hb.cancel()
            _GATE.reset(tok)
        await t.done()
        return out
    # FastAPI reads the endpoint signature off the wrapper: hand it the
    # original one with annotations already resolved in fn's own module.
    wrapper.__signature__ = inspect.signature(fn, eval_str=True)
    return wrapper


def wal_written(msg: Any, wal_id: Any) -> None:
    """Never raises (sits on the /message hot path)."""
    if not wal_id:
        return
    try:
        rid = getattr(msg, "inbox_id", None)
        if rid:
            core.Ticket(provider=(getattr(msg, "channel", None) or "web").lower(), kind="handoff",
                        id=int(rid)).done_sync()
        t = _GATE.get()
        if t is not None:
            t.done_sync()
    except Exception as e:  # noqa: BLE001
        log.warning("inbox.wal_written_failed", error=str(e)[:160])
