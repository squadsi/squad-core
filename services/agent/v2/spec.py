"""
v2/spec.py — CRUD + validators for the spec→todos→milestones shadow schema.

Phase 1 of the spec-first architecture (see migration 026). This module
is DB-only: the LLM that populates a spec lives in
v2/agents/spec_generator.py, and the dual-write hook that calls both
lives in session_orchestrator{,_v2}._handle_new_message. Keeping CRUD
here mirrors how v2/entities.py isolated the old
bug/task/story/feature CRUD from any workflow logic.

Design decisions worth knowing:

  - Plain dicts returned from every function; no dataclasses. Matches
    entities.py and keeps callers dict-native.
  - IDs use prefixed UUIDs so admin panel output is self-documenting:
    spec_<16hex>, todo_<16hex>.
  - All functions catch exceptions and return None / [] after a
    `print(f"[spec] ...", flush=True)`. Never raises — callers don't
    need try/except around CRUD. Same contract as entities.py.
  - Todos own a JSONB `project_ids` array instead of a junction table.
    Todos are always fetched together with their spec; a junction
    would add a join with zero query benefit. The trade-off: moving
    a todo between projects is a JSONB write, not an INSERT/DELETE.
    Acceptable given todos are immutable once the spec is approved.
  - State enums mirror the migration's CHECK constraints — update
    _SPEC_STATES / _TODO_STATES here when the migration changes.

The schema lives in alembic/versions/026_specs_todos_shadow_schema.py.
"""
from __future__ import annotations

import uuid
from typing import Any, Optional

from psycopg2.extras import Json

import db
from v2.orchestration import transitions as _tr

# ─────────────────────────────────────────────────────────────────────
# State enums — mirror migration 026's CHECK constraints
# ─────────────────────────────────────────────────────────────────────
from v2.states import (  # single source of state truth (P0.2)
    SPEC_SIBLING_REAP as _CANON_SIBLING_REAP,
)
from v2.states import (
    SPEC_STATES as _CANON_SPEC_STATES,
)
from v2.states import (
    TODO_STATES as _CANON_TODO_STATES,
)

_SPEC_STATES: frozenset[str] = _CANON_SPEC_STATES

# Terminal spec states that should trigger the sibling-milestone reap
# (the zombie-creation chokepoint in update_spec). Deliberately EXCLUDES
# `completed` — a fully-completed spec has no non-terminal siblings to
# reap, and the cascade would be a wasted (though harmless) query. These
# are exactly the states that terminalize a spec while OTHER milestones
# may still be in-flight: a single milestone failing → failed /
# partial_success, customer/admin cancel → cancelled, TTL sweep →
# expired, and rejection → rejected.
_SPEC_TERMINAL_STATES: frozenset[str] = _CANON_SIBLING_REAP

_TODO_STATES: frozenset[str] = _CANON_TODO_STATES

_SCOPE_HINTS: frozenset[str] = frozenset({
    "minimal", "targeted", "sprint", "question", "chat", "unknown",
})


class SpecError(Exception):
    """Raised for invalid spec/todo operations (unknown state, bad input)."""


# ─────────────────────────────────────────────────────────────────────
# ID generators
# ─────────────────────────────────────────────────────────────────────


def _new_spec_id() -> str:
    return f"spec_{uuid.uuid4().hex[:16]}"


def _new_todo_id() -> str:
    return f"todo_{uuid.uuid4().hex[:16]}"


# ─────────────────────────────────────────────────────────────────────
# Spec CRUD
# ─────────────────────────────────────────────────────────────────────


_SPEC_COLUMNS = (
    "id session_id tenant_id workspace_id phone channel "
    "user_message analysis acceptance_criteria scope_hint state "
    "generator_model generator_provider "
    "generator_tokens_in generator_tokens_out generator_latency_ms "
    "generator_error approved_at approved_by created_at updated_at "
    "ref_code contracts assignee_user_id reopen_reason reopen_feedback "
    "ischecked rate didimprove"  # founder review loop (2026-08-11)
).split()


def create_spec(
    *,
    session_id: str,
    user_message: str,
    tenant_id: str = "",
    workspace_id: str = "",
    phone: str = "",
    channel: str = "",
    analysis: Optional[dict] = None,
    acceptance_criteria: Optional[list] = None,
    scope_hint: str = "unknown",
    state: str = "generating",
    generator_model: str = "",
    generator_provider: str = "",
    generator_tokens_in: int = 0,
    generator_tokens_out: int = 0,
    generator_latency_ms: int = 0,
    generator_error: str = "",
    contracts: Optional[list] = None,
    discovery: Optional[dict] = None,
) -> Optional[dict]:
    """Insert a new spec row. Returns the row as a dict, or None on DB error.

    No back-pressure on duplicates: the caller (dual-write hook) must
    check via list_specs_for_session first if it wants 1:1 enforcement.
    The schema doesn't enforce it because a single session can in
    principle have a regenerated spec during the revise flow.
    """
    if state not in _SPEC_STATES:
        raise SpecError(f"invalid spec state: {state!r}")
    if scope_hint not in _SCOPE_HINTS:
        raise SpecError(f"invalid scope_hint: {scope_hint!r}")

    spec_id = _new_spec_id()
    # Generate the chat-friendly ref_code at INSERT time. The DB UNIQUE
    # index is the real authority; we retry on the tiny chance of a
    # collision. If generation itself fails (RuntimeError after 20
    # attempts), let it raise — the caller needs to know the spec
    # didn't land.
    ref_code = _tr.generate_spec_ref()
    cols = [
        "id", "session_id", "tenant_id", "workspace_id", "phone", "channel",
        "user_message", "analysis", "acceptance_criteria", "scope_hint",
        "state", "generator_model", "generator_provider",
        "generator_tokens_in", "generator_tokens_out", "generator_latency_ms",
        "generator_error", "ref_code", "contracts", "discovery",
    ]
    vals: list[Any] = [
        spec_id, session_id, tenant_id, workspace_id, phone, channel,
        user_message, Json(analysis or {}), Json(acceptance_criteria or []),
        scope_hint, state, generator_model, generator_provider,
        int(generator_tokens_in or 0), int(generator_tokens_out or 0),
        int(generator_latency_ms or 0), generator_error, ref_code,
        Json(contracts or []), Json(discovery or {}),
    ]

    placeholders = ", ".join(["%s"] * len(vals))
    col_list = ", ".join(cols)
    returning = ", ".join(_SPEC_COLUMNS)

    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"INSERT INTO specs ({col_list}) VALUES ({placeholders}) "
                f"RETURNING {returning}",
                vals,
            )
            row = cur.fetchone()
            row_dict = dict(row) if row else None
    except Exception as e:
        print(f"[spec] create_spec failed: {e}", flush=True)
        return None
    # SHADOW (dark, plan-verifiability off): measure how falsifiable this spec's
    # acceptance criteria are — slice 1 of closing the plan↔verify gap that let
    # `completed_unverified` ship (2026-10-07). The real spec_id here = a clean per-spec
    # denominator; scope_hint lets question/chat specs be excluded. Best-effort, never
    # touches spec creation.
    if row_dict is not None:
        try:
            from v2 import plan_verifiability as _pv  # noqa: PLC0415
            _pv.record_shadow(acceptance_criteria, spec_id=spec_id, request_type=scope_hint)
        except Exception as e:  # noqa: BLE001
            import logging  # noqa: PLC0415
            logging.getLogger("squadcode.spec").debug("plan_verifiability shadow skip: %r", e)
    _tr.audit_create("spec", row_dict, extra={"scope_hint": scope_hint})
    if row_dict is not None:  # Projects Phase 3d attach seam (shadow) — never raises
        from initiatives import attach as _attach  # noqa: PLC0415
        _attach.schedule_for_spec(row_dict)
    return row_dict


