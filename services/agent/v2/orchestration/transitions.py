"""v2/orchestration/transitions.py — single-point-of-truth state transitions.

Every state change on a spec / todo / milestone goes through
`record_transition()`. It does three things atomically-ish:

  1. Reads the current state from DB (so the audit log captures the
     real `from_state`, not what the caller *thinks* it is).
  2. Updates the state column.
  3. Appends one row to `session_events` with full context.

Why this exists
---------------
Before this module, state changes were scattered across spec_pipeline /
spec_orchestrator / spec_generator as raw `UPDATE x SET state=...`.
Two consequences:

  * No audit log per entity. If a milestone moved from `executing` to
    `failed` we couldn't tell when, why, or by whom.
  * The pipeline was the source of truth. Worker crash = the spec sits
    `executing` forever with no way to recover.

After this, every transition is an event row. The resumer cron + read
API + /commands all read from those rows. The pipeline becomes one
*driver* of state, not the only one.

Ref codes (chat-friendly)
-------------------------
UUIDs (`spec_390612b66c77457e`) are unusable in WhatsApp/Slack. Codes:

    spec       'S-A4F2H7'        — `generate_spec_ref()` at INSERT time
    milestone  'S-A4F2H7.M3'     — `next_milestone_ref(spec_id)` likewise

Lookup is the inverse — `lookup_ref('S-A4F2H7.M3')` returns the entity.

Hard rules
----------
* `record_transition` is fire-and-forget for the audit write. If
  `session_events` write fails we still flip the state — we will not
  let a logging failure leave the pipeline thinking a transition
  succeeded when it didn't, and we won't leave it thinking it failed
  when it did.
* Ref-code generation retries on collision. The UNIQUE index from
  migration 035 catches anything that slips through.
* `lookup_ref` is read-only and tenant-scoped — caller MUST pass
  `tenant_id` so we never resolve a code that belongs to someone else.
"""
from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass
from typing import Any, Literal, Optional

import db
from observability.logging import get_logger

_log = get_logger("squadcode.transitions")


# ─────────────────────────────────────────────────────────────────────
# Types
# ─────────────────────────────────────────────────────────────────────

EntityType = Literal["spec", "todo", "milestone"]
Actor = Literal["user", "agent", "system", "admin"]


@dataclass(frozen=True)
class TransitionResult:
    ok: bool
    from_state: str
    to_state: str
    message: str = ""


@dataclass(frozen=True)
class RefLookup:
    """What `lookup_ref` returns. All UUIDs are resolved; `seq` only
    set for milestone refs."""
    entity_type: EntityType
    entity_id: str
    spec_id: str
    tenant_id: str
    session_id: str
    seq: Optional[int] = None  # milestone seq within spec, if applicable


# ─────────────────────────────────────────────────────────────────────
# Ref-code generation
# ─────────────────────────────────────────────────────────────────────
#
# Crockford base32 — no I / L / O / U. 6 chars body → ~1B codes.
# Same alphabet as migration 035 so backfilled codes and runtime codes
# share the same shape.
# ─────────────────────────────────────────────────────────────────────

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_REF_BODY_LEN = 6
_REF_GEN_MAX_ATTEMPTS = 20

_SPEC_REF_RE = re.compile(r"^S-[" + _CROCKFORD + r"]{" + str(_REF_BODY_LEN) + r"}$")
_MILESTONE_REF_RE = re.compile(
    r"^(S-[" + _CROCKFORD + r"]{" + str(_REF_BODY_LEN) + r"})\.M(\d+)$"
)


def _random_body() -> str:
    return "".join(secrets.choice(_CROCKFORD) for _ in range(_REF_BODY_LEN))


