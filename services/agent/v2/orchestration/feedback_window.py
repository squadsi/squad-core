"""
v2/orchestration/feedback_window.py — durable 7-second debounce for
user intents during the spec approval confirmation phase.

Pattern (per user design 2026-04-20):

  1. User sends `📝 Revise 2` (or `Revise 2`, etc.) during
     spec_pending_approval. Orchestrator parses it with
     user_intent.parse_user_intent and opens a window:

        open_window(session_id, intent={
            "action": "revise",
            "scope":  "points",
            "points": [2],
            "feedback": ""
        }, ttl_seconds=7)

  2. Every subsequent user message while the window is open:
       - If message parses as ✅ → close window, execute immediately
       - If message parses as ❌ → discard window, clear state
       - Otherwise → append text to the window's feedback buffer AND
         extend fire_at by ttl_seconds

  3. Once `now >= fire_at` with no new input, the sweep loop (tied
     into recovery_agent) fires the buffered intent: action, scope,
     points, feedback.

Durability: windows are stored on v2_sessions.data.pending_intent.
Session.data merges atomically (migration d30f17c fix), so the
write survives a container restart. A sweep-loop task runs every
2s inside the recovery agent and fires any window whose fire_at
has passed, even if it was opened by a prior container instance
that died.

Important: this module owns the STATE (session.data.pending_intent)
and the SWEEP TRIGGER. It does NOT own the business logic of what
"execute intent" means — that's spec_orchestrator's job. The sweep
loop fires a callback the orchestrator registers at module boot.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from typing import Optional

import db
from v2.orchestration import session_manager

DEFAULT_TTL_SECONDS = 7.0

# Revise-with-no-feedback cannot fire: there's nothing to revise against.
# The user clicked the button but hasn't typed yet. We wait up to
# REVISE_INPUT_MAX_WAIT_SECONDS for the first character of feedback,
# extending fire_at each sweep. If that hard cap elapses with an empty
# buffer, the window is cancelled and the user is told.
REVISE_INPUT_MAX_WAIT_SECONDS = 120.0


@dataclass
class PendingIntent:
    """Shape serialized into session.data.pending_intent."""
    action: str                       # "approve" | "revise" | "cancel"
    scope: str                        # "all" | "points"
    points: list[int]                 # 1-indexed, empty when scope="all"
    feedback_buffer: str              # concatenation of all trailing text
    opened_at: float                  # epoch seconds
    fire_at: float                    # epoch seconds — when the window closes
    phase: str = "confirming"         # "confirming" | "firing" | "fired"
    explicit: bool = False            # True = the user EXPLICITLY invoked revise
                                      # (📝 button / keyword), not a plain message
                                      # auto-classified as feedback. Only an
                                      # explicit revise-with-note auto-fires; an
                                      # inferred one still waits for ✅ (guards the
                                      # 2026-09-03 'plain msg → wiped plan' case).

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "PendingIntent":
        return cls(
            action=(d.get("action") or ""),
            scope=(d.get("scope") or "all"),
            points=list(d.get("points") or []),
            feedback_buffer=(d.get("feedback_buffer") or ""),
            opened_at=float(d.get("opened_at") or 0),
            fire_at=float(d.get("fire_at") or 0),
            phase=(d.get("phase") or "confirming"),
            explicit=bool(d.get("explicit", False)),
        )


# ─────────────────────────────────────────────────────────────────────
# Window lifecycle — store, append, close
# ─────────────────────────────────────────────────────────────────────


def open_window(
    session_id: str,
    *,
    action: str,
    scope: str = "all",
    points: Optional[list[int]] = None,
    initial_feedback: str = "",
    ttl_seconds: float = DEFAULT_TTL_SECONDS,
    allow_overwrite_firing: bool = False,
    explicit: bool = False,
) -> PendingIntent:
    """Start a new window for this session.

    Bug #52: pre-fix this overwrote any prior pending_intent unconditionally.
    A concurrent button click during a window in `phase=firing` would
    clobber the in-flight fire's state. Now we refuse to overwrite a
    window that's actively firing unless `allow_overwrite_firing=True`.
    A confirming-phase window IS still replaced (that's the legitimate
    'user changed their mind' case)."""
    now = time.time()
    pi = PendingIntent(
        action=action,
        scope=scope,
        points=list(points or []),
        feedback_buffer=(initial_feedback or ""),
        opened_at=now,
        fire_at=now + max(1.0, ttl_seconds),
        phase="confirming",
        explicit=bool(explicit),
    )
    if not allow_overwrite_firing:
        existing = get_window(session_id)
        if existing is not None and existing.phase == "firing":
            print(
                f"[feedback_window] open_window REFUSED on session "
                f"{session_id[:8]} — existing window is firing; "
                f"caller must wait or pass allow_overwrite_firing=True",
                flush=True,
            )
            return existing
    session_manager.update(session_id, data={"pending_intent": pi.to_json()})
    return pi


def get_window(session_id: str) -> Optional[PendingIntent]:
    """Fetch the session's current pending_intent, or None."""
    sess = db.get_v2_session_by_id(session_id)
    if not sess:
        return None
    data = sess.get("data") or {}
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            return None
    pi = (data or {}).get("pending_intent")
    if not pi or not isinstance(pi, dict):
        return None
    try:
        return PendingIntent.from_dict(pi)
    except Exception:
        return None


