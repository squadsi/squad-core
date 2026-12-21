"""v2/orchestration/smoke_gate.py — internal smoke check before PR is shown.

Goal (per ROADMAP_1M.md week 3): catch obvious regressions BEFORE the
customer sees a PR. The gate is INTERNAL — customers never see "smoke
failed: 500 on /login" or screenshots; they get either:

  ✓ pass → PR proceeds normally, no extra noise
  ✗ fail → "I caught a problem during my own check, retrying" — agent
            self-heals, customer sees nothing about the broken attempt

Current MVP:
  * Visit each route in `routes` (default: ["/"])
  * Pass criteria: HTTP 2xx/3xx + zero console errors + no 5xx network failures
  * Uses the existing browser sandbox (integrations.browser_client)
  * Uses the existing Coolify preview infra (preview_phases.build_preview)

What the gate does NOT do (yet):
  * Auto-derive routes from diff/spec (route discovery is a separate piece)
  * Visual regression (screenshot comparison)
  * Authenticated routes (no login flow)
  * Multi-step interaction (run_scenario hookup is wired but unused)

Behind the `smoke_gate_enabled` feature flag — default off until canary.
When off, the gate is bypassed entirely and the existing flow runs.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional

from observability.logging import get_logger

_log = get_logger("squadcode.smoke_gate")


# Hard floor on what's considered a successful response. 1xx is rare
# (server-pushed); 5xx is always a fail. 4xx is grey area — a 401 on
# an authed route isn't necessarily a regression. For MVP we treat 4xx
# as fail too; tighten later when we add authed-route awareness.
_OK_STATUS_RANGE = range(200, 400)


@dataclass
class RouteResult:
    route: str
    final_url: str = ""
    response_status: Optional[int] = None
    title: Optional[str] = None
    console_errors: list[str] = field(default_factory=list)
    network_failures: list[str] = field(default_factory=list)
    duration_ms: int = 0
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        if self.error:
            return False
        if self.response_status is None:
            return False
        if self.response_status not in _OK_STATUS_RANGE:
            return False
        if self.console_errors:
            return False
        # network_failures: only 5xx counts as critical for MVP
        critical_net = [n for n in self.network_failures if "5" in str(n)[:6]]
        if critical_net:
            return False
        return True

    @property
    def reason(self) -> str:
        """Short human-readable reason for failure. Empty when ok."""
        if self.ok:
            return ""
        if self.error:
            return f"browser error: {self.error[:120]}"
        if self.response_status not in _OK_STATUS_RANGE:
            return f"HTTP {self.response_status}"
        if self.console_errors:
            return f"{len(self.console_errors)} console error(s)"
        critical_net = [n for n in self.network_failures if "5" in str(n)[:6]]
        if critical_net:
            return f"{len(critical_net)} 5xx network failure(s)"
        return "unknown"


@dataclass
class SmokeResult:
    ok: bool
    routes: list[RouteResult]
    preview_url: str = ""
    duration_s: float = 0.0
    error: Optional[str] = None

    @property
    def summary(self) -> str:
        if self.error:
            return f"smoke gate skipped: {self.error}"
        n_pass = sum(1 for r in self.routes if r.ok)
        n_total = len(self.routes)
        verdict = "PASS" if self.ok else "FAIL"
        return f"{verdict} ({n_pass}/{n_total} routes, {self.duration_s:.1f}s)"

    @property
    def failure_details(self) -> str:
        """Multi-line internal log message — never shown to customer."""
        lines = [f"smoke gate {self.summary} preview={self.preview_url}"]
        for r in self.routes:
            mark = "✓" if r.ok else "✗"
            lines.append(f"  {mark} {r.route} — {r.reason or 'ok'}")
        return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────
# Feature flag — default off
# ─────────────────────────────────────────────────────────────────────


def enabled(tenant_id: Optional[str] = None) -> bool:
    """True when the smoke gate should run for this tenant. Default off
    so canarying one tenant at a time is the explicit operator action.
    """
    try:
        from flags import is_on
        return is_on("smoke_gate_enabled", tenant_id=tenant_id, default=False)
    except Exception:
        return False


# ─────────────────────────────────────────────────────────────────────
# Smoke run
# ─────────────────────────────────────────────────────────────────────


async def run_smoke(
    *,
    preview_url: str,
    routes: Optional[list[str]] = None,
    per_route_timeout_ms: int = 15000,
) -> SmokeResult:
    """Visit each route, verify status + console + network. Returns a
    SmokeResult with per-route detail.

    `routes` are paths (e.g. "/", "/login") joined to `preview_url`.
    For MVP we default to ["/"].
    """
    started = time.time()
    routes = routes or ["/"]
    results: list[RouteResult] = []

    if not preview_url:
        return SmokeResult(ok=False, routes=[], error="no preview_url")

    try:
        from integrations import browser_client
    except ImportError as e:
        return SmokeResult(ok=False, routes=[], error=f"browser_client unavailable: {e}")

    if not browser_client.enabled():
        return SmokeResult(ok=False, routes=[], error="browser sandbox not configured")

    base = preview_url.rstrip("/")
    for route in routes:
        path = route if route.startswith("/") else "/" + route
        url = base + path
        try:
            ev = await browser_client.visit(
                url=url,
                timeout_ms=per_route_timeout_ms,
                screenshot=False,   # screenshots only on fail (handled elsewhere)
            )
            results.append(RouteResult(
                route=path,
                final_url=ev.final_url,
                response_status=ev.response_status,
                title=ev.title,
                console_errors=list(ev.console_errors or []),
                network_failures=list(ev.network_failures or []),
                duration_ms=ev.duration_ms,
                error=ev.error,
            ))
        except Exception as e:
            results.append(RouteResult(
                route=path,
                error=f"{type(e).__name__}: {e}",
            ))

    elapsed = time.time() - started
    ok = all(r.ok for r in results)
    out = SmokeResult(
        ok=ok,
        routes=results,
        preview_url=preview_url,
        duration_s=round(elapsed, 2),
    )

    # Internal log — full detail. Never customer-facing.
    if ok:
        _log.info("smoke_gate.pass",
                  preview_url=preview_url, routes=len(results),
                  duration_s=elapsed)
    else:
        _log.warning("smoke_gate.fail",
                     preview_url=preview_url,
                     summary=out.failure_details)

    return out


# ─────────────────────────────────────────────────────────────────────
# Customer-facing message helpers
# ─────────────────────────────────────────────────────────────────────


def customer_pass_message() -> str:
    """When the gate passes — short success blip. Could also be silent
    so we don't pile on chatter. For now a single check-mark is honest
    and reassuring without leaking infra details."""
    return "✓ Internal checks passed."


def customer_fail_message() -> str:
    """When the gate fails — never expose details. Tells the customer
    we're retrying without surfacing the broken state.

    Per `feedback_acceptance_check_customer_facing.md`: no DevTools/
    CLI/test names. Plain prose only.
    """
    return (
        "I caught a problem during my own check before showing you the "
        "result. Retrying — give me a moment."
    )


def to_acceptance_signal_metadata(r: SmokeResult) -> dict:
    """Compact JSON for the acceptance_signals.metadata column. Strips
    screenshots, keeps the verdict + per-route status so analytics
    (smoke pass rate, top failing routes) is one query away."""
    return {
        "smoke_gate": {
            "ok":           r.ok,
            "preview_url":  r.preview_url,
            "duration_s":   r.duration_s,
            "error":        r.error,
            "routes":       [
                {
                    "route":   rr.route,
                    "ok":      rr.ok,
                    "status":  rr.response_status,
                    "reason":  rr.reason or None,
                }
                for rr in r.routes
            ],
        },
    }
