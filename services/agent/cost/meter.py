"""cost/meter.py — single chokepoint for spend recording + cap enforcement.

Every LLM completion, preview deploy, build run, and smoke run flows
through `charge()`. The function:
  1. Computes cents (from token counts × model pricing, or accepts an
     explicit amount for non-token kinds).
  2. Inserts a row into `costs` (admin-only ledger).
  3. Increments `v2_sessions.cost_cents_running` and the precise
     `v2_sessions.cost_micros_running` (alembic 116) for the spec.
  4. Returns the amount charged so callers can log it.

`cap_status()` answers "is this spec still under its cap?" without
charging. Callers use it BEFORE expensive operations to short-circuit.

`CapBlocked` is the exception raised when an operation would exceed the
cap and the caller asks meter to enforce. Most call sites prefer the
soft check (`cap_status`) so they can pause cleanly with a user message
instead of a stack trace.

NEVER raises in normal operation — a metering failure must not block
real work. Errors are logged and swallowed.
"""
from __future__ import annotations

import json
from typing import Any, Literal, Optional

import db
from cost.pricing import (
    _CACHE_WRITE_FALLBACK_MULTIPLIER,
    BUILD_CENTS_PER_MINUTE,
    PREVIEW_CENTS_PER_HOUR,
    SMOKE_CENTS_PER_RUN,
    cache_read_cents_per_1m,
    cache_read_fallback_fraction,
    cache_write_cents_per_1m,
    price_for_model,  # noqa: F401 — re-exported; tests patch meter.price_for_model
    token_cents,
)


def _cache_in_cents(model: str, in_price_cents: float) -> float:
    """Per-model cache-read rate (cents/1M): the DB rate when known, else a
    family-aware fraction of input (10% Anthropic / 20% others). See
    pricing.cache_read_fallback_fraction."""
    r = cache_read_cents_per_1m(model)
    return r if r is not None else in_price_cents * cache_read_fallback_fraction(model)


def _cache_write_cents(model: str, in_price_cents: float) -> float:
    """Per-model cache-WRITE rate (cents/1M): the DB rate when known, else
    the legacy input × 1.25 surcharge. See pricing.cache_write_cents_per_1m
    — every model keeps 1.25× unless its DB row overrides it (backward-compat)."""
    r = cache_write_cents_per_1m(model)
    return r if r is not None else in_price_cents * _CACHE_WRITE_FALLBACK_MULTIPLIER

CostKind = Literal["tokens", "preview_hours", "build_minutes", "smoke_runs", "misc"]


class CapBlocked(Exception):
    """Raised when a charge would exceed the spec's per-spec cost cap and
    the caller opted into hard enforcement via `enforce_cap=True`."""

    def __init__(self, used_cents: int, cap_cents: int, would_charge: int):
        self.used_cents = used_cents
        self.cap_cents = cap_cents
        self.would_charge = would_charge
        super().__init__(
            f"cost cap reached: used={used_cents}c cap={cap_cents}c "
            f"would_charge={would_charge}c"
        )


# ── Token cost computation ──────────────────────────────────────────────

def _cents_from_tokens(
    *,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
) -> int:
    """Compute charge in cents from token counts + model pricing.

    Cache pricing:
      regular input @ in_price
      cache_read   @ real DB rate, else family-aware fallback (10% Anthropic
                     / 20% others — see _cache_in_cents)
      cache_write  @ real DB rate (cache_write_per_1m_usd), else in_price × 1.25
                     (backward-compat — see _cache_write_cents)
      output       @ out_price
    """
    # Input excludes cache reads/writes (each priced at its own rate). All
    # four rates — incl. a prompt-size tier (> threshold → tier rates for the
    # whole request) — come from pricing.rates_for via token_cents.
    cents_float = token_cents(model, input_tokens, output_tokens,
                              cache_read_tokens, cache_write_tokens) * _peak(model)
    # ── 2026-05-15 fix (Phase 1b): no more 1¢ floor ─────────────────
    # Previous behavior charged a 1¢ minimum on every token-bearing
    # call, which inflated atlas_embed by 150× ($1,576 ledger vs $0.12
    # real cost over 7 days) because each Titan v2 call is fractional
    # cents. Now we honestly return 0 for sub-cent calls. The admin
    # dashboard recomputes via `micros_from_tokens` for granular display.
    return max(0, int(round(cents_float)))


