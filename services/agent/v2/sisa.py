"""v2/sisa.py — Squad Self-Improvement Agent (SISA) orchestrator.

The SAFE foundation of the SISA v2 rollout (SISA_V2_DESIGN_2026-08-12): the
dossier-only lane + the nightly report. It ties together the pieces that already
exist — the failure ledger (Stage 1 target), self_dossier (Stage 2 diagnosis
brief, never writes code), self_dev_scope (the enforced diff gate for the future
execute lane) — behind the sisa kill switch.

What this module does NOW (zero code-write risk):
  • pick the top Squad-owned defect from the ledger (deduped, cooldown-gated),
  • produce an injection-safe diagnosis dossier,
  • compose the 8 PM report (today's spec-review ratings + the dossier).

What it deliberately does NOT do yet (the high-stakes lanes, per the fable
review): call the fable plan/diff gates, run an isolated-runner executor, or open
any PR. Those land behind their own flags once this safe lane is proven.
"""
from __future__ import annotations

import os
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.sisa")


def sisa_mode() -> str:
    """the kill switch. off (default) | shadow | on.
    off  → the whole agent is inert.
    shadow → run the dossier lane + report, change nothing else (the safe lane).
    on   → shadow + (later) the gated execute lane."""
    return "off"


def sisa_enabled() -> bool:
    return sisa_mode() in ("shadow", "on", "1", "true", "yes")


_ON = ("on", "1", "true", "yes")


def send_receipt_enabled() -> bool:
    """sisa-send-receipt (default on; "off" in the flag store = rollback):
    the nightly report's send is confirmed by the WhatsApp message id (logged),
    a failure is logged + retried once (api/ops_internal.notify_sisa_daily)."""
    return True


def skip_undiagnosable_enabled() -> bool:
    """sisa-skip-undiagnosable (default on; "off" = rollback): a defect whose
    owner has no editable code scope, or whose evidence is empty / spec IDs only,
    is skipped (ranked last) and the report says why
    (observability/self_dossier.select_diagnosable)."""
    return True


def run_sisa_cycle(*, window_days: int = 30, floor: Optional[int] = None) -> dict:
    """Stage 1→2: pick the top Squad defect + produce its diagnosis dossier.
    Delegates to the already-reviewed self_dossier (which never writes code).
    Marks the cause's cooldown so the same defect isn't re-surfaced every cycle.
    Never raises — returns {mode, target, brief, ...}. No-op when SISA is off."""
    out: dict[str, Any] = {"mode": sisa_mode(), "target": None, "brief": "",
                           "acted": False}
    if not sisa_enabled():
        return out
    try:
        from observability import self_dossier as _sd
        _floor = floor if floor is not None else int(
            os.getenv("SQ_SELF_BACKLOG_FLOOR_TARGET", "5") or 5)
        dossier = _sd.build_dossier(window_days=window_days, floor=_floor)
        out.update({
            "target": dossier.get("target"),
            "brief": dossier.get("brief") or "",
            "on_cooldown": dossier.get("on_cooldown"),
            "sufficient": dossier.get("sufficient"),
            "unknown_rate": dossier.get("unknown_rate"),
            "evidence_count": dossier.get("evidence_count"),
            "skipped": dossier.get("skipped") or [],
        })
        tgt = dossier.get("target")
        # Only "act" (mark cooldown so we advance to the next defect next cycle)
        # on a real, not-already-cooling target. Dossier production itself is
        # read-only; marking is the only side effect, and it's idempotent.
        if tgt and not dossier.get("on_cooldown"):
            _sd.mark_attempt(tgt.get("cause", ""))
            out["acted"] = True
    except Exception as e:  # noqa: BLE001
        _log.warning("sisa cycle failed: %s", type(e).__name__)
    return out