def get_spec(spec_id: str) -> Optional[dict]:
    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(_SPEC_COLUMNS)} FROM specs WHERE id = %s",
                (spec_id,),
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        print(f"[spec] get_spec({spec_id}) failed: {e}", flush=True)
        return None


def list_specs_for_session(session_id: str) -> list[dict]:
    """Every spec ever produced for a session, newest first.

    During the revise flow a session can accumulate multiple specs;
    the "current" one is the most recent non-rejected row. Callers
    that want just the active spec should filter by state themselves.
    """
    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(_SPEC_COLUMNS)} FROM specs "
                "WHERE session_id = %s ORDER BY created_at DESC",
                (session_id,),
            )
            return [dict(r) for r in (cur.fetchall() or [])]
    except Exception as e:
        print(f"[spec] list_specs_for_session({session_id}) failed: {e}", flush=True)
        return []


def update_spec(spec_id: str, **kwargs) -> Optional[dict]:
    """Update any subset of spec columns. jsonb columns MERGE via
    COALESCE(col, '{}'::jsonb) || %s so callers can do a partial update
    of analysis/acceptance_criteria without clobbering other keys.
    Non-dict updates (scalars) use plain `col = %s`.
    """
    if not kwargs:
        return get_spec(spec_id)

    merge_columns = {"analysis"}  # acceptance_criteria is a list, not merge
    set_parts: list[str] = []
    values: list[Any] = []
    for k, v in kwargs.items():
        if k not in _SPEC_COLUMNS:
            # ── 2026-05-18 (Phase F: F1) ──
            # Pre-fix: print + continue silently dropped unknown
            # kwargs. `update_spec(approval_state="approved")` in
            # session_orchestrator_v2 just no-op'd — silent business-
            # logic corruption. Now: raise so a typo'd column name
            # surfaces immediately at call time instead of months later
            # when someone notices the spec never approves.
            raise SpecError(f"unknown spec column {k!r}")
        if k == "state" and v not in _SPEC_STATES:
            raise SpecError(f"invalid spec state: {v!r}")
        if k == "scope_hint" and v not in _SCOPE_HINTS:
            raise SpecError(f"invalid scope_hint: {v!r}")
        if k in merge_columns and isinstance(v, dict):
            set_parts.append(f"{k} = COALESCE({k}, '{{}}'::jsonb) || %s::jsonb")
            values.append(Json(v))
        elif isinstance(v, (dict, list)):
            set_parts.append(f"{k} = %s")
            values.append(Json(v))
        else:
            set_parts.append(f"{k} = %s")
            values.append(v)

    if not set_parts:
        return get_spec(spec_id)

    # Capture pre-state ONLY when state is actually changing, so the
    # audit log has the real `from_state`. Skip the SELECT otherwise to
    # keep the common-path UPDATE one round-trip.
    prev_row: Optional[dict] = None
    if "state" in kwargs:
        prev_row = get_spec(spec_id)

    # ── success gate chokepoint (2026-10-29, spec_07cc82d8) ──────────────
    # No path may land a spec in 'completed' without a POSITIVE success-gate
    # record (build/CI evidence, no hard blocker). Finalize runs the gate; any
    # other writer (recovery, epics, v1) is downgraded to 'completed_unverified'
    # here so ✅ can never be reached around it. success-gate on only.
    if (kwargs.get("state") or "").lower() == "completed" and prev_row:
        from v2.orchestration import success_gate as _sg  # noqa: PLC0415
        _allowed = _sg.allowed_completed_write(prev_row, kwargs.get("analysis"))
        if _allowed != "completed":
            idx = list(kwargs).index("state")
            kwargs["state"] = _allowed
            set_parts[idx] = "state = %s"
            values[idx] = _allowed

    # ── harvest W1b — refuse a dishonest 'completed' write (flag-gated by
    # write-guards; shadow logs, strict raises WriteGuardError). Only the
    # literal 'completed' state is guarded — 'no_changes_needed' is exempt.
    if (kwargs.get("state") or "").lower() == "completed":
        from v2 import write_guards as _wg  # noqa: PLC0415
        _wg.guard_spec_completion(
            spec_id, "completed",
            pr_url_in_write=kwargs.get("pr_url"),
            prev_pr_url=(prev_row or {}).get("pr_url"),
            milestones=list_milestones_for_spec(spec_id),
        )

    set_parts.append("updated_at = NOW()")
    values.append(spec_id)

    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"UPDATE specs SET {', '.join(set_parts)} WHERE id = %s "
                f"RETURNING {', '.join(_SPEC_COLUMNS)}",
                values,
            )
            row = cur.fetchone()
            row_dict = dict(row) if row else None
    except Exception as e:
        print(f"[spec] update_spec({spec_id}) failed: {e}", flush=True)
        return None
    if prev_row and row_dict:
        _tr.audit_update_state("spec", prev_row, row_dict)

    # ── 2026-06-27 zombie-creation chokepoint ────────────────────────
    # When a spec is SET to a terminal state because one milestone (or
    # the pipeline) failed, its OTHER still-running sibling milestones
    # were not always cancelled on every path that terminalizes a spec
    # (only some call sites called cascade_cancel_to_milestones). Those
    # orphaned non-terminal milestones became 24h "zombies" — the
    # dominant failure mode (~60-82%).
    #
    # Make zombie creation impossible at the single chokepoint that
    # almost every terminalizing path routes through: this CRUD setter.
    # Whenever THIS update lands the spec in a terminal state, auto-reap
    # every non-terminal sibling milestone.
    #
    # Safety / invariants:
    #   * Only fires when state is actually in this update's kwargs AND
    #     the row landed in a terminal state — a spec that is legitimately
    #     still running (executing/revising/…) never has its milestones
    #     touched.
    #   * Idempotent: cascade only touches non-terminal milestones
    #     (status NOT IN complete/failed/cancelled/skipped), so re-running
    #     on an already-terminal spec is a no-op.
    #   * Best-effort: wrapped so a cascade failure NEVER propagates into
    #     the caller (same never-raise contract as the rest of this CRUD).
    #   * Lazy import of cancellation to avoid an import cycle
    #     (cancellation imports db; spec.py is imported widely).
    if row_dict is not None and "state" in kwargs:
        _new_state = (row_dict.get("state") or "").lower()
        # R5.5 lifecycle timestamps (started/finished) — own UPDATE, never raises.
        from initiatives import timestamps as _spec_ts  # noqa: PLC0415
        _spec_ts.stamp_spec_state(spec_id, _new_state)
        __import__("entitlements").on_spec_state(spec_id, _new_state)  # never raises
        if _new_state in _SPEC_TERMINAL_STATES:
            __import__("initiatives.step_kick", fromlist=["_"]).on_spec_terminal(row_dict)  # never raises
            try:
                from v2.cancellation import (  # noqa: PLC0415
                    cascade_cancel_to_milestones,
                )
                cascade_cancel_to_milestones(
                    spec_id,
                    reason=f"spec_terminalized:{_new_state}",
                )
            except Exception as _casc_err:
                print(
                    f"[spec] update_spec({spec_id}): sibling cascade after "
                    f"terminal state {_new_state!r} failed (best-effort): "
                    f"{_casc_err}",
                    flush=True,
                )
            # Disjointness shadow (2026-07-22 fix): the old hook sat on ONE
            # finalize body while specs completed via other paths — 0 events
            # in 7 days. Same chokepoint rationale as the cascade above:
            # every completing path routes through this CRUD setter. Only
            # success-shaped terminals carry diffs worth measuring.
            if _new_state in ("completed", "partial_success"):
                try:
                    from v2.orchestration.todo_disjointness import (  # noqa: PLC0415
                        log_for_spec_id,
                    )
                    log_for_spec_id(spec_id)
                except Exception as _dj_err:  # noqa: BLE001
                    from observability.logging import get_logger as _dj_log  # noqa: PLC0415
                    _dj_log("squadcode.spec").warning(
                        "disjointness shadow failed (non-fatal): %s", _dj_err)

    return row_dict