def is_window_open(session_id: str) -> bool:
    pi = get_window(session_id)
    if not pi:
        return False
    return pi.phase == "confirming"


def append_feedback(
    session_id: str,
    text: str,
    *,
    extend_by: float = DEFAULT_TTL_SECONDS,
) -> Optional[PendingIntent]:
    """Extend the window by `extend_by` seconds and append text to
    the feedback buffer. No-op if no window is open."""
    pi = get_window(session_id)
    if not pi or pi.phase != "confirming":
        return None
    text = (text or "").strip()
    if text:
        pi.feedback_buffer = (
            f"{pi.feedback_buffer}\n{text}".strip() if pi.feedback_buffer else text
        )
    pi.fire_at = time.time() + max(1.0, extend_by)
    session_manager.update(session_id, data={"pending_intent": pi.to_json()})
    return pi


def close_window(session_id: str) -> None:
    """Clear pending_intent entirely. Called after firing or on
    explicit cancel/back.

    BUG (post-#10 deep-merge fix, 2026-04-27): pre-fix this called
    `session_manager.update(sid, data={"pending_intent": {}})` and
    relied on shallow OVERWRITE semantics to clobber the existing
    pending_intent. After bug #10 made `data` updates deep-merge,
    `_deep_merge_dicts({...firing window...}, {})` returns the
    original dict unchanged → window NEVER actually closed → next
    open_window blocked forever by my bug #52 firing-guard.
    Symptom: user's ✅ classified correctly, then `open_window REFUSED`
    log, session stuck in spec_*_pending_confirmation.
    Fix: bypass the JSON merge path entirely with a direct SQL
    `data - 'pending_intent'` to remove the key cleanly.
    """
    try:
        import db as _db
        with _db.get_cursor() as _cur:
            _cur.execute(
                "UPDATE v2_sessions "
                "SET data = COALESCE(data, '{}'::jsonb) - 'pending_intent', "
                "    updated_at = NOW() "
                "WHERE id = %s",
                (session_id,),
            )
    except Exception as _e:
        # Last-ditch: try the merge path with None instead of {}.
        # Deep-merge replaces dict→non-dict, so this works.
        print(f"[feedback_window] close_window SQL failed: {_e} — falling back", flush=True)
        try:
            session_manager.update(session_id, data={"pending_intent": None})
        except Exception as _e2:
            print(f"[feedback_window] close_window fallback also failed: {_e2}", flush=True)