def micros_from_tokens(
    *,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> int:
    """Same math as `_cents_from_tokens` but in MICRO-CENTS (cents × 100).

    Use this in admin-dashboard rollups when you want to sum tiny-call
    rows accurately. The ledger's `amount_cents` rounds sub-cent calls
    to 0; this returns the un-rounded value × 100 so summing 100 such
    calls produces real cents.

    Example:
      Titan v2 call: 40 tokens × $0.02/M = $0.0000008 = 0.00008 cents
      micros = 0.00008 × 100 = 0.008 micro-cents → rounded to 0
      But 10,000 such calls = 0.8 cents (showable as $0.008)
    """
    cents_float = token_cents(model, input_tokens, output_tokens,
                              cache_read_tokens, cache_write_tokens)
    return max(0, int(round(cents_float * 100)))


def _peak(model: str) -> float:
    """Time-of-day multiplier at booking time (DeepSeek peak = 2x; 1.0 for every
    other model) — pricing.peak_multiplier, docshaiku 2026-11-11."""
    from datetime import datetime, timezone  # noqa: PLC0415

    from cost.pricing import peak_multiplier  # noqa: PLC0415
    return peak_multiplier(model, datetime.now(timezone.utc))


def _micros_for_charge(
    kind: str,
    model: Optional[str],
    amount_cents: int,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    overridden: bool,
) -> int:
    """Precise per-call cost in MICRO-DOLLARS (dollars × 1_000_000).

    `amount_cents` rounds sub-cent calls to 0, so summing it under-counts
    agentic-spec spend ~1.9x. This returns the un-rounded value the ledger
    stores in `costs.amount_micros`. Token rows are priced via `cost_dollars`
    — the SAME function /cost/calls' `real_dollars` uses — so what we STORE
    equals what ops SEE. Whole-cent kinds (preview/build/smoke/misc) and
    explicit `amount_cents` overrides convert exactly (1¢ = 10_000 micro-$).
    """
    default = int(amount_cents) * 10_000
    if not (kind == "tokens" and model and not overridden):
        return default
    try:
        from cost.pricing import cost_dollars
        return int(round(cost_dollars(
            model,
            input_tokens or 0,
            output_tokens or 0,
            cache_read_tokens or 0,
            cache_write_tokens or 0,
        ) * _peak(model) * 1_000_000))
    except Exception as _mx:
        # Rare — cost_dollars is total. Keep the cents×10_000 default and
        # log; a lost precise price must not vanish silently in money code.
        from observability.logging import get_logger
        get_logger("cost.meter").warning(
            "micros pricing failed for model=%s (%s) — cents×10_000 fallback",
            model, _mx,
        )
        return default


def _cents_matching_micros(kind: str, amount_cents: int, amount_micros: int, overridden: bool) -> int:
    """A token row's cents = its booked micros, rounded (opscost 2026-11-12).

    _cents_from_tokens prices WITHOUT the booking-time multiplier (DeepSeek
    peak 2x), so amount_cents — and the spec running totals / caps fed by it —
    booked peak calls at half while amount_micros had the real price. Deriving
    the cents from the micros keeps both columns one price. cost-cents-from-micros
    (default on; "off" = the previous token-priced cents)."""
    if kind != "tokens" or overridden or amount_micros is None:
        return amount_cents
    return max(0, int(round(int(amount_micros) / 10_000)))


# ── Projects attribution (alembic 100) ─────────────────────────────────

_LEGACY_INSERT = """
    INSERT INTO costs (
        spec_id, session_id, todo_id, project_id, tenant_id,
        kind, model,
        amount_cents, amount_micros, input_tokens, output_tokens,
        cache_read_tokens, cache_write_tokens, metadata,
        stage, latency_ms
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""

_ATTR_INSERT = """
    INSERT INTO costs (
        spec_id, session_id, todo_id, project_id, tenant_id,
        kind, model,
        amount_cents, amount_micros, input_tokens, output_tokens,
        cache_read_tokens, cache_write_tokens, metadata,
        stage, latency_ms,
        initiative_id, milestone_id, feature_id, project_stage
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
              %s, %s, %s, %s)
"""

# Flips to False when the attribution columns are missing (new code running
# before alembic 100) — then rows are written the legacy way, never lost.
_ATTR_COLUMNS_OK = True


def _project_attribution(initiative_id, milestone_id, feature_id, project_stage) -> dict:
    """{initiative_id, milestone_id, feature_id, project_stage, tenant_id} or {}.
    Explicit kwargs win; otherwise the caller's billing context."""
    if not initiative_id:
        try:
            from cost import context as _cc  # noqa: PLC0415
            c = _cc.get()
            if not c.initiative_id:
                return {}
            return {"initiative_id": c.initiative_id, "milestone_id": c.milestone_id,
                    "feature_id": c.feature_id, "project_stage": c.project_stage,
                    "tenant_id": c.tenant_id}
        except Exception as e:  # attribution is enrichment, never a blocker
            from observability.logging import get_logger  # noqa: PLC0415
            get_logger("cost.meter").debug("project attribution context unreadable: %s", e)
            return {}
    return {"initiative_id": initiative_id, "milestone_id": milestone_id,
            "feature_id": feature_id, "project_stage": project_stage}


def _insert_cost_row(cur, row: tuple, attr: dict) -> None:
    """INSERT one costs row — with the project columns when attributed."""
    global _ATTR_COLUMNS_OK
    if attr and _ATTR_COLUMNS_OK:
        try:
            cur.execute("SAVEPOINT cost_attr")
            cur.execute(_ATTR_INSERT, row + (
                attr.get("initiative_id"), attr.get("milestone_id"),
                attr.get("feature_id"), attr.get("project_stage")))
            cur.execute("RELEASE SAVEPOINT cost_attr")
            return
        except Exception as e:  # noqa: BLE001
            # Never lose the row over attribution: undo the attributed INSERT
            # and write the legacy row. A deadlock aborts the whole tx — then
            # ROLLBACK TO fails and the caller's deadlock retry replays it.
            if getattr(e, "pgcode", None) == "40P01":
                raise
            cur.execute("ROLLBACK TO SAVEPOINT cost_attr")
            from observability.logging import get_logger  # noqa: PLC0415
            if getattr(e, "pgcode", None) == "42703":  # undefined_column: pre-alembic-100
                _ATTR_COLUMNS_OK = False
                get_logger("cost.meter").warning(
                    "costs.initiative_id missing (pre-alembic-100) — writing unattributed rows")
            else:
                get_logger("cost.meter").warning("attributed cost insert failed (%s) — "
                                                 "writing the row unattributed", e)
    cur.execute(_LEGACY_INSERT, row)


def _resolve_attribution(**fields) -> dict:
    """cost/attribution.resolve, fail-soft: on an unexpected error the fields
    pass through unchanged (a cost row is never lost over attribution). The
    strict-mode UnattributedCost (CI guard) is the one exception that escapes."""
    from cost import attribution as _ca  # noqa: PLC0415
    try:
        return _ca.resolve(fields)
    except _ca.UnattributedCost:
        raise
    except Exception as e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("cost.meter").warning("cost attribution resolve failed: %s", e)
        return dict(fields, _meta={})


def _attribute(spec_id, session_id, todo_id, project_id, tenant_id, stage, attr, metadata):
    """Resolve a row's attribution: context → deterministic id joins → platform
    bucket → named+counted "unattributed" (cost/attribution.py). Returns the
    resolved (spec_id, session_id, todo_id, project_id, tenant_id, stage,
    project-attr dict, metadata dict)."""
    res = _resolve_attribution(
        spec_id=spec_id, session_id=session_id, todo_id=todo_id,
        project_id=project_id, tenant_id=tenant_id, stage=stage,
        initiative_id=attr.get("initiative_id"))
    ini = None
    if res.get("initiative_id") and not attr.get("initiative_id"):
        ini = res["initiative_id"]
    elif res.get("_spec_initiative_id") and not attr:
        # A spec of a project: tag the row with it (the project rollup counts
        # spec rows once, through the spec — initiatives/costs._planning_rows
        # only reads spec-less rows, so this never double counts).
        ini = res["_spec_initiative_id"]
    if ini:
        attr = {"initiative_id": ini, "milestone_id": None, "feature_id": None,
                "project_stage": None}
    meta = dict(metadata or {})
    for k, v in (res.get("_meta") or {}).items():
        meta.setdefault(k, v)
    return (res["spec_id"], res["session_id"], res["todo_id"], res["project_id"],
            res["tenant_id"], res["stage"], attr, meta)


# ── Public API ──────────────────────────────────────────────────────────

def _todo_fk_fallback_on() -> bool:
    return True


def _todo_fk_row(e: Exception, row: tuple, meta: dict) -> Optional[tuple]:
    """A todo_id that is not a todos row (review_repair's synthetic "review_repair",
    sq-advisor-root 2026-11-20) violates fk_costs_todo: the row to retry with — same row,
    todo link dropped (kept in metadata.todo_ref) — or None. cost-todo-fk-fallback."""
    es = str(e).lower()
    if row[2] is None or not _todo_fk_fallback_on():
        return None
    if "fk_costs_todo" not in es and not (getattr(e, "pgcode", None) == "23503" and "todo" in es):
        return None
    meta["todo_ref"] = str(row[2])[:64]
    return (*row[:2], None, *row[3:13], json.dumps(meta), *row[14:])


def charge(
    *,
    spec_id: Optional[str] = None,
    session_id: Optional[str] = None,
    todo_id: Optional[str] = None,
    project_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    kind: CostKind,
    model: Optional[str] = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    preview_seconds: float = 0.0,
    build_seconds: float = 0.0,
    smoke_runs: int = 0,
    amount_cents: Optional[int] = None,
    metadata: Optional[dict[str, Any]] = None,
    stage: Optional[str] = None,
    latency_ms: Optional[int] = None,
    enforce_cap: bool = False,
    initiative_id: Optional[str] = None,
    milestone_id: Optional[int] = None,
    feature_id: Optional[int] = None,
    project_stage: Optional[str] = None,
) -> int:
    """Record a cost row and update the spec's running total.

    Returns the amount charged in cents.

    Pricing rules:
      - kind="tokens": cents derived from model + token counts
      - kind="preview_hours": cents = preview_seconds / 3600 × PREVIEW_CENTS_PER_HOUR
      - kind="build_minutes": cents = build_seconds / 60 × BUILD_CENTS_PER_MINUTE
      - kind="smoke_runs":    cents = smoke_runs × SMOKE_CENTS_PER_RUN
      - kind="misc":          must pass `amount_cents` explicitly

    `amount_cents` overrides everything if given.

    `enforce_cap=True` raises CapBlocked if this charge would push the
    spec over its tenant's per-spec cap. Default False — callers
    typically prefer `cap_status()` for soft checks.

    NEVER raises on metering errors (DB blip, etc.) — logs + returns 0.
    """
    if amount_cents is None:
        if kind == "tokens" and model:
            amount_cents = _cents_from_tokens(
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
            )
        elif kind == "preview_hours" and preview_seconds > 0:
            amount_cents = max(1, int(round(preview_seconds / 3600 * PREVIEW_CENTS_PER_HOUR)))
        elif kind == "build_minutes" and build_seconds > 0:
            amount_cents = max(1, int(round(build_seconds / 60 * BUILD_CENTS_PER_MINUTE)))
        elif kind == "smoke_runs" and smoke_runs > 0:
            amount_cents = smoke_runs * SMOKE_CENTS_PER_RUN
        else:
            amount_cents = 0
        _amount_overridden = False
    else:
        _amount_overridden = True

    # ── Precise micro-dollar amount (2026-07-07 money-accuracy fix) ──
    # amount_cents rounds sub-cent calls to 0, undercounting the rollups
    # ~1.9x on agentic specs (hundreds of sub-cent execution/planning
    # calls). Store the UNROUNDED cost in micro-dollars (dollars × 1e6).
    # For token rows we use cost_dollars — the SAME function /cost/calls'
    # `real_dollars` uses — so what we STORE equals what ops SEE. An
    # explicit amount_cents override (misc rows) and non-token kinds are
    # already whole cents → exact ×10_000 (1¢ = 10_000 micro-dollars).
    amount_micros = _micros_for_charge(
        kind, model, amount_cents,
        input_tokens, output_tokens,
        cache_read_tokens, cache_write_tokens,
        _amount_overridden,
    )
    amount_cents = _cents_matching_micros(kind, amount_cents, amount_micros, _amount_overridden)

    # ── 2026-05-20: persist token-call rows even at 0 cents ─────────
    # Founder mandate: EVERY LLM call must be visible in the admin Ops
    # ledger, regardless of stage or caller. Two classes of call were
    # silently dropped at this early-return before:
    #   • sub-cent calls — tiny Nova/Titan classification/metadata
    #     calls round to 0 cents, so the row was never written and the
    #     call was invisible in the per-call ledger.
    #   • failure-telemetry rows — `_log_failure` writes amount_cents=0
    #     to count burned cycles, but the row it intends to write never
    #     landed because of this same return.
    # For kind="tokens" we now fall through to the INSERT at 0 cents.
    # The admin UI recomputes real_dollars from tokens × pricing, so a
    # 0-cent row still reports accurate sub-cent spend. Non-token zero
    # charges (preview/build/smoke/misc with nothing to record) are
    # still skipped — there is genuinely nothing to persist.
    if amount_cents <= 0 and kind != "tokens":
        return 0

    # Hard cap enforcement (opt-in). Only meaningful for a positive
    # charge. Compared in micro-dollars (2026-12-25 judges' finding): a
    # sub-cent call rounds to 0 cents, so a cents comparison let a cheap
    # model run past a 1-cent cap forever.
    _micros_pos = int(amount_micros or 0) > 0
    if enforce_cap and (amount_cents > 0 or _micros_pos) and spec_id and tenant_id:
        status = cap_status(spec_id=spec_id, tenant_id=tenant_id)
        cap = status.get("cap_cents")
        _used_m = int(status.get("used_micros") or int(status.get("used_cents") or 0) * _MICROS_PER_CENT)
        _add_m = int(amount_micros) if _micros_pos else amount_cents * _MICROS_PER_CENT
        if cap is not None and _used_m + _add_m > int(cap) * _MICROS_PER_CENT:
            raise CapBlocked(
                used_cents=status["used_cents"],
                cap_cents=cap,
                would_charge=amount_cents,
            )

    # Persist + increment running total. Wrapped in try so meter never
    # blocks the actual work — a missing cost row is recoverable;
    # losing the LLM response or PR is not.
    # Resolve effective stage: prefer the explicit kwarg, fall back to
    # metadata['stage'] for backward compat with callers that haven't
    # migrated to the new kwarg yet. Mirrored into metadata too so the
    # JSONB path stays accurate until all admin views switch to the
    # column (Phase 2 — separate PR).
    _stage = stage
    if _stage is None and metadata:
        _stage = metadata.get("stage")

    # Projects attribution (alembic 100): explicit kwargs win, else the
    # caller's billing context (charge() runs in the caller's thread, where
    # cost.context.project_scope() set it). See initiatives/costs.py.
    _attr = _project_attribution(initiative_id, milestone_id, feature_id, project_stage)
    _ctx_tenant = _attr.pop("tenant_id", None)
    tenant_id = tenant_id or _ctx_tenant

    spec_id, session_id, todo_id, project_id, tenant_id, _stage, _attr, _meta = _attribute(
        spec_id, session_id, todo_id, project_id, tenant_id, _stage, _attr, metadata)
    if _stage and "stage" not in _meta:
        _meta["stage"] = _stage

    # 2026-06-07 H9 fix — wrap the INSERT + UPDATE block in a retry
    # loop for PG deadlock (SQLSTATE 40P01). The two UPDATEs against
    # v2_sessions take row-level locks that race with concurrent
    # charge() calls for the same spec (revise-flow opens a 2nd
    # session for the same spec_id, and both can charge concurrently).
    # Forensics §H9: one 2¢ charge LOST on 2026-06-07 08:37 because
    # the bare `except Exception` below swallowed the deadlock without
    # retrying. Now: up to 3 attempts with jittered backoff. After 3
    # we still swallow + log (the print-not-raise contract from the
    # module docstring is intentional — a lost cost row is bad but a
    # raise here would propagate up through the executor and break
    # the in-flight LLM call).
    import random as _rnd
    import time as _time

    _row = (
        spec_id, session_id, todo_id, project_id, tenant_id,
        kind, model,
        amount_cents, amount_micros,
        input_tokens or None,
        output_tokens or None,
        cache_read_tokens or None,
        cache_write_tokens or None,
        json.dumps(_meta),
        _stage or None,
        int(latency_ms) if latency_ms is not None else None,
    )

    _run_micros = int(amount_micros) if _micros_pos else max(0, amount_cents) * _MICROS_PER_CENT

    def _do_charge_writes() -> None:
        with db.get_cursor() as cur:
            _insert_cost_row(cur, _row, _attr)
            if spec_id and (amount_cents > 0 or _run_micros > 0):
                # 0-cost token rows (failure telemetry) are persisted
                # above for ledger visibility but add nothing to the
                # running total — skip the UPDATE round-trip. A SUB-cent
                # call (0 cents, >0 micros) still feeds the precise
                # micro-dollar running total the cost cap reads.
                # ── 2026-05-16 incident fix ──
                # Pre-fix: `WHERE id = %s` bound to `spec_id`. But
                # v2_sessions.id is a UUID (the session id) and
                # spec_id has the `spec_` prefix — the WHERE matched
                # nothing, so cost_cents_running stayed at 0 forever
                # even though `costs` rows landed correctly. Verified
                # on session 267429c3 / spec_24cb3b8fe: $0.29 in
                # `costs` rolled up to $0.00 in v2_sessions.
                # Sessions store their spec_id in `data->>'spec_id'`
                # (see _v2_persist in spec_pipeline_v2). Updating
                # through that field lets the running total track
                # the spec, no schema migration needed.
                #
                # ── 2026-05-18 fix ──
                # Pre-fix: the UPDATE matched EVERY v2_sessions row
                # sharing this spec_id. Revise creates a 2nd session
                # for the same spec; each charge() then incremented
                # both rows by the FULL amount, and cap_status (which
                # SUMs across rows) read N× the real total. Cap fired
                # at half/third the real budget, premature pause.
                # Fix: scope the UPDATE to a SINGLE row — the latest
                # non-terminal session for this spec_id. Total spec
                # spend is still queryable via SUM across all rows
                # (each row's running total is now correct for THAT
                # session, and summing gives the true cumulative
                # spec spend across revises).
                _session_running_update(cur, amount_cents, _run_micros, spec_id, live_only=True)
                # If no live row matched (all sessions for this spec
                # are terminal — e.g. a late-arriving cost row after
                # finalize), attribute to the most recent row of any
                # state so the cumulative SUM still reflects truth.
                if cur.rowcount == 0:
                    _session_running_update(cur, amount_cents, _run_micros, spec_id, live_only=False)
                if amount_cents > 0:
                    _bump_spec_running(cur, amount_cents, spec_id)  # spec row too (10-29: 18c vs ~$9)

    # PG deadlock retry (SQLSTATE 40P01): the server aborted the txn; the entire INSERT+UPDATE
    # must replay from scratch — there's nothing to commit on the
    # connection we held. db.get_cursor() opens a fresh transaction
    # per call, so calling _do_charge_writes() again is the right
    # primitive.
    _MAX_DEADLOCK_RETRIES = 3
    _attempt = 0
    while True:
        _attempt += 1
        try:
            _do_charge_writes()
            break
        except Exception as e:  # noqa: BLE001
            # Detect PG deadlock via SQLSTATE on the wrapped psycopg
            # error. psycopg2 surfaces it as `errors.DeadlockDetected`
            # but we don't want a hard import here (the import path
            # varies under psycopg2 vs psycopg3); pgcode '40P01' is
            # the stable contract.
            _pgcode = getattr(e, "pgcode", None)
            if _micros_column_missing(e):
                continue   # alembic 116 not applied yet: replay with the cents-only running total
            _is_deadlock = (_pgcode == "40P01") or (
                "deadlock detected" in str(e).lower()
            )
            if _is_deadlock and _attempt < _MAX_DEADLOCK_RETRIES:
                # Jittered backoff so concurrent retriers don't
                # immediately re-collide. 50-200ms is well below the
                # cost meter's call cadence and well above PG's own
                # deadlock detection cycle (~1s).
                _sleep_s = 0.05 + _rnd.random() * 0.15
                print(
                    f"[cost.meter] deadlock detected on attempt "
                    f"{_attempt}/{_MAX_DEADLOCK_RETRIES} "
                    f"(kind={kind} cents={amount_cents} "
                    f"spec={spec_id[:14] if spec_id else '?'}); "
                    f"retrying in {_sleep_s*1000:.0f}ms",
                    flush=True,
                )
                _time.sleep(_sleep_s)
                continue
            _fk_row = _todo_fk_row(e, _row, _meta)   # todo_id not in todos: keep the row, drop the link
            if _fk_row is not None:
                _row = _fk_row
                continue
            # Non-deadlock OR retries exhausted: print, never raise (would break the user's LLM call).
            print(
                f"[cost.meter] charge failed (kind={kind} "
                f"cents={amount_cents} attempt={_attempt}/{_MAX_DEADLOCK_RETRIES}): "
                f"{type(e).__name__}: {e}",
                flush=True,
            )
            break

    # ── Live LLM-call velocity monitor (2026-06-28) ─────────────────────
    # Every LLM completion flows through charge(kind="tokens"), so this is
    # the canonical chokepoint to watch CALL RATE (the gap cumulative-cost
    # caps + per-stage round caps + after-the-fact zombie_sweep all miss —
    # see the spec_9f3527bc0 ~482-calls/hr incident). Best-effort, gated
    # dark ; NEVER raises into the LLM call.
    if kind == "tokens" and spec_id:
        try:
            from cost import velocity_tracker as _vt
            if _vt.V.is_enabled():
                _is_retry = bool((_meta or {}).get("is_retry"))
                _vt.observe(spec_id, now_ts=_time.time(), is_retry=_is_retry)
        except Exception:
            pass

    return amount_cents


def cap_status(*, spec_id: str, tenant_id: str) -> dict[str, Any]:
    """Soft check: is this spec still under its tenant's per-spec cap?

    Returns:
        {
            "within_cap":      bool,
            "used_cents":      int,          # display only (half-up cents)
            "used_micros":     int,          # precise spend; the cap compares this
            "cap_cents":       int | None,   # None = no cap configured
            "remaining_cents": int | None,
            "ratio":           float | None, # used / cap, 0..1+
        }

    A None cap means unlimited (the tenant hasn't opted in to caps).
    Most production tenants SHOULD have a cap configured.
    """
    out: dict[str, Any] = {
        "within_cap": True,
        "used_cents": 0,
        "used_micros": 0,
        "cap_cents": None,
        "remaining_cents": None,
        "ratio": None,
    }
    try:
        try:
            cap = _cap_status_read(out, spec_id, tenant_id)
        except Exception as e:  # noqa: BLE001
            if not _micros_column_missing(e):
                raise
            cap = _cap_status_read(out, spec_id, tenant_id)   # retry with the cents-only total

        if cap is not None:
            cap_m = int(cap) * _MICROS_PER_CENT
            used_m = int(out.get("used_micros") or 0)
            out["cap_cents"] = cap
            out["cap_micros"] = cap_m
            out["remaining_cents"] = max(0, (cap_m - used_m) // _MICROS_PER_CENT)
            out["ratio"] = (used_m / cap_m) if cap_m > 0 else 0.0
            out["within_cap"] = used_m < cap_m
    except Exception as e:  # noqa: BLE001
        print(f"[cost.meter] cap_status failed for spec={spec_id}: {e}", flush=True)
    return out


def _cap_status_read(out: dict, spec_id: str, tenant_id: str):
    """Fill out[used_micros/used_cents]; return the tenant's per-spec cap in cents (None = no cap)."""
    with db.get_cursor() as cur:
        # 2026-05-16: same WHERE-clause bug as the running-total
        # UPDATE in `charge()`. v2_sessions.id is a UUID; spec_id
        # has the `spec_` prefix. Match via `data->>'spec_id'`.
        # Pre-fix this returned used_cents=0 for every spec, so
        # `cap_status` always reported "within_cap=True" and the
        # cap was never enforced. Sum across rows in case multiple
        # sessions share the spec (revise path can create a
        # second session for the same spec_id).
        # Phase G: G8 — also match the legacy nested-spec_id shape
        # that pre-2026-05 sessions wrote into
        # `data.todo_pipeline_v2.spec_id`. Without this OR clause,
        # legacy-schema sessions' running totals roll up to 0 and
        # `within_cap` always returns True for them — the cap is
        # never enforced.
        # 2026-12-25 (judges' finding): read the PRECISE micro-dollar
        # running total. cost_cents_running adds every call rounded to
        # whole cents, so sub-cent calls (DeepSeek v4-flash: every call
        # under half a cent) added 0 and a 1-cent cap never fired.
        # Rows from before alembic 116 (micros NULL) count their cents.
        used_m = _session_used_micros(cur, spec_id)
        out["used_micros"] = used_m
        out["used_cents"] = _cents_of_micros(used_m)

        cur.execute(
            "SELECT cost_cap_cents_per_spec FROM tenants WHERE id = %s",
            (tenant_id,),
        )
        row = cur.fetchone()
        return row["cost_cap_cents_per_spec"] if row else None


def render_customer_cost_line(*, spec_id: str, tenant_id: str) -> str:
    """Render a single live-cost line for customer-facing messages.

    Format:
      "💸 $4.32 / cap $15.00 (29%)"   — when cap is configured
      "💸 $4.32 spent on this spec"   — when no cap
      ""                              — on lookup failure / 0 spend

    Used in per-todo progress messages so the customer sees the
    running cost ticking up as the task progresses. No surprise bills.
    Failures return empty string (the cost line is enrichment, never
    a blocker).
    """
    try:
        s = cap_status(spec_id=spec_id, tenant_id=tenant_id)
    except Exception:
        return ""
    used = int(s.get("used_cents") or 0)
    cap = s.get("cap_cents")
    if used <= 0:
        return ""
    if cap and cap > 0:
        ratio = used / cap
        return (
            f"💸 ${used / 100:.2f} / cap ${cap / 100:.2f} "
            f"({int(ratio * 100)}%)"
        )
    return f"💸 ${used / 100:.2f} spent on this spec"


_MICROS_PER_CENT = 10_000   # 1 cent = 10,000 micro-dollars (costs.amount_micros unit)
# alembic 116 adds v2_sessions.cost_micros_running. Until an install has run it, the
# running-total UPDATE falls back to cents only (flipped off on the first
# "column does not exist" error, so the cost row and the cents total are never lost).
_MICROS_COL = {"on": True}


def _cents_of_micros(micros: int) -> int:
    """Whole cents for display (half up). Never used for the cap comparison."""
    return int((int(micros or 0) + _MICROS_PER_CENT // 2) // _MICROS_PER_CENT)


def _micros_column_missing(e: Exception) -> bool:
    """True once when the error says cost_micros_running does not exist (alembic 116 not
    applied): the caller replays the write with the cents-only SQL."""
    if not _MICROS_COL["on"]:
        return False
    msg = str(e).lower()
    if "cost_micros_running" in msg and ("does not exist" in msg or getattr(e, "pgcode", None) == "42703"):
        _MICROS_COL["on"] = False
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("cost.meter").warning(
            "v2_sessions.cost_micros_running missing (run alembic upgrade head); running total falls back to cents")
        return True
    return False


def _session_running_update(cur, amount_cents: int, amount_micros: int, spec_id: str,
                            *, live_only: bool) -> None:
    """Add one charge to ONE v2_sessions row of the spec (the latest live one, or with
    live_only=False the latest of any state). Feeds the cents total (display, legacy) and
    the precise micro-dollar total (the cost cap). A NULL micro total (row from before
    alembic 116) is seeded from its cents so nothing already spent is forgotten."""
    live = ("AND state NOT IN ('completed', 'failed', 'cancelled', 'expired')"
            if live_only else "")
    target = (f"(SELECT id FROM v2_sessions WHERE data->>'spec_id' = %s {live} "
              "ORDER BY updated_at DESC LIMIT 1)")
    if _MICROS_COL["on"]:
        cur.execute(
            "UPDATE v2_sessions "
            "   SET cost_cents_running = COALESCE(cost_cents_running, 0) + %s, "
            "       cost_micros_running = COALESCE(cost_micros_running, "
            "           COALESCE(cost_cents_running, 0)::bigint * 10000) + %s "
            f" WHERE id = {target}",
            (max(0, int(amount_cents)), max(0, int(amount_micros)), spec_id),
        )
    else:
        cur.execute(
            "UPDATE v2_sessions "
            "   SET cost_cents_running = COALESCE(cost_cents_running, 0) + %s "
            f" WHERE id = {target}",
            (max(0, int(amount_cents)), spec_id),
        )


def _session_used_micros(cur, spec_id: str) -> int:
    """The spec's spend in micro-dollars, summed across its sessions (revise flows open a
    second session; legacy sessions keep the spec id under todo_pipeline_v2)."""
    where = ("WHERE data->>'spec_id' = %s "
             "   OR data->'todo_pipeline_v2'->>'spec_id' = %s")
    if _MICROS_COL["on"]:
        sql = ("SELECT COALESCE(SUM(COALESCE(cost_micros_running, "
               "COALESCE(cost_cents_running, 0)::bigint * 10000)), 0)::bigint AS used FROM v2_sessions ")
        scale = 1
    else:
        sql = "SELECT COALESCE(SUM(cost_cents_running), 0)::bigint AS used FROM v2_sessions "
        scale = _MICROS_PER_CENT
    cur.execute(sql + where, (spec_id, spec_id))
    row = cur.fetchone()
    if not row:
        return 0
    return int((row.get("used") if isinstance(row, dict) else row[0]) or 0) * scale


def _bump_spec_running(cur, amount_cents: int, spec_id: str) -> None:
    """2026-10-29 (spec_07cc82d8: specs.cost_cents_running = 18c vs ~$9 real): the SPEC
    row's running total was only ever fed by the pre-spec back-fill — every charge made
    with spec_id set incremented v2_sessions only. Feed the spec row too (admin + epic
    rollups read it); finalize re-derives it exactly from the ledger (recompute_spec_cost)
    so sub-cent rows are not lost."""
    cur.execute(
        "UPDATE specs SET cost_cents_running = COALESCE(cost_cents_running, 0) + %s WHERE id = %s",
        (amount_cents, spec_id),
    )


SPEC_COST_SQL = (
    "SELECT ROUND(COALESCE(SUM(COALESCE(c.amount_micros / 10000.0, c.amount_cents)), 0))"
    "::bigint AS cents FROM costs c "
    "WHERE c.spec_id = %(spec)s "
    "   OR (%(sess)s <> '' AND c.session_id = %(sess)s "
    "       AND (c.spec_id IS NULL OR c.spec_id = '' OR c.spec_id = %(sess)s))"
)


def recompute_spec_cost(spec_id: str, session_id: str = "") -> Optional[int]:
    """Re-derive specs.cost_cents_running EXACTLY from the costs ledger (precise
    micros, incl. sub-cent rows and rows tagged only with the spec's session).
    Idempotent; returns the new total in cents, None on failure. Never raises.
    (2026-10-29: the running total read 18c for a ~$9 spec.)"""
    if not spec_id:
        return None
    try:
        with db.get_cursor() as cur:
            if not session_id:
                cur.execute("SELECT session_id FROM specs WHERE id = %s", (spec_id,))
                row = cur.fetchone()
                session_id = str((row.get("session_id") if isinstance(row, dict)
                                  else (row[0] if row else "")) or "")
            cur.execute(SPEC_COST_SQL, {"spec": spec_id, "sess": session_id or ""})
            row = cur.fetchone()
            cents = int((row.get("cents") if isinstance(row, dict) else row[0]) or 0)
            cur.execute("UPDATE specs SET cost_cents_running = %s WHERE id = %s",
                        (cents, spec_id))
        return cents
    except Exception as _e:  # noqa: BLE001
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("cost.meter").warning(
            "spec cost recompute failed (non-fatal) spec=%s: %s", (spec_id or "")[:14], _e)
        return None


def attribute_session_costs_to_spec(session_id: str, spec_id: str) -> int:
    """Back-fill: attach a session's UNATTRIBUTED cost rows to a spec_id.

    spec-gen + discovery + intake run BEFORE the spec row exists, so their
    charges land with spec_id=NULL (tagged only by session_id). The moment
    spec-gen creates the spec, call this so that pre-spec output — ~49% of the
    real Sonnet 5 output the meter was missing (2026-07-14 bill audit) — rolls
    up under the spec instead of vanishing from every per-spec view.

    Only touches rows for THIS session that have no spec yet (never steals a
    row already attributed to a different spec — a revise flow reuses the
    session). Also increments the spec's running cost total by the back-filled
    cents. Returns rows updated. Never raises (metering must not break a spec)."""
    if not (session_id and spec_id):
        return 0
    try:
        with db.get_cursor() as cur:
            cur.execute(
                """
                WITH moved AS (
                    UPDATE costs
                       SET spec_id = %s
                     WHERE session_id = %s
                       AND (spec_id IS NULL OR spec_id = '')
                    RETURNING amount_cents
                )
                SELECT COALESCE(SUM(amount_cents), 0), COUNT(*) FROM moved
                """,
                (spec_id, session_id),
            )
            row = cur.fetchone()
            moved_cents = int((row.get("coalesce") if isinstance(row, dict)
                               else row[0]) or 0)
            moved_n = int((row.get("count") if isinstance(row, dict)
                           else row[1]) or 0)
            if moved_cents > 0:
                cur.execute(
                    "UPDATE specs SET cost_cents_running = "
                    "COALESCE(cost_cents_running, 0) + %s WHERE id = %s",
                    (moved_cents, spec_id),
                )
        return moved_n
    except Exception as _e:
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("cost.meter").warning(
            "session→spec cost back-fill failed (non-fatal) sid=%s spec=%s: %s",
            (session_id or "")[:12], (spec_id or "")[:14], _e)
        return 0