def set_spec_review(spec_id: str, *, ischecked=None, rate=None,
                    didimprove=None) -> Optional[dict]:
    """Set the founder review fields on a spec (any tenant) — the human quality
    loop (2026-08-11 standing directive). Only the fields you pass change; the
    rest stay. `rate` must be 1-5 (5 = no change was needed). Returns the updated
    row, or None on DB error. Raises SpecError on a bad rate."""
    sets: list[str] = []
    vals: list[Any] = []
    if ischecked is not None:
        sets.append("ischecked = %s"); vals.append(bool(ischecked))
    if rate is not None:
        r = int(rate)
        if not (1 <= r <= 5):
            raise SpecError(f"rate must be 1-5, got {rate!r}")
        sets.append("rate = %s"); vals.append(r)
    if didimprove is not None:
        sets.append("didimprove = %s"); vals.append(bool(didimprove))
    if not sets:
        return get_spec(spec_id)
    sets.append("updated_at = NOW()")
    vals.append(spec_id)
    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"UPDATE specs SET {', '.join(sets)} WHERE id = %s "
                f"RETURNING {', '.join(_SPEC_COLUMNS)}",
                vals,
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        print(f"[spec] set_spec_review({spec_id}) failed: {e}", flush=True)
        return None


def list_specs_for_review(*, unchecked_only: bool = False, limit: int = 100) -> list[dict]:
    """List specs (ALL tenants) with their review fields, newest first — the
    founder review queue. `unchecked_only` filters to ischecked IS NULL."""
    where = "WHERE ischecked IS NULL" if unchecked_only else ""
    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(_SPEC_COLUMNS)} FROM specs {where} "
                f"ORDER BY created_at DESC LIMIT %s",
                (max(1, min(500, limit)),),
            )
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        print(f"[spec] list_specs_for_review failed: {e}", flush=True)
        return []


# ─────────────────────────────────────────────────────────────────────
# Todo CRUD
# ─────────────────────────────────────────────────────────────────────


_TODO_COLUMNS = (
    "id spec_id order_idx description acceptance "
    "project_ids depends_on_todo_id state data "
    "created_at updated_at"
).split()