# A window whose phase has been "firing" for longer than
# STALE_FIRING_SECONDS is treated as a crashed attempt. The next
# mark_firing call resets it to "confirming" and claims it fresh.
# Prevents the silent-stuck pattern from 2026-04-20 session
# 6d59022d where _fire_pending_intent mark_firing'd, started
# execution, and then aborted somewhere (a script-level asyncio
# lifecycle cut off the spawned task), leaving phase=firing forever
# and every subsequent sweep bailing on "already firing".
# Bug #15: 30s was too short under heavy load — the prior fire worker may
# still be inside _fire_pending_intent (e.g. mid-LLM call) when another
# worker reclaims the "stale" window. Bumped to 600s by default and
# env-tunable; the legitimate reclaim case is "container crashed" which
# has no urgency to be detected in 30s — recovery sweep heals slow cases.
STALE_FIRING_SECONDS = float(os.getenv("FEEDBACK_WINDOW_STALE_FIRING_S", "600"))


def mark_firing(session_id: str) -> Optional[PendingIntent]:
    """Atomically claim a window for firing.

    Uses a single conditional UPDATE in Postgres so concurrent workers
    (uvicorn --workers 3 runs 3 sweep loops) cannot all claim the same
    window. Only the row whose pending_intent.phase actually transitions
    from 'confirming' → 'firing' (or stale 'firing' → 'firing' after
    STALE_FIRING_SECONDS) returns a RETURNING payload; every other
    racing worker gets an empty row and returns None.

    Returns the claimed pi on success. None when someone else is live-
    firing the same window or the window vanished.
    """
    now_ts = time.time()
    stale_cutoff = now_ts - STALE_FIRING_SECONDS

    sql = """
    UPDATE v2_sessions
    SET data = jsonb_set(
            jsonb_set(
                COALESCE(data, '{}'::jsonb),
                '{pending_intent,phase}',
                '"firing"'::jsonb
            ),
            '{pending_intent,fire_at}',
            to_jsonb(%s::float)
        ),
        updated_at = NOW()
    WHERE id = %s
      AND data ? 'pending_intent'
      AND (
        data->'pending_intent'->>'phase' = 'confirming'
        OR (
          data->'pending_intent'->>'phase' = 'firing'
          AND COALESCE((data->'pending_intent'->>'fire_at')::float, 0) < %s
        )
      )
    RETURNING data->'pending_intent' AS pending_intent,
              (
                data->'pending_intent'->>'phase' = 'firing'
                AND COALESCE((data->'pending_intent'->>'fire_at')::float, 0) < %s
              ) AS was_stale
    """

    try:
        with db.get_cursor() as cur:
            cur.execute(sql, (now_ts, session_id, stale_cutoff, stale_cutoff))
            row = cur.fetchone()
    except Exception as e:
        print(f"[feedback_window] mark_firing SQL failed: {e}", flush=True)
        return None

    if not row:
        return None

    pi_raw = row.get("pending_intent") or {}
    if isinstance(pi_raw, str):
        try:
            pi_raw = json.loads(pi_raw)
        except Exception:
            return None
    try:
        pi = PendingIntent.from_dict(pi_raw)
    except Exception:
        return None
    # Mirror the write we just committed.
    pi.phase = "firing"
    pi.fire_at = now_ts

    if row.get("was_stale"):
        print(
            f"[feedback_window] stale firing reclaimed for session "
            f"{session_id[:8]}",
            flush=True,
        )

    return pi


# ─────────────────────────────────────────────────────────────────────
# Sweep — find expired windows across all sessions
# ─────────────────────────────────────────────────────────────────────


