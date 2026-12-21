"""clarification/state.py — DB persistence for the clarification flow.

Two surfaces:
  - `clarification_questions` table: one row per question asked
    (so we have an audit trail and can compute "rounds_to_settle"
    distribution per tenant later)
  - `v2_sessions.clarification_round` integer column: tracks how many
    rounds this session has gone through. Set to 0 once the gate
    decides 'proceed' so spec gen knows there's nothing to wait for.

A "clarification session" is a regular `v2_sessions` row in state
'awaiting_clarification' — the spec hasn't been generated yet, but the
agent has the user's original message + accumulated answers stored in
`data->>'original_text'` and `data->>'clarification_history'`.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Optional

import db
from observability.logging import get_logger

_log = get_logger("squadcode.clarification.state")

# Default TTL: 24h after asking, the question is stale; spec is abandoned.
_QUESTION_TTL_HOURS = 24


# ── Pending-clarification session lookup ─────────────────────────────────

def get_pending_clarification(phone: str, tenant_id: str) -> Optional[dict]:
    """Return the active 'awaiting_clarification' session for this phone +
    tenant, if any."""
    from v2.session_isolation import clar_filter  # this thread's question only
    xf, xp = clar_filter()
    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"""
                SELECT id, phone, tenant_id, workspace_id, project_id,
                       state, channel, chat_id, clarification_round,
                       data, created_at, updated_at
                  FROM v2_sessions
                 WHERE phone = %s AND tenant_id = %s
                   AND state = 'awaiting_clarification'
                   AND (expires_at IS NULL OR expires_at > now()){xf}
                 ORDER BY updated_at DESC
                 LIMIT 1
                """,
                (phone, tenant_id, *xp),
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:  # noqa: BLE001
        print(f"[clarification.state] get_pending failed: {e}", flush=True)
        return None


def recent_question_count(phone: str, tenant_id: str, within_minutes: int) -> int:
    """How many clarification questions this phone+tenant has already been
    asked across ALL sessions in the last `within_minutes`.

    The per-session round cap bounds ONE clarification; it does NOT bound a
    user who gets re-clarified across SEQUENTIAL sessions (each fresh message
    opens a new `clar_` session asking more questions). This cumulative count
    is what the conversation budget in the gate reads to stop interrogating a
    user who has already answered enough. Fail-OPEN (returns 0 on any error)
    so a DB hiccup never silently suppresses legitimate clarification."""
    try:
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT count(*)::int AS n
                  FROM clarification_questions q
                  JOIN v2_sessions s ON s.id = q.session_id
                 WHERE s.phone = %s AND s.tenant_id = %s
                   AND q.asked_at > now() - (%s || ' minutes')::interval
                """,
                (phone, tenant_id, int(within_minutes)),
            )
            row = cur.fetchone()
            return int(row["n"]) if row and row.get("n") is not None else 0
    except Exception as e:  # noqa: BLE001
        _log.warning("clarification.recent_count_failed", error=type(e).__name__)
        return 0