def create_todo(
    *,
    spec_id: str,
    description: str,
    order_idx: int = 0,
    acceptance: str = "",
    project_ids: Optional[list[str]] = None,
    depends_on_todo_id: Optional[str] = None,
    state: str = "pending",
    data: Optional[dict] = None,
) -> Optional[dict]:
    if state not in _TODO_STATES:
        raise SpecError(f"invalid todo state: {state!r}")

    todo_id = _new_todo_id()
    cols = [
        "id", "spec_id", "order_idx", "description", "acceptance",
        "project_ids", "depends_on_todo_id", "state", "data",
    ]
    vals = [
        todo_id, spec_id, int(order_idx), description, acceptance,
        Json(project_ids or []), depends_on_todo_id, state,
        Json(data or {}),
    ]

    placeholders = ", ".join(["%s"] * len(vals))
    col_list = ", ".join(cols)
    returning = ", ".join(_TODO_COLUMNS)

    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"INSERT INTO todos ({col_list}) VALUES ({placeholders}) "
                f"RETURNING {returning}",
                vals,
            )
            row = cur.fetchone()
            row_dict = dict(row) if row else None
    except Exception as e:
        print(f"[spec] create_todo failed: {e}", flush=True)
        return None
    _tr.audit_create("todo", row_dict, extra={"order_idx": order_idx})
    return row_dict


def create_todos_bulk(spec_id: str, todos: list[dict]) -> list[dict]:
    """Insert many todos in one pass. Preserves the order in `todos`.

    Each entry is expected to look like:
        {"description": str, "acceptance": str, "project_ids": [pid, ...]}

    Anything else is ignored. Empty descriptions are dropped silently
    — a spec with no valid todos returns [].
    """
    out: list[dict] = []
    from v2.neutral_voice import neutral_todo  # noqa: PLC0415 — pure, never raises
    for i, t in enumerate(todos or []):
        if isinstance(t, dict):
            t = neutral_todo(t)   # «منضيف X» → «إضافة X» (judges' live copy, 25 Dec 2026)
        desc = (t.get("description") or "").strip()
        if not desc:
            continue
        row = create_todo(
            spec_id=spec_id,
            description=desc,
            order_idx=i,
            acceptance=(t.get("acceptance") or "").strip(),
            project_ids=[
                p for p in (t.get("project_ids") or []) if isinstance(p, str) and p
            ],
            data=t.get("data") or {},
        )
        if row:
            out.append(row)
    return out


def list_todos_for_spec(spec_id: str) -> list[dict]:
    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(_TODO_COLUMNS)} FROM todos "
                "WHERE spec_id = %s ORDER BY order_idx ASC, created_at ASC",
                (spec_id,),
            )
            return [dict(r) for r in (cur.fetchall() or [])]
    except Exception as e:
        print(f"[spec] list_todos_for_spec({spec_id}) failed: {e}", flush=True)
        return []


def update_todo(todo_id: str, **kwargs) -> Optional[dict]:
    if not kwargs:
        return None
    set_parts: list[str] = []
    values: list[Any] = []
    for k, v in kwargs.items():
        if k not in _TODO_COLUMNS:
            print(f"[spec] WARNING: ignoring unknown todo column {k!r}", flush=True)
            continue
        if k == "state" and v not in _TODO_STATES:
            raise SpecError(f"invalid todo state: {v!r}")
        if k == "data" and isinstance(v, dict):
            set_parts.append("data = COALESCE(data, '{}'::jsonb) || %s::jsonb")
            values.append(Json(v))
        elif isinstance(v, (dict, list)):
            set_parts.append(f"{k} = %s")
            values.append(Json(v))
        else:
            set_parts.append(f"{k} = %s")
            values.append(v)

    if not set_parts:
        return None

    # Capture pre-state ONLY when state is changing — keeps the common
    # data-only update paths (e.g. analysis JSONB merges) at one round-
    # trip. The state path eats one extra SELECT so the audit row has
    # an accurate from_state.
    prev_row: Optional[dict] = None
    if "state" in kwargs:
        try:
            with db.get_cursor() as cur:
                cur.execute(
                    f"SELECT {', '.join(_TODO_COLUMNS)} FROM todos WHERE id = %s",
                    (todo_id,),
                )
                _r = cur.fetchone()
                prev_row = dict(_r) if _r else None
        except Exception:
            prev_row = None

    set_parts.append("updated_at = NOW()")
    values.append(todo_id)

    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"UPDATE todos SET {', '.join(set_parts)} WHERE id = %s "
                f"RETURNING {', '.join(_TODO_COLUMNS)}",
                values,
            )
            row = cur.fetchone()
            row_dict = dict(row) if row else None
    except Exception as e:
        print(f"[spec] update_todo({todo_id}) failed: {e}", flush=True)
        return None
    if prev_row and row_dict:
        _tr.audit_update_state("todo", prev_row, row_dict)
    return row_dict


# ─────────────────────────────────────────────────────────────────────
# Emergent scope inference
# ─────────────────────────────────────────────────────────────────────
# Replaces the upfront bug-vs-feature classifier. Called AFTER the
# spec's todos are known. Rules:
#   0 todos   → caller decides (usually "chat" or "question" from LLM)
#   1 todo, 1 project  → "minimal"  (was "bug")
#   1 todo, 2-3 projs  → "targeted" (was "task" cross-project)
#   else                → "sprint"   (was "feature")


def infer_scope_hint(todos: list[dict]) -> str:
    if not todos:
        return "unknown"
    total_projects: set[str] = set()
    for t in todos:
        for p in (t.get("project_ids") or []):
            if isinstance(p, str) and p:
                total_projects.add(p)

    n_todos = len(todos)
    n_projs = len(total_projects)

    if n_todos == 1 and n_projs <= 1:
        return "minimal"
    if n_todos == 1 and n_projs <= 3:
        return "targeted"
    if n_todos <= 2 and n_projs <= 2:
        return "targeted"
    return "sprint"


# ─────────────────────────────────────────────────────────────────────
# Convenience: create a full spec+todos bundle in one call
# ─────────────────────────────────────────────────────────────────────


