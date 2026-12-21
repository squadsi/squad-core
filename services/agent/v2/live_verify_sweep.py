"""v2/live_verify_sweep.py — P4: deferred POST-DEPLOY live verification.

P2 built the comparative gate (`v2.live_verify`); P3 captures the pre-fix
baseline at diagnosis. But Squad opens a PR — it does NOT control when the
customer merges + deploys, so the live "did the behaviour actually change?"
check CANNOT run at finalize (the fix isn't live yet). It must run LATER,
after a deploy grace window, as a sweep — exactly like the zombie/stuck-spec
recovery sweeps already do.

FLOW
  finalize (bug-fix spec, PR opened, live baseline captured)
     └─ persist a PENDING receipt on the session:
        {symptom, baseline, domains, pr_urls, finalized_ts}
  recovery loop (every CHECK_INTERVAL, the verified leader):
     └─ for each pending receipt past the deploy grace:
          re-probe the symptom URL, compare to baseline →
            LIVE_STILL_BROKEN → the shipped "fix" changed nothing live →
                                surface honestly (apply) / log (shadow)
            LIVE_FIXED / INCONCLUSIVE → clear the receipt, done.

SAFETY
  * Every probe goes through v2.live_probe (read-only, SSRF-guarded, registered
    workspace domains only) via v2.live_verify — this module never touches the
    network directly (injected probe).
  * NEVER raises — a sweep must never crash the recovery loop.
  * (off | shadow | apply), OFF by default → no receipts are
    written and the sweep is a no-op. shadow → verify + LOG, change nothing.
    apply → a STILL_BROKEN verdict is surfaced (honest signal), never a silent
    "completed".
  * Deploy grace SQ_LIVE_VERIFY_GRACE_S (default 900s) — don't re-probe before
    the customer could plausibly have deployed.

Design: workspace/SQUAD_LIVE_VERIFICATION_DESIGN_2026-08-07.md (Phase 2, deferred).
"""
from __future__ import annotations

import os
from typing import Any, Callable, Optional

from observability.logging import get_logger
from v2.live_verify import (
    GATE_REPAIR,
    LIVE_STILL_BROKEN,
    LiveObservation,
    verify_live,
)

_log = get_logger("squadcode.live_verify_sweep")

_RECEIPT_KEY = "live_verify_pending"


def deploy_grace_s() -> int:
    """Seconds to wait after finalize before the first live re-probe — the
    customer's deploy can't have landed instantly. Bounded [60, 86400]."""
    try:
        v = int(os.getenv("SQ_LIVE_VERIFY_GRACE_S", "900"))
        return max(60, min(86400, v))
    except (TypeError, ValueError) as e:
        _log.debug("live_verify_sweep.bad_grace", error=type(e).__name__)
        return 900


# ── Pending receipt (a plain JSON dict on the session) ───────────────────
def build_pending_receipt(
    *, session: dict, all_ms_results: list, finalized_ts: float,
) -> Optional[dict]:
    """PURE builder. Returns the receipt to persist for a later live re-check,
    or None when live-verify doesn't apply: no captured baseline, no symptom
    signal, or no PR actually opened (nothing was shipped to verify).

    The baseline is the one P3 captured at discovery (`discovery_live_baseline`);
    the symptom signal is `discovery_failure_signal`. We only defer a check when
    the baseline was a BAD shape — a fix that had nothing broken to change live
    is not worth re-probing."""
    data = (session.get("data") or {}) if isinstance(session, dict) else {}
    signal = data.get("discovery_failure_signal") or {}
    baseline = data.get("discovery_live_baseline") or {}
    if not signal or not baseline or not baseline.get("ok"):
        return None
    # Only defer if the baseline actually showed the bug (bad shape); a healthy
    # baseline means nothing was broken live → nothing to re-verify.
    if not _obs_from_dict(baseline).is_bad:
        return None
    pr_urls = sorted({
        (r.get("pr_url") or "").strip()
        for r in (all_ms_results or []) if (r.get("pr_url") or "").strip()
    })
    if not pr_urls:
        return None
    # The re-probe needs the SSRF allowlist. The baseline URL's host is already
    # a registered workspace domain (it passed the check at capture time), so it
    # is a sufficient, self-contained allowlist — no dependency on extra keys.
    domains = [d for d in (data.get("discovery_live_domains") or []) if d]
    if not domains:
        host = _host_of(str(baseline.get("url") or ""))
        if host:
            domains = [host]
    if not domains:
        return None
    return {
        "symptom": signal,
        "baseline": baseline,
        "domains": domains,
        "pr_urls": pr_urls,
        "finalized_ts": float(finalized_ts),
    }


