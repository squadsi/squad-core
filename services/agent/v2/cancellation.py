"""v2/cancellation.py — cooperative cancellation for in-flight pipelines.

Customer hits ❌ (or admin runs `UPDATE v2_sessions SET state='cancelled'`)
and expects the agent to STOP. Pre-2026-05-16 there was no mechanism
for the in-flight asyncio tasks to learn about the cancellation: the
engine kept blasting through LLM rounds, the planner kept producing
plans, the executor kept opening PRs. The only thing the cancel did
was update one DB row.

This module provides the missing primitive:

  * `OperationCancelled` — distinct exception so callers can tell
    "user cancelled" from "we crashed".
  * `check_cancelled(session_id)` — cheap DB poll with a short
    per-process TTL cache so hot loops can call it every round
    without hammering Postgres. Raises `OperationCancelled` if the
    session has reached a terminal state (cancelled/failed/expired).
  * `cascade_cancel_to_milestones(spec_id)` — when a session moves
    to cancelled, mark every non-terminal milestone for its spec as
    cancelled too. Without this the milestones table lies about
    "still planning" forever.

Design notes:

  * Cache TTL is intentionally short (2 seconds). The hot loops call
    this once per LLM round (~10-60s), so the cache mostly serves the
    burst-of-tool-calls case within a round. A user pressing cancel
    will be seen within 2s of the next round boundary.

  * Reading the SESSION not the milestone — the customer cancels the
    SPEC (via the session). Milestones can transition to terminal for
    other reasons; only session-level terminal counts as cancel.

  * Treats `failed` + `expired` as cancellation triggers too. A session
    that was force-failed should also halt its in-flight tasks.
"""
from __future__ import annotations

import time
from typing import Optional


class OperationCancelled(RuntimeError):
    """Raised when the current operation's session is in a terminal
    state (cancelled/failed/expired). Distinct from CancelledError so
    callers can tell user-cancel from asyncio-cancel."""

    def __init__(self, session_id: str, state: str, why: str = ""):
        self.session_id = session_id
        self.state = state
        self.why = why
        msg = (
            f"session {session_id[:14]} reached terminal state {state!r}"
            + (f" — {why}" if why else "")
        )
        super().__init__(msg)


# Per-process cache of (session_id → (state, expires_at)). Cuts DB load
# on hot loops where the same session is polled many times per second.
_CACHE_TTL_S = 2.0
_state_cache: dict[str, tuple[str, float]] = {}

# Session states that should halt in-flight work. `cancelled` is the
# user-facing one; `failed`/`expired` cover admin force-close and TTL
# sweeps. `completed` is not here because reaching `completed` is
# itself the normal pipeline exit — checking again would be redundant.
TERMINAL_STATES_FOR_CANCEL: frozenset[str] = frozenset({
    "cancelled", "failed", "expired",
})


def get_session_state(session_id: str, *, force_refresh: bool = False) -> str:
    """Return the current session state, with a short TTL cache. Empty
    string on lookup failure (don't raise — caller is the one to
    decide what to do).

    ── 2026-05-18 (Phase E: E10) ──
    Pre-fix: one DB call, on failure returned "" — `check_cancelled`
    then treated "" as "not cancelled" and the in-flight LLM rounds
    kept burning Bedrock through a DB blip. Now: retry 2× with short
    backoff before falling through to "". `check_cancelled` still
    sees "" on full exhaustion, but the window where a transient
    glitch swallows a real cancel collapses from "any single blip"
    to "blip lasting ~1s across all 3 attempts".
    """
    if not session_id:
        return ""
    if not force_refresh:
        cached = _state_cache.get(session_id)
        if cached and cached[1] > time.time():
            return cached[0]
    last_err: Exception | None = None
    state = ""
    for _attempt in range(3):
        try:
            import db  # noqa: PLC0415
            with db.get_cursor() as cur:
                cur.execute(
                    "SELECT state FROM v2_sessions WHERE id = %s",
                    (session_id,),
                )
                row = cur.fetchone()
            state = (row.get("state") if row else "") or ""
            last_err = None
            break
        except Exception as e:
            last_err = e
            if _attempt < 2:
                time.sleep(0.2 * (_attempt + 1))  # 0.2s, 0.4s
                continue
    if last_err is not None:
        print(
            f"[cancel] state lookup exhausted 3 attempts for "
            f"{session_id[:14]}: {last_err}",
            flush=True,
        )
        # Don't cache lookup failures — try again next call.
        return ""
    _state_cache[session_id] = (state, time.time() + _CACHE_TTL_S)
    return state


# Per-spec state cache. Separate namespace from sessions so a spec_id
# that collides with a session_id (shouldn't happen, but defensive) is
# never confused.
_spec_state_cache: dict[str, tuple[str, float]] = {}