def persist_spec_bundle(
    *,
    session_id: str,
    user_message: str,
    tenant_id: str = "",
    workspace_id: str = "",
    phone: str = "",
    channel: str = "",
    analysis: Optional[dict] = None,
    acceptance_criteria: Optional[list] = None,
    todos: Optional[list[dict]] = None,
    generator_model: str = "",
    generator_provider: str = "",
    generator_tokens_in: int = 0,
    generator_tokens_out: int = 0,
    generator_latency_ms: int = 0,
    generator_error: str = "",
    override_scope_hint: Optional[str] = None,
    contracts: Optional[list] = None,
    discovery: Optional[dict] = None,
) -> Optional[dict]:
    """Write the spec row AND its todos in one call.

    Called by the dual-write hook. Returns a dict of the form:
        {"spec": {...}, "todos": [{...}, ...]}
    or None if spec creation itself failed (todos aren't even attempted
    in that case).

    scope_hint is inferred from the todos unless the caller overrides.
    generation_failed/empty-todos paths pass override_scope_hint=
    "unknown" directly.
    """
    spec_state = (
        "generation_failed" if generator_error else "pending_approval"
    )
    scope_hint = override_scope_hint or infer_scope_hint(todos or [])
    # Premise guard (2026-10-29 spec_982def7f): a brief whose endpoint this
    # request still has to CREATE says so — producer "create it", consumer
    # "created by step N" — so no planner hunts for it and asks the customer.
    try:
        from v2.orchestration.premise_guard import annotate_creates  # noqa: PLC0415
        annotate_creates(todos or [], contracts or [])
    except Exception as _pg_err:  # noqa: BLE001
        from observability.logging import get_logger as _pg_log  # noqa: PLC0415
        _pg_log("squadcode.spec").warning("spec.premise_annotate_failed", error=str(_pg_err)[:160])

    # ── Supersede rule (2026-07-02, the Stripe triple) ───────────────
    # A NEW spec for a session REPLACES any prior spec of that session
    # still stuck pre-execution ('pending_approval' from an abandoned
    # card, 'revising' from a revise that spawned this replacement,
    # 'generating' leftovers). One message produced THREE live specs
    # today — bc4d8808 pending_approval + 1b936e13 revising + the
    # replacement. Scoped strictly to pre-execution states: an
    # approved/executing spec is real in-flight work, never touched.
    try:
        with db.get_cursor() as cur:
            cur.execute(
                """
                UPDATE specs
                   SET state = 'rejected', updated_at = now()
                 WHERE session_id = %s
                   AND state IN ('generating', 'pending_approval', 'revising')
                 RETURNING id
                """,
                (session_id,),
            )
            _stale = [r["id"] for r in (cur.fetchall() or [])]
            if _stale:
                print(f"[spec] superseded {len(_stale)} stale spec(s) of "
                      f"session {session_id[:12]}: "
                      f"{[s[:16] for s in _stale]}", flush=True)
    except Exception as _sup_err:  # noqa: BLE001
        print(f"[spec] supersede failed (non-fatal): {_sup_err}", flush=True)

    if not generator_error:     # sa-fixes2 earlier change + «reported scenario works» AC
        from v2 import followup_context as _fuc  # noqa: PLC0415
        analysis, acceptance_criteria = _fuc.on_persist(
            session_id=session_id, tenant_id=tenant_id, phone=phone, user_message=user_message, analysis=analysis,
            acceptance_criteria=acceptance_criteria, todos=todos)
    spec = create_spec(
        session_id=session_id,
        user_message=user_message,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        phone=phone,
        channel=channel,
        analysis=analysis or {},
        acceptance_criteria=acceptance_criteria or [],
        scope_hint=scope_hint,
        state=spec_state,
        generator_model=generator_model,
        generator_provider=generator_provider,
        generator_tokens_in=generator_tokens_in,
        generator_tokens_out=generator_tokens_out,
        generator_latency_ms=generator_latency_ms,
        generator_error=generator_error,
        contracts=contracts or [],
        discovery=discovery,
    )
    if not spec:
        return None

    # Attribute the session's pre-spec LLM spend (discovery + spec-gen +
    # intake — all charged before this row existed, with spec_id=NULL) to the
    # new spec, so the ~49% of output the meter was missing (2026-07-14 bill
    # audit) rolls up per-spec instead of vanishing. Best-effort; never blocks.
    try:
        from cost.meter import attribute_session_costs_to_spec  # noqa: PLC0415
        from observability.logging import get_logger as _bf_log  # noqa: PLC0415
        _n_backfilled = attribute_session_costs_to_spec(session_id, spec["id"])
        if _n_backfilled:
            _bf_log("squadcode.spec").info(
                "attributed %s pre-spec cost row(s) of session %s to %s",
                _n_backfilled, session_id[:12], spec["id"][:16])
    except Exception as _bf_err:  # noqa: BLE001
        from observability.logging import get_logger as _bf_log2  # noqa: PLC0415
        _bf_log2("squadcode.spec").warning(
            "cost back-fill failed (non-fatal): %s", _bf_err)

    created_todos = create_todos_bulk(spec["id"], todos or [])

    # Stable contract-party ids (2026-09-06 audit, group specgen-persist-ids):
    # contract parties are authored by `todo_idx`; the stable `todo_id` only
    # exists once the rows above are written. Stamp it NOW from the created
    # rows' `order_idx` and re-write specs.contracts, so every later reader
    # (feedforward, route_lock, planner_park, verifier) joins on the id that
    # survives reorder/split/retry instead of a position. Best-effort: a
    # failed stamp leaves the idx-only contracts in place (the matchers fall
    # back to (project_id, todo_idx)) and is logged, never raised.
    try:
        from v2.contracts.persist_ids import stamp_contract_todo_ids  # noqa: PLC0415
        _stamped, _changed = stamp_contract_todo_ids(spec.get("contracts"), created_todos)
        if _changed:
            if update_spec(spec["id"], contracts=_stamped) is not None:
                spec["contracts"] = _stamped
            else:
                from observability.logging import get_logger as _st_log0  # noqa: PLC0415
                _st_log0("squadcode.spec").warning(
                    "contract todo_id stamp not persisted (update_spec returned None) spec=%s",
                    spec["id"][:16])
    except Exception as _st_err:  # noqa: BLE001
        from observability.logging import get_logger as _st_log  # noqa: PLC0415
        _st_log("squadcode.spec").warning(
            "contract todo_id stamp failed (non-fatal) spec=%s: %s", spec["id"][:16], _st_err)

    # Estimate shadow (2026-07-22 fix): EVERY spec creation passes through
    # this bundle — the old hook sat on one of three orchestrator transition
    # sites and logged nothing for 7 days. Flag-gated + fail-open inside.
    try:
        from v2.orchestration.estimate_shadow import log_for_spec as _est
        _est(spec["id"], session_id, tenant_id)
    except Exception as _est_err:  # noqa: BLE001
        from observability.logging import get_logger as _est_log  # noqa: PLC0415
        _est_log("squadcode.spec").warning(
            "estimate shadow failed (non-fatal): %s", _est_err)

    return {"spec": spec, "todos": created_todos}


