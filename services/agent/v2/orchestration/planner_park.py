"""planner_park.py — park a todo on the planner's OWN clarifying question, route
the customer's answer, and resume THAT todo.

Mirrors the sensitive-scope approval gate (park → reply handler → resumer),
which was the only park the retry loops recognised.

Incidents (Example Slack, 2026-09-04 spec_89e4290 / 2026-09-05 spec_66215abe):
the v2 per-todo pipeline sent "❓ … planner needs clarification" to the customer
and returned ``ok=False`` with a plain error string. Both retry loops (the
DAG-parallel ``_run_one_todo_parallel_v2`` and the serial
``_after_todo_pipeline_result_v2``) only recognised ``awaiting_approval`` as a
park, so the QUESTION was treated as a failed attempt: 0.2 s later the planner
re-ran with "AUTO-RETRY — the previous attempt FAILED … pin down the exact files
to edit", invented a plan, and executed it. The customer's answer arrived while
the session was still ``spec_executing_parallel`` (a ``_WORK_STATE``) and got
"🚧 Still working". The ``awaiting_user_input`` marker had zero readers.

Second defect found on the same trace: the planner's cross-todo CONTRACTS block
(spec_pipeline._plan_milestone, Phase 7) resolved the todo index from
``milestone.todo_idx`` (no such column) and ``todo.data.order_idx`` (the column
is top-level ``todos.order_idx``), so it was ``None`` on every call and the
block never rendered — zero ``[planner] injected`` lines in 7 days of prod logs.
The New Panel planner then asked the customer for request/response shapes the
locked contract already carried.

This module owns the whole loop so the frozen god-modules only gain hooks:

* ``parked_kind(result)``          retry loops: approval OR planner question ⇒ no retry
* ``park_and_ask(...)``            flip session → ``SPEC_AWAITING_PLANNER_ANSWER``, stash
                                   the question, stamp the milestone, send it with a
                                   reply hint
* ``parked_session_state(sid)``    DAG driver: don't start the next layer / finalize
                                   while parked
* ``handle_planner_answer(...)``   spec_orchestrator._route_session: cancel / answer →
                                   persist the answer on the milestone, restore the
                                   work state, re-kick the SAME todo
* ``customer_answer_block(ms)``    planner prompt block so the re-plan USES the answer
* ``contract_todo_idx`` /
  ``contract_is_party``            the planner CONTRACTS block relevance check
* ``with_prior_context(...)``      hand the planner the "previous todos" block when the
                                   analysis stage is merged away (it used to reach only
                                   the analyzer, which the cost lever skips)
* ``looks_like_cancel(btn, text)`` work-state cancel accepts "❌ Cancel" and the
                                   multilingual cancel words

No ``print``; every swallowed exception is logged (code-health ratchets).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from observability.logging import get_logger
from v2 import progress_i18n as _progress
from v2.states import SPEC_AWAITING_PLANNER_ANSWER

__all__ = [
    "SPEC_AWAITING_PLANNER_ANSWER", "HALT_STATES", "PARK_MARKER", "PENDING_KEY", "QUEUE_KEY",
    "todo_waiting_on_customer", "question_text",
    "QUESTION_MAX_CHARS", "ANSWER_MAX_CHARS",
    "parked_kind", "park_and_ask", "park_session", "parked_session_state",
    "handle_planner_answer", "customer_answer_block",
    "contract_todo_idx", "contract_is_party", "with_prior_context",
    "looks_like_cancel", "is_cancel_strict",
]

_log = get_logger("squadcode.planner_park")

# Milestone-result / milestone.data marker for "parked on the customer".
PARK_MARKER = "awaiting_user_input"
# session.data key holding the pending question while parked.
PENDING_KEY = "pending_planner_question"
# session.data key: further planner questions of OTHER steps, waiting behind the
# shown one (2026-10-29 spec_982def7f: two steps asked within 40 s, each with a
# "⏸ waiting" banner, and the second park OVERWROTE the first — step 1's
# question could never be answered). One question on screen per conversation.
QUEUE_KEY = "queued_planner_questions"
# Session states the DAG driver must not run past (approval gate, operator
# pause, planner question).
HALT_STATES: frozenset[str] = frozenset({
    "awaiting_approval", "paused", SPEC_AWAITING_PLANNER_ANSWER,
})
# Work states a park may be restored to after the answer. Anything else
# (unexpected caller) restores to the DAG/serial execution state.
_RESUMABLE_WORK_STATES: frozenset[str] = frozenset({
    "spec_executing_parallel", "executing",
})
_DEFAULT_RESUME_STATE = "spec_executing_parallel"

# Customer-facing planner question / answer caps. The old 500-char cap cut the
# question mid-sentence in Slack (2026-09-05: "…so please confirm the endpoints e").
QUESTION_MAX_CHARS = 2000
ANSWER_MAX_CHARS = 4000

_REPLY_HINT = _progress.REPLY_HINT_EN   # legacy name — templates live in v2/progress_i18n.py

# Exact-match cancel tokens accepted in a busy (work) state — the legacy set.
_WORK_STATE_CANCEL_EXACT: frozenset[str] = frozenset({
    "❌", "cancel", "stop", "abort", "back", "no", "n",
})
_CANCEL_EMOJI_PREFIXES = ("❌", "✖", "✕", "×")


# ─────────────────────────────────────────────────────────────────────
# Pure helpers
# ─────────────────────────────────────────────────────────────────────

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _session_data(session: dict | None) -> dict:
    data = (session or {}).get("data") or {}
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError) as e:
            _log.warning("planner_park.session_data_decode_failed", error=str(e)[:120])
            return {}
    return data if isinstance(data, dict) else {}


def parked_kind(result: dict | None) -> str:
    """Why a todo result is parked: ``"approval"`` (sensitive-scope gate),
    ``"planner answer"`` (this module), or ``""`` when it is not parked.
    Both retry loops call this INSTEAD of the old approval-only check, so a
    planner question is never auto-retried again."""
    for m in ((result or {}).get("milestones") or []):
        if not isinstance(m, dict):
            continue
        if m.get("awaiting_approval"):
            return "approval"
        if m.get(PARK_MARKER):
            return "planner answer"
    return ""


def with_prior_context(user_message: str, prior_context: str) -> str:
    """Planner task text = the spec request + the "previous todos in this
    spec" block. Pre-fix the block was only fed to the ANALYZER; with the
    analysis+planning merge lever on, the analyzer is skipped, so the planner
    of todo N had no idea todo N-1 (same spec, other repo) just landed the code
    it must consume."""
    um = (user_message or "").strip()
    pc = (prior_context or "").strip()
    return f"{um}\n\n{pc}".strip() if pc else um


def customer_answer_block(milestone: dict | None) -> str:
    """Planner prompt block for a re-plan after the customer answered."""
    data = (milestone or {}).get("data")
    if not isinstance(data, dict):
        return ""
    q = str(data.get("ask_user_question") or "").strip()
    a = str(data.get("ask_user_answer") or "").strip()
    if not (q and a):
        return ""
    return (
        "## The customer ANSWERED your previous clarifying question\n"
        f"Your question: {q[:QUESTION_MAX_CHARS]}\n"
        f"Customer's answer: {a[:ANSWER_MAX_CHARS]}\n"
        "Treat the answer as ground truth and plan NOW. Do NOT ask this "
        "question again. If the answer says something is out of scope, will "
        "be provided elsewhere (e.g. data entered directly in the database), "
        "or is already handled, plan only what remains — or declare "
        "NO_CHANGES_NEEDED if nothing remains for this todo."
    )


def contract_todo_idx(milestone: dict | None, todo: dict | None) -> Optional[int]:
    """Todo index for contract-party matching, read from the shapes that
    actually exist: ``todos.order_idx`` (top-level column) first, then the
    legacy/optional locations."""
    ms = milestone or {}
    td = todo or {}
    ms_data = ms.get("data") if isinstance(ms.get("data"), dict) else {}
    td_data = td.get("data") if isinstance(td.get("data"), dict) else {}
    for val in (
        td.get("order_idx"), td_data.get("order_idx"),
        ms.get("todo_idx"), ms_data.get("todo_idx"),
    ):
        if isinstance(val, bool) or val is None:
            continue
        if isinstance(val, int):
            return val
        sval = str(val).strip()
        if sval.lstrip("-").isdigit():
            return int(sval)
    return None


def contract_is_party(
    contract: dict | None, *, project_id: str, todo_idx: Optional[int], todo_id: str,
) -> bool:
    """True when this (project, todo) is the producer or a consumer of the
    contract. Stable ``todo_id`` wins when both sides carry one (reorder-safe);
    otherwise (project_id, todo_idx) — the same rule as feedforward."""
    if not isinstance(contract, dict):
        return False
    try:
        from v2.contracts.feedforward import _party_matches  # noqa: PLC0415
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_park.party_matcher_import_failed", error=str(e)[:120])
        return False
    if _party_matches(contract.get("producer") or {}, project_id, todo_idx, todo_id):
        return True
    return any(
        isinstance(c, dict) and _party_matches(c, project_id, todo_idx, todo_id)
        for c in (contract.get("consumers") or [])
    )


def _is_cancel_word(text: str) -> bool:
    try:
        from v2.orchestration.text_intents import _is_cancel  # noqa: PLC0415
        return bool(_is_cancel(text))
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_park.cancel_word_check_failed", error=str(e)[:120])
        return (text or "").strip().lower() in {"cancel", "stop", "abort", "quit"}


def _strip_cancel_emoji(text: str) -> str:
    t = (text or "").strip()
    while t and t[0] in _CANCEL_EMOJI_PREFIXES:
        t = t[1:].strip()
    return t


def is_cancel_strict(btn: Optional[str], text: str) -> bool:
    """Cancel intent while parked on a planner question. Deliberately NARROW:
    the customer's answer may legitimately be "no", so only the button, a bare
    ❌, "❌ <cancel word>", or an explicit cancel word (EN/AR/TR/ES/FR) cancels."""
    if btn == "cancel_task":
        return True
    t = (text or "").strip()
    if not t:
        return False
    if t[0] in _CANCEL_EMOJI_PREFIXES:
        rest = _strip_cancel_emoji(t)
        return (not rest) or _is_cancel_word(rest)
    return _is_cancel_word(t)


def looks_like_cancel(btn: Optional[str], text: str) -> bool:
    """Cancel intent in a busy work state. Keeps the legacy exact tokens and
    adds what the bot's own prompt tells people to type ("❌ Cancel"), plus the
    multilingual cancel words — 2026-09-05: "❌ Cancel" typed as one message
    bounced with "🚧 Still working"."""
    if btn == "cancel_task":
        return True
    low = (text or "").strip().lower()
    if not low:
        return False
    if low in _WORK_STATE_CANCEL_EXACT:
        return True
    if low.startswith(("cancel ", "stop ", "abort ")):
        return True
    return is_cancel_strict(None, low)


# ─────────────────────────────────────────────────────────────────────
# Park side (called from the v2 pipeline)
# ─────────────────────────────────────────────────────────────────────

def _locked_session_data(cur, sid: str) -> dict:
    cur.execute("SELECT data FROM v2_sessions WHERE id = %s FOR UPDATE", (sid,))
    row = cur.fetchone()
    data = (row or {}).get("data") if isinstance(row, dict) else None
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError as e:
            _log.warning("planner_park.session_data_unreadable", session_id=sid[:14], error=str(e)[:120])
            data = {}
    return data if isinstance(data, dict) else {}


def _write_data(cur, sid: str, patch: dict) -> None:
    cur.execute(
        "UPDATE v2_sessions SET data = COALESCE(data, '{}'::jsonb) || %s::jsonb, "
        "updated_at = NOW() WHERE id = %s",
        (json.dumps(patch, ensure_ascii=False, default=str), sid),
    )


def _claim_or_queue(sid: str, pending: dict) -> str:
    """Atomically (row lock): show this question ("shown") or, while another
    step's question is on screen, queue it behind ("queued"). Fail-open "shown"."""
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            data = _locked_session_data(cur, sid)
            cur_p = data.get(PENDING_KEY)
            mid = pending.get("milestone_id")
            if isinstance(cur_p, dict) and cur_p.get("question") and cur_p.get("milestone_id") != mid:
                queue = [q for q in (data.get(QUEUE_KEY) or [])
                         if isinstance(q, dict) and q.get("milestone_id") != mid]
                queue.append(pending)
                queue.sort(key=lambda q: int(q.get("todo_idx") or 0))
                _write_data(cur, sid, {QUEUE_KEY: queue})
                return "queued"
            queue = [q for q in (data.get(QUEUE_KEY) or [])
                     if isinstance(q, dict) and q.get("milestone_id") != mid]
            _write_data(cur, sid, {PENDING_KEY: pending, QUEUE_KEY: queue})
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_park.queue_check_failed", session_id=sid[:14], error=str(e)[:200])
    return "shown"