def sweep_expired_windows(now: Optional[float] = None) -> list[dict]:
    """Return a list of {session_id, pending_intent} for every
    session whose window has passed fire_at and is still phase=
    confirming. Caller (recovery_agent) invokes the dispatch
    callback for each. Writes are caller's responsibility — this
    sweep is pure-read."""
    if now is None:
        now = time.time()
    expired: list[dict] = []
    try:
        with db.get_cursor() as cur:
            # Only sessions plausibly in spec flow — cheap prefilter.
            cur.execute(
                """
                SELECT id, data, phone, channel, chat_id
                FROM v2_sessions
                WHERE state IN (
                    'spec_pending_approval',
                    'spec_pending_confirmation',
                    'spec_todos_pending_approval',
                    'spec_todos_pending_confirmation',
                    'spec_plans_pending_approval',
                    'spec_plans_pending_confirmation'
                )
                  AND data ? 'pending_intent'
                """,
            )
            rows = cur.fetchall() or []
    except Exception as e:
        print(f"[feedback_window] sweep query failed: {e}", flush=True)
        return expired

    for row in rows:
        data = row.get("data") or {}
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except Exception:
                continue
        pi_raw = (data or {}).get("pending_intent")
        if not pi_raw or not isinstance(pi_raw, dict):
            continue
        try:
            pi = PendingIntent.from_dict(pi_raw)
        except Exception:
            continue
        if pi.phase != "confirming":
            continue
        if pi.fire_at <= now:
            expired.append({
                "session_id": row["id"],
                "phone": row["phone"],
                "channel": row["channel"],
                "chat_id": row["chat_id"],
                "pending_intent": pi,
            })
    return expired