def _today_review_summary() -> dict:
    """Counts of specs REVIEWED today by rating (the #385 auto-review + manual
    reviews land in specs.ischecked/rate). Best-effort; {} on error."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                """
                SELECT rate, count(*) AS n
                FROM specs
                WHERE ischecked = true
                  AND updated_at >= date_trunc('day', now())
                GROUP BY rate ORDER BY rate
                """)
            rows = cur.fetchall() or []
        by_rate = {int(r["rate"]): int(r["n"]) for r in rows if r.get("rate") is not None}
        return {"by_rate": by_rate, "total": sum(by_rate.values())}
    except Exception as e:  # noqa: BLE001
        _log.debug("sisa today-summary skipped: %s", e)
        return {}


def daily_report_text(cycle: Optional[dict] = None) -> str:
    """The 8 PM founder report: today's review-rating histogram + the top Squad
    defect to fix (the dossier target). Pure-ish (one read). Never raises."""
    cyc = cycle if cycle is not None else run_sisa_cycle()
    summ = _today_review_summary()
    lines = ["🌙 SISA daily — Squad self-review"]
    if summ.get("total"):
        hist = " ".join(f"r{k}:{v}" for k, v in sorted(summ["by_rate"].items()))
        low = summ["by_rate"].get(1, 0) + summ["by_rate"].get(2, 0)
        lines.append(f"  {summ['total']} spec(s) reviewed today — {hist}  "
                     f"({low} flagged red ≤2)")
    else:
        lines.append("  no specs reviewed today.")
    tgt = (cyc or {}).get("target")
    if tgt and tgt.get("undiagnosable"):
        lines.append(
            f"  ▸ No diagnosable Squad defect. Top candidate `{tgt.get('cause')}` "
            f"(owner {tgt.get('owner')}) — {tgt.get('n_specs')} specs, "
            f"~${(tgt.get('cost_cents') or 0)/100:.2f} — ranked last: "
            f"{'; '.join(tgt.get('undiagnosable') or [])}. No dossier to act on.")
    elif tgt:
        lines.append(
            f"  ▸ Top Squad defect to fix: `{tgt.get('cause')}` "
            f"(owner {tgt.get('owner')}) — {tgt.get('n_specs')} specs, "
            f"~${(tgt.get('cost_cents') or 0)/100:.2f}. Dossier ready.")
    elif not (cyc or {}).get("sufficient"):
        lines.append("  ▸ Ledger not yet sufficient to pick a target "
                     "(need more failure signal).")
    else:
        lines.append("  ▸ No actionable Squad defect above the floor 🎉")
    lines.extend(_skipped_lines(cyc, tgt))
    lines.append("  (dossier-only lane — no code was written; execute lane is "
                 "flag-gated + human-merge.)")
    return "\n".join(lines)


def _skipped_lines(cyc: Optional[dict], tgt: Optional[dict]) -> list[str]:
    """Report lines naming the defects skipped as undiagnosable, and why."""
    shown = [s for s in ((cyc or {}).get("skipped") or [])
             if not (tgt and s.get("cause") == tgt.get("cause"))]
    if not shown:
        return []
    out = ["  ▸ Skipped (can't be diagnosed further):"]
    for s in shown[:3]:
        out.append(f"    • `{s.get('cause')}` (owner {s.get('owner')}, "
                   f"{s.get('n_specs')} specs): {'; '.join(s.get('why') or [])}")
    if len(shown) > 3:
        out.append(f"    • +{len(shown) - 3} more")
    return out


def sisa_execute_enabled() -> bool:
    """the execute lane's OWN flag, separate from sisa.
    off (default) → dossier-only, no dispatch. Requires the founder's X1–X3
    (branch protection + sisa-dispatch-token + SISA_ANTHROPIC_API_KEY secrets
    + a dry run) before it can safely be on (per the fable executor review)."""
    return False


def claim_execute_slot(day_key: str) -> bool:
    """Atomic ≤1/day execute-dispatch cap (the fable review's cap floor). Reuses
    the self_fix_state PK: only the first dispatch of the day wins. Best-effort;
    False on error (skip — never over-dispatch)."""
    if not day_key:
        return False
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "INSERT INTO self_fix_state (cause, attempts, last_attempt) "
                "VALUES (%s, 1, now()) ON CONFLICT (cause) DO NOTHING RETURNING cause",
                (f"__sisa_exec_{day_key}__",))
            return cur.fetchone() is not None
    except Exception as e:  # noqa: BLE001
        _log.debug("sisa execute-slot claim skipped: %s", e)
        return False


def maybe_dispatch_execute(target: dict, brief: str, day_key: str) -> dict:
    """If the execute lane is on AND the target is fixable AND the ≤1/day cap
    isn't hit, dispatch the ISOLATED GitHub Actions execute workflow with the
    diagnosis brief (per the fable review: prod never runs the fixer — it only
    triggers a scoped, sandboxed workflow whose only output is a gated PR). Never
    raises. Returns {dispatched, reason}."""
    out = {"dispatched": False, "reason": ""}
    out["reason"] = "execute_off_or_no_target"
    return out


def claim_daily_report(day_key: str) -> bool:
    """Atomic single-instance claim for the 8 PM report so it fires ONCE
    fleet-wide, not once per uvicorn worker (the multi-instance race the fable
    review flagged). Reuses the self_fix_state PK: only the worker that INSERTs
    the day's marker wins. Best-effort; on DB error returns False (skip — better
    a missed report than N duplicates)."""
    if not day_key:
        return False
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO self_fix_state (cause, attempts, last_attempt)
                VALUES (%s, 1, now())
                ON CONFLICT (cause) DO NOTHING
                RETURNING cause
                """,
                (f"__sisa_report_{day_key}__",))
            return cur.fetchone() is not None
    except Exception as e:  # noqa: BLE001
        _log.debug("sisa daily-report claim skipped: %s", e)
        return False


__all__ = ["sisa_mode", "sisa_enabled", "run_sisa_cycle", "daily_report_text",
           "send_receipt_enabled", "skip_undiagnosable_enabled",
           "claim_daily_report", "sisa_execute_enabled", "maybe_dispatch_execute",
           "claim_execute_slot"]