def _pop_next_question(sid: str) -> Optional[dict]:
    """After an answer: the next queued question becomes the shown one."""
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            data = _locked_session_data(cur, sid)
            queue = [q for q in (data.get(QUEUE_KEY) or []) if isinstance(q, dict) and q.get("question")]
            if not queue:
                return None
            nxt, rest = queue[0], queue[1:]
            _write_data(cur, sid, {PENDING_KEY: nxt, QUEUE_KEY: rest})
            return nxt
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_park.queue_pop_failed", session_id=sid[:14], error=str(e)[:200])
        return None


def todo_waiting_on_customer(session_id: str, todo_idx: int) -> bool:
    """True when step `todo_idx` has an unanswered question (shown or queued) —
    the DAG/serial advance must not re-run it before the customer answers."""
    if not session_id:
        return False
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.execute("SELECT data FROM v2_sessions WHERE id = %s", (session_id,))
            row = cur.fetchone()
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_park.waiting_check_failed", session_id=session_id[:14], error=str(e)[:200])
        return False
    data = (row or {}).get("data") if isinstance(row, dict) else None
    if not isinstance(data, dict):
        return False
    items = [data.get(PENDING_KEY)] + list(data.get(QUEUE_KEY) or [])
    return any(isinstance(q, dict) and q.get("question") and int(q.get("todo_idx", -1)) == int(todo_idx)
               for q in items)


