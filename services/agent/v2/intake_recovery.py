"""v2/intake_recovery.py — a request that dies at intake on an INFRA error is retried, and a re-sent request is never
swallowed by its dead intake (pytest #14853 trial run 2, 2026-12-22).

What happened: Postgres restarted (host OOM) while the first-index gate / discovery of a request ran; the handler
raised OperationalError, the user got «something went wrong — try again in a few minutes», the session stayed in
«intake». When the user re-sent the identical request 6 min later, request_scope.intake_running() saw an open intake
and answered «👍 Got it — I'm adding this to the same request.» — nothing ran until an unrelated nudge.

  is_infra_error(exc)       PURE. DB / redis / network connection failures (never a code bug).
  live(phone, text)         context manager around one handler call: the (phone, request) is being processed now.
  mark_failed(phone, text)  this request's intake died on an infra error (in memory; the session row is also
                            stamped «intake_failed_at» when the DB answers again).
  should_restart(session, phone, text)
                            PURE-ish. An in-thread message must START OVER instead of joining the open intake when
                            that intake died (marked failed / stamped), or the message is the same request again and
                            no handler is processing it any more.
  schedule_retry(key, run)  the failed request runs again by itself with backoff (15 s, 30 s, 60 s, 120 s, 240 s;
                            each try waits until the DB answers). One retry loop per request; a success / a non-infra
                            error ends it. The inbound WAL row (inbound_messages) stays the durable copy: the startup
                            replay picks it up if the process restarts meanwhile.
SQ_INTAKE_RETRY=off disables the automatic retry (the restart-instead-of-join rule stays). Never raises.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import time
from typing import Any, Awaitable, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.intake_recovery")

DELAYS = (15, 30, 60, 120, 240)
FAILED_TTL_S = 3600
_INFRA_NAMES = ("OperationalError", "InterfaceError", "ConnectionError", "ConnectionRefusedError",
                "ConnectionResetError", "BrokenPipeError", "ConnectionDoesNotExistError", "CannotConnectNowError",
                "AdminShutdown", "PoolTimeout", "TooManyConnectionsError")
_INFRA_TEXT = re.compile(r"server closed the connection|database system is (?:in recovery mode|starting up|shutting"
                         r" down)|terminating connection|could not connect to server|connection refused|"
                         r"connection to server at .{0,80} failed|Connection reset by peer|Error \d+ connecting to|"
                         r"the connection is closed|SSL SYSCALL error", re.I)

_LIVE: dict = {}
_FAILED: dict = {}
_RETRIES: dict = {}


def retry_on() -> bool:
    return (os.getenv("SQ_INTAKE_RETRY", "on") or "on").strip().lower() not in ("0", "off", "false", "no")


def is_infra_error(exc: BaseException) -> bool:
    """PURE. A connection-level failure of the DB / redis / network (the request itself was fine)."""
    seen = 0
    e: Optional[BaseException] = exc
    while e is not None and seen < 5:
        if type(e).__name__ in _INFRA_NAMES or _INFRA_TEXT.search(str(e) or ""):
            return True
        if isinstance(e, BaseExceptionGroup):   # noqa: F821 — py3.11
            if any(is_infra_error(x) for x in e.exceptions):
                return True
        e = e.__cause__ or e.__context__
        seen += 1
    return False


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def key_of(phone: str, text: str) -> str:
    return f"{phone}:{hashlib.sha256(_norm(text).encode()).hexdigest()[:16]}"


@contextlib.contextmanager
def live(phone: str, text: str):
    k = key_of(phone, text)
    _LIVE[k] = _LIVE.get(k, 0) + 1
    try:
        yield
    finally:
        _LIVE[k] = _LIVE.get(k, 1) - 1
        if _LIVE[k] <= 0:
            _LIVE.pop(k, None)


def live_count(phone: str, text: str) -> int:
    return int(_LIVE.get(key_of(phone, text), 0))


def live_for_phone(phone: str) -> bool:
    """A /message handler (main._intake_infra_retry's caller) is processing a message of this phone right now."""
    return any(k.startswith(f"{phone}:") and n > 0 for k, n in list(_LIVE.items()))


def mark_failed(phone: str, text: str, error: str = "") -> None:
    now = time.time()
    for k in [k for k, t in _FAILED.items() if now - t > FAILED_TTL_S]:
        _FAILED.pop(k, None)
    k = key_of(phone, text)
    _FAILED[k] = now
    _FAILED[f"{phone}:*"] = now
    _log.warning("intake_recovery.marked_failed", key=k[-16:], error_kind=str(error).split(":", 1)[0][:60])


def clear_failed(phone: str, text: str) -> None:
    _FAILED.pop(key_of(phone, text), None)
    _FAILED.pop(f"{phone}:*", None)


def _first_user_text(session: dict) -> str:
    import json  # noqa: PLC0415
    msgs = session.get("messages") or []
    if isinstance(msgs, str):
        try:
            msgs = json.loads(msgs)
        except ValueError as e:
            _log.debug("intake_recovery.bad_messages_json", error=type(e).__name__)
            msgs = []
    for m in msgs if isinstance(msgs, list) else []:
        if isinstance(m, dict) and m.get("role") == "user" and str(m.get("text") or "").strip():
            return str(m.get("text"))
    return ""


def _ts(v: Any) -> float:
    import datetime as dt  # noqa: PLC0415
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, dt.datetime):
        return v.timestamp()
    try:
        return dt.datetime.fromisoformat(str(v)).timestamp()
    except (TypeError, ValueError) as e:
        _log.debug("intake_recovery.bad_ts", error=type(e).__name__)
        return 0.0


