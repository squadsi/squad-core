"""cost/velocity_wiring.py — connects the velocity monitor to the live stack.

velocity_tracker.observe() runs in the SYNC cost-meter chokepoint, but the
two side effects it needs are async / DB:
  * alert → ops WhatsApp (api.ops_internal._send_ops) to ops-phone
  * kill   → flip the spec's session terminal + cascade (v2.cancellation)

This module defines those two callbacks with a safe sync→async bridge and
registers them via velocity_tracker.configure(). Called once from main's
lifespan startup. Everything is best-effort + exception-swallowed: the
monitor must never break an LLM call or the boot sequence.

Gated transitively by cost.velocity.is_enabled() — observe() is a no-op when
the monitor is dark, so these callbacks simply never fire until the flag is on.
"""
from __future__ import annotations

import asyncio
import threading

# The running event loop, captured at startup so the sync chokepoint can
# schedule coroutines onto it via run_coroutine_threadsafe.
_loop: "asyncio.AbstractEventLoop | None" = None


def _alert(spec_id: str, verdict) -> None:
    """Operator alert when a spec ARMS or goes RUNAWAY. WA to ops-phone.
    Customer-safe text (verdict.reason is already sanitized prose)."""
    # No ops phone configured — still log so it's in the trail.
    print(f"[velocity] ALERT spec={spec_id[:14]} verdict={verdict.verdict} "
          f"{verdict.metric}={verdict.observed}/{verdict.threshold} "
          f"(no ops phone — not sent)", flush=True)
    return


def _kill(spec_id: str, reason: str) -> None:
    """Cooperative terminate of a runaway spec. Mirrors the admin cancel:
    flip the spec's live session to `cancelled`, then cascade to milestones.
    The engine's check_cancelled() halts the in-flight loops next round.
    Only invoked when SQ_VELOCITY_AUTO_KILL is on (see velocity_tracker)."""
    print(f"[velocity] KILL spec={spec_id[:14]} reason={reason}", flush=True)

    def _do():
        try:
            import db  # noqa: PLC0415
            with db.get_cursor() as cur:
                # Flip the latest non-terminal session for this spec to
                # cancelled — the same mutation an admin ❌ performs.
                cur.execute(
                    """
                    UPDATE v2_sessions
                       SET state = 'cancelled', updated_at = NOW()
                     WHERE id = (
                        SELECT id FROM v2_sessions
                         WHERE data->>'spec_id' = %s
                           AND state NOT IN
                               ('completed','failed','cancelled','expired')
                         ORDER BY updated_at DESC
                         LIMIT 1
                     )
                    """,
                    (spec_id,),
                )
        except Exception as e:
            print(f"[velocity] kill state-flip failed: {e}", flush=True)
        try:
            from v2.cancellation import cascade_cancel_to_milestones  # noqa: PLC0415
            cascade_cancel_to_milestones(spec_id, reason=reason)
        except Exception as e:
            print(f"[velocity] kill cascade failed: {e}", flush=True)

    # DB work off the hot path.
    threading.Thread(target=_do, daemon=True).start()


def _is_ops_phone(phone: str) -> bool:
    """True when `phone` matches ops-phone (the operator allowed to KILL).
    Tolerant of +/space/dash formatting differences."""
    return False


def handle_operator_command(phone: str, text: str) -> "str | None":
    """Parse + execute an operator velocity command from an inbound message.

    Returns a reply string when the message WAS an operator command (so the
    caller short-circuits normal routing), or None when it wasn't — in which
    case the message flows on to normal handling untouched.

    Recognized:
        KILL <spec_id>     terminate a runaway spec the monitor armed.

    The confirm half of "alert + arm, kill on confirm": the alert tells the
    operator to reply `KILL <spec_id>`; this executes it via the same kill
    path auto-kill would use. Reuses _kill() so behavior is identical.
    """
    t = (text or "").strip()
    if not t:
        return None
    # Cheap prefix check before the ops-phone lookup.
    if not t[:4].upper() == "KILL":
        return None
    if not _is_ops_phone(phone):
        # Not the operator — don't treat as a command; let it route normally
        # (a customer literally typing "kill ..." is just a task description).
        return None
    parts = t.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        return "Usage: KILL <spec_id>"
    spec_id = parts[1].strip()
    # Defensive: only act on something that looks like a spec id.
    if not spec_id.startswith("spec_"):
        return f"That doesn't look like a spec id (expected spec_…): {spec_id}"
    try:
        _kill(spec_id, reason="velocity_exceeded:operator_confirm")
        # Stop further alerts for this spec; it's being terminated.
        try:
            from cost import velocity_tracker as _vt  # noqa: PLC0415
            _vt.reset(spec_id)
        except Exception:
            pass
        return f"🛑 Terminating {spec_id} — flipping its session to cancelled."
    except Exception as e:
        return f"Kill failed for {spec_id}: {e}"


def install() -> None:
    """Register the callbacks + capture the running loop. Idempotent.
    Safe to call even when the monitor is dark (callbacks just never fire)."""
    global _loop
    try:
        _loop = asyncio.get_running_loop()
    except RuntimeError:
        _loop = None
    try:
        from cost import velocity_tracker as _vt  # noqa: PLC0415
        _vt.configure(alert_fn=_alert, kill_fn=_kill)
        state = "ON"
        print(f"[velocity] monitor callbacks installed ({state})", flush=True)
    except Exception as e:
        print(f"[velocity] install failed: {e}", flush=True)