def question_text(pending: dict, parked: bool = True) -> str:
    """The planner's question, in the language stamped on the pending question
    at park time (v2/progress_i18n.py; legacy rows: English)."""
    return _progress.clarification(
        pending.get("project_name") or "", int(pending.get("todo_idx") or 0),
        int(pending.get("total") or 0), pending.get("question") or "",
        pending.get("lang") or "en", parked=parked)


def _reader_lang(session: Optional[dict]) -> str:
    return _progress.lang_for(session)


def park_session(
    *, session: dict, spec_id: str, todo: dict, todo_idx: int,
    milestone: dict, project_name: str, question: str, total: int = 0,
) -> bool | str:
    """Flip the session to ``SPEC_AWAITING_PLANNER_ANSWER`` and stash the
    pending question. Returns False (caller keeps the legacy retry behaviour)
    when the session cannot be parked, "queued" when another step's question is
    on screen (this one waits behind it, nothing is sent), else True."""
    sid = str((session or {}).get("id") or "")
    if not sid:
        _log.error("planner_park.park_no_session_id", milestone_id=str(milestone.get("id", ""))[:14])
        return False
    prev_state = str((session or {}).get("state") or "").strip()
    pending: dict[str, Any] = {
        "spec_id": spec_id or str(_session_data(session).get("spec_id") or ""),
        "milestone_id": str(milestone.get("id") or ""),
        "todo_id": str(todo.get("id") or milestone.get("todo_id") or ""),
        "todo_idx": int(todo_idx),
        "project_id": str(milestone.get("project_id") or ""),
        "project_name": project_name or "",
        "question": (question or "")[:QUESTION_MAX_CHARS],
        "asked_at": _now_iso(),
        "prev_state": prev_state if prev_state in _RESUMABLE_WORK_STATES else _DEFAULT_RESUME_STATE,
        "total": int(total or 0),
        "lang": _reader_lang(session),
    }
    if _claim_or_queue(sid, pending) == "queued":
        _log.info("planner_park.queued", session_id=sid[:14], milestone_id=pending["milestone_id"][:14],
                  todo_idx=todo_idx, project=project_name)
        return "queued"
    try:
        from v2.orchestration import session_manager as _sm  # noqa: PLC0415
        _sm.update(sid, state=SPEC_AWAITING_PLANNER_ANSWER, data={PENDING_KEY: pending})
    except Exception as e:  # noqa: BLE001
        _log.error(
            "planner_park.park_failed", session_id=sid[:14],
            milestone_id=pending["milestone_id"][:14], error=str(e)[:200],
        )
        return False
    _log.info(
        "planner_park.parked", session_id=sid[:14], spec_id=pending["spec_id"][:16],
        milestone_id=pending["milestone_id"][:14], todo_idx=todo_idx,
        project=project_name, question_chars=len(pending["question"]),
    )
    return True