def record_planner_question(session_id: str, question: str) -> None:
    """Record a PLANNER-emitted clarification (the per-todo `park_and_ask` path,
    asked DURING execution) into clarification_questions.

    Pre-fix, only the cold-intake gate recorded its questions; the planner's
    per-todo `ask_user` questions were never recorded, so (a) they were invisible
    in the clarification ledger, and (b) `recent_question_count` — and therefore
    the #602 per-conversation budget — was BLIND to them, so the planner could
    re-ask without bound. Prod spec_e4a920d5 (Example trainer English-name) spun
    66 planning rounds re-asking the same thing in Arabic (the English-regex
    self-serve/redundant guards never caught it). Recording here lets the budget
    finally see planner asks. round_number = running max+1 so intake + planner
    rounds share one honest counter. Best-effort; never raises."""
    if not (session_id and (question or "").strip()):
        return
    try:
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT COALESCE(MAX(round_number), 0) + 1 AS r "
                "FROM clarification_questions WHERE session_id = %s",
                (session_id,),
            )
            row = cur.fetchone()
            rnd = int(row["r"]) if row and row.get("r") is not None else 1
            # clarification_questions has CHECK (round_number BETWEEN 1 AND 3)
            # (migration 031). The budget counts ROWS not rounds (intake already
            # inserts N questions all at round 1), and round_number is audit-only,
            # so clamp to 3 — beyond that, keep recording at round 3 so the count
            # (and therefore the conversation budget) KEEPS RISING instead of the
            # INSERT silently violating the CHECK and the loop surviving.
            rnd = min(max(rnd, 1), 3)
            cur.execute(
                """
                INSERT INTO clarification_questions (
                    session_id, round_number, question, asked_at
                ) VALUES (%s, %s, %s, now())
                """,
                (session_id, rnd, question[:1000]),
            )
    except Exception as e:  # noqa: BLE001
        _log.warning("clarification.record_planner_q_failed", error=type(e).__name__)


def planner_asks_exhausted(phone: str, tenant_id: str) -> tuple[bool, int, int]:
    """Whether this conversation has already hit the clarification budget — the
    loop-breaker for the per-todo planner `park_and_ask` path, which (unlike the
    cold gate) had NO cap at all. Reuses the #602 per-conversation budget
    (`clarification_conversation_budget` / `clarification_budget_window_min`
    feature flags). Returns (exhausted, asked_in_window, budget). Fail-OPEN: any
    error → (False, 0, budget) so a DB/flag hiccup never blocks a legitimate
    question (same doctrine as recent_question_count)."""
    try:
        from flags import get as _flag_get  # noqa: PLC0415
        budget = int(_flag_get("clarification_conversation_budget",
                               tenant_id=tenant_id, default="4") or 4)
        window = int(_flag_get("clarification_budget_window_min",
                               tenant_id=tenant_id, default="120") or 120)
    except Exception as e:  # noqa: BLE001
        _log.warning("clarification.budget_flags_failed", error=type(e).__name__)
        budget, window = 4, 120
    # Clamp like the cold gate (clarification/gate.py): a misconfigured 0/negative
    # budget must NEVER fail-closed and block every clarification fleet-wide.
    budget = max(1, min(20, budget))
    window = max(1, min(1440, window))
    asked = recent_question_count(phone, tenant_id, window)
    return (asked >= budget, asked, budget)


# ── Create / advance a clarification session ────────────────────────────

def _seed_text(original_text: str, tenant_id: str = "") -> str:
    """The session's first user message. It used to be cut at 500 chars for the panel title, and the spec request
    is anchored on it (v2/request_scope.spec_request_for) — Alex's 1730-char request was planned from its first 499
    chars (spec_6c22aa7fa587461c). spec-request-full on: the whole request (8000 cap); off: 500."""
    try:
        from v2.request_scope import _full_on  # noqa: PLC0415
        cap = 8000 if _full_on(tenant_id) else 500
    except Exception as e:  # noqa: BLE001 — never block opening a clarification
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.clarification").debug("clarification.seed_cap_flag_failed", error=type(e).__name__)
        cap = 500
    return (original_text or "")[:cap]


