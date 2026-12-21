"""v2/orchestration/repair_fallback.py — a bounded repair pass may never
destroy the success it was asked to improve.

The serial-todo executor loop (spec_pipeline._run_one_serial_todo_inner) runs
ONE extra bounded executor pass when Jev flags a confident false completion or
the commit gate flags a wrong-method graft. Its documented contract is "never
blocks; on exhaustion the current result ships (I1)". In practice the extra
pass's result REPLACED the successful one: under the L-heavy persistent
workspace the first pass had already committed its work locally, so the repair
pass found nothing left to change, GATE 3 returned
`{"ok": False, "commit_sha": ""}` ("execution produced 0 file changes") and the
milestone was marked failed. Finalize then skipped it ("ok=False AND no
commit_sha; nothing to push") and the customer got "didn't land, send again".

Prod 2026-10-20, session f5eb791c (super-admin CI/CD + EB deploy request for
Example-Academy/superagent): every DAG attempt did the work and committed it
locally (51f8fdf20bd5, b5f73033bf69, e7303e2e842e, 8c1f95ebb9bb, 3786d71e7475),
Jev judged the deploy-only diff a false completion, the repair pass produced 0
changes, and all 6 attempts failed -> prs=0.

`keep_prior_ok` restores the documented contract: when a repair pass FAILS
after a prior pass in the same loop SUCCEEDED, the prior success ships (and
the persistent workspace is rewound to its commit so the failed pass's
leftovers can't leak into the next todo). A repair pass that succeeds always
wins. No prior success -> the current result is returned untouched (normal
failure handling). Pure apart from the optional rewind; never raises.

repair-brief-with-verdict (repairbrief 2026-11-09, v2/orchestration/repair_brief.py):
the kept result also records WHY the repair pass wrote nothing (repair_zero_write:
nothing_needed / out_of_rounds / tool_errors / stopped / run_error / changes_rejected),
and a repair pass that ends with an accepted NO_CHANGES_NEEDED (ok, no_diff) after a
first pass that DID change files keeps that first pass (its commit is the delivered
work) instead of replacing it with an empty no-diff result. Flag off -> legacy.
"""
from __future__ import annotations

from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.repair_fallback")

KEPT_PRIOR_KEY = "repair_kept_prior"


def keep_prior_ok(prior: Optional[dict], current: Any,
                  workspace_path: Optional[str] = None) -> Any:
    """Return the result the loop should continue with.

    prior          — the last SUCCESSFUL result of this loop that triggered a
                     repair pass (None when no repair pass is in flight).
    current        — the result the repair pass just returned.
    workspace_path — the L-heavy persistent workspace (None in legacy mode).
    """
    try:
        if not isinstance(prior, dict) or not prior.get("ok"):
            return current
        from v2.orchestration import repair_brief as _rb  # noqa: PLC0415
        zw = _rb.classify_zero_write(current)   # None when the flag is off
        if isinstance(current, dict) and current.get("ok"):
            if not (zw and zw.get("kind") == "nothing_needed" and _rb.prior_delivered(prior)):
                return current
        cur = current if isinstance(current, dict) else {}
        sha = str(prior.get("commit_sha") or "").strip()
        rewound = None
        if workspace_path and sha:
            from v2 import workspace_pool as _ws_pool  # noqa: PLC0415
            rewound = _ws_pool.reset_to_sha(workspace_path, sha)
        _log.warning(
            "repair_pass_failed_kept_prior_success",
            prior_commit=sha[:12], prior_branch=prior.get("branch") or "",
            repair_error=str(cur.get("error") or cur.get("response") or "")[:200],
            workspace_rewound=rewound, zero_write=(zw or {}).get("kind"),
        )
        kept = dict(prior)
        kept[KEPT_PRIOR_KEY] = True
        if zw:
            kept[_rb.ZERO_WRITE_KEY] = zw
            _log.info("repair_zero_write", kind=zw.get("kind"), rounds=zw.get("rounds"),
                      max_rounds=zw.get("max_rounds"), write_file_calls=zw.get("write_file_calls"),
                      tool_errors=zw.get("tool_errors"), detail=str(zw.get("detail") or "")[:160])
        return kept
    except Exception as err:  # noqa: BLE001 — never break the executor loop
        _log.error("repair_fallback_failed", error=f"{type(err).__name__}: {str(err)[:200]}")
        return current


__all__ = ["KEPT_PRIOR_KEY", "keep_prior_ok"]
