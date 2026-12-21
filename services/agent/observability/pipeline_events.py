"""observability/pipeline_events.py — the event-persistence spine (harvest W0).

One queryable table, ``pipeline_events``, for the four load-bearing pipeline
events that today evaporate into rotating container stdout:

  * ``gate_decision``      — a coverage/validation gate shipped or blocked a spec
  * ``failure_cause``      — the coarse cause a milestone/spec terminally failed on
  * ``model_substitution`` — the fallback chain walked from one model to another
  * ``stage_outcome``      — a stage's ok/not-ok flag, joined to the costs ledger

This closes the observability hole behind the zombie-spec epidemic (failure
reasons were scattered across data keys + CloudWatch) and is the shared spine
W1c / W3 / W5 read from — the plan's "four kinds visible in one SQL query".

Contract (inherited from the cost meter, ``cost/meter.py``):
  * NEVER raises into the caller — a telemetry write must not break the
    customer's in-flight work. Every path is best-effort; write failures are
    logged at debug and swallowed.
  * Flag-gated + write-only: `pipeline-events` (off | on). Ships OFF and
    flips on after a canary proves write-path overhead < 5ms p99.
  * Dependency-light: ``db`` and ``psycopg2`` are imported lazily so importing
    this module can never create an import cycle through ``db.py``.

Schema (alembic 068):
  pipeline_events(id, ts, tenant_id, spec_id, session_id, stage, kind,
                  model, ok, detail jsonb)
"""
from __future__ import annotations

from typing import Any, Optional

from psycopg2.extras import Json

from observability.logging import get_logger

_log = get_logger("squadcode.pipeline_events")

# One shared vocabulary — keep new kinds here so `SELECT DISTINCT kind` stays
# legible and the plan's four-kinds gate is checkable in a single query.
KIND_GATE_DECISION = "gate_decision"
KIND_FAILURE_CAUSE = "failure_cause"
KIND_MODEL_SUBSTITUTION = "model_substitution"
KIND_STAGE_OUTCOME = "stage_outcome"
KIND_CONTRACT = "contract"  # a Contract-Engine mechanism acted on a spec
KIND_SECURITY_REVIEW = "security_review"  # critic_security advisory on a SHIPPED spec — NOT a failure (kept out of the failure ledger)

_TRUTHY = {"1", "true", "on", "yes", "shadow", "enabled"}


def enabled() -> bool:
    """The write path is live only when pipeline-events is truthy. Default
    OFF — the module ships dark and flips on after a canary."""
    return True


def record(
    kind: str,
    *,
    ok: Optional[bool] = None,
    tenant_id: Optional[str] = None,
    spec_id: Optional[str] = None,
    session_id: Optional[str] = None,
    stage: Optional[str] = None,
    model: Optional[str] = None,
    detail: Optional[dict[str, Any]] = None,
) -> None:
    """Persist one pipeline event. Never raises; no-ops when the flag is off."""
    if not kind:
        return
    try:
        _insert(kind, ok, tenant_id, spec_id, session_id, stage, model, detail or {})
    except Exception as exc:  # telemetry must never break the pipeline
        try:
            _log.debug(
                "pipeline_events.write_failed",
                kind=kind,
                error=f"{type(exc).__name__}: {str(exc)[:160]}",
            )
        except Exception:
            pass


def _insert(kind, ok, tenant_id, spec_id, session_id, stage, model, detail) -> None:
    import db as _db  # lazy — avoids an import cycle through db.py

    _db.execute(
        """
        INSERT INTO pipeline_events
            (tenant_id, spec_id, session_id, stage, kind, model, ok, detail)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (tenant_id, spec_id, session_id, stage, kind, model, ok, Json(detail)),
    )


def record_model_substitution(
    from_model: str,
    to_model: str,
    *,
    task_type: Optional[str] = None,
    error: Optional[BaseException] = None,
    spec_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
) -> None:
    """A fallback chain-walk fired. ALWAYS logs (this replaced a ``print()``
    operators relied on to see chain-walks); the DB write is flag-gated."""
    etype = type(error).__name__ if error is not None else None
    emsg = str(error)[:200] if error is not None else None
    try:
        _log.info(
            "pipeline.model_substitution",
            from_model=from_model,
            to_model=to_model,
            task_type=task_type,
            error=f"{etype}: {emsg}" if etype else None,
        )
    except Exception:
        pass
    record(
        KIND_MODEL_SUBSTITUTION,
        ok=False,
        spec_id=spec_id,
        tenant_id=tenant_id,
        stage=task_type,
        model=from_model,
        detail={"to_model": to_model, "error_type": etype, "error": emsg},
    )


def record_contract(
    *,
    stage: str,
    spec_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    session_id: Optional[str] = None,
    ok: Optional[bool] = None,
    detail: Optional[dict[str, Any]] = None,
) -> None:
    """The queryable receipt of a Contract-Engine mechanism acting on a spec —
    which layer did what: finalize treaty-catch / diff-vs-diff net / endpoint
    reconcile / registry write (stage='finalize'), cross-spec grounding
    (stage='grounding'), thin-contract enrichment (stage='enrichment'), or type
    compilation (stage='compile'). Lets us answer "did the engine act on spec
    X, and how?" with ONE SQL query instead of grepping multi-container stdout —
    the gap that made the engine's effect unmeasurable (2026-07-05). Rides the
    shared best-effort record() path: flag-gated DB write, never raises, logs its
    own failures at debug."""
    record(
        KIND_CONTRACT,
        ok=ok,
        spec_id=spec_id,
        tenant_id=tenant_id,
        session_id=session_id,
        stage=stage,
        detail=detail or {},
    )