def open_clarification(
    *,
    phone: str,
    tenant_id: str,
    workspace_id: str,
    channel: str,
    chat_id: str,
    original_text: str,
    questions: list[str],
    confidence: float,
    project_id: Optional[str] = None,
) -> str:
    """Create a new v2_sessions row in 'awaiting_clarification' state and
    record the questions. Returns the session id."""
    import secrets as _secrets
    sid = f"clar_{_secrets.token_hex(8)}"
    expires = datetime.utcnow() + timedelta(hours=_QUESTION_TTL_HOURS)

    data = {
        "original_text": original_text,
        "clarification_history": [
            {"round": 1, "questions": questions, "answer": None},
        ],
    }

    superseded_ids: list = []
    from v2.session_isolation import clar_filter  # another thread's open question is not superseded
    xf, xp = clar_filter()
    try:
        with db.get_cursor() as cur:
            # ── Supersede rule (incident 2026-07-02) ─────────────────
            # One user had 3 sessions open at once: a NEW clarification
            # opened while an older one still sat 'awaiting_clarification'.
            # A new clarification for the same phone+tenant SUPERSEDES any
            # prior one still waiting for answers — scoped STRICTLY to the
            # clarify-family state so a clar_ session whose spec already
            # progressed to generation/execution is never touched.
            cur.execute(
                f"""
                UPDATE v2_sessions
                   SET state = 'cancelled', updated_at = now()
                 WHERE phone = %s AND tenant_id = %s
                   AND id LIKE 'clar\\_%%'
                   AND state = 'awaiting_clarification'{xf}
                 RETURNING id
                """,
                (phone, tenant_id, *xp),
            )
            superseded_ids = [r["id"] for r in (cur.fetchall() or [])]
            if superseded_ids:
                print(f"[clarification.state] superseded "
                      f"{len(superseded_ids)} stale clarification(s) for "
                      f"…{phone[-6:]}: {[s[:12] for s in superseded_ids]}",
                      flush=True)
            # Seed the customer's original request as the first message —
            # the panel titles a session from its first user message, so a
            # bare clar_ row rendered as "Untitled task" (founder 2026-07-03:
            # a clarifying question must never look like a NEW task).
            _seed_msgs = json.dumps([{
                "role": "user", "text": _seed_text(original_text, tenant_id),
                "ts": datetime.utcnow().isoformat(),
            }])
            cur.execute(
                """
                INSERT INTO v2_sessions (
                    id, phone, tenant_id, workspace_id, project_id,
                    state, channel, chat_id, clarification_round,
                    data, expires_at, messages
                ) VALUES (
                    %s, %s, %s, %s, %s,
                    'awaiting_clarification', %s, %s, 1,
                    %s::jsonb, %s, %s::jsonb
                )
                """,
                (sid, phone, tenant_id, workspace_id, project_id,
                 channel, chat_id,
                 json.dumps(data), expires, _seed_msgs),
            )
            for q in questions:
                cur.execute(
                    """
                    INSERT INTO clarification_questions (
                        session_id, round_number, question,
                        confidence_before, ttl_at
                    ) VALUES (%s, 1, %s, %s, %s)
                    """,
                    (sid, q[:1000], float(confidence), expires),
                )
    except Exception as e:  # noqa: BLE001
        print(f"[clarification.state] open failed: {e}", flush=True)
    # The question replies under the customer's ORIGINAL message (anchor
    # write-once; the answer's spec session inherits it).
    from v2.request_anchor import stamp_session
    stamp_session({"id": sid, "channel": channel, "chat_id": chat_id, "data": {}})
    # A superseded clarification is a LEGITIMATE planner question the customer
    # never answered (they resent instead). Stamp it — AFTER the txn above
    # committed — so the ledger sees `clarification_unanswered` (not the `unknown`
    # blind spot) and the customer gets an honest message. record() never raises
    # and no-ops when telemetry is off, so no guard/print is needed here.
    if superseded_ids:
        from observability import pipeline_events as _pe_cu  # noqa: PLC0415
        for _sid in superseded_ids:
            _pe_cu.record(
                kind="failure_cause", ok=False,
                spec_id=_sid or None, session_id=_sid or None,
                tenant_id=tenant_id or None, stage="clarification",
                detail={"cause": "clarification_unanswered"})
    return sid


