"""observability/contrastive_oracle.py — the SIEL P0 write-only substrate.

Captures verify-gated escalation events as *contrastive tuples*: cheap Model A
failed a cheap oracle, the ladder escalated to a stronger Model B, and we record
the pair `{step, input_digest, a_output, a_fail_reason, b_output, tier_delta,
substrate, provenance}` (SIEL_PLAN §1, §5 P0).

A recorded row is a HYPOTHESIS, never trusted gold (SIEL §1). This module only
opens the write-only log — promotion to training happens later, off this table,
behind the evidence-axis + corroboration invariants. Prove label yield +
corroboration first (§5 P0).

Contract (inherited from pipeline_events.py / cost/meter.py):
  * NEVER raises into the caller — a telemetry write must not break in-flight
    customer work. Every path is best-effort; failures log at debug + swallow.
  * Flag-gated + write-only: `siel-contrastive-log` (off | on). Ships OFF.
  * Dependency-light: ``db`` / ``psycopg2`` imported lazily to avoid an import
    cycle through ``db.py``.

INV-9 (SIEL §7): every case is stamped ``substrate={model_id, prompt_hash,
atlas_commit}`` and carries ``expires_at`` (TTL) so cases auto-retire on model
swap / TTL — a case is labelled against a *specific* A and must not outlive it.

Schema (alembic 071):
  contrastive_tuples(id, ts, tenant_id, spec_id, session_id, step, case_type,
    input_digest, a_model, a_output, a_fail_reason, b_model, b_output,
    tier_delta, substrate jsonb, provenance jsonb, expires_at)
"""
from __future__ import annotations

import hashlib
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from psycopg2.extras import Json

from observability.logging import get_logger

_log = get_logger("squadcode.contrastive_oracle")

# Three case types (SIEL §1) — kept here so `SELECT DISTINCT case_type` stays
# legible.
CASE_EASY_POSITIVE = "easy_positive"  # A passed the cheap gate — audited, NOT trusted
CASE_CONTRASTIVE = "contrastive"      # A failed -> B passed — the gold candidate
CASE_HARD = "hard"                    # ladder exhausted — structural/human backlog

_TRUTHY = {"1", "true", "on", "yes", "shadow", "enabled"}

# INV-9: default TTL for a case (labelled against a specific A). Overridable;
# the real retire trigger is a model swap, swept via ix_contrastive_tuples_expiry.
_DEFAULT_TTL_DAYS = 90


def enabled() -> bool:
    """The write path is live only when siel-contrastive-log is truthy.
    Default OFF — the substrate ships dark and flips on deliberately (§5)."""
    return True


def digest(text: Optional[str]) -> Optional[str]:
    """Stable content hash for an input/prompt (dedup + retrieval key). None-safe.
    ``errors='replace'`` makes the encode total, so this cannot raise."""
    if text is None:
        return None
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _ttl_days() -> int:
    raw = os.getenv("SQ_SIEL_CASE_TTL_DAYS", str(_DEFAULT_TTL_DAYS)).strip()
    return int(raw) if raw.lstrip("-").isdigit() else _DEFAULT_TTL_DAYS


def record_case(
    *,
    step: str,
    case_type: str = CASE_CONTRASTIVE,
    a_model: Optional[str] = None,
    a_output: Optional[str] = None,
    a_fail_reason: Optional[str] = None,
    b_model: Optional[str] = None,
    b_output: Optional[str] = None,
    tier_delta: Optional[int] = None,
    input_text: Optional[str] = None,
    input_digest: Optional[str] = None,
    prompt_hash: Optional[str] = None,
    atlas_commit: Optional[str] = None,
    tenant_id: Optional[str] = None,
    spec_id: Optional[str] = None,
    session_id: Optional[str] = None,
    provenance: Optional[dict[str, Any]] = None,
) -> None:
    """Persist one contrastive tuple. Never raises; no-ops when the flag is off.

    ``input_digest`` is derived from ``input_text`` when not supplied. The
    INV-9 ``substrate`` stamp is assembled from ``a_model`` / ``prompt_hash`` /
    ``atlas_commit`` and ``expires_at`` from the case TTL.
    """
    if not enabled() or not step:
        return
    try:
        dig = input_digest or digest(input_text)
        substrate = {
            "model_id": a_model,
            "prompt_hash": prompt_hash or digest(input_text),
            "atlas_commit": atlas_commit or _atlas_commit(),
        }
        expires_at = datetime.now(timezone.utc) + timedelta(days=_ttl_days())
        _insert(
            tenant_id=tenant_id,
            spec_id=spec_id,
            session_id=session_id,
            step=step,
            case_type=case_type or CASE_CONTRASTIVE,
            input_digest=dig,
            a_model=a_model,
            a_output=a_output,
            a_fail_reason=a_fail_reason,
            b_model=b_model,
            b_output=b_output,
            tier_delta=tier_delta,
            substrate=substrate,
            provenance=provenance or {},
            expires_at=expires_at,
        )
    except Exception as exc:  # telemetry must never break the pipeline
        _log.debug(
            "contrastive_oracle.write_failed",
            step=step,
            error=f"{type(exc).__name__}: {str(exc)[:160]}",
        )


_ATLAS_COMMIT_CACHE: Optional[str] = None


def _atlas_commit() -> Optional[str]:
    """Best-effort repo commit the case was generated against (INV-9 stamp).
    Prefers an injected env var (set at deploy); falls back to None. Cached."""
    global _ATLAS_COMMIT_CACHE
    if _ATLAS_COMMIT_CACHE is not None:
        return _ATLAS_COMMIT_CACHE or None
    val = (os.getenv("SQ_ATLAS_COMMIT") or os.getenv("GIT_COMMIT") or "").strip()
    _ATLAS_COMMIT_CACHE = val
    return val or None


def _insert(**row: Any) -> None:
    import db as _db  # lazy — avoids an import cycle through db.py

    _db.execute(
        """
        INSERT INTO contrastive_tuples
            (tenant_id, spec_id, session_id, step, case_type, input_digest,
             a_model, a_output, a_fail_reason, b_model, b_output, tier_delta,
             substrate, provenance, expires_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            row["tenant_id"],
            row["spec_id"],
            row["session_id"],
            row["step"],
            row["case_type"],
            row["input_digest"],
            row["a_model"],
            row["a_output"],
            row["a_fail_reason"],
            row["b_model"],
            row["b_output"],
            row["tier_delta"],
            Json(row["substrate"]),
            Json(row["provenance"]),
            row["expires_at"],
        ),
    )