def get_spec_state(spec_id: str, *, force_refresh: bool = False) -> str:
    """Mirror of `get_session_state` but for the `specs` table.

    The session and spec state machines can diverge — most notably,
    when a sibling cascade marks `specs.state='failed'` the parent
    session can still hold 'spec_executing_parallel'. Callers that
    need a complete cancel-decision must poll BOTH. Returns empty
    string on lookup failure (don't raise).

    Live-observation 2026-05-25 (spec_9f2641d8c14a4bb7): executor on
    todo #0 kept burning rounds for ~1h after the spec went to
    'failed' because the cancel poll only read session.state — which
    was still 'spec_executing_parallel'. This helper closes that gap.
    """
    if not spec_id:
        return ""
    if not force_refresh:
        cached = _spec_state_cache.get(spec_id)
        if cached and cached[1] > time.time():
            return cached[0]
    last_err: Exception | None = None
    state = ""
    for _attempt in range(3):
        try:
            import db  # noqa: PLC0415
            with db.get_cursor() as cur:
                cur.execute("SELECT state FROM specs WHERE id = %s", (spec_id,))
                row = cur.fetchone()
            state = (row.get("state") if row else "") or ""
            last_err = None
            break
        except Exception as e:
            last_err = e
            if _attempt < 2:
                time.sleep(0.2 * (_attempt + 1))
                continue
    if last_err is not None:
        print(
            f"[cancel] spec-state lookup exhausted 3 attempts for "
            f"{spec_id[:14]}: {last_err}",
            flush=True,
        )
        return ""
    _spec_state_cache[spec_id] = (state, time.time() + _CACHE_TTL_S)
    return state


def check_cancelled(
    session_id: Optional[str], *, why: str = "", force_refresh: bool = False,
    spec_id: Optional[str] = None, tenant_id: Optional[str] = None,
) -> None:
    """Raise `OperationCancelled` if the session is in a terminal-
    cancel state OR if its per-spec cost cap has been exceeded.
    No-op if `session_id` is empty (admin/operator calls with no
    session context can pass "").

    `why` is a free-form tag for telemetry/logging — pass the call site
    name (e.g. `"pipeline_v2.kickoff"`, `"claude_runner.round"`) so logs
    show where the cancellation was first noticed.

    Set `force_refresh=True` at top-level entry points (kickoff, finalize)
    to bypass the cache; hot loops should leave it False.

    P2 #10 (2026-05-16): when `spec_id` + `tenant_id` are supplied,
    also poll `cost.meter.cap_status`. If `within_cap=False`, mark the
    session as failed with a clear cap-exceeded message and raise
    OperationCancelled. This bounds doomed-task spend: pre-flight (P0
    #1) catches infra issues at task start; this catches anything
    that escapes pre-flight and starts blowing through the per-tenant
    cap mid-flight. Combined ceiling is ~one LLM round past the cap.
    """
    if not session_id:
        return
    state = get_session_state(session_id, force_refresh=force_refresh)
    if state.lower() in TERMINAL_STATES_FOR_CANCEL:
        print(
            f"[cancel] HALTING — session={session_id[:14]} state={state!r} "
            f"({why or 'no tag'})",
            flush=True,
        )
        raise OperationCancelled(session_id, state, why=why)

    # ── Cost-cap gate ───────────────────────────────────────────────
    # Only fires when caller supplies spec_id + tenant_id. The cap
    # comes from `tenants.cost_cap_cents_per_spec`; tenants without a
    # cap configured are unbounded (no-op). Marks the session as
    # `state='failed'` so the standard cancel cascade halts every
    # other in-flight task on this session.
    if spec_id and tenant_id:
        try:
            from cost.meter import cap_status  # noqa: PLC0415
            _cs = cap_status(spec_id=spec_id, tenant_id=tenant_id)
            if (_cs.get("cap_cents") is not None
                    and not _cs.get("within_cap", True)):
                _used = int(_cs.get("used_cents") or 0)
                _cap = int(_cs.get("cap_cents") or 0)
                print(
                    f"[cancel] COST-CAP EXCEEDED — session={session_id[:14]} "
                    f"spec={spec_id[:14]} used=${_used / 100:.2f} "
                    f"cap=${_cap / 100:.2f} ({why or 'no tag'})",
                    flush=True,
                )
                # Mark the session failed so the standard cancel
                # cascade halts every other in-flight task for this
                # spec (LLM rounds, planner, executor).
                try:
                    import db  # noqa: PLC0415
                    with db.get_cursor() as cur:
                        cur.execute(
                            "UPDATE v2_sessions SET state='failed', "
                            "updated_at=NOW() WHERE id=%s "
                            "AND state NOT IN ('completed','failed','cancelled','expired')",
                            (session_id,),
                        )
                    cascade_cancel_to_milestones(
                        spec_id,
                        reason=f"cost_cap_exceeded:{_used}c/{_cap}c",
                    )
                except Exception as _mark_err:
                    print(
                        f"[cancel] cost-cap state update failed: {_mark_err}",
                        flush=True,
                    )
                invalidate_cache(session_id)
                raise OperationCancelled(
                    session_id, "failed",
                    why=f"cost_cap_exceeded ${_used / 100:.2f}/${_cap / 100:.2f}",
                )
        except OperationCancelled:
            raise
        except Exception as _cap_err:
            # Cap check is best-effort. Don't ever block live work
            # because the cap-status lookup crashed.
            print(
                f"[cancel] cap-status lookup failed (proceeding): "
                f"{_cap_err}",
                flush=True,
            )


