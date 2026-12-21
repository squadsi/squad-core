"""
v2/analysis_store.py — CRUD for persisted, reusable codebase analyses.

Backs the `/analyze` command. The read-only discovery pass already
produces a rich `DiscoveryReport`; today it's discarded after grounding
spec-gen. `/analyze` runs it on demand and persists it here so the
customer gets a ref code (`AN-XXXXXX`) and a later `/build AN-XXXXXX`
can rehydrate the stored discovery as grounding without re-investigating.

Design mirrors v2/spec.py exactly:
  - DB-only; plain dicts returned.
  - Prefixed-UUID ids (`an_<16hex>`).
  - Every function catches exceptions and returns None / [] after a
    `print(f"[analysis] ...", flush=True)`. Never raises — callers don't
    need try/except.

Schema: alembic/versions/059_analyses.py (+ db.py dual-write).
"""
from __future__ import annotations

import dataclasses
import uuid
from typing import Any, Optional

from psycopg2.extras import Json

import db

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_REF_BODY_LEN = 6
_REF_GEN_MAX_ATTEMPTS = 20

_COLUMNS = [
    "id", "tenant_id", "session_id", "ref_code", "phone", "channel",
    "workspace_id", "user_message", "discovery_report", "discovery_summary",
    "discovery_affected_project_ids", "discovery_confidence", "state",
    "created_at", "updated_at",
]


def _new_analysis_id() -> str:
    return f"an_{uuid.uuid4().hex[:16]}"


def generate_analysis_ref(prefix: str = "AN-") -> str:
    """Generate an unused `<prefix>XXXXXX` ref_code, retrying on the rare
    collision. Mirrors transitions.generate_spec_ref (the UNIQUE index on
    analyses.ref_code is the real authority against the tiny TOCTOU
    window). `prefix` defaults to "AN-" (/analyze); /ask passes "ASK-" so
    answers are visually distinct yet share the same table + /build path."""
    import secrets  # noqa: PLC0415
    for _ in range(_REF_GEN_MAX_ATTEMPTS):
        code = prefix + "".join(
            secrets.choice(_CROCKFORD) for _ in range(_REF_BODY_LEN)
        )
        existing = db.fetch_one(
            "SELECT 1 FROM analyses WHERE ref_code = %s", (code,),
        )
        if not existing:
            return code
    raise RuntimeError(
        f"could not generate unique analysis ref_code after "
        f"{_REF_GEN_MAX_ATTEMPTS} attempts"
    )


def create_analysis(
    *,
    tenant_id: str,
    session_id: str = "",
    phone: str = "",
    channel: str = "web",
    workspace_id: str = "",
    user_message: str = "",
    report: Any,
    ref_prefix: str = "AN-",
) -> Optional[dict]:
    """Persist a DiscoveryReport as a reusable analysis. Returns the
    inserted row (dict) or None on failure. Never raises.

    `report` is a v2.agents.discovery DiscoveryReport (a slotted
    dataclass); we store the full `asdict()` so /build can rehydrate the
    `discovery_*` grounding keys, plus denormalized flat columns for
    listing/display.
    """
    # Prefer the report's own storage shape when it provides one (the
    # deep-analysis report flattens its discovery core to the TOP LEVEL
    # via to_dict() so /build's rehydration — which reads top-level
    # raw_text/component_inventory — keeps working; plain DiscoveryReport
    # has no to_dict and falls back to asdict, unchanged).
    try:
        _to_dict = getattr(report, "to_dict", None)
        report_dict = _to_dict() if callable(_to_dict) else dataclasses.asdict(report)
    except Exception as e:
        print(f"[analysis] report serialize failed: {e}", flush=True)
        report_dict = {}

    summary = (getattr(report, "summary", "") or "")
    confidence = float(getattr(report, "confidence", 0.0) or 0.0)
    # affected_project_ids is a derived `set` property on DiscoveryReport;
    # store as a sorted list for stable JSON.
    try:
        affected = sorted(getattr(report, "affected_project_ids", set()) or set())
    except Exception:
        affected = []

    try:
        ref_code = generate_analysis_ref(ref_prefix or "AN-")
    except Exception as e:
        print(f"[analysis] ref generation failed: {e}", flush=True)
        return None

    an_id = _new_analysis_id()
    cols = [
        "id", "tenant_id", "session_id", "ref_code", "phone", "channel",
        "workspace_id", "user_message", "discovery_report",
        "discovery_summary", "discovery_affected_project_ids",
        "discovery_confidence", "state",
    ]
    vals: list[Any] = [
        an_id, tenant_id, session_id, ref_code, phone, channel,
        workspace_id, user_message, Json(report_dict or {}),
        summary, Json(affected), confidence, "completed",
    ]
    placeholders = ", ".join(["%s"] * len(vals))
    col_list = ", ".join(cols)
    returning = ", ".join(_COLUMNS)
    try:
        with db.get_cursor() as cur:
            cur.execute(
                f"INSERT INTO analyses ({col_list}) VALUES ({placeholders}) "
                f"RETURNING {returning}",
                vals,
            )
            row = cur.fetchone()
            return dict(row) if row else None
    except Exception as e:
        print(f"[analysis] create_analysis failed: {e}", flush=True)
        return None


def get_analysis_by_ref(ref_code: str, tenant_id: str) -> Optional[dict]:
    """Tenant-scoped lookup by ref_code (case-insensitive on the code).
    Returns None if not found or on error. A tenant can only load its
    OWN analyses — never another tenant's."""
    if not ref_code or not tenant_id:
        return None
    try:
        return db.fetch_one(
            f"SELECT {', '.join(_COLUMNS)} FROM analyses "
            f"WHERE ref_code = %s AND tenant_id = %s",
            (ref_code.strip().upper(), tenant_id),
        )
    except Exception as e:
        print(f"[analysis] get_analysis_by_ref failed: {e}", flush=True)
        return None


def latest_for_phone(tenant_id: str, phone: str, hours: int = 24) -> Optional[dict]:
    """The person's newest saved /ask or /analyze answer of the last `hours` (tenant-scoped),
    or None. Never raises."""
    if not tenant_id or not phone:
        return None
    try:
        return db.fetch_one(
            f"SELECT {', '.join(_COLUMNS)} FROM analyses "
            f"WHERE tenant_id = %s AND phone = %s AND state = 'completed' "
            f"AND created_at > NOW() - make_interval(hours => %s) "
            f"ORDER BY created_at DESC LIMIT 1",
            (tenant_id, phone, int(hours)),
        )
    except Exception as e:
        from observability.logging import get_logger  # noqa: PLC0415
        get_logger("squadcode.analysis_store").warning("analysis.latest_for_phone_failed", error=str(e)[:200])
        return None


def list_analyses(tenant_id: str, limit: int = 10) -> list[dict]:
    """Recent analyses for a tenant, newest first. [] on error."""
    if not tenant_id:
        return []
    try:
        return db.fetch_all(
            f"SELECT {', '.join(_COLUMNS)} FROM analyses "
            f"WHERE tenant_id = %s ORDER BY created_at DESC LIMIT %s",
            (tenant_id, int(limit)),
        )
    except Exception as e:
        print(f"[analysis] list_analyses failed: {e}", flush=True)
        return []
