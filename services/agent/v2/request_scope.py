"""v2/request_scope.py — ONE request per thread, end to end (deploy 3, owner 2026-11-08 15:01).

Owner rule: a message continues an earlier request ONLY when the user replies INSIDE that
request's thread; a new top-level message is ALWAYS a new, independent request. Routing is
thread-scoped in v2/session_isolation.py. This module covers what
happens INSIDE one request's thread (incident 2026-11-08 14:43, Example #1749 / S-ERR43N: an
in-thread reply sent during discovery started a SECOND discovery on the same session with only
the 28-char reply, whose plan "no mapping" was the opposite of the request):

  intake-inflight-route (on) an in-thread message while the request is still in intake
      (discovery running / about to run) JOINS it: appended as a follow-up, one short ack,
      never a second discovery on the same session.
  specgen-original-anchor (on) the plan is always written from the ORIGINAL request + the
      in-thread follow-ups, never from the latest message alone.
  specgen-supersede-check (on) before the plan card is posted the session is re-read; a
      closed / superseded request, or one whose questions are open in the same thread, gets no
      card and its spec is cancelled (no orphan pending_approval like S-ERR43N). Follow-ups that
      arrived while the plan was being written trigger at most ONE combined re-run.
  spec-lib-suggest (off) the "this looks similar to … reply reuse" card is not sent
      (no handler exists for "reuse"); the match is still logged (routing.spec_library_match,
      suggested=False) so it stays countable.

Memory subsystems (prior attempts, requirement ledger, repeat detection) are untouched.
Never raises into callers.
"""
from __future__ import annotations

import os
import re
import time
from typing import Optional

from observability.logging import get_logger
from v2.states import SESSION_TERMINAL

_TERMINAL = SESSION_TERMINAL | frozenset({"closed"})

_log = get_logger("squadcode.request_scope")
_OFF = {"0", "off", "false", "no", "disabled"}
INTAKE_TTL_S = 900          # an intake older than this is a zombie (the stale sweep owns it)
_FU_HEAD = "Follow-up from the requester in the same thread (part of the SAME request):"


def _on(name: str, default: str = "on") -> bool:
    return (os.getenv(name, default) or default).strip().lower() not in _OFF


def _data(session: Optional[dict]) -> dict:
    from v2.request_anchor import _data as _d  # noqa: PLC0415
    return _d(session)


def _user_texts(session: Optional[dict]) -> list[str]:
    import json  # noqa: PLC0415
    msgs = (session or {}).get("messages") or []
    if isinstance(msgs, str):
        try:
            msgs = json.loads(msgs)
        except ValueError as e:
            _log.debug("request_scope.bad_messages_json", error=str(e)[:80])
            msgs = []
    return [str(m.get("text") or "") for m in msgs if isinstance(m, dict) and m.get("role") == "user"]


def _age_s(ts) -> float:
    import datetime as dt  # noqa: PLC0415
    if isinstance(ts, (int, float)):
        return time.time() - float(ts)
    if isinstance(ts, dt.datetime):
        now = dt.datetime.now(ts.tzinfo) if ts.tzinfo else dt.datetime.utcnow()
        return (now - ts).total_seconds()
    return 1e9


# ── in-thread message during intake ───────────────────────────────────────

def intake_running(session: Optional[dict]) -> bool:
    """The request is in intake (discovery running or about to run) and already holds its
    original message — an in-thread message now is a follow-up, not a new request."""
    try:
        if not session or (session.get("state") or "") != "intake":
            return False
        if not _user_texts(session):
            return False          # a just-created row: this message IS the request
        d = _data(session)
        started = d.get("discovery_started_at")
        if d.get("discovery_in_flight") and started:
            return _age_s(started) < INTAKE_TTL_S
        return _age_s(session.get("created_at")) < INTAKE_TTL_S
    except Exception as e:  # noqa: BLE001
        _log.debug("request_scope.intake_check_failed", error=str(e)[:120])
        return False


def _followups(session: Optional[dict]) -> list[str]:
    return [str(f.get("text") or "") for f in (_data(session).get("inthread_followups") or [])
            if isinstance(f, dict) and str(f.get("text") or "").strip()]