async def fire_expired_windows() -> int:
    """Sweep + dispatch any windows whose fire_at has passed.

    For each expired window:
      - Mark phase=firing (atomic — blocks a concurrent sweep from
        double-firing the same window).
      - Call spec_orchestrator._fire_pending_intent to execute the
        buffered intent.

    Returns the number of windows fired. Designed to run from a
    long-lived background task; caller determines cadence.
    """
    expired = sweep_expired_windows()
    if not expired:
        return 0

    # Bug #25: pre-fix this `from main import` ran 60×/min/worker (sweep
    # cadence is 1s). Now we cache the resolved orchestrator after first
    # successful import. The factory _get_spec_orchestrator itself is
    # idempotent, so calling it once and caching is safe.
    global _CACHED_SPEC_ORCH_GETTER
    try:
        getter = _CACHED_SPEC_ORCH_GETTER
    except NameError:
        getter = None
    if getter is None:
        try:
            from main import _get_spec_orchestrator as _g
            globals()["_CACHED_SPEC_ORCH_GETTER"] = _g
            getter = _g
        except Exception as _imp_err:
            print(f"[feedback_window] orchestrator import failed: {_imp_err}", flush=True)
            return 0
    orch = getter()
    if orch is None:
        return 0

    fired = 0
    for item in expired:
        sid = item["session_id"]
        sess = db.get_v2_session_by_id(sid)
        if not sess:
            # Session vanished — clear the window orphan.
            close_window(sid)
            continue

        pi_item: PendingIntent = item["pending_intent"]

        # ── SAFETY [2026-09-03]: a REVISE never auto-fires on silence. ──────────
        # Regenerating a spec is DESTRUCTIVE — it discards accepted work and burns
        # billed minutes — so it must be EXPLICITLY confirmed. The old 7s auto-fire
        # regenerated a customer's whole plan the moment they went quiet (a plain
        # message read as "revise all" → 7s silence → wiped). Now ANY revise window
        # at expiry — WITH or WITHOUT a typed note — is kept OPEN, waiting for the
        # user's ✅ (immediate fire in _handle_confirmation) or ❌ Cancel. Silence
        # changes NOTHING. Only `approve` still auto-confirms (opt-in, non-destructive
        # "proceed" debounce). The legacy note-less drop stays behind
        # auto-kill-enabled, for the empty-feedback case only.
        if pi_item.action == "revise":
            has_fb = bool((pi_item.feedback_buffer or "").strip())
            # An EXPLICIT revise (📝 button / keyword) WITH a typed note is a
            # complete, unambiguous instruction. The debounce (fire_at) has now
            # elapsed with no new input, so FIRE it — fall through to the dispatch
            # below. Requiring a REDUNDANT ✅ after the user already clicked 📝 and
            # typed exactly what to change left revises hung in silence forever
            # (2026-09-15 spec_0b713c82: '📝' + 'هذا خطأ فرونت' → no response ever).
            # The 2026-09-03 safety (never regenerate on SILENCE) still fully holds
            # for the two cases it was written for:
            #   (a) a NOTE-LESS revise (nothing to revise against), and
            #   (b) an INFERRED revise — a plain message auto-classified as feedback
            #       (the destructive 'plain msg read as revise-all → wiped a good
            #       plan' incident). Those still wait for an explicit ✅.
            if not (has_fb and pi_item.explicit):
                age = time.time() - float(pi_item.opened_at or 0)
                if (not has_fb) and age >= REVISE_INPUT_MAX_WAIT_SECONDS:
                    # Legacy: drop a NOTE-LESS revise after the wait cap (claim-guarded so
                    # concurrent sweeps don't both notify).
                    if mark_firing(sid) is None:
                        continue
                    close_window(sid)
                    try:
                        from v2.orchestration import session_manager as _sm
                        _sm.update(sid, state="spec_pending_approval")
                    except Exception:
                        pass
                    try:
                        from main import _get_spec_orchestrator
                        _orch = _get_spec_orchestrator()
                        if _orch is not None:
                            await _orch.wa_send(
                                sess.get("phone", ""),
                                "No changes received — nothing was changed. Send ✅ to approve, 📝 to make changes, or ❌ to cancel when you're ready.",
                                sess.get("channel", "web") or "web",
                                sess.get("chat_id", sess.get("phone", "")) or "",
                            )
                    except Exception as _err:
                        print(f"[feedback_window] revise-timeout notice failed for {sid[:8]}: {_err}", flush=True)
                    continue
                # Otherwise (note-less, or an INFERRED note): keep the window OPEN
                # and wait for an EXPLICIT ✅ — never regenerate on silence.
                pi_item.fire_at = time.time() + DEFAULT_TTL_SECONDS
                session_manager.update(sid, data={"pending_intent": pi_item.to_json()})
                continue

        try:
            # Route to the correct gate's fire handler based on
            # session.state. Before this, the sweep ALWAYS called
            # _fire_pending_intent (the SPEC gate) — so a ✅ on the
            # analyses/plans batch gate triggered _start_execution,
            # which re-ran the analyzer from scratch and looped the
            # user (2026-04-21 session spec_37a2b03d4: user saw
            # "Analyzing 1 todo..." 5× for the same todo). The
            # dispatcher lives on the orchestrator so each gate owns
            # its own fire semantics without this file growing stage
            # logic.
            reply = await orch.fire_window_for_state(
                sess,
                sess.get("tenant_id", "") or "",
                sess.get("workspace_id", "") or "",
                sess.get("channel", "web") or "web",
                sess.get("chat_id", sess.get("phone", "")) or "",
            )
            # If _fire_pending_intent returned a string, deliver it.
            if reply:
                try:
                    await orch.wa_send(
                        sess.get("phone", ""),
                        reply,
                        sess.get("channel", "web") or "web",
                        sess.get("chat_id", sess.get("phone", "")) or "",
                    )
                except Exception as _send_err:
                    print(
                        f"[feedback_window] fire-reply send failed for "
                        f"{sid[:8]}: {_send_err}",
                        flush=True,
                    )
            fired += 1
        except Exception as e:
            print(
                f"[feedback_window] fire failed for {sid[:8]}: "
                f"{type(e).__name__}: {str(e)[:200]}",
                flush=True,
            )
            # Clear the orphan window so it doesn't loop.
            close_window(sid)

    return fired


__all__ = [
    "PendingIntent",
    "DEFAULT_TTL_SECONDS",
    "open_window",
    "get_window",
    "is_window_open",
    "append_feedback",
    "close_window",
    "mark_firing",
    "sweep_expired_windows",
    "fire_expired_windows",
]