# ─────────────────────────────────────────────────────────────────────
# Milestone helpers (Phase B.1 — spec-owned execution)
# ─────────────────────────────────────────────────────────────────────
# Milestones continue to live in the existing `milestones` table (see
# migration 021). Migration 027 loosened the parent_kind/parent_id
# NOT NULL so a spec-flow milestone can parent under a todo (via the
# todo_id column added in migration 026) instead of the V1/V2
# bug/task intermediate entities. Everything else — status machine,
# indexes, audit hooks — is unchanged.


_MILESTONE_COLUMNS = (
    "id owner_id reviewer_id project_id repo_id tenant_id workspace_id "
    "title original_text language analysis plan summary pr_url pr_branch "
    "commit_sha status progress_pct added_at updated_at solved_at "
    "reopened_at input_tokens output_tokens cost_usd session_id data "
    "parent_kind parent_id todo_id ref_code spec_seq"
).split()


def _new_milestone_id() -> str:
    return f"ms_{uuid.uuid4().hex[:16]}"


def create_milestone_for_todo(
    *,
    todo_id: str,
    project_id: str,
    owner_id: str,
    tenant_id: str = "",
    workspace_id: str = "",
    session_id: str = "",
    title: str = "",
    original_text: str = "",
    language: str = "en",
    status: str = "intake",
) -> Optional[dict]:
    """Create a milestone that parents under a todo (spec flow).

    Skips the legacy bug/task intermediate entities — migration 027
    allows parent_kind/parent_id to be NULL when todo_id is set.
    """
    ms_id = _new_milestone_id()

    # Resolve the spec_id from the todo so we can mint a milestone
    # ref_code under that spec's prefix. The lookup is one PK hit on
    # todos. If anything goes wrong (todo missing / spec missing) we
    # land the milestone WITHOUT a ref_code rather than failing the
    # whole insert — the partial unique index allows NULL, and
    # /commands will simply not be able to address this milestone.
    ref_code: Optional[str] = None
    spec_seq: Optional[int] = None
    try:
        spec_row = db.fetch_one(
            "SELECT s.id AS spec_id "
            "  FROM todos t JOIN specs s ON s.id = t.spec_id "
            " WHERE t.id = %s",
            (todo_id,),
        )
        if spec_row and spec_row.get("spec_id"):
            ref_code, spec_seq = _tr.next_milestone_ref(spec_row["spec_id"])
    except Exception as e:
        print(f"[spec] ref_code lookup failed for todo {todo_id}: {e}", flush=True)

    cols = [
        "id", "owner_id", "project_id", "tenant_id", "workspace_id",
        "session_id", "title", "original_text", "language", "status",
        "todo_id",
    ]
    vals: list[Any] = [
        ms_id, owner_id, project_id, tenant_id, workspace_id,
        session_id, title[:256], original_text[:4000] if original_text else "",
        language, status, todo_id,
    ]
    if ref_code is not None and spec_seq is not None:
        cols.extend(["ref_code", "spec_seq"])
        vals.extend([ref_code, spec_seq])

    placeholders = ", ".join(["%s"] * len(vals))
    col_list = ", ".join(cols)
    returning = ", ".join(_MILESTONE_COLUMNS)
    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"INSERT INTO milestones ({col_list}) VALUES ({placeholders}) "
                f"RETURNING {returning}",
                vals,
            )
            row = cur.fetchone()
            row_dict = dict(row) if row else None
    except Exception as e:
        print(f"[spec] create_milestone_for_todo failed: {e}", flush=True)
        return None
    _tr.audit_create("milestone", row_dict, extra={"project_id": project_id})
    return row_dict


def list_milestones_for_todo(todo_id: str) -> list[dict]:
    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(_MILESTONE_COLUMNS)} FROM milestones "
                "WHERE todo_id = %s ORDER BY added_at ASC",
                (todo_id,),
            )
            return [dict(r) for r in (cur.fetchall() or [])]
    except Exception as e:
        print(f"[spec] list_milestones_for_todo({todo_id}) failed: {e}", flush=True)
        return []


def list_milestones_for_spec(spec_id: str) -> list[dict]:
    """Every milestone across every todo of a spec, newest first.
    Used by the admin endpoint + recovery agent."""
    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"SELECT m.{', m.'.join(_MILESTONE_COLUMNS)} FROM milestones m "
                "JOIN todos t ON t.id = m.todo_id "
                "WHERE t.spec_id = %s ORDER BY m.added_at DESC",
                (spec_id,),
            )
            return [dict(r) for r in (cur.fetchall() or [])]
    except Exception as e:
        print(f"[spec] list_milestones_for_spec({spec_id}) failed: {e}", flush=True)
        return []


def get_milestone(milestone_id: str) -> Optional[dict]:
    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(_MILESTONE_COLUMNS)} FROM milestones "
                "WHERE id = %s",
                (milestone_id,),
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        print(f"[spec] get_milestone({milestone_id}) failed: {e}", flush=True)
        return None


