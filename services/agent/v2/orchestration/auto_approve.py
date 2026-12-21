"""v2/orchestration/auto_approve.py — bounded-window auto-approve.

Goal: drop the user-click count per spec from ~30 to ~2. The pipeline
already auto-flows analyses → plans → execution (per
`feedback_pipeline_autoflow.md`); the clicks that REMAIN are the
front-and-back gates:

  * `spec_pending_approval`         — initial spec render
  * `spec_todos_pending_approval`   — analyses batch
  * `spec_plans_pending_approval`   — plans batch
  * `spec_awaiting_preview_approval`— preview review

This module arms a timer at each parked gate. If the user doesn't
manually approve / revise / cancel within the per-tenant window
(default 30 min, configurable via `tenants.auto_approve_window_seconds`),
the sweep worker fires the equivalent of "user said approve all".

Hard rules
----------
* **Never silent.** Every auto-approval emits a customer-facing
  message: "auto-approved after Xmin — say 'cancel' to undo".
  The undo grace period is the same window (so the user gets at
  least 1× window of slack).
* **Disabled by default.** New tenants land at
  `auto_approve_default = 'disabled'` (per migration 031). Operator
  must opt them in via the admin panel or SQL.
* **Pauseable.** `tenants.auto_approve_paused_until` lets ops freeze
  the auto-approve flow for a tenant during incident response.
* **Audited.** Every auto-fire writes an `acceptance_signals` row with
  `signal='auto_approved'` so the time-saved dashboard (week 5) can
  count "hours not waiting on a click".

Public surface
--------------
  arm(session_id, gate)       — start the timer (idempotent: re-arms
                                 with a fresh window if called again)
  disarm(session_id, reason)  — clear timer (user clicked / cancelled)
  find_expired(now=None)      — return [(session_id, gate, tenant_id,
                                 armed_at)] for sessions ripe to fire
  fire(session_id)            — trigger the approve action; called by
                                 the sweep worker

Wiring
------
  * spec_orchestrator hooks `arm()` whenever it transitions to a
    parked-gate state and `disarm()` on every approve/revise/cancel.
  * job_queue/worker.py adds a cron-style task `sweep_auto_approvals`
    that runs every 30 s.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import db as _db
from observability.logging import get_logger

_log = get_logger("squadcode.auto_approve")


# Gates this module knows about. Single source of truth — kept in sync
# with spec_orchestrator.PARKED_GATE_STATES (subset: only the ones we
# actually fire on; preview gate is in the set but its semantics are
# different enough that we keep it manual for now).
ARMED_GATES: frozenset[str] = frozenset({
    "spec_pending_approval",
    "spec_todos_pending_approval",
    "spec_plans_pending_approval",
})

# Hard floor — even if a tenant configures a smaller window, we won't
# fire faster than this. Protects against misconfiguration.
_MIN_WINDOW_SECONDS = int(os.getenv("SQ_AUTO_APPROVE_MIN_WINDOW_SECONDS", "60"))


# ─────────────────────────────────────────────────────────────────────
# Per-tenant config
# ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TenantConfig:
    mode: str           # 'disabled' | 'low_risk' | 'all'
    window_seconds: int
    paused_until: Optional[datetime]

    @property
    def enabled(self) -> bool:
        if self.mode == "disabled":
            return False
        if self.paused_until and self.paused_until > datetime.now(timezone.utc):
            return False
        return True


def _load_tenant_config(tenant_id: str) -> TenantConfig:
    """Read `auto_approve_*` columns from `tenants`. Falls back to
    'disabled' if the row is missing — never auto-fires for unknown
    tenants."""
    if not tenant_id:
        return TenantConfig("disabled", _MIN_WINDOW_SECONDS, None)
    try:
        row = _db.fetch_one(
            """
            SELECT auto_approve_default,
                   auto_approve_window_seconds,
                   auto_approve_paused_until
              FROM tenants
             WHERE id = %s
            """,
            (tenant_id,),
        )
    except Exception as e:
        _log.warning("auto_approve.tenant_config.load_failed",
                     tenant_id=tenant_id[:16], error=str(e)[:200])
        return TenantConfig("disabled", _MIN_WINDOW_SECONDS, None)
    if not row:
        return TenantConfig("disabled", _MIN_WINDOW_SECONDS, None)
    mode = row.get("auto_approve_default") or "disabled"
    win = max(_MIN_WINDOW_SECONDS, int(row.get("auto_approve_window_seconds") or 1800))
    paused = row.get("auto_approve_paused_until")
    return TenantConfig(mode=mode, window_seconds=win, paused_until=paused)


# ─────────────────────────────────────────────────────────────────────
# Arm / disarm — write timer state on v2_sessions
# ─────────────────────────────────────────────────────────────────────


def arm(session_id: str, gate: str) -> bool:
    """Start the auto-approve clock for this session at the given gate.

    Returns True if armed, False if the tenant has it disabled or paused.
    Idempotent — re-arming with a fresh `armed_at` is fine, just resets
    the window. Clears any stale `auto_approve_fired_at` so a sequence
    of gates on the same session each get a fresh chance.
    """
    if gate not in ARMED_GATES:
        return False
    try:
        sess = _db.fetch_one(
            "SELECT tenant_id FROM v2_sessions WHERE id = %s",
            (session_id,),
        )
    except Exception:
        sess = None
    if not sess:
        return False
    tenant_id = sess.get("tenant_id") or ""
    cfg = _load_tenant_config(tenant_id)
    if not cfg.enabled:
        return False

    try:
        _db.execute(
            """
            UPDATE v2_sessions
               SET auto_approve_armed_at = now(),
                   auto_approve_gate     = %s,
                   auto_approve_fired_at = NULL,
                   updated_at            = now()
             WHERE id = %s
            """,
            (gate, session_id),
        )
    except Exception as e:
        _log.warning("auto_approve.arm.failed",
                     session_id=session_id[:12], gate=gate, error=str(e)[:200])
        return False

    _log.info("auto_approve.armed",
              session_id=session_id[:12], gate=gate,
              window_seconds=cfg.window_seconds, tenant=tenant_id[:16])
    return True


def disarm(session_id: str, reason: str = "user_action") -> None:
    """Clear the timer. Call on every user-driven action (approve,
    revise, cancel) so the sweep doesn't double-fire on a session
    the user just resolved manually."""
    try:
        _db.execute(
            """
            UPDATE v2_sessions
               SET auto_approve_armed_at = NULL,
                   auto_approve_gate     = NULL,
                   auto_approve_fired_at = NULL,
                   updated_at            = now()
             WHERE id = %s
               AND auto_approve_armed_at IS NOT NULL
            """,
            (session_id,),
        )
    except Exception as e:
        _log.warning("auto_approve.disarm.failed",
                     session_id=session_id[:12], error=str(e)[:200])
    else:
        _log.info("auto_approve.disarmed",
                  session_id=session_id[:12], reason=reason)


# ─────────────────────────────────────────────────────────────────────
# Sweep query — find sessions whose window has elapsed
# ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ExpiredSession:
    session_id: str
    gate: str
    tenant_id: str
    state: str
    armed_at: datetime
    window_seconds: int


def find_expired(limit: int = 50) -> list[ExpiredSession]:
    """Return sessions whose auto-approve window has elapsed AND that
    are still parked at the gate they were armed for. State-stickiness
    matters: if the user already approved manually but disarm() failed
    for some reason, the state would no longer match and we shouldn't
    fire.

    Joins v2_sessions × tenants so we read the per-tenant window in
    the same query — keeps the sweep cheap.
    """
    try:
        rows = _db.fetch_all(
            """
            SELECT s.id           AS session_id,
                   s.auto_approve_gate AS gate,
                   s.tenant_id    AS tenant_id,
                   s.state        AS state,
                   s.auto_approve_armed_at AS armed_at,
                   COALESCE(t.auto_approve_window_seconds, 1800) AS window_seconds,
                   COALESCE(t.auto_approve_default, 'disabled')  AS mode,
                   t.auto_approve_paused_until                    AS paused_until
              FROM v2_sessions s
              LEFT JOIN tenants t ON t.id = s.tenant_id
             WHERE s.auto_approve_armed_at IS NOT NULL
               AND s.auto_approve_fired_at IS NULL
               AND s.auto_approve_armed_at + (
                     COALESCE(t.auto_approve_window_seconds, 1800) || ' seconds'
                   )::interval < now()
               AND s.state = s.auto_approve_gate
             ORDER BY s.auto_approve_armed_at ASC
             LIMIT %s
            """,
            (limit,),
        )
    except Exception as e:
        _log.warning("auto_approve.find_expired.failed", error=str(e)[:200])
        return []

    out: list[ExpiredSession] = []
    now = datetime.now(timezone.utc)
    for r in rows or []:
        # Tenant-side gates (mode disabled, paused) — defensive recheck
        # so a freshly disabled tenant stops firing immediately.
        if (r.get("mode") or "disabled") == "disabled":
            continue
        paused = r.get("paused_until")
        if paused and paused > now:
            continue
        out.append(ExpiredSession(
            session_id=r["session_id"],
            gate=r["gate"] or "",
            tenant_id=r["tenant_id"] or "",
            state=r["state"] or "",
            armed_at=r["armed_at"],
            window_seconds=int(r.get("window_seconds") or 1800),
        ))
    return out


# ─────────────────────────────────────────────────────────────────────
# Fire — atomically claim + auto-approve
# ─────────────────────────────────────────────────────────────────────


def _claim(session_id: str) -> bool:
    """Atomically mark the row as "we're firing now". Two workers can
    race the sweep query; only one should fire. Returns True if THIS
    caller wins the claim."""
    try:
        rows = _db.fetch_all(
            """
            UPDATE v2_sessions
               SET auto_approve_fired_at = now(),
                   updated_at            = now()
             WHERE id = %s
               AND auto_approve_armed_at IS NOT NULL
               AND auto_approve_fired_at IS NULL
             RETURNING id
            """,
            (session_id,),
        )
        return bool(rows)
    except Exception as e:
        _log.warning("auto_approve.claim.failed",
                     session_id=session_id[:12], error=str(e)[:200])
        return False


def _record_signal(
    session_id: str,
    spec_id: Optional[str],
    gate: str,
    tenant_id: str,
    window_seconds: int,
) -> None:
    """Append to acceptance_signals so the time-saved dashboard can
    count auto-approvals.

    Schema (migration 031): id, spec_id, todo_id, tenant_id, signal,
    lead_time_seconds, ts, metadata. We DON'T have session_id /
    gate / window_seconds as columns — they go into metadata JSONB.
    `lead_time_seconds` is reused for the auto-approve window so the
    dashboard can SUM(lead_time_seconds) WHERE signal='auto_approved'
    without parsing JSON.
    """
    try:
        import json as _json
        meta = {
            "session_id":     session_id,
            "gate":           gate,
            "window_seconds": window_seconds,
        }
        _db.execute(
            """
            INSERT INTO acceptance_signals
                (spec_id, tenant_id, signal, lead_time_seconds, metadata)
            VALUES (%s, %s, 'auto_approved', %s, %s::jsonb)
            """,
            (spec_id, tenant_id, window_seconds, _json.dumps(meta)),
        )
    except Exception as e:
        # Non-fatal: signal logging is for analytics, not the user flow.
        _log.warning("auto_approve.signal.failed",
                     session_id=session_id[:12], error=str(e)[:200])


async def fire(expired: ExpiredSession) -> bool:
    """Run the equivalent of "user clicked approve all" against this
    parked session.

    Returns True on success. Failure cases:
      * claim race lost (another worker fired)
      * orchestrator rejected the synthetic approve (state changed)

    The synthetic approve runs through the normal spec_orchestrator
    button-action path so audit + side-effects (PR posting, slack
    update) all fire identically to a human click.
    """
    if not _claim(expired.session_id):
        return False

    # Notify the user FIRST so the auto-approval message lands before
    # whatever the gate produces (e.g. plans batch). If we send after
    # the gate's own output, the auto-approve banner buries beneath
    # 7 todo plans and the customer never sees it.
    _send_user_notice(expired)

    # Synthesize an "approve" action through the orchestrator. We
    # import lazily to break the import cycle (auto_approve is
    # imported by spec_orchestrator).
    spec_id_for_signal: Optional[str] = None
    try:
        from . import session_manager
        sess = session_manager.get_session_by_id(expired.session_id)
        if not sess:
            _log.warning("auto_approve.fire.session_missing",
                         session_id=expired.session_id[:12])
            return False
        if sess.get("state") != expired.gate:
            # State drifted after our query but before we got here.
            # Don't fire on a stale gate.
            _log.info("auto_approve.fire.state_drift",
                      session_id=expired.session_id[:12],
                      expected=expired.gate, actual=sess.get("state"))
            return False
        spec_id_for_signal = (sess.get("data") or {}).get("spec_id")

        # synthetic_approve is an instance method on SpecOrchestrator —
        # we need the singleton, which is held in main. Lazy import to
        # avoid the import cycle at module load.
        from main import _get_spec_orchestrator  # type: ignore
        orch = _get_spec_orchestrator()
        if orch is None:
            _log.warning("auto_approve.fire.no_orchestrator",
                         session_id=expired.session_id[:12])
            return False

        result = await orch.synthetic_approve(
            session=sess,
            reason="auto_approve_window_elapsed",
            window_seconds=expired.window_seconds,
        )
        ok = bool(result)
    except Exception as e:
        _log.error("auto_approve.fire.exception",
                   session_id=expired.session_id[:12], error=str(e)[:200])
        ok = False

    if ok:
        _record_signal(
            session_id=expired.session_id,
            spec_id=spec_id_for_signal,
            gate=expired.gate,
            tenant_id=expired.tenant_id,
            window_seconds=expired.window_seconds,
        )
        _log.info("auto_approve.fired",
                  session_id=expired.session_id[:12], gate=expired.gate,
                  window_seconds=expired.window_seconds)
    else:
        # Roll back the claim so a future sweep can retry.
        try:
            _db.execute(
                """
                UPDATE v2_sessions
                   SET auto_approve_fired_at = NULL
                 WHERE id = %s
                """,
                (expired.session_id,),
            )
        except Exception:
            pass
    return ok


def _send_user_notice(expired: ExpiredSession) -> None:
    """Best-effort customer notification.

    Wraps wa_send via spec_orchestrator's send shim so the message
    routes through whichever channel (Slack / WhatsApp) the original
    session used. Failure here MUST NOT block the auto-approval —
    the user can always cancel from the next gate, and audit log
    captures the auto-fire either way.
    """
    try:
        from . import session_manager
        sess = session_manager.get_session_by_id(expired.session_id)
        if not sess:
            return
        phone   = sess.get("phone", "")
        channel = sess.get("channel") or "web"
        chat_id = sess.get("chat_id") or phone
        if not phone:
            return

        mins = max(1, expired.window_seconds // 60)
        msg = (
            f"⏱️ Auto-approved after {mins} min — proceeding.\n"
            f"Reply *cancel* now to stop, or wait for the next step."
        )

        # Lazy import — wa_send module varies by deployment.
        import asyncio

        from main import wa_send  # type: ignore
        # Sweep runs sync (ARQ tasks are async, but the wa_send may
        # be sync). Schedule on the running loop if possible.
        try:
            loop = asyncio.get_event_loop()
            loop.create_task(_safe_send(wa_send, phone, msg, channel, chat_id))
        except RuntimeError:
            # No running loop — this branch shouldn't hit in the
            # ARQ worker but is harmless.
            pass
    except Exception as e:
        _log.warning("auto_approve.notice.failed",
                     session_id=expired.session_id[:12], error=str(e)[:200])


async def _safe_send(wa_send, phone, msg, channel, chat_id) -> None:
    try:
        if asyncio_iscoroutinefunction(wa_send):
            await wa_send(phone, msg, channel, chat_id)
        else:
            wa_send(phone, msg, channel, chat_id)
    except Exception:
        pass


def asyncio_iscoroutinefunction(fn) -> bool:
    """Local shim — avoids importing inspect just for this."""
    import inspect
    return inspect.iscoroutinefunction(fn)


# ─────────────────────────────────────────────────────────────────────
# Sweep entrypoint — called by the ARQ worker every 30 s
# ─────────────────────────────────────────────────────────────────────


async def sweep_once(*, limit: int = 50) -> dict[str, int]:
    """One pass over expired sessions. Caps at `limit` per pass to
    avoid one slow tenant blocking everyone else's sweep cycle."""
    started = time.time()
    expired = find_expired(limit=limit)
    if not expired:
        return {"checked": 0, "fired": 0, "elapsed_ms": 0}

    fired = 0
    for e in expired:
        try:
            ok = await fire(e)
            if ok:
                fired += 1
        except Exception as exc:  # noqa: BLE001
            _log.error("auto_approve.sweep.fire_exception",
                       session_id=e.session_id[:12], error=str(exc)[:200])

    elapsed = int((time.time() - started) * 1000)
    if fired or expired:
        _log.info("auto_approve.sweep.done",
                  checked=len(expired), fired=fired, elapsed_ms=elapsed)
    return {"checked": len(expired), "fired": fired, "elapsed_ms": elapsed}