def record_answer_and_advance(
    *,
    session: dict,
    answer: str,
    next_questions: Optional[list[str]],
    new_confidence: float,
) -> None:
    """Mark the latest unanswered round's questions as answered, and (if
    next_questions is non-empty) record a new round."""
    sid = session["id"]
    cur_round = int(session.get("clarification_round") or 1)
    next_round = cur_round + 1 if next_questions else cur_round

    data = session.get("data") or {}
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            data = {}
    history = data.get("clarification_history") or []

    # Mark the most recent round's answer
    if history:
        history[-1]["answer"] = answer
        history[-1]["confidence_after"] = float(new_confidence)
    if next_questions:
        history.append({
            "round": next_round,
            "questions": next_questions,
            "answer": None,
            "confidence_before": float(new_confidence),
        })
    data["clarification_history"] = history

    try:
        with db.get_cursor() as cur:
            # Update prior answered question rows with the answer text
            cur.execute(
                """
                UPDATE clarification_questions
                   SET answer = %s,
                       answered_at = now(),
                       confidence_after = %s
                 WHERE session_id = %s AND round_number = %s
                   AND answered_at IS NULL
                """,
                (answer[:1000], float(new_confidence), sid, cur_round),
            )

            if next_questions:
                expires = datetime.utcnow() + timedelta(hours=_QUESTION_TTL_HOURS)
                cur.execute(
                    """
                    UPDATE v2_sessions
                       SET clarification_round = %s,
                           data = %s::jsonb,
                           expires_at = %s,
                           updated_at = now()
                     WHERE id = %s
                    """,
                    (next_round, json.dumps(data), expires, sid),
                )
                for q in next_questions:
                    cur.execute(
                        """
                        INSERT INTO clarification_questions (
                            session_id, round_number, question,
                            confidence_before, ttl_at
                        ) VALUES (%s, %s, %s, %s, %s)
                        """,
                        (sid, next_round, q[:1000], float(new_confidence), expires),
                    )
            else:
                # Mark session as no-longer-pending; caller will advance
                # to spec_generating state separately.
                cur.execute(
                    """
                    UPDATE v2_sessions
                       SET clarification_round = 0,
                           data = %s::jsonb,
                           updated_at = now()
                     WHERE id = %s
                    """,
                    (json.dumps(data), sid),
                )
    except Exception as e:  # noqa: BLE001
        print(f"[clarification.state] record_answer failed: {e}", flush=True)


def consume_clarified_text(session: dict) -> str:
    """Return the original message + all answers concatenated, ready for
    handing off to spec generation. The caller is responsible for
    transitioning the session out of 'awaiting_clarification'."""
    data = session.get("data") or {}
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            data = {}
    parts: list[str] = []
    original = (data.get("original_text") or "").strip()
    if original:
        parts.append(original)
    for entry in data.get("clarification_history") or []:
        ans = (entry.get("answer") or "").strip()
        qs = entry.get("questions") or []
        if ans and qs:
            # Pair every question with the answer turn so the spec gen
            # has the dialog rather than just a wall of text.
            for q in qs:
                parts.append(f"\n— {q}\n  → {ans}")
    return "\n\n".join(parts)


def abandon(session_id: str, reason: str = "") -> None:
    """Mark a clarification session abandoned. Called when user opts out
    or TTL expires."""
    try:
        with db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE v2_sessions
                   SET state = 'cancelled',
                       cancel_reason = %s,
                       updated_at = now()
                 WHERE id = %s
                """,
                (reason[:500] or "clarification_abandoned", session_id),
            )
    except Exception as e:  # noqa: BLE001
        print(f"[clarification.state] abandon failed: {e}", flush=True)


def transition_to_spec_gen(session_id: str) -> None:
    """Move a clarified session out of 'awaiting_clarification' so spec
    gen can claim it. Caller already extracted clarified text."""
    try:
        with db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE v2_sessions
                   SET state = 'active',
                       clarification_round = 0,
                       updated_at = now()
                 WHERE id = %s
                """,
                (session_id,),
            )
    except Exception as e:  # noqa: BLE001
        print(f"[clarification.state] transition failed: {e}", flush=True)
