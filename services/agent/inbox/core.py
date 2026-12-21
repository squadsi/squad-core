"""inbox/core.py — durable inbound inbox: admit → run → replay.

Why (Sabaa, 2026-10-25): Slack was acked 200 before anything durable existed
(an in-memory task did the work), so a restart between the ack and the work
lost the user's message for good. Now every inbound delivery is written with
ONE INSERT before the ack and the work runs under a ticket:

  admit()  INSERT … ON CONFLICT DO NOTHING (provider, dedupe_key). A conflict
           is a duplicate delivery → ack, skip. DB down → fail-open: the
           ticket is "untracked" and the work runs live exactly as before.
  run()    claim (received → processing, atomic across uvicorn workers),
           first replay any OLDER unfinished row of the same chat (ordering),
           then the work under a heartbeat (claimed_at refreshed every 60 s
           so a long handler is never mistaken for a dead one) → done | failed.
  handoff  a chat message is marked done the moment /message has written its
           own WAL row (inbound_messages owns it from then on) — see
           inbox.ingress.wal_written — so the two logs never both replay it.
  replay   replay_once() (boot + every INBOX_LOOP_S): rows never claimed for
           INBOX_REPLAY_AFTER_S, or whose claim went stale (INBOX_STALE_S),
           younger than INBOX_MAX_AGE_S, are re-run through the handler
           registered for (provider, kind), oldest first. Older rows expire to
           failed. Payloads are Fernet-encrypted and dropped once finished.


"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import os
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from observability.logging import get_logger

from .store import PgStore

log = get_logger("inbox")

STORE: Any = PgStore()
Handler = Callable[[dict, "Ticket"], Awaitable[None]]
_HANDLERS: dict[tuple[str, str], Handler] = {}
_BG: set = set()
_REPLAYING: contextvars.ContextVar = contextvars.ContextVar("inbox_replaying", default=None)
CURRENT: contextvars.ContextVar = contextvars.ContextVar("inbox_ticket", default=None)
_HANDOFF_WAIT_S = 60.0
_STRIP_KEYS = ("token",)          # Slack verification token — never needed for replay


def _env_int(name: str, default: int, floor: int) -> int:
    try:
        return max(int(os.getenv(name, str(default))), floor)
    except ValueError:
        log.warning("inbox.bad_env_int", name=name)
        return default


def cfg() -> dict:
    return {
        "after": _env_int("INBOX_REPLAY_AFTER_S", 30, 5),     # never-claimed grace
        "stale": _env_int("INBOX_STALE_S", 180, 60),          # dead-claim threshold (> 3 heartbeats)
        "max_age": _env_int("INBOX_MAX_AGE_S", 1800, 300),    # older → failed 'expired'
        "attempts": _env_int("INBOX_MAX_ATTEMPTS", 3, 1),
        "heartbeat": _env_int("INBOX_HEARTBEAT_S", 60, 5),
    }


def enabled() -> bool:
    return True


# ── metrics (best-effort; never block the ack on them) ────────────────────

try:
    from prometheus_client import Counter, Gauge
    _EVENTS = Counter("squadcode_inbox_events_total", "Durable inbox events by outcome",
                      ["provider", "kind", "outcome"])
    _BACKLOG = Gauge("squadcode_inbox_backlog", "Unfinished inbox rows older than 2 min",
                     ["provider"])
except Exception as _m_err:  # noqa: BLE001 — duplicate registration on reload
    log.warning("inbox.metrics_unavailable", error=str(_m_err)[:120])
    _EVENTS = _BACKLOG = None


def metric(provider: str, kind: str, outcome: str) -> None:
    if _EVENTS is None:
        return
    try:
        _EVENTS.labels(provider=provider, kind=kind, outcome=outcome).inc()
    except Exception as e:  # noqa: BLE001
        log.warning("inbox.metric_failed", error=str(e)[:120])


def set_backlog(provider: str, n: int) -> None:
    if _BACKLOG is None:
        return
    try:
        _BACKLOG.labels(provider=provider).set(n)
    except Exception as e:  # noqa: BLE001
        log.warning("inbox.metric_failed", error=str(e)[:120])


# ── helpers ───────────────────────────────────────────────────────────────

def chat_key(*parts: Any) -> str:
    """Opaque per-chat ordering key (no raw user / channel ids stored)."""
    raw = ":".join(str(p or "") for p in parts)
    return hashlib.sha256(raw.encode()).hexdigest()[:24] if raw.strip(":") else ""


def seal(payload: Any) -> str | None:
    """Encrypted JSON for the payload column, or None (→ the row is a dedupe
    marker only, never replayed) when no server key is configured."""
    if payload is None:
        return None
    if isinstance(payload, dict):
        payload = {k: v for k, v in payload.items() if k not in _STRIP_KEYS}
    try:
        from security import secret_box  # noqa: PLC0415
        return secret_box.encrypt(json.dumps(payload, separators=(",", ":"), default=str))
    except Exception as e:  # noqa: BLE001 — SecretBoxUnavailable / bad payload
        log.warning("inbox.seal_failed", error=type(e).__name__)
        return None


def unseal(value: str | None) -> dict | None:
    if not value:
        return None
    try:
        from security import secret_box  # noqa: PLC0415
        plain = secret_box.decrypt(value)
        return json.loads(plain) if plain else None
    except Exception as e:  # noqa: BLE001
        log.warning("inbox.unseal_failed", error=type(e).__name__)
        return None


def register(provider: str, kind: str, handler: Handler) -> None:
    _HANDLERS[(provider, kind)] = handler


def replaying() -> bool:
    """True inside a replayed handler (side effects that already happened on
    the first try — e.g. an instant click ack — may be skipped)."""
    return _REPLAYING.get() is not None


async def _db(fn, *a, **kw):
    return await asyncio.to_thread(fn, *a, **kw)


# ── tickets ───────────────────────────────────────────────────────────────

@dataclass
class Ticket:
    provider: str
    kind: str
    key: str = ""
    chat: str = ""
    id: int | None = None          # None = untracked (fail-open / disabled)
    duplicate: bool = False
    busy: bool = False             # conflict with an unfinished, live row
    claimed: bool = False
    finished: bool = False
    handed: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def tracked(self) -> bool:
        return self.id is not None

    def done_sync(self) -> None:
        if self.id is None or self.finished:
            return
        self.finished = True
        try:
            if STORE.done(self.id):
                metric(self.provider, self.kind, "done")
        except Exception as e:  # noqa: BLE001 — a lost 'done' only means a later
            # replay finds a claimed row; its heartbeat stopped → replay re-runs it
            log.warning("inbox.done_failed", id=self.id, error=str(e)[:160])

    def fail_sync(self, error: str) -> None:
        if self.id is None or self.finished:
            return
        self.finished = True
        try:
            STORE.fail(self.id, error)
            metric(self.provider, self.kind, "failed")
        except Exception as e:  # noqa: BLE001
            log.warning("inbox.fail_failed", id=self.id, error=str(e)[:160])

    async def done(self) -> None:
        await _db(self.done_sync)


def handoff_id() -> int | None:
    """Called right before a handler passes the message on to /message: the
    row id to send along (/message marks the row done once its WAL row
    exists), and the signal that lets an ordered replay move to the next row
    of the chat while this one keeps running."""
    t = CURRENT.get()
    if t is None:
        return None
    t.handed.set()
    return t.id


def _new_ticket(provider: str, kind: str, key: str, chat: str) -> Ticket:
    return Ticket(provider=provider, kind=kind, key=key, chat=chat)


def admit_sync(provider: str, kind: str, key: str, *, tenant_ref: str = "", chat: str = "",
               payload: Any = None, status: str = "received",
               takeover: bool = False) -> Ticket:
    """ONE INSERT. Never raises. takeover=True (sender-owned redelivery, e.g.
    the whatsapp service spool): a conflict with a STALE unfinished row
    claims it; with a live one → busy (the sender retries later)."""
    t = _new_ticket(provider, kind, key, chat)
    if not key:
        key = t.key = f"nokey:{os.urandom(12).hex()}"
    c = cfg()
    try:
        rid = STORE.insert(provider, kind, key, tenant_ref, chat, seal(payload), status)
        if rid is not None:
            t.id = rid
            t.claimed = status == "processing"
            metric(provider, kind, "received")
            return t
        if takeover:
            row = STORE.lookup(provider, key, c["stale"]) or {}
            if row.get("status") in ("received", "processing") and (
                    row.get("status") == "received" or row.get("stale")):
                if STORE.claim(int(row["id"]), c["stale"], c["attempts"] + 1):
                    t.id, t.claimed = int(row["id"]), True
                    metric(provider, kind, "taken_over")
                    log.info("inbox.taken_over", provider=provider, kind=kind, id=t.id)
                    return t
            if row.get("status") in ("received", "processing"):
                t.busy = True
                metric(provider, kind, "busy")
                return t
        t.duplicate = True
        metric(provider, kind, "duplicate")
        log.info("inbox.duplicate", provider=provider, kind=kind, key=key[:80])
    except Exception as e:  # noqa: BLE001 — fail-open: process live, untracked
        metric(provider, kind, "store_error")
        log.warning("inbox.admit_failed_processing_live", provider=provider, kind=kind,
                    error=f"{type(e).__name__}: {str(e)[:160]}")
    return t


async def admit(provider: str, kind: str, key: str, **kw) -> Ticket:
    return await _db(admit_sync, provider, kind, key, **kw)


def release_quiet(t: Ticket) -> None:
    """Graceful shutdown cancelled the work: hand the row back (received) so
    the next boot replays it at once instead of waiting for the claim to go
    stale. Best-effort (a hard kill skips this — the stale claim covers it)."""
    if t.id is None or t.finished:
        return
    try:
        STORE.release(t.id)
        metric(t.provider, t.kind, "released")
        log.info("inbox.released_on_shutdown", provider=t.provider, kind=t.kind, id=t.id)
    except Exception as e:  # noqa: BLE001
        log.warning("inbox.release_failed", id=t.id, error=str(e)[:160])


async def _heartbeat(row_id: int, every: int) -> None:
    while True:
        await asyncio.sleep(every)
        try:
            await _db(STORE.heartbeat, row_id)
        except Exception as e:  # noqa: BLE001
            log.warning("inbox.heartbeat_failed", id=row_id, error=str(e)[:120])


async def _work(t: Ticket, fn: Callable[[], Awaitable[Any]]) -> Any:
    """Run fn with the ticket current, a heartbeat, then done | failed."""
    hb = asyncio.get_running_loop().create_task(_heartbeat(t.id, cfg()["heartbeat"])) \
        if t.id is not None else None
    tok = CURRENT.set(t)
    try:
        out = await fn()
    except asyncio.CancelledError:
        release_quiet(t)                        # shutdown: back to received → replayed at boot
        raise
    except Exception as e:
        log.warning("inbox.handler_failed", provider=t.provider, kind=t.kind, id=t.id,
                    error=f"{type(e).__name__}: {str(e)[:200]}")
        await _db(t.fail_sync, f"{type(e).__name__}: {str(e)[:200]}")
        return None
    finally:
        CURRENT.reset(tok)
        if hb is not None:
            hb.cancel()
    await t.done()
    return out


async def run(t: Ticket, fn: Callable[[], Awaitable[Any]]) -> Any:
    """Live path (already acked): claim, drain older rows of the chat, work."""
    if t.id is None:
        return await fn()                        # untracked → exactly the old behaviour
    c = cfg()
    if not t.claimed:
        try:
            t.claimed = await _db(STORE.claim, t.id, c["stale"], c["attempts"])
        except Exception as e:  # noqa: BLE001 — DB hiccup: run anyway (no loss)
            log.warning("inbox.claim_failed_running_live", id=t.id, error=str(e)[:160])
            t.claimed = True
        if not t.claimed:
            log.info("inbox.claimed_elsewhere", provider=t.provider, kind=t.kind, id=t.id)
            return None
    if t.chat:
        await drain_chat(t.chat, t.id)
    return await _work(t, fn)


def spawn(t: Ticket, fn: Callable[[], Awaitable[Any]]) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(run(t, fn))
    _BG.add(task)
    task.add_done_callback(_BG.discard)
    return task


# ── replay ────────────────────────────────────────────────────────────────

async def replay_row(row: dict, *, claimed: bool = False) -> str:
    provider, kind, rid = row["provider"], row["kind"], int(row["id"])
    handler = _HANDLERS.get((provider, kind))
    if handler is None:
        log.warning("inbox.no_handler", provider=provider, kind=kind, id=rid)
        return "no_handler"
    c = cfg()
    if not claimed and not await _db(STORE.claim, rid, c["stale"], c["attempts"]):
        return "not_claimed"
    t = Ticket(provider=provider, kind=kind, chat=row.get("chat_key") or "", id=rid, claimed=True)
    payload = unseal(row.get("payload"))
    if payload is None:
        await _db(t.fail_sync, "payload_unreadable")
        return "unreadable"
    metric(provider, kind, "replayed")
    log.info("inbox.replaying", provider=provider, kind=kind, id=rid)
    tok = _REPLAYING.set(rid)
    try:
        task = asyncio.get_running_loop().create_task(_work(t, lambda: handler(payload, t)))
    finally:
        _REPLAYING.reset(tok)
    _BG.add(task)
    task.add_done_callback(_BG.discard)
    # Next row of the chat may start once this one is handed to /message (or
    # finished) — order of hand-off is kept without waiting minutes for a reply.
    waiter = asyncio.get_running_loop().create_task(t.handed.wait())
    try:
        await asyncio.wait({task, waiter}, timeout=_HANDOFF_WAIT_S,
                           return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiter.cancel()
    return "replayed"


async def drain_chat(chat: str, before_id: int) -> int:
    """Ordering: replay unfinished EARLIER rows of this chat before newer work."""
    c = cfg()
    try:
        rows = await _db(STORE.older_in_chat, chat, before_id, c["stale"], c["max_age"],
                         c["attempts"])
    except Exception as e:  # noqa: BLE001
        log.warning("inbox.drain_failed", error=str(e)[:160])
        return 0
    n = 0
    for row in rows:
        if await replay_row(row) == "replayed":
            n += 1
    return n


async def replay_once(limit: int = 50) -> int:
    """Expire hopeless rows, then replay the replayable ones oldest-first
    (sequentially → per-chat order is kept). Never raises."""
    c = cfg()
    n = 0
    try:
        expired = await _db(STORE.expire, c["max_age"], c["stale"], c["attempts"])
        if expired:
            log.warning("inbox.expired", n=expired)
            metric("all", "all", "expired")
        rows = await _db(STORE.pending, c["after"], c["stale"], c["max_age"], c["attempts"], limit)
        for row in rows:
            try:
                if await replay_row(row) == "replayed":
                    n += 1
            except Exception as e:  # noqa: BLE001 — one bad row never blocks the rest
                log.warning("inbox.replay_row_failed", id=row.get("id"), error=str(e)[:200])
    except Exception as e:  # noqa: BLE001
        log.warning("inbox.replay_failed", error=f"{type(e).__name__}: {str(e)[:200]}")
    if n:
        log.info("inbox.replayed", n=n)
    return n


def _reset_for_tests(store: Any = None) -> None:
    global STORE
    STORE = store if store is not None else PgStore()
    _BG.clear()