def _stamp_milestone_awaiting(milestone_id: str, question: str) -> None:
    """Mark the (still 'planning') milestone as parked on a human so sweeps,
    ops and the report contract (NEEDS_CONTEXT) can tell it is not stuck, and
    RELEASE the executor claim: nothing heartbeats while we wait for a person,
    so a held fingerprint would only look "hung" to the recovery sweeps, and
    the resume (possibly on another container after a deploy) must be able to
    re-claim it immediately."""
    if not milestone_id:
        return
    patch = {PARK_MARKER: True, "ask_user_question": (question or "")[:QUESTION_MAX_CHARS]}
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE milestones SET
                    data = COALESCE(data, '{}'::jsonb) || %s::jsonb,
                    claim_fingerprint = NULL,
                    claimed_at = NULL,
                    heartbeat_at = NULL,
                    updated_at = NOW()
                WHERE id = %s AND status = 'planning'
                """,
                (json.dumps(patch, ensure_ascii=False), milestone_id),
            )
    except Exception as e:  # noqa: BLE001
        _log.warning(
            "planner_park.milestone_stamp_failed", milestone_id=milestone_id[:14],
            error=str(e)[:200],
        )


async def park_and_ask(
    *, session: dict, spec_id: str, todo: dict, todo_idx: int, total: int,
    milestone: dict, project_name: str, question: str,
    wa_send: Callable, safe_send: Callable,
) -> bool:
    """Park the session, stamp the milestone, ask the customer. Returns whether
    the park succeeded — the pipeline puts that on the milestone result as
    ``awaiting_user_input`` so the retry loops stop instead of retrying."""
    from v2.attachment_context import explain_failed  # noqa: PLC0415
    question = explain_failed(session, question)   # a file we could not read: say which + why
    parked = park_session(
        session=session, spec_id=spec_id, todo=todo, todo_idx=todo_idx,
        milestone=milestone, project_name=project_name, question=question, total=total,
    )
    _stamp_milestone_awaiting(str(milestone.get("id") or ""), question)
    if parked == "queued":
        return True   # shown when the question on screen is answered
    phone = session.get("phone", "") or ""
    text = question_text({"project_name": project_name, "todo_idx": todo_idx, "total": total,
                          "question": question, "lang": _reader_lang(session)}, parked=bool(parked))
    await safe_send(
        wa_send, phone, text,
        session.get("channel", "web") or "web",
        session.get("chat_id", phone) or phone,
    )
    return parked


def parked_session_state(session_id: str) -> str:
    """The session's current state if it is one of ``HALT_STATES`` (re-read
    from the DB — the in-memory session dict is stale mid-pipeline), else ``""``."""
    if not session_id:
        return ""
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.execute("SELECT state FROM v2_sessions WHERE id = %s", (session_id,))
            row = cur.fetchone()
    except Exception as e:  # noqa: BLE001
        _log.warning(
            "planner_park.state_read_failed", session_id=session_id[:14], error=str(e)[:200],
        )
        return ""
    state = str(((row or {}).get("state")) or "").strip().lower()
    return state if state in HALT_STATES else ""


# ─────────────────────────────────────────────────────────────────────
# Answer side (called from spec_orchestrator._route_session)
# ─────────────────────────────────────────────────────────────────────

def _mh_continuity(op: str, sid: str, detail: Optional[dict] = None) -> None:
    try:
        from v2 import memory_health as _mh  # noqa: PLC0415
        _mh.record("continuity", op, session_id=sid, detail=detail or {})
    except Exception as _swallowed:  # noqa: BLE001
        _log.debug("best_effort_swallowed", where="planner_park.py:491", error=type(_swallowed).__name__)
        pass


def _record_answer_ledger(sid: str, question: str, answer: str) -> None:
    """Close the clarification ledger row the question was recorded under
    (clarification_questions.answer stayed NULL for every planner answer, so
    'answered' was unmeasurable and the budget could not tell answered from
    ignored). Best-effort."""
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.execute(
                "UPDATE clarification_questions SET answer = %s, answered_at = now() "
                "WHERE id = (SELECT id FROM clarification_questions WHERE session_id = %s "
                "AND answered_at IS NULL ORDER BY (left(question, 120) = left(%s, 120)) DESC, "
                "asked_at DESC LIMIT 1)",
                (answer[:ANSWER_MAX_CHARS], sid, question or ""))
        _mh_continuity("clar_attach", sid)
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_park.answer_ledger_failed", session_id=sid[:14], error=type(e).__name__)


def _orphaned_question(spec_id: str, answered_mid: str, total: int = 0) -> Optional[dict]:
    """A milestone of this spec still marked awaiting_user_input with no answer
    (and not the one just answered) → a pending-question dict, else None."""
    if not spec_id:
        return None
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.execute(
                "SELECT m.id, m.todo_id, m.project_id, m.data, t.order_idx "
                "FROM milestones m JOIN todos t ON t.id = m.todo_id "
                "WHERE t.spec_id = %s AND m.id <> %s AND m.status = 'planning' "
                "AND COALESCE(m.data->>'awaiting_user_input','false') = 'true' "
                "AND COALESCE(m.data->>'ask_user_answer','') = '' "
                "AND COALESCE(m.data->>'ask_user_question','') <> '' "
                "ORDER BY t.order_idx NULLS LAST LIMIT 1", (spec_id, answered_mid or ""))
            row = cur.fetchone()
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_park.orphan_scan_failed", spec_id=spec_id[:16], error=type(e).__name__)
        return None
    if not row:
        return None
    d = row.get("data") if isinstance(row.get("data"), dict) else {}
    pname = ""
    try:
        from v2.orchestration import spec_pipeline as _sp  # noqa: PLC0415
        pname = str(((_sp._load_projects_json("projects") or {}).get(row.get("project_id")) or {}).get("name") or "")
    except Exception as _swallowed:  # noqa: BLE001
        _log.debug("best_effort_swallowed", where="planner_park.py:541", error=type(_swallowed).__name__)
        pname = ""
    return {"spec_id": spec_id, "milestone_id": str(row.get("id") or ""),
            "todo_id": str(row.get("todo_id") or ""), "todo_idx": int(row.get("order_idx") or 0),
            "project_id": str(row.get("project_id") or ""), "project_name": pname or "this project",
            "question": str(d.get("ask_user_question") or "")[:QUESTION_MAX_CHARS],
            "asked_at": _now_iso(), "prev_state": _DEFAULT_RESUME_STATE, "total": int(total or 0),
            "restored": True}


def _persist_answer(milestone_id: str, answer: str) -> bool:
    if not milestone_id:
        return False
    patch = {
        "ask_user_answer": answer[:ANSWER_MAX_CHARS],
        "ask_user_answered_at": _now_iso(),
        PARK_MARKER: False,
        "ask_user": False,
    }
    try:
        import db as _db  # noqa: PLC0415
        with _db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE milestones SET
                    data = COALESCE(data, '{}'::jsonb) || %s::jsonb,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (json.dumps(patch, ensure_ascii=False), milestone_id),
            )
        return True
    except Exception as e:  # noqa: BLE001
        _log.error(
            "planner_park.answer_persist_failed", milestone_id=milestone_id[:14],
            error=str(e)[:200],
        )
        return False


async def handle_planner_answer(
    orch: Any, session: dict, text: str, channel: str, chat_id: str,
) -> str:
    """Route one inbound message for a session parked on a planner question.

    Return contract matches ``_route_session``: a non-empty string is sent as
    the reply. ``orch`` is the SpecOrchestrator (for ``wa_send`` and
    ``_cancel_execution``)."""
    sid = str(session.get("id") or "")
    data = _session_data(session)
    pending = data.get(PENDING_KEY) or {}
    if not isinstance(pending, dict):
        pending = {}
    t = (text or "").strip()
    try:
        from v2.orchestration.action_dispatch import current_button_action  # noqa: PLC0415
        btn = current_button_action()
    except Exception as e:  # noqa: BLE001
        _log.warning("planner_park.button_action_read_failed", error=str(e)[:120])
        btn = None

    if is_cancel_strict(btn, t):
        try:
            orch._cancel_execution(session)
        except Exception as e:  # noqa: BLE001
            _log.error("planner_park.cancel_failed", session_id=sid[:14], error=str(e)[:200])
            return "⚠️ Couldn't cancel cleanly — please send ❌ again."
        _log.info("planner_park.cancelled_by_customer", session_id=sid[:14])
        return "❌ Cancelled. This task will not continue."

    question = str(pending.get("question") or "")
    if not t:
        return "❓ I'm still waiting for your answer" + (f":\n{question}" if question else ".")

    todo_idx = int(pending.get("todo_idx") or 0)
    milestone_id = str(pending.get("milestone_id") or "")
    project_name = str(pending.get("project_name") or "this project")
    resume_state = str(pending.get("prev_state") or _DEFAULT_RESUME_STATE)
    if resume_state not in _RESUMABLE_WORK_STATES:
        resume_state = _DEFAULT_RESUME_STATE

    _persist_answer(milestone_id, t)
    _record_answer_ledger(sid, question, t)
    # One question at a time: the next queued step's question (if any) becomes
    # the shown one and the session stays parked on it.
    nxt = _pop_next_question(sid)
    if not nxt:
        # A step still parked on a question that is neither shown nor queued
        # (lost — S-DZ9J82: todo 0's question vanished, both answers bound to
        # todo 1, todo 0 was restarted with no answer and failed) is surfaced
        # now instead of being silently resumed without its answer.
        nxt = _orphaned_question(str(data.get("spec_id") or pending.get("spec_id") or ""),
                                 milestone_id, total=int(pending.get("total") or 0))
        if nxt:
            try:
                import db as _db  # noqa: PLC0415
                with _db.get_cursor() as cur:
                    _locked_session_data(cur, sid)
                    _write_data(cur, sid, {PENDING_KEY: nxt})
            except Exception as e:  # noqa: BLE001
                _log.warning("planner_park.orphan_restore_failed", session_id=sid[:14], error=str(e)[:160])
                nxt = None
            else:
                _log.warning("planner_park.orphan_question_restored", session_id=sid[:14],
                             milestone_id=str(nxt.get("milestone_id") or "")[:14],
                             todo_idx=int(nxt.get("todo_idx") or 0))
                _mh_continuity("clar_attach", sid, detail={"orphan_restored": True})

    try:
        from v2.orchestration import session_manager as _sm  # noqa: PLC0415
        _sm.update(
            sid, state=(SPEC_AWAITING_PLANNER_ANSWER if nxt else resume_state),
            data={
                PENDING_KEY: nxt,
                "last_planner_answer": {
                    "milestone_id": milestone_id, "todo_idx": todo_idx,
                    "question": question[:QUESTION_MAX_CHARS],
                    "answer": t[:ANSWER_MAX_CHARS], "answered_at": _now_iso(),
                },
            },
        )
    except Exception as e:  # noqa: BLE001
        _log.error("planner_park.unpark_failed", session_id=sid[:14], error=str(e)[:200])
        return "⚠️ I couldn't record your answer (database error). Please send it again."

    spec_id = str(data.get("spec_id") or pending.get("spec_id") or "")
    try:
        from v2.orchestration import session_manager as _sm2  # noqa: PLC0415
        from v2.orchestration.spec_pipeline_v2 import _safe_kickoff_task  # noqa: PLC0415
        from v2.spec import get_spec  # noqa: PLC0415
        spec = get_spec(spec_id) if spec_id else None
        if not spec:
            raise RuntimeError(f"spec row missing for {spec_id[:16]!r}")
        fresh = _sm2.get_session_by_id(sid) or {**session, "state": resume_state}
        _safe_kickoff_task(
            session=fresh, spec=spec, idx=todo_idx, feedback="",
            wa_send=orch.wa_send, sid=sid, label=f"planner_answer_resume:{todo_idx}",
        )
    except Exception as e:  # noqa: BLE001
        _log.error(
            "planner_park.resume_failed", session_id=sid[:14], spec_id=spec_id[:16],
            todo_idx=todo_idx, error=str(e)[:200],
        )
        return _progress.resume_failed(_reader_lang(session))
    _log.info(
        "planner_park.resumed", session_id=sid[:14], spec_id=spec_id[:16],
        todo_idx=todo_idx, milestone_id=milestone_id[:14], answer_chars=len(t),
    )
    ack = _progress.replan_ack(project_name, todo_idx, _reader_lang(session))
    if nxt:
        _log.info("planner_park.next_question_shown", session_id=sid[:14],
                  todo_idx=int(nxt.get("todo_idx") or 0))
        return f"{ack}\n\n{question_text(nxt)}"
    return ack
