"""v2/supervision_wiring.py — impure seam for human-supervision (P2).

Separated from v2/supervision.py ON PURPOSE: that module is pure (no I/O)
and unit-tested with plain dicts; this one owns the db/spec side effects.
Called from spec_orchestrator at the spec_pending_approval flip (the LIVE
approval path — session_orchestrator_v2 is frozen/deprecated since
2026-04-28 and must not be wired).

Shadow: pick + persist + log, return None — zero behavior change.
Apply: additionally returns the technician's user row so a future caller
(P2b) can re-route the approval card; NO caller consumes it yet.
Fail-open everywhere: any error → current opener flow untouched.
"""
from __future__ import annotations

from typing import Optional


def assign_for_spec(spec_id: str, opener_phone: str,
                    tenant_id: str) -> Optional[dict]:
    """Assign the human technician for a supervised spec at approval time.

    Idempotent — an already-assigned spec (revise/recovery re-entry)
    returns the SAME technician in apply mode (the re-rendered card must
    go back to whoever asked for changes). Never raises."""
    try:
        from v2.supervision import (
            ROLE_LADDER,
            is_nontechnical_opener,
            pick_assignee,
            supervision_mode,
        )
        mode = supervision_mode()
        if mode == "off":
            return None
        import db as _db
        from v2.spec import get_spec, update_spec

        opener = _db.get_user_by_phone(opener_phone, tenant_id=tenant_id)
        if not is_nontechnical_opener(opener):
            return None
        spec_id = (spec_id or "").strip()
        spec = get_spec(spec_id) if spec_id else None
        if not spec:
            print(f"[supervision] skip: no spec {spec_id[:20]}", flush=True)
            return None
        _existing = (spec.get("assignee_user_id") or "").strip()
        if _existing:
            if mode == "apply":
                _row = _db.get_user(_existing)
                if _row and (_row.get("phone") or "").strip():
                    return _row
                print(f"[supervision] apply: assignee {_existing[:16]} has "
                      f"no phone — falling back to opener flow", flush=True)
            return None
        candidates = _db.get_tenant_users_by_roles(tenant_id, list(ROLE_LADDER))
        if mode == "apply":
            # routing needs a reachable technician — phoneless users can't
            # receive the card, so they aren't candidates in apply mode.
            candidates = [c for c in candidates
                          if (c.get("phone") or "").strip()]
        counts = _db.count_active_assigned_specs(
            [str(c.get("id")) for c in candidates if c.get("id")])
        chosen = pick_assignee(candidates, counts)
        if not chosen:
            print(f"[supervision] mode={mode} spec={spec_id[:20]} "
                  f"NO technician on ladder for tenant={tenant_id[:16]} — "
                  f"falling back to opener flow", flush=True)
            return None
        update_spec(spec_id, assignee_user_id=str(chosen["id"]))
        _load = counts.get(str(chosen["id"]), 0)
        print(f"[supervision] mode={mode} spec={spec_id[:20]} "
              f"opener=tech_support assignee={str(chosen['id'])[:16]} "
              f"({(chosen.get('name') or chosen.get('email') or '?')!r} "
              f"role={chosen.get('role')}) load={_load} "
              f"candidates={len(candidates)}", flush=True)
        return chosen if mode == "apply" else None
    except Exception as _sup_err:  # noqa: BLE001
        print(f"[supervision] assign skipped (non-fatal): {_sup_err}", flush=True)
        return None


__all__ = ["assign_for_spec"]