def update_milestone_status(
    milestone_id: str, status: str,
    *,
    pr_url: str = "",
    pr_branch: str = "",
    commit_sha: str = "",
    error: str = "",
    no_diff: bool = False,
    no_diff_reason: str = "",
    no_change_verified: bool = False,
    execution_outcome: Optional[dict] = None,
) -> Optional[dict]:
    """Partial update of a milestone. Only touches the fields passed;
    the rest are left untouched. `error` lands in data.last_error for
    post-mortem inspection without adding a dedicated column.

    A4 (2026-05-12): when `no_diff=True`, also persists data.no_diff +
    data.no_diff_reason so customer-facing renderers can show "no
    changes needed" instead of falsely claiming a build.

    2026-08-20: `no_change_verified` (only meaningful alongside no_diff)
    persists the GATE-3 disk-verified stamp (v2/no_change_evidence) so the
    finalize DB-union pass can exempt a PROVEN no-op from the
    empty-completion guard. Callers must pass the pipeline-stamped value —
    never model self-report (tripwire-walled)."""
    # Capture pre-status before the UPDATE so the audit log captures
    # the real `from_state`. One PK lookup on milestones.
    prev_row: Optional[dict] = None
    try:
        prev_row = get_milestone(milestone_id)
    except Exception:
        prev_row = None

    # ── Cancel guard (2026-05-20) ──────────────────────────────────
    # `cancelled` is terminal by customer action. A stale executor
    # that finishes AFTER the customer clicked ❌ used to flip its
    # milestone `cancelled → complete` here — and finalize then
    # opened a PR for a spec the customer had cancelled. Refuse to
    # move a cancelled milestone to any non-cancelled state except
    # `planning` (the explicit revise/reopen flow legitimately resets
    # milestones to planning).
    if (
        prev_row
        and (prev_row.get("status") or "").lower() == "cancelled"
        and (status or "").lower() not in ("cancelled", "planning")
    ):
        print(
            f"[spec] update_milestone_status({milestone_id}): refusing "
            f"cancelled → {status} — milestone was cancelled by the "
            f"customer; keeping it cancelled.",
            flush=True,
        )
        return prev_row

    set_parts = ["status = %s", "updated_at = NOW()"]
    values: list[Any] = [status]
    if pr_url:
        set_parts.append("pr_url = %s")
        values.append(pr_url)
    if pr_branch:
        set_parts.append("pr_branch = %s")
        values.append(pr_branch)
    if commit_sha:
        set_parts.append("commit_sha = %s")
        values.append(commit_sha)
    # Build data JSONB merge from error + no_diff in one go so we only
    # add ONE `data = data || %s` clause regardless of which fields fire.
    _data_merge: dict = {}
    if error:
        _data_merge["last_error"] = error[:500]
    if no_diff:
        _data_merge["no_diff"] = True
        if no_diff_reason:
            _data_merge["no_diff_reason"] = no_diff_reason[:500]
        # Merge-only jsonb: written ONLY inside the no_diff branch, and read
        # back _is_ok-AND-no_diff-gated (finalize union pass), so a re-failed
        # row can never surface a stale verified exemption (#410 class).
        if no_change_verified:
            _data_merge["no_change_verified"] = bool(no_change_verified)
    # ── 2026-06-11 failure-cause stamp ───────────────────────────────
    # When a milestone is marked `failed`, classify the error string
    # into a coarse cause (zombie_sweep / clone / auth / planner_blocked
    # / analyzer_empty / …) and persist it as data.failure_cause so the
    # ops dashboard can GROUP BY cause instead of grepping last_error.
    # The milestones table's 53% fail-rate was misleading: ~52% of it is
    # zombie-sweeps + clone-failures + stalls (infra/janitor), NOT the
    # planner producing bad plans (~3-4%). The taxonomy already exists
    # (spec_pipeline_v2._classify_failure_cause); reuse it. Imported
    # LAZILY to avoid a spec.py ↔ spec_pipeline_v2 import cycle, and
    # wrapped so a classifier failure never blocks the status write.
    if (status or "").lower() == "failed" and error:
        try:
            from v2.orchestration.spec_pipeline_v2 import (  # noqa: PLC0415
                _classify_failure_cause,
            )
            _data_merge["failure_cause"] = _classify_failure_cause(error)
        except Exception:
            pass
        # harvest W0 — persist the terminal failure cause to the event spine
        # (flag-gated, never-raises) so ops can GROUP BY cause across specs.
        try:
            from observability import pipeline_events as _pe  # noqa: PLC0415

            # Attribute to the OWNING stage (not a hardcoded "execution") via the
            # deterministic cause→owner map, and carry tenant_id — so the self-
            # backlog ledger + any consumer can GROUP BY the real owner.
            from observability.failure_ledger import classify_owner  # noqa: PLC0415
            _fc = _data_merge.get("failure_cause")
            _owner_stage, _ = classify_owner(_fc or "")
            # A milestone row carries todo_id/parent_id, NOT spec_id
            # (_MILESTONE_COLUMNS has no spec_id) — resolve it, else every
            # failure_cause lands with spec_id NULL and the ledger counts 0.
            _fc_spec_id = (prev_row or {}).get("spec_id")
            if not _fc_spec_id and (prev_row or {}).get("parent_kind") == "spec":
                _fc_spec_id = (prev_row or {}).get("parent_id")
            if not _fc_spec_id and (prev_row or {}).get("todo_id"):
                try:
                    with db.get_cursor() as _fc_cur:
                        _fc_cur.execute("SELECT spec_id FROM todos WHERE id = %s",
                                        ((prev_row or {}).get("todo_id"),))
                        _fc_r = _fc_cur.fetchone()
                        _fc_spec_id = dict(_fc_r).get("spec_id") if _fc_r else None
                except Exception:
                    _fc_spec_id = None
            _pe.record(
                kind="failure_cause", ok=False,
                spec_id=_fc_spec_id,
                tenant_id=(prev_row or {}).get("tenant_id"),
                stage=(_owner_stage if _owner_stage != "unknown" else "execution"),
                # Prereq-0 (self-dev): keep the short `error` for the ledger's
                # GROUP BY, but ALSO persist a fuller error slice + a
                # session/transcript pointer, so the diagnosis lane has repro-
                # grade evidence (error[:200] is attribution-grade only).
                detail={"cause": _fc,
                        "milestone_id": milestone_id, "error": error[:200],
                        "error_full": error[:4000],
                        "session_id": (prev_row or {}).get("session_id")},
            )
        except Exception:
            pass
    # ── A2 report contract (2026-07-13): every terminal milestone write emits
    # ONE canonical 4-status report (DONE / DONE_WITH_CONCERNS / BLOCKED /
    # NEEDS_CONTEXT) on the event spine, so an outcome is routable instead of
    # a status string + scattered data keys. Never raises; non-terminal
    # statuses classify to None and emit nothing.
    from v2.report_contract import classify_report, record_report  # noqa: PLC0415
    record_report(  # pure classify + never-raises emit
        report_status=classify_report(
            status, error=error, no_diff=no_diff,
            exec_status=str((execution_outcome or {}).get("status") or ""),
        ),
        stage="execution",
        session_id=(prev_row or {}).get("session_id"),
        milestone_id=milestone_id,
        detail={"milestone_status": (status or "").lower(),
                "todo_id": (prev_row or {}).get("todo_id") or ""},
    )
    # ── harvest W1b — a milestone can't be both complete AND carry an error
    from v2 import write_guards as _wg  # noqa: PLC0415
    _wg.guard_milestone_completion(milestone_id, status, error=error)
    # ── 2026-06-12 executor structured outcome ───────────────────────
    # When the executor's submit_execution_done tool is on
    #, it returns a structured outcome
    # (status complete|partial|blocked, incomplete_items[]). Persist the
    # queryable bits so the executor's real completeness is visible:
    # e.g. how many milestones came back `partial` (made edits but didn't
    # satisfy every acceptance criterion) — invisible before. The full
    # customer_summary is NOT stored here (it's long + the planner's
    # summary is the customer-facing one); we keep status + the
    # unsatisfied-criteria list, which is the observability win.
    if isinstance(execution_outcome, dict) and execution_outcome:
        _exec_status = str(execution_outcome.get("status") or "").strip()
        if _exec_status:
            _data_merge["exec_status"] = _exec_status[:32]
        _incomplete = execution_outcome.get("incomplete_items") or []
        if isinstance(_incomplete, list) and _incomplete:
            _data_merge["exec_incomplete_items"] = [
                str(x)[:200] for x in _incomplete[:20]
            ]
    if _data_merge:
        set_parts.append("data = COALESCE(data, '{}'::jsonb) || %s::jsonb")
        values.append(Json(_data_merge))
    values.append(milestone_id)
    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"UPDATE milestones SET {', '.join(set_parts)} "
                f"WHERE id = %s RETURNING {', '.join(_MILESTONE_COLUMNS)}",
                values,
            )
            row = cur.fetchone()
            row_dict = dict(row) if row else None
    except Exception as e:
        print(f"[spec] update_milestone_status({milestone_id}) failed: {e}", flush=True)
        return None
    if pr_url and row_dict is not None:  # R5.5 pr_opened_at — never raises
        from initiatives import timestamps as _spec_ts  # noqa: PLC0415
        _spec_ts.stamp_pr_opened_for_milestone(milestone_id)
        from initiatives import touch_alerts as _touch  # noqa: PLC0415 — R1.7, never raises
        _touch.schedule_for_milestone(row_dict)
    if prev_row and row_dict:
        _tr.audit_update_state(
            "milestone", prev_row, row_dict,
            extra={"error": error[:200]} if error else None,
        )
    return row_dict