def should_restart(session: Optional[dict], phone: str, text: str) -> bool:
    """An in-thread message must start the request over instead of joining this open intake."""
    try:
        if not session or str(session.get("state") or "") != "intake":
            return False
        data = session.get("data") if isinstance(session.get("data"), dict) else {}
        created = _ts(session.get("created_at"))
        failed_at = max(_ts(data.get("intake_failed_at")), _FAILED.get(f"{phone}:*", 0.0))
        if failed_at and failed_at >= created - 1:
            return True                       # this intake died on an infra error
        orig = _first_user_text(session)
        if orig and _norm(orig) == _norm(text) and live_count(phone, text) <= 1:
            return True                       # the same request again, and no handler works on the first one
        return False
    except Exception as e:  # noqa: BLE001
        _log.debug("intake_recovery.should_restart_failed", error=type(e).__name__)
        return False


def close_for_restart(session: dict) -> None:
    """Close the dead intake (its late result, if any, is superseded) so the message starts a fresh request."""
    try:
        from v2.orchestration import session_manager  # noqa: PLC0415
        session_manager.close(session["id"], "failed")
        _log.info("intake_recovery.restarted", sid=str(session.get("id"))[:12])
    except Exception as e:  # noqa: BLE001
        _log.warning("intake_recovery.close_failed", error=f"{type(e).__name__}: {str(e)[:120]}")


def _db_ok() -> bool:
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute("SELECT 1")
        return True
    except Exception as e:  # noqa: BLE001
        _log.debug("intake_recovery.db_probe_failed", error=type(e).__name__)
        return False


def stamp_failed_sessions(phone: str, tenant_id: str = "") -> None:
    """Once the DB answers again: stamp the phone's open intake «intake_failed_at» (survives a restart)."""
    try:
        from v2.orchestration import session_manager  # noqa: PLC0415
        s = session_manager.get_active_session(phone, tenant_id or None)
        if s and str(s.get("state") or "") == "intake":
            session_manager.update(s["id"], data={"intake_failed_at": time.time()})
    except Exception as e:  # noqa: BLE001
        _log.debug("intake_recovery.stamp_failed", error=type(e).__name__)


async def _loop(key: str, run: Callable[[], Awaitable[Any]], *, delays, sleep, probe, on_ok, on_give_up) -> str:
    try:
        for i, d in enumerate(delays):
            await sleep(d)
            waited = 0
            while not probe() and waited < 300:
                await sleep(5)
                waited += 5
            try:
                await run()
                _log.info("intake_recovery.retry_ok", key=key[-16:], attempt=i + 1)
                if on_ok:
                    on_ok()
                return "ok"
            except Exception as e:  # noqa: BLE001
                if not is_infra_error(e):
                    _log.warning("intake_recovery.retry_failed", key=key[-16:], attempt=i + 1,
                                 error=f"{type(e).__name__}: {str(e)[:160]}")
                    return "error"
                _log.warning("intake_recovery.retry_infra", key=key[-16:], attempt=i + 1,
                             error=f"{type(e).__name__}: {str(e)[:120]}")
        if on_give_up:
            await on_give_up()
        return "gave_up"
    finally:
        _RETRIES.pop(key, None)


def schedule_retry(key: str, run: Callable[[], Awaitable[Any]], *, delays=DELAYS,
                   sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep, probe: Callable[[], bool] = _db_ok,
                   on_ok: Optional[Callable[[], None]] = None,
                   on_give_up: Optional[Callable[[], Awaitable[Any]]] = None) -> Optional[asyncio.Task]:
    """Start (once per key) the background retry of a request whose intake died on an infra error."""
    if not retry_on():
        return None
    t = _RETRIES.get(key)
    if t is not None and not t.done():
        return t
    t = asyncio.get_running_loop().create_task(_loop(key, run, delays=delays, sleep=sleep, probe=probe,
                                                     on_ok=on_ok, on_give_up=on_give_up))
    _RETRIES[key] = t
    return t


RETRYING_TEXT = {
    "en": "⚠️ A temporary problem inside Squad (its database restarted) interrupted your request — it is saved, "
          "and I'll start it again by myself in a moment. No need to re-send it.",
    "ar": "⚠️ صار خلل مؤقت بـ Squad (قاعدة البيانات رجعت اشتغلت من جديد) وقطع طلبك — طلبك محفوظ، ورح أعيد تشغيله لحالي "
          "بعد لحظات. ما في داعي تبعته مرة تانية.",
}
GAVE_UP_TEXT = {
    "en": "⚠️ I still could not restart your request because of the same problem inside Squad. Please send it again "
          "in a few minutes.",
    "ar": "⚠️ لسا ما قدرت أعيد تشغيل طلبك بسبب نفس الخلل بـ Squad. ابعته مرة تانية بعد كم دقيقة لو سمحت.",
}


def text_for(table: dict, lang: str) -> str:
    return table["ar"] if str(lang or "").lower().startswith("ar") else table["en"]


def _reset_for_tests() -> None:
    _LIVE.clear()
    _FAILED.clear()
    _RETRIES.clear()


__all__ = ["is_infra_error", "live", "live_count", "live_for_phone", "mark_failed", "clear_failed", "should_restart",
           "close_for_restart", "schedule_retry", "stamp_failed_sessions", "key_of", "text_for", "RETRYING_TEXT",
           "GAVE_UP_TEXT", "DELAYS", "retry_on"]