def cascade_cancel_to_milestones(
    spec_id: str, *, reason: str = "", protect_parked: bool = True,
) -> int:
    """Mark every non-terminal milestone for `spec_id` as cancelled.
    Called when a session enters the cancelled state so the milestones
    table reflects ground truth instead of stale `planning`/`executing`
    rows. Returns the count of rows updated.

    2026-09-28 (founder invariant — only the customer or the zombie sweep may end
    a task): ``protect_parked`` (default True) EXCLUDES a milestone parked awaiting
    the customer's answer (``data.awaiting_user_input``) so an AUTOMATIC cascade
    (cost cap / velocity / cascade-abort / recovery) can never cancel a spec that
    is simply waiting for the human — that killed the spec and orphaned the answer.
    Only the customer's explicit ❌ (and an operator remove) pass
    ``protect_parked=False`` to cancel everything, parked included.

    The recovery agent's stranded-scan also filters on session state
    (`s.state NOT IN ('cancelled', ...)`), so without this cascade the
    milestone rows are technically orphaned — recovery won't pick them
    up, but the admin panel + cost rollups misreport them as in-flight.
    """
    if not spec_id:
        return 0
    # ── 2026-05-18 (Phase E: E9) ──
    # Pre-fix built the JSONB merge fragment via f-string:
    #   f'{{"cancel_reason": "{reason[:200]}"}}'
    # Any `"` / `\` / `}` in `reason` corrupted the JSON, the UPDATE
    # raised, and the bare `except Exception` below returned 0
    # silently — milestones stayed non-terminal forever for that spec,
    # admin panel + cost rollups misreported them as in-flight, and
    # the recovery sweep re-fired them. Use `psycopg2.extras.Json` so
    # `reason` is properly escaped by the driver.
    import json as _json
    try:
        from psycopg2.extras import Json as _PgJson  # noqa: PLC0415
    except Exception:
        _PgJson = None  # type: ignore[assignment]
    _cancel_blob: dict | str
    if _PgJson is not None:
        _cancel_blob = _PgJson({"cancel_reason": reason[:200]})
    else:
        # Fallback: encode via json.dumps so all metacharacters get
        # escaped. The DB will see a JSON-shaped string and `||`
        # will fail if not parseable — better than the f-string
        # injection vector.
        _cancel_blob = _json.dumps({"cancel_reason": reason[:200]})
    try:
        import db  # noqa: PLC0415
        with db.get_cursor() as cur:
            _parked_guard = (
                "\n                   AND COALESCE(data->>'awaiting_user_input', '') <> 'true'"
                if protect_parked else ""
            )
            cur.execute(
                """
                UPDATE milestones
                   SET status = 'cancelled',
                       updated_at = NOW(),
                       data = COALESCE(data, '{}'::jsonb)
                              || %s::jsonb
                 WHERE todo_id IN (SELECT id FROM todos WHERE spec_id = %s)
                   AND status NOT IN ('complete', 'failed', 'cancelled', 'skipped')"""
                + _parked_guard + "\n                ",
                (_cancel_blob, spec_id),
            )
            try:
                count = cur.rowcount or 0
            except Exception:
                count = 0
        if count:
            print(
                f"[cancel] cascade — {count} non-terminal milestone(s) "
                f"under spec={spec_id[:14]} marked cancelled "
                f"(reason={reason[:80]!r})",
                flush=True,
            )
        return count
    except Exception as e:
        print(
            f"[cancel] cascade failed for spec={spec_id[:14]}: {e}",
            flush=True,
        )
        return 0


def invalidate_cache(session_id: str = "") -> None:
    """Drop cached state for one session (or all if empty). Call this
    from the session-cancel path so the next `check_cancelled` sees
    the update without waiting 2 seconds."""
    if session_id:
        _state_cache.pop(session_id, None)
    else:
        _state_cache.clear()