# ─────────────────────────────────────────────────────────────────────
# Rollups — compute todo and spec state from their children
# ─────────────────────────────────────────────────────────────────────

_MILESTONE_TERMINAL: frozenset[str] = frozenset({
    "complete", "cancelled", "skipped", "failed",
})


def roll_up_todo_state(todo_id: str) -> str:
    """Compute a todo's state from its milestones' statuses.
      - every milestone complete               → completed
      - every milestone terminal + ≥1 failed   → failed
      - every milestone terminal + 0 failed    → completed (skipped only)
      - any milestone non-terminal             → executing (if any started)
                                                 / pending (if none started)
    Does NOT write to the DB — caller decides when to persist. Returns
    the computed state string.
    """
    return todo_state_from_milestones(list_milestones_for_todo(todo_id))


def todo_state_from_milestones(ms: list) -> str:
    """PURE: roll_up_todo_state's rule on already-loaded milestone rows (2026-11-04,
    v2/orchestration/status_recompute.py — one rule, no copy)."""
    if not ms:
        return "pending"
    terminal = [m for m in ms if (m.get("status") or "") in _MILESTONE_TERMINAL]
    if len(terminal) == len(ms):
        any_failed = any((m.get("status") or "") == "failed" for m in ms)
        return "failed" if any_failed else "completed"
    any_started = any(
        (m.get("status") or "") not in ("intake", "pending") for m in ms
    )
    return "executing" if any_started else "pending"


def roll_up_spec_state(spec_id: str) -> str:
    """Compute spec state from its todos' states.
      - all todos terminal + all completed     → completed
      - all todos terminal + ≥1 failed         → partial_success (if ≥1 done)
                                                 / failed (if 0 done)
      - any todo non-terminal                  → executing
    """
    return spec_state_from_todos(list_todos_for_spec(spec_id))


def spec_state_from_todos(todos: list) -> str:
    """PURE: roll_up_spec_state's rule on already-loaded todo rows (2026-11-04,
    v2/orchestration/status_recompute.py — one rule, no copy)."""
    if not todos:
        return "failed"
    _TODO_TERMINAL = {"completed", "failed", "cancelled", "skipped"}
    terminal = [t for t in todos if (t.get("state") or "") in _TODO_TERMINAL]
    if len(terminal) != len(todos):
        return "executing"
    done = [t for t in todos if (t.get("state") or "") == "completed"]
    failed = [t for t in todos if (t.get("state") or "") == "failed"]
    if failed and done:
        return "partial_success"
    if done and not failed:
        return "completed"
    return "failed"


__all__ = [
    "SpecError",
    "create_spec",
    "get_spec",
    "list_specs_for_session",
    "update_spec",
    "create_todo",
    "create_todos_bulk",
    "list_todos_for_spec",
    "update_todo",
    "infer_scope_hint",
    "persist_spec_bundle",
    "create_milestone_for_todo",
    "list_milestones_for_todo",
    "list_milestones_for_spec",
    "get_milestone",
    "update_milestone_status",
    "roll_up_todo_state",
    "roll_up_spec_state",
    "todo_state_from_milestones",
    "spec_state_from_todos",
]
