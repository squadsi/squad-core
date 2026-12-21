"""security/decision_actor.py — WHO is changing an owner decision (2026-10-29,
Phase 6 / item 19 of the Acme Funnels fix plan).

What went wrong: on 10-28 21:24 ops replayed Alex's ✅ on check-in #213 "as his
user" from a shell (actions.click(user_id=<Alex>)), and on 10-29 04:09 /
06:00 ops superseded his open questions #239–#243 with raw SQL and re-dispatched
the steps. Nobody asked him.

The rule now:
  * an owner decision is answered / approved / rejected / closed ONLY by the
    owner's own channel event (a Slack / Telegram / WhatsApp / portal request
    handled by the running service);
  * ops (or any internal code) may close one only with an OWNER-SIGNED ticket
    (security/owner_override.py) recorded in audit_log;
  * a user's action is never replayed "as the user" — from a shell, a script
    or a one-off process the click / command handlers refuse.

How it is enforced:
  * current() is the actor of this call:
      owner:<user_id>:<channel>  inside as_owner(...) (the dispatcher, a card
                                 click, the portal decide / control endpoints)
      ops:<ticket>               inside ops_ticket(...)
      system                     anything else in a SERVICE process (main /
                                 worker called mark_service) — ticks, sweeps
      ''                         a shell / script / one-off process (no actor)
  * db_rls.ShadowCursor stamps it (SELECT set_config('squad.actor', …, true),
    transaction-local) right before every UPDATE that touches decision_log;
  * the DB trigger sq_decision_guard (alembic 105) refuses a status change of a
    PROPOSED decision unless: owner:… → yes; ops:<ticket> → only when the
    owner approved that ticket for that decision and it hasn't expired;
    system → only a withdraw (superseded / stale) of a NON-question decision
    (a plan draft replaced by a newer one) — never an answer (active /
    rejected) and never anything on an owner's question (source 'question:%');
    no actor → never. Every allowed change is written to audit_log
    (decision.status_change, actor).

decision-guard report (registry) makes the SERVICE's 'system' actor
'system:report' — the trigger then lets a would-be-refused system change
through and records decision.guard_would_block instead. Shells / scripts are
ALWAYS enforced. Default: enforce.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Optional

_OWNER: ContextVar[str] = ContextVar("squad_decision_owner", default="")
_TICKET: ContextVar[str] = ContextVar("squad_decision_ops_ticket", default="")
_SERVICE: dict = {"role": ""}


class ReplayRefused(RuntimeError):
    """A user's action was attempted outside the user's own channel event."""


def mark_service(role: str) -> None:
    """Called once at start-up by the long-running service processes (the API
    lifespan, the worker). A shell / script never calls it."""
    _SERVICE["role"] = str(role or "service")


def service_role() -> str:
    return _SERVICE.get("role") or ""


def in_service() -> bool:
    return bool(service_role())


def current() -> str:
    """The actor stamped on decision_log updates (see module doc)."""
    owner = _OWNER.get()
    if owner:
        return owner
    t = _TICKET.get()
    if t:
        return f"ops:{t}"
    if in_service():
        return "system"
    return ""


def owner_user() -> str:
    """The user id of the owner whose channel event is being handled ('' none)."""
    o = _OWNER.get()
    return o.split(":", 2)[1] if o.startswith("owner:") else ""


def _clean(s: str, n: int) -> str:
    return "".join(c for c in str(s or "") if c.isalnum() or c in "_-")[:n]


@contextmanager
def as_owner(user_id: str, channel: str = ""):
    """The block runs as user_id's OWN channel event. Raises ReplayRefused
    outside a service process: a shell or script replaying a user's press."""
    uid = _clean(user_id, 80)
    if not uid:
        raise ReplayRefused("no user")
    if not in_service():
        raise ReplayRefused(f"replay of {uid}'s action outside the user's own channel event")
    tok = _OWNER.set(f"owner:{uid}:{_clean(channel, 20)}")
    try:
        yield
    finally:
        _OWNER.reset(tok)


def bind_request_owner(user_id: str, channel: str = "portal") -> None:
    """An authenticated portal request IS the user's own channel event: the
    rest of the request (its task / thread context only) runs as that user.
    No reset needed — every HTTP request runs in its own context copy."""
    uid = _clean(user_id, 80)
    if not uid:
        return
    if not in_service():
        raise ReplayRefused(f"replay of {uid}'s request outside the running service")
    _OWNER.set(f"owner:{uid}:{_clean(channel, 20)}")


@contextmanager
def ops_ticket(ticket_id: str):
    """Ops work under an owner-approved ticket (security/owner_override.py).
    The DB checks the ticket per decision; nothing is checked here."""
    t = _clean(ticket_id, 40)
    if not t:
        raise ValueError("ticket id required")
    tok = _TICKET.set(t)
    try:
        yield
    finally:
        _TICKET.reset(tok)


def stamp(cur, actor: Optional[str] = None) -> None:
    """Transaction-local squad.actor on this cursor. Uses the base cursor's
    execute so the stamp itself is never re-inspected."""
    a = current() if actor is None else actor
    base = getattr(cur, "_sq_base_execute", None)
    q, p = "SELECT set_config('squad.actor', %s, true)", (a,)
    if base is not None:
        base(q, p)
    else:
        cur.execute(q, p)


def heartbeat() -> bool:
    """Arm the DB guard: the 'no actor' refusal applies while this row is < 15
    min old (alembic 105). Called by the running service every 5 min."""
    try:
        import db  # noqa: PLC0415
        db.execute("INSERT INTO sq_guard_heartbeat (id, seen_at, process) VALUES (1, now(), %s) "
                   "ON CONFLICT (id) DO UPDATE SET seen_at = now(), process = EXCLUDED.process",
                   (service_role() or "service",))
        return True
    except Exception as e:  # noqa: BLE001 — before alembic 105 the table doesn't exist
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger(__name__).info("decision_guard_heartbeat_failed", error=str(e)[:160])
        return False


def schedule_heartbeat(every_s: float = 300.0) -> None:
    """From the API lifespan. Never raises."""
    import asyncio  # noqa: PLC0415

    async def _loop():
        while True:
            await asyncio.to_thread(heartbeat)
            await asyncio.sleep(every_s)
    try:
        asyncio.get_running_loop().create_task(_loop())
    except RuntimeError as e:
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger(__name__).info("decision_guard_heartbeat_no_loop", error=str(e)[:120])


def touches_decision_status(query) -> bool:
    """Cheap test: an UPDATE statement on decision_log."""
    if isinstance(query, (bytes, bytearray)):
        query = query.decode("utf-8", "replace")
    if not isinstance(query, str) or "decision_log" not in query:
        return False
    return "UPDATE" in query.upper()


def audit_replay_refused(*, tenant_id: str, user_id: str, what: str, channel: str = "") -> None:
    """A refused replay is itself recorded (for whom, what). Never raises."""
    try:
        from security import audit  # noqa: PLC0415
        audit.record("decision.replay_refused", tenant_id=tenant_id, actor="no-channel-event",
                     target=str(user_id or "")[:120],
                     details={"what": str(what or "")[:200], "channel": channel,
                              "process": service_role() or "shell"},
                     channel=channel or "none", status="refused")
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger(__name__).warning("decision_replay_audit_failed", error=str(e)[:200])