def note_followup(session: Optional[dict], text: str) -> None:
    """Remember an in-thread message of a request that is still being prepared."""
    try:
        if not session or not (text or "").strip():
            return
        import db  # noqa: PLC0415
        fresh = db.get_v2_session_by_id(session["id"]) or session
        lst = list(_data(fresh).get("inthread_followups") or [])
        lst.append({"text": (text or "")[:4000], "ts": time.time()})
        db.update_v2_session(session["id"], data={"inthread_followups": lst[-10:]})
        _log.info("request_scope.followup_noted", sid=str(session["id"])[:12], n=len(lst),
                  state=session.get("state") or "")
    except Exception as e:  # noqa: BLE001
        _log.warning("request_scope.followup_note_failed", error=str(e)[:160])


async def join_inflight(orch, session: dict, text: str, channel: str, chat_id: str) -> str:
    """An in-thread message while discovery runs: part of the SAME request (no 2nd discovery)."""
    from v2.orchestration import session_manager  # noqa: PLC0415
    sid = session["id"]
    try:
        session_manager.add_message(sid, "user", text)
    except Exception as e:  # noqa: BLE001
        _log.warning("request_scope.add_message_failed", error=str(e)[:160])
    note_followup(session, text)
    _log.info("intake.inthread_followup_joined", sid=str(sid)[:12])
    try:
        from i18n.strings import STRINGS  # noqa: PLC0415
        lang = session_manager.reply_lang(session.get("phone") or "", session.get("tenant_id"),
                                          session=session)
        b = STRINGS.get("inthread_followup_joined") or {}
        await orch.wa_send(session.get("phone") or "", b.get(lang) or b.get("en") or "👍",
                           channel, chat_id)
    except Exception as e:  # noqa: BLE001
        _log.warning("request_scope.join_ack_failed", error=str(e)[:160])
    return ""


def with_followups(session_or_id, text: str) -> str:
    """text + the request's in-thread follow-ups (for the clarification / plan request)."""
    try:
        s = session_or_id
        if isinstance(s, str):
            import db  # noqa: PLC0415
            s = db.get_v2_session_by_id(s)
        extra = [f for f in _followups(s) if f.strip() and f.strip() not in (text or "")]
        if not extra:
            return text
        return (text or "") + "\n\n" + _FU_HEAD + "\n" + "\n".join(f"- {f}" for f in extra)
    except Exception as e:  # noqa: BLE001
        _log.debug("request_scope.with_followups_failed", error=str(e)[:120])
        return text


def _full_on(tenant_id: str = "") -> bool:
    """spec-request-full (flag store / env, default on): plan from the owner's whole request. Never raises."""
    return "on" not in _OFF


def _full_original(session: Optional[dict], orig: str) -> str:
    """The FULL original request: the session seed message was cut at 500 chars (clarification/state.py), so a
    seed that is a prefix of data.original_text gives way to it (spec_6c22aa7fa587461c planned from 499 of
    1730 chars and said «the message is cut after item 1»)."""
    try:
        d = (session or {}).get("data") or {}
        if isinstance(d, str):
            import json  # noqa: PLC0415
            d = json.loads(d)
        full = str((d or {}).get("original_text") or "").strip()
        if full and len(full) > len(orig) and full.startswith(orig[:max(1, len(orig) - 3)].strip()):
            return full
    except Exception as e:  # noqa: BLE001
        _log.debug("request_scope.full_original_failed", error=str(e)[:120])
    return orig


def _carries(req: str, orig: str) -> bool:
    """req already carries the whole original request (original + the owner's answers / quoted reply)."""
    o = re.sub(r"\s+", " ", orig).strip()
    r = re.sub(r"\s+", " ", req).strip()
    return bool(o) and len(r) >= len(o) and o[: min(len(o), 400)] in r


def spec_request_for(session: Optional[dict], spec_request: str) -> str:
    """The plan request: the ORIGINAL message (+ in-thread follow-ups), never the latest
    message alone (S-ERR43N was written from the 28-char reply)."""
    try:
        if not session:
            return spec_request
        users = _user_texts(session)
        orig = (users[0] if users else "").strip()
        req = (spec_request or "").strip()
        base = spec_request
        if _full_on(str(session.get("tenant_id") or "")):
            orig = _full_original(session, orig)
            if orig and req and _carries(req, orig):     # the clarified text already IS original + answers
                orig = req
        if orig and req and req != orig and req in {u.strip() for u in users[1:]}:
            base = orig
            _log.warning("specgen.original_anchor_restored", sid=str(session.get("id"))[:12],
                         latest_chars=len(req), original_chars=len(orig))
        out = with_followups(session, base)
        n = len(_followups(session))
        if n:
            import db  # noqa: PLC0415
            db.update_v2_session(session["id"], data={"specgen_followups_included": n})
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("request_scope.spec_request_failed", error=str(e)[:160])
        return spec_request