def generate_spec_ref() -> str:
    """Generate an unused `S-XXXXXX` ref_code, retrying on the rare
    collision. Caller is responsible for INSERTing the row that uses it
    quickly — there's a tiny TOCTOU window between this function
    returning and the INSERT, but the UNIQUE index from migration 035
    is the real authority."""
    for _ in range(_REF_GEN_MAX_ATTEMPTS):
        code = f"S-{_random_body()}"
        existing = db.fetch_one(
            "SELECT 1 FROM specs WHERE ref_code = %s", (code,),
        )
        if not existing:
            return code
    raise RuntimeError(
        f"could not generate unique spec ref_code after "
        f"{_REF_GEN_MAX_ATTEMPTS} attempts"
    )


def next_milestone_ref(spec_id: str) -> tuple[str, int]:
    """Return `(ref_code, seq)` for the next milestone in this spec.

    Seq is monotonic within a spec — never reused, never gapped on
    failure (we want `M3` to mean the same milestone forever even if
    M2 was skipped or failed). The DB-side MAX() lookup is concurrent-
    safe under SERIALIZABLE; under READ COMMITTED a race is theoretically
    possible but the UNIQUE index on `milestones.ref_code` (partial)
    catches it and the caller can retry.
    """
    spec = db.fetch_one(
        "SELECT ref_code FROM specs WHERE id = %s", (spec_id,),
    )
    if not spec or not spec.get("ref_code"):
        raise ValueError(f"spec {spec_id!r} has no ref_code (run migration 035)")
    spec_ref = spec["ref_code"]
    row = db.fetch_one(
        "SELECT COALESCE(MAX(spec_seq), 0) AS max_seq "
        "FROM milestones WHERE todo_id IN ("
        "    SELECT id FROM todos WHERE spec_id = %s"
        ")",
        (spec_id,),
    )
    seq = int((row or {}).get("max_seq") or 0) + 1
    return f"{spec_ref}.M{seq}", seq


def parse_ref(code: str) -> Optional[tuple[str, Optional[int]]]:
    """Parse a chat-typed ref. Returns (spec_ref, milestone_seq_or_None)
    or None if the string isn't a ref-code shape.

    Tolerant of:
      * whitespace          → stripped
      * lowercase           → upper-cased (Crockford is case-insensitive)
      * leading slash/!     → stripped (chat artefacts)
    """
    if not code:
        return None
    s = code.strip().lstrip("/!").strip().upper()
    m = _MILESTONE_REF_RE.match(s)
    if m:
        return m.group(1), int(m.group(2))
    if _SPEC_REF_RE.match(s):
        return s, None
    return None


def lookup_ref(code: str, tenant_id: str) -> Optional[RefLookup]:
    """Resolve a chat-typed ref-code to an entity, scoped to tenant.

    Returns None if the code doesn't parse, the spec doesn't exist,
    the spec belongs to a different tenant, or the milestone seq doesn't
    exist within the spec. The caller should treat None as "I don't
    know what you're referring to" — never as authorization failure.
    """
    parsed = parse_ref(code)
    if not parsed:
        return None
    spec_ref, seq = parsed

    spec = db.fetch_one(
        "SELECT id, tenant_id, session_id FROM specs "
        " WHERE ref_code = %s AND tenant_id = %s",
        (spec_ref, tenant_id),
    )
    if not spec:
        return None

    if seq is None:
        return RefLookup(
            entity_type="spec",
            entity_id=spec["id"],
            spec_id=spec["id"],
            tenant_id=spec["tenant_id"],
            session_id=spec["session_id"],
        )

    milestone = db.fetch_one(
        "SELECT m.id "
        "  FROM milestones m "
        "  JOIN todos t ON t.id = m.todo_id "
        " WHERE t.spec_id = %s AND m.spec_seq = %s",
        (spec["id"], seq),
    )
    if not milestone:
        return None

    return RefLookup(
        entity_type="milestone",
        entity_id=milestone["id"],
        spec_id=spec["id"],
        tenant_id=spec["tenant_id"],
        session_id=spec["session_id"],
        seq=seq,
    )


# ─────────────────────────────────────────────────────────────────────
# Session-id resolution
# ─────────────────────────────────────────────────────────────────────
# session_events.session_id is NOT NULL — every transition needs to
# resolve to one. Spec is direct; todo via spec_id; milestone via
# todo_id → spec_id.
# ─────────────────────────────────────────────────────────────────────