def receipt_is_due(receipt: dict, *, now_ts: float, grace_s: int) -> bool:
    """PURE. The deploy grace has elapsed since finalize → safe to re-probe."""
    try:
        return (now_ts - float((receipt or {}).get("finalized_ts") or 0)) >= grace_s
    except (TypeError, ValueError) as e:
        _log.debug("live_verify_sweep.due_bad_ts", error=type(e).__name__)
        return False


def _host_of(url: str) -> str:
    """The hostname of a URL, or "" — used to self-derive the re-probe
    allowlist from the baseline URL. Never raises."""
    try:
        from urllib.parse import urlparse
        return (urlparse(url or "").hostname or "").strip()
    except (ValueError, TypeError) as e:
        _log.debug("live_verify_sweep.host_parse_miss", error=type(e).__name__)
        return ""


def _obs_from_dict(d: dict) -> LiveObservation:
    d = d or {}
    return LiveObservation(
        url=str(d.get("url") or ""), ok=bool(d.get("ok")),
        status=int(d.get("status") or 0),
        classification=str(d.get("classification") or ""),
        detail=str(d.get("detail") or ""))


# ── Per-receipt verify ───────────────────────────────────────────────────
def verify_receipt(receipt: dict, *, probe: Optional[Callable] = None):
    """Re-probe the symptom for one pending receipt and return the
    LiveGateResult (verify_live compares now vs the stored baseline). Never
    raises — verify_live already resolves every failure to a SKIP result."""
    signal = (receipt or {}).get("symptom") or {}
    domains = (receipt or {}).get("domains") or []
    baseline = _obs_from_dict((receipt or {}).get("baseline") or {})
    return verify_live(signal=signal, allowed_domains=domains,
                       baseline=baseline, probe=probe)


# ── The sweep ────────────────────────────────────────────────────────────
def run_sweep(
    *,
    receipts: list,
    now_ts: float,
    probe: Optional[Callable] = None,
    on_still_broken: Optional[Callable[[dict, Any], None]] = None,
    grace_s: Optional[int] = None,
) -> dict:
    """Verify every DUE pending receipt. Returns a summary
    {checked, still_broken, fixed, inconclusive, not_due}. For each
    STILL_BROKEN result, call on_still_broken(receipt, gate_result) — in apply
    mode that surfaces the honest signal; in shadow it's None (log only).
    NEVER raises: a bad receipt is counted and skipped."""
    grace = deploy_grace_s() if grace_s is None else grace_s
    summary = {"checked": 0, "still_broken": 0, "fixed": 0,
               "inconclusive": 0, "not_due": 0, "errors": 0}
    for rc in (receipts or []):
        try:
            if not receipt_is_due(rc, now_ts=now_ts, grace_s=grace):
                summary["not_due"] += 1
                continue
            res = verify_receipt(rc, probe=probe)
            summary["checked"] += 1
            if res.verdict == LIVE_STILL_BROKEN:
                summary["still_broken"] += 1
                _log.warning("live_verify_sweep.still_broken",
                             url=res.url, prs=(rc.get("pr_urls") or [])[:3],
                             move=res.detail, mode="apply")
                if on_still_broken is not None:
                    on_still_broken(rc, res)
            elif res.action == GATE_REPAIR:  # defensive; STILL_BROKEN is the repair verdict
                summary["still_broken"] += 1
            elif res.verdict == "live_fixed":
                summary["fixed"] += 1
            else:
                summary["inconclusive"] += 1
        except Exception as e:  # noqa: BLE001 — never break the recovery loop
            summary["errors"] += 1
            _log.warning("live_verify_sweep.receipt_error", error=type(e).__name__)
    if summary["checked"]:
        _log.info("live_verify_sweep.done", **summary)
    return summary


__all__ = ["deploy_grace_s", "build_pending_receipt",
    "receipt_is_due", "verify_receipt", "run_sweep", "_RECEIPT_KEY",
]