# ── before the plan card ──────────────────────────────────────────────────

def _root(session: Optional[dict]) -> str:
    from v2.request_anchor import anchor_of  # noqa: PLC0415
    a = anchor_of(session) or {}
    return str(a.get("root") or (session or {}).get("thread_ts") or "")


def open_questions_in_thread(session: Optional[dict]) -> int:
    """Number of open clarification questions of the SAME request thread (0 = none)."""
    root = _root(session)
    if not root or not session:
        return 0
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            cur.execute("SELECT data FROM v2_sessions WHERE tenant_id = %s AND phone = %s "
                        "AND left(id, 5) = 'clar_' AND state = 'awaiting_clarification' "
                        "AND (thread_ts = %s OR data->'anchor'->>'root' = %s) "
                        "ORDER BY updated_at DESC LIMIT 1",
                        (session.get("tenant_id"), session.get("phone"), root, root))
            row = cur.fetchone()
        if not row:
            return 0
        hist = _data(dict(row)).get("clarification_history") or []
        qs = (hist[-1] or {}).get("questions") if hist and isinstance(hist[-1], dict) else None
        return max(1, len(qs or []))
    except Exception as e:  # noqa: BLE001
        _log.debug("request_scope.questions_lookup_failed", error=str(e)[:120])
        return 0


def cancel_open_specs(sid: str, reason: str) -> int:
    """Cancel the session's not-yet-approved specs (system actor, no customer message)."""
    n = 0
    try:
        from v2 import cancellation as _canc  # noqa: PLC0415
        from v2.spec import list_specs_for_session, update_spec  # noqa: PLC0415
        for sp in list_specs_for_session(sid):
            if (sp.get("state") or "") == "pending_approval":   # never an approved / running spec
                update_spec(sp["id"], state="cancelled")
                _canc.cascade_cancel_to_milestones(sp["id"], reason=reason)
                n += 1
        if n:
            _canc.invalidate_cache(sid)
            _log.info("specgen.open_specs_cancelled", sid=str(sid)[:12], n=n, reason=reason)
    except Exception as e:  # noqa: BLE001
        _log.warning("request_scope.cancel_specs_failed", error=str(e)[:160])
    return n


async def before_plan_card(sid: str, spec: dict, tenant_id: str) -> bool:
    """True = do NOT post this plan card (the spec was cancelled or a combined re-run started)."""
    try:
        import db  # noqa: PLC0415
        fresh = db.get_v2_session_by_id(sid)
        d = _data(fresh)
        reason = ""
        if not fresh or (fresh.get("state") or "") in _TERMINAL:
            reason = "session_closed"
        elif d.get("superseded_by"):
            reason = "superseded"
        elif open_questions_in_thread(fresh):
            reason = "questions_open_in_thread"
        if reason:
            cancel_open_specs(sid, f"specgen_supersede:{reason}")
            _log.warning("specgen.card_dropped", sid=str(sid)[:12], spec=str(spec.get("id"))[:20],
                         reason=reason)
            return True
        n_fu, n_inc = len(_followups(fresh)), int(d.get("specgen_followups_included") or 0)
        if n_fu > n_inc and not d.get("combined_rerun_done"):
            cancel_open_specs(sid, "specgen_combined_rerun")
            db.update_v2_session(sid, state="spec_generating", data={"combined_rerun_done": True})
            users = _user_texts(fresh)
            from job_queue.enqueue import enqueue_spec_gen  # noqa: PLC0415
            await enqueue_spec_gen(sid, users[0] if users else "", tenant_id)
            _log.info("specgen.combined_rerun", sid=str(sid)[:12], followups=n_fu, included=n_inc)
            return True
        return False
    except Exception as e:  # noqa: BLE001 — never lose a plan on a check failure
        _log.warning("request_scope.before_card_failed", error=str(e)[:160])
        return False


__all__ = [
           "intake_running", "note_followup", "join_inflight", "with_followups", "spec_request_for",
           "open_questions_in_thread", "cancel_open_specs", "before_plan_card"]