def _resolve_session_id(entity_type: EntityType, entity_id: str) -> Optional[str]:
    if entity_type == "spec":
        r = db.fetch_one(
            "SELECT session_id FROM specs WHERE id = %s", (entity_id,),
        )
    elif entity_type == "todo":
        r = db.fetch_one(
            "SELECT s.session_id FROM specs s "
            " JOIN todos t ON t.spec_id = s.id "
            "WHERE t.id = %s",
            (entity_id,),
        )
    elif entity_type == "milestone":
        r = db.fetch_one(
            "SELECT s.session_id FROM specs s "
            " JOIN todos t ON t.spec_id = s.id "
            " JOIN milestones m ON m.todo_id = t.id "
            "WHERE m.id = %s",
            (entity_id,),
        )
    else:
        return None
    return (r or {}).get("session_id")


# ─────────────────────────────────────────────────────────────────────
# Audit
# ─────────────────────────────────────────────────────────────────────

def _write_event(
    *,
    session_id: str,
    todo_id: Optional[str],
    event_type: str,
    actor: Actor,
    actor_id: str,
    payload: dict,
) -> None:
    """Append one row to session_events. Never raises — failures are
    logged, the caller's transition still succeeds."""
    if actor not in ("user", "agent", "system", "admin"):
        actor = "system"
    try:
        db.execute(
            """
            INSERT INTO session_events
                (session_id, todo_id, event_type, actor, actor_id, payload)
            VALUES (%s, %s, %s, %s, %s, %s::jsonb)
            """,
            (
                session_id,
                todo_id,
                event_type,
                actor,
                actor_id or None,
                json.dumps(payload, default=str),
            ),
        )
    except Exception as e:  # noqa: BLE001
        _log.warning(
            "transitions.event.write_failed",
            session_id=(session_id or "")[:12],
            event_type=event_type,
            error=str(e)[:200],
        )


# ─────────────────────────────────────────────────────────────────────
# Public API: record a state transition
# ─────────────────────────────────────────────────────────────────────

# State columns by entity. Kept in one place so the helper doesn't
# have to know schema details inline.
_STATE_COL = {"spec": "state", "todo": "state", "milestone": "status"}
_TABLE = {"spec": "specs", "todo": "todos", "milestone": "milestones"}


