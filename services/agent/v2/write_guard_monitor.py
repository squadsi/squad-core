"""v2/write_guard_monitor.py — prod invariant monitor (harvest W1c).

The W1b write-guards (v2/write_guards.py) refuse dishonest completions at WRITE
time, but CI's fresh DB satisfies any data invariant vacuously — so the real
check must run over LIVE prod data. This module runs the same two invariants as
a read-only scan. The worker cron (weekly) logs + alerts on any violation; an
ops endpoint exposes it on demand.

Invariants (mirror v2/write_guards):
  1. a spec in state 'completed' with ZERO PR-bearing milestones (and no
     spec-level pr_url). 'no_changes_needed' is the honest no-PR terminal and is
     NOT counted.
  2. a milestone in a 'complete'/'completed' status that still carries
     data.last_error — done AND failed in the same row.

Read-only; never raises (returns ok=False + error on a DB blip).
"""
from __future__ import annotations

from typing import Any

from observability.logging import get_logger

_log = get_logger("squadcode.write_guard_monitor")


def run_invariant_monitor(window_days: int = 7) -> dict[str, Any]:
    """Scan + log (structured) — the entry point the weekly worker cron calls.
    Logs a WARNING on any violation (or scan error), INFO when clean. Returns
    the scan result; never raises."""
    result = scan_write_guard_invariants(window_days)
    try:
        n = result.get("total_violations", 0)
        if n:
            _log.warning(
                "write_guard.invariant_violation",
                total=n,
                completed_without_pr=result["completed_without_pr"]["count"],
                complete_with_error=result["complete_with_error"]["count"],
                complete_but_partial=result["complete_but_partial"]["count"],
                sample_specs=result["completed_without_pr"]["sample"][:3],
                sample_milestones=result["complete_with_error"]["sample"][:3],
                sample_partial=result["complete_but_partial"]["sample"][:3],
            )
        elif not result.get("ok", True):
            _log.warning("write_guard.invariant_scan_error", error=result.get("error"))
        else:
            _log.info("write_guard.invariant_clean", window_days=result.get("window_days"))
    except Exception:
        pass
    return result


def scan_write_guard_invariants(window_days: int = 7) -> dict[str, Any]:
    try:
        days = max(1, min(int(window_days), 90))
    except (TypeError, ValueError):
        days = 7

    out: dict[str, Any] = {
        "window_days": days,
        "completed_without_pr": {"count": 0, "sample": []},
        "complete_with_error": {"count": 0, "sample": []},
        "complete_but_partial": {"count": 0, "sample": []},
        "total_violations": 0,
        "ok": True,
    }

    try:
        import db as _db

        with _db.get_cursor() as cur:
            # Invariant 1: spec 'completed' with zero PR-bearing milestones.
            # (The specs table has NO spec-level PR column — PR-bearing is
            # decided solely by the milestones; an earlier spec-column clause
            # here errored the whole scan on prod.) count() OVER() gives the true
            # total + sample in one query. 'no_changes_needed' excluded by state.
            cur.execute(
                """
                SELECT count(*) OVER() AS total, s.id
                FROM specs s
                WHERE s.state = 'completed'
                  AND s.updated_at >= now() - make_interval(days => %s)
                  AND NOT EXISTS (
                    SELECT 1 FROM todos t
                    JOIN milestones m ON m.todo_id = t.id
                    WHERE t.spec_id = s.id AND COALESCE(m.pr_url, '') <> ''
                  )
                ORDER BY s.updated_at DESC
                LIMIT 10
                """,
                (days,),
            )
            rows = cur.fetchall() or []
            if rows:
                out["completed_without_pr"]["count"] = int(rows[0]["total"])
                out["completed_without_pr"]["sample"] = [
                    {"spec_id": str(r["id"])[:16]} for r in rows
                ]

            # Invariant 2: a 'complete'/'completed' milestone carrying an error.
            cur.execute(
                """
                SELECT count(*) OVER() AS total, m.id
                FROM milestones m
                WHERE LOWER(COALESCE(m.status, '')) IN ('complete', 'completed')
                  AND m.added_at >= now() - make_interval(days => %s)
                  AND COALESCE(m.data->>'last_error', '') <> ''
                ORDER BY m.added_at DESC
                LIMIT 10
                """,
                (days,),
            )
            rows2 = cur.fetchall() or []
            if rows2:
                out["complete_with_error"]["count"] = int(rows2[0]["total"])
                out["complete_with_error"]["sample"] = [
                    {"milestone_id": str(r["id"])[:16]} for r in rows2
                ]

            # Invariant 3 (QUALITY_PLAN P0.5): a 'complete'/'completed' milestone
            # whose executor SELF-REPORTED status='partial'.
            # The honest signal exists on data.exec_status but nothing consumes
            # it — a "partial" that opened a PR is stamped complete, hiding the
            # acknowledged gaps from the customer.
            cur.execute(
                """
                SELECT count(*) OVER() AS total, m.id
                FROM milestones m
                WHERE LOWER(COALESCE(m.status, '')) IN ('complete', 'completed')
                  AND m.added_at >= now() - make_interval(days => %s)
                  AND LOWER(COALESCE(m.data->>'exec_status', '')) = 'partial'
                ORDER BY m.added_at DESC
                LIMIT 10
                """,
                (days,),
            )
            rows3 = cur.fetchall() or []
            if rows3:
                out["complete_but_partial"]["count"] = int(rows3[0]["total"])
                out["complete_but_partial"]["sample"] = [
                    {"milestone_id": str(r["id"])[:16]} for r in rows3
                ]
    except Exception as e:  # DB blip — report, never raise into the cron
        out["ok"] = False
        out["error"] = str(e)[:200]

    out["total_violations"] = (
        out["completed_without_pr"]["count"]
        + out["complete_with_error"]["count"]
        + out["complete_but_partial"]["count"]
    )
    return out
