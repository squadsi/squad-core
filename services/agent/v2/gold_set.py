"""v2/gold_set.py — assemble the intent gold-set candidates (QUALITY_PLAN P0.3).

The spec-vs-request judge (A1) and its false-positive measurement need a LABELED
gold set: (original request, shipped spec, did-it-match-intent). The label
sources shipped in P0.1 (reopen_reason + reopen_feedback — a customer revising a
spec is the strongest "this didn't match intent" signal) and P0.2 (CI outcome).
This assembles the candidate rows the founder labels; the labeled set becomes
A1's only valid FP oracle (live customer-approval is the rubber-stamp we
distrust). Read-only, never raises, admin-gated at the endpoint.
"""
from __future__ import annotations

from typing import Any


def _iso(v):
    return v.isoformat() if v is not None and hasattr(v, "isoformat") else v


def assemble_intent_gold_candidates(window_days: int = 30, limit: int = 100) -> dict[str, Any]:
    """Specs REVISED (reopen_reason set) in the window — the strongest
    'spec may not have matched intent' candidates. Returns the original request +
    the customer's revise feedback (the raw material to label intent_matched y/n)."""
    try:
        days = max(1, min(int(window_days), 365))
    except (TypeError, ValueError):
        days = 30
    try:
        lim = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        lim = 100

    out: dict[str, Any] = {"window_days": days, "count": 0, "candidates": [], "ok": True}
    try:
        import db as _db

        with _db.get_cursor() as cur:
            cur.execute(
                """
                SELECT id, ref_code, user_message, reopen_reason, reopen_feedback,
                       created_at, updated_at
                FROM specs
                WHERE reopen_reason IS NOT NULL
                  AND updated_at >= now() - make_interval(days => %s)
                ORDER BY updated_at DESC
                LIMIT %s
                """,
                (days, lim),
            )
            rows = cur.fetchall() or []
            out["count"] = len(rows)
            out["candidates"] = [
                {
                    "spec_id": r["id"],
                    "ref_code": r.get("ref_code"),
                    "request": (r.get("user_message") or "")[:600],
                    "reopen_reason": r.get("reopen_reason"),
                    "reopen_feedback": (r.get("reopen_feedback") or "")[:600],
                    "created_at": _iso(r.get("created_at")),
                    "revised_at": _iso(r.get("updated_at")),
                    "label": None,  # founder fills: intent_matched y/n
                }
                for r in rows
            ]
    except Exception as e:  # DB blip — report, never raise
        out["ok"] = False
        out["error"] = str(e)[:200]
    return out