def record_transition(
    *,
    entity_type: EntityType,
    entity_id: str,
    to_state: str,
    actor: Actor = "system",
    actor_id: str = "",
    reason: str = "",
    extra: Optional[dict[str, Any]] = None,
) -> TransitionResult:
    """Move an entity from its current state to `to_state` and audit it.

    Returns TransitionResult with the actual `from_state` (read fresh
    from DB) so callers can log the truth, not their assumption.

    Idempotent: if `from_state == to_state` we still write the event
    (the caller's intent is recorded) but skip the UPDATE. This makes
    the resumer cron's "re-dispatch already-running milestone" path
    safe.

    Failure modes:
      * entity not found       → ok=False, from_state=''
      * UPDATE raises           → ok=False, error in message
      * audit write fails       → ok=True (state moved), warning logged
    """
    table = _TABLE.get(entity_type)
    state_col = _STATE_COL.get(entity_type)
    if not table or not state_col:
        return TransitionResult(
            ok=False, from_state="", to_state=to_state,
            message=f"unknown entity_type={entity_type!r}",
        )

    cur = db.fetch_one(
        f"SELECT {state_col} AS state FROM {table} WHERE id = %s",
        (entity_id,),
    )
    if not cur:
        return TransitionResult(
            ok=False, from_state="", to_state=to_state,
            message=f"{entity_type} {entity_id!r} not found",
        )
    from_state = cur.get("state") or ""

    # Skip the UPDATE on a no-op, but still record the event so the
    # audit log shows the resumer's tick.
    if from_state == to_state:
        session_id = _resolve_session_id(entity_type, entity_id)
        if session_id:
            _write_event(
                session_id=session_id,
                todo_id=entity_id if entity_type == "todo" else None,
                event_type=f"{entity_type}.transition.noop",
                actor=actor,
                actor_id=actor_id,
                payload={
                    "entity_type": entity_type,
                    "entity_id": entity_id,
                    "state": from_state,
                    "reason": reason,
                    **(extra or {}),
                },
            )
        return TransitionResult(
            ok=True, from_state=from_state, to_state=to_state,
            message="no-op (already in target state)",
        )

    try:
        db.execute(
            f"UPDATE {table} "
            f"   SET {state_col} = %s, updated_at = NOW() "
            f" WHERE id = %s",
            (to_state, entity_id),
        )
    except Exception as e:  # noqa: BLE001
        _log.error(
            "transitions.update_failed",
            entity_type=entity_type, entity_id=entity_id[:24],
            from_state=from_state, to_state=to_state, error=str(e)[:200],
        )
        return TransitionResult(
            ok=False, from_state=from_state, to_state=to_state,
            message=f"db update failed: {e}",
        )

    session_id = _resolve_session_id(entity_type, entity_id)
    if session_id:
        _write_event(
            session_id=session_id,
            todo_id=entity_id if entity_type == "todo" else None,
            event_type=f"{entity_type}.transition",
            actor=actor,
            actor_id=actor_id,
            payload={
                "entity_type": entity_type,
                "entity_id": entity_id,
                "from_state": from_state,
                "to_state": to_state,
                "reason": reason,
                **(extra or {}),
            },
        )
    else:
        # Unusual — every entity should reach a session via the joins
        # above. Log loud so we notice if the schema drifts.
        _log.warning(
            "transitions.no_session_id",
            entity_type=entity_type, entity_id=entity_id[:24],
        )

    return TransitionResult(
        ok=True, from_state=from_state, to_state=to_state,
    )


# ─────────────────────────────────────────────────────────────────────
# Convenience: arbitrary event without a state change
# ─────────────────────────────────────────────────────────────────────

def record_event(
    *,
    entity_type: EntityType,
    entity_id: str,
    event_type: str,
    actor: Actor = "system",
    actor_id: str = "",
    payload: Optional[dict[str, Any]] = None,
) -> None:
    """Append a non-state event (e.g. preview_built, plan_warning).

    Use record_transition() for actual state changes; this is for
    everything else that should be visible in the per-entity event log.
    """
    session_id = _resolve_session_id(entity_type, entity_id)
    if not session_id:
        _log.warning(
            "transitions.event.no_session_id",
            entity_type=entity_type, entity_id=entity_id[:24],
            event_type=event_type,
        )
        return
    _write_event(
        session_id=session_id,
        todo_id=entity_id if entity_type == "todo" else None,
        event_type=event_type,
        actor=actor,
        actor_id=actor_id,
        payload={"entity_type": entity_type, "entity_id": entity_id, **(payload or {})},
    )


# ─────────────────────────────────────────────────────────────────────
# Customer-facing message formatters
# ─────────────────────────────────────────────────────────────────────
# Conventions (kept here so every channel renders identically):
#
#   spec header        '🆔 S-A4F2H7'
#   milestone header   '🆔 S-A4F2H7.M3'
#   inline parens      '(S-A4F2H7.M3)'         — for prepending to lines
#   footer             '(spec S-A4F2H7)'       — for appending to blocks
#
# Format helpers all degrade gracefully when ref_code is missing
# (legacy data, or generation failure). They return '' so callers can
# unconditionally concatenate:
#
#     msg = f"❌ *{pname}* {fmt_inline_ref(milestone)} — {err}"
#
# A missing ref produces the same message as before, no None/empty
# placeholder cluttering the output.

def fmt_inline_ref(entity_or_ref: Any) -> str:
    """Format `(S-A4F2H7.M3)` inline. Accepts a milestone/spec dict OR
    a bare ref_code string. Returns '' when no ref available."""
    code = _coerce_ref(entity_or_ref)
    return f"({code})" if code else ""


def fmt_spec_footer(spec: Any) -> str:
    """Render `_(spec S-A4F2H7)_` for appending to a block of text.
    The italics + parens make it easy for customers to scan past when
    they don't need the code, and easy to spot + copy when they do."""
    code = _coerce_ref(spec)
    return f"_(spec {code})_" if code else ""


def fmt_milestone_footer(milestone: Any) -> str:
    """Render `_(S-A4F2H7.M3)_` for appending to a per-milestone line."""
    code = _coerce_ref(milestone)
    return f"_({code})_" if code else ""


def _coerce_ref(arg: Any) -> str:
    """Best-effort extraction of a ref_code from whatever the caller
    passed. Mirrors how v2/spec.py CRUD returns dicts and how
    /commands receives strings."""
    if not arg:
        return ""
    if isinstance(arg, str):
        return arg.strip().upper() if _SPEC_REF_RE.match(arg.strip().upper()) or _MILESTONE_REF_RE.match(arg.strip().upper()) else ""
    if isinstance(arg, dict):
        return str(arg.get("ref_code") or "").strip().upper()
    return ""


# ─────────────────────────────────────────────────────────────────────
# Friendly facade for v2/spec.py CRUD wiring
# ─────────────────────────────────────────────────────────────────────
# Two concerns that every CRUD entry point shares:
#   1. After a successful INSERT, log "<entity>.created"
#   2. After a successful UPDATE that changed state, log "<entity>.transition"
# Both are best-effort. A failure here MUST NOT mask the actual write —
# the row is already in the DB; we just lost an audit row.

def audit_create(
    entity_type: EntityType,
    entity_row: Optional[dict],
    *,
    actor: Actor = "system",
    actor_id: str = "",
    extra: Optional[dict[str, Any]] = None,
) -> None:
    """One-call audit for a newly created entity. Pulls state/status off
    the row automatically so callers don't have to."""
    if not entity_row or not entity_row.get("id"):
        return
    state_col = _STATE_COL.get(entity_type)
    payload: dict[str, Any] = {}
    if state_col and state_col in entity_row:
        payload[state_col] = entity_row.get(state_col)
    if entity_row.get("ref_code"):
        payload["ref_code"] = entity_row["ref_code"]
    if extra:
        payload.update(extra)
    try:
        record_event(
            entity_type=entity_type,
            entity_id=entity_row["id"],
            event_type=f"{entity_type}.created",
            actor=actor,
            actor_id=actor_id,
            payload=payload,
        )
    except Exception:  # noqa: BLE001
        pass


def audit_update_state(
    entity_type: EntityType,
    prev_row: Optional[dict],
    curr_row: Optional[dict],
    *,
    actor: Actor = "system",
    actor_id: str = "",
    reason: str = "",
    extra: Optional[dict[str, Any]] = None,
) -> None:
    """If the state/status column actually changed between prev and curr,
    emit a transition event. No-op otherwise.

    Caller is responsible for fetching prev_row BEFORE the UPDATE and
    passing curr_row from the UPDATE's RETURNING clause."""
    state_col = _STATE_COL.get(entity_type)
    if not state_col or not prev_row or not curr_row:
        return
    pre = prev_row.get(state_col)
    post = curr_row.get(state_col)
    if pre == post:
        return
    payload: dict[str, Any] = {
        "from_state": pre,
        "to_state": post,
    }
    if reason:
        payload["reason"] = reason
    if curr_row.get("ref_code"):
        payload["ref_code"] = curr_row["ref_code"]
    if extra:
        payload.update(extra)
    try:
        record_event(
            entity_type=entity_type,
            entity_id=curr_row.get("id") or prev_row.get("id"),
            event_type=f"{entity_type}.transition",
            actor=actor,
            actor_id=actor_id,
            payload=payload,
        )
    except Exception:  # noqa: BLE001
        pass
