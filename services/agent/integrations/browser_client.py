"""
integrations/browser_client.py — Agent-side client for services/browser.

Thin async HTTP client that calls the browser container's /visit, /scenario,
/assert endpoints. Used by the verify and reproduce phases to drive Playwright
against a preview URL and collect structured evidence (console errors, network
failures, screenshots) that can be piped into self-heal prompts.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any

import httpx

_log = logging.getLogger(__name__)

BROWSER_URL = os.getenv("BROWSER_URL", "").rstrip("/")
_DEFAULT_TIMEOUT = float(os.getenv("SQ_BROWSER_HTTP_TIMEOUT", "180"))


class BrowserError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, body: str | None = None):
        super().__init__(message)
        self.status = status
        self.body = body


def enabled() -> bool:
    return bool(BROWSER_URL)


_TOKEN_CACHE: dict[str, Any] = {"path": None, "mtime": None, "value": ""}


def browser_token() -> str:
    """Internal shared secret for services/browser (S1 browser auth).
    SQ_BROWSER_TOKEN, else the host-provisioned file SQ_BROWSER_TOKEN_FILE
    (default /run/sq-secrets/browser-token, written by the EB host hook)."""
    env = (os.getenv("SQ_BROWSER_TOKEN") or "").strip()
    if env:
        return env
    path = os.getenv("SQ_BROWSER_TOKEN_FILE", "/run/sq-secrets/browser-token")
    try:
        mtime = os.stat(path).st_mtime
        if _TOKEN_CACHE["path"] != path or _TOKEN_CACHE["mtime"] != mtime:
            with open(path, encoding="utf-8") as fh:
                _TOKEN_CACHE.update(path=path, mtime=mtime, value=fh.read().strip())
    except OSError as e:
        _log.warning("browser token unavailable (%s): %s", path, type(e).__name__)
        return ""
    return _TOKEN_CACHE["value"]


def auth_headers() -> dict[str, str]:
    tok = browser_token()
    return {"Authorization": f"Bearer {tok}"} if tok else {}


@dataclass
class VisitEvidence:
    ok: bool
    final_url: str
    response_status: int | None
    title: str | None
    console_errors: list[str] = field(default_factory=list)
    console_warnings: list[str] = field(default_factory=list)
    network_failures: list[dict[str, Any]] = field(default_factory=list)
    screenshot_b64: str | None = None
    duration_ms: int = 0
    error: str | None = None

    @property
    def has_failures(self) -> bool:
        if not self.ok:
            return True
        if self.console_errors:
            return True
        if any((n.get("status") or 0) >= 400 for n in self.network_failures):
            return True
        return False


@dataclass
class StepOutcome:
    index: int
    action: str
    ok: bool
    duration_ms: int
    detail: str | None = None
    error: str | None = None


@dataclass
class ScenarioOutcome:
    ok: bool
    failed_step: int | None
    final_url: str | None
    steps: list[StepOutcome] = field(default_factory=list)
    console_errors: list[str] = field(default_factory=list)
    network_failures: list[dict[str, Any]] = field(default_factory=list)
    screenshot_b64: str | None = None
    duration_ms: int = 0
    error: str | None = None


async def _post(path: str, body: dict[str, Any]) -> dict[str, Any]:
    if not BROWSER_URL:
        raise BrowserError("BROWSER_URL not set")
    url = f"{BROWSER_URL}{path}"
    try:
        async with httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT) as client:
            resp = await client.post(url, json=body, headers=auth_headers())
    except httpx.RequestError as e:
        raise BrowserError(f"browser service unreachable: {type(e).__name__}: {e}") from e
    if resp.status_code >= 400:
        raise BrowserError(
            f"browser {path} failed: HTTP {resp.status_code}",
            status=resp.status_code,
            body=resp.text[:500],
        )
    try:
        return resp.json()
    except ValueError as e:
        raise BrowserError(f"browser {path} returned non-JSON: {resp.text[:200]}") from e


async def visit(
    url: str,
    *,
    wait_for: str | None = None,
    wait_ms: int | None = None,
    timeout_ms: int = 30000,
    screenshot: bool = True,
    headers: dict[str, str] | None = None,
    user_agent: str | None = None,
) -> VisitEvidence:
    body: dict[str, Any] = {"url": url, "timeout_ms": timeout_ms, "screenshot": screenshot}
    if wait_for:
        body["wait_for"] = wait_for
    if wait_ms:
        body["wait_ms"] = wait_ms
    if headers:
        body["headers"] = headers
    if user_agent:
        body["user_agent"] = user_agent
    data = await _post("/visit", body)
    return VisitEvidence(
        ok=bool(data.get("ok")),
        final_url=str(data.get("final_url") or url),
        response_status=data.get("response_status"),
        title=data.get("title"),
        console_errors=list(data.get("console_errors") or []),
        console_warnings=list(data.get("console_warnings") or []),
        network_failures=list(data.get("network_failures") or []),
        screenshot_b64=data.get("screenshot_b64"),
        duration_ms=int(data.get("duration_ms") or 0),
        error=data.get("error"),
    )


async def run_scenario(
    *,
    start_url: str,
    steps: list[dict[str, Any]],
    timeout_ms: int = 30000,
    step_timeout_ms: int = 15000,
    screenshot_on_fail: bool = True,
    screenshot_on_success: bool = False,
    headers: dict[str, str] | None = None,
    viewport: dict[str, int] | None = None,
) -> ScenarioOutcome:
    body: dict[str, Any] = {
        "start_url": start_url,
        "steps": steps,
        "timeout_ms": timeout_ms,
        "step_timeout_ms": step_timeout_ms,
        "screenshot_on_fail": screenshot_on_fail,
        "screenshot_on_success": screenshot_on_success,
    }
    if headers:
        body["headers"] = headers
    if viewport:
        body["viewport"] = viewport
    data = await _post("/scenario", body)
    steps_out = [
        StepOutcome(
            index=int(s["index"]),
            action=str(s["action"]),
            ok=bool(s["ok"]),
            duration_ms=int(s["duration_ms"]),
            detail=s.get("detail"),
            error=s.get("error"),
        )
        for s in (data.get("steps") or [])
    ]
    return ScenarioOutcome(
        ok=bool(data.get("ok")),
        failed_step=data.get("failed_step"),
        final_url=data.get("final_url"),
        steps=steps_out,
        console_errors=list(data.get("console_errors") or []),
        network_failures=list(data.get("network_failures") or []),
        screenshot_b64=data.get("screenshot_b64"),
        duration_ms=int(data.get("duration_ms") or 0),
        error=data.get("error"),
    )


async def health_check() -> dict[str, Any]:
    if not BROWSER_URL:
        return {"ok": False, "error": "BROWSER_URL not set"}
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(f"{BROWSER_URL}/healthz")
            return {"ok": resp.status_code == 200 and bool(resp.json().get("ok"))}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def summarize_evidence(evidence: VisitEvidence) -> str:
    """Compact human-readable summary — used in PR bodies + self-heal prompts."""
    lines = []
    if evidence.ok:
        lines.append(f"✅ {evidence.final_url} ({evidence.response_status})")
    else:
        lines.append(f"❌ {evidence.final_url} ({evidence.response_status or 'no response'})")
        if evidence.error:
            lines.append(f"  error: {evidence.error}")
    if evidence.console_errors:
        lines.append(f"  console errors ({len(evidence.console_errors)}):")
        for msg in evidence.console_errors[:5]:
            lines.append(f"    • {msg[:160]}")
    net_fail = [n for n in evidence.network_failures if (n.get("status") or 0) >= 400 or n.get("failure")]
    if net_fail:
        lines.append(f"  network failures ({len(net_fail)}):")
        for n in net_fail[:5]:
            status = n.get("status") or n.get("failure") or "?"
            lines.append(f"    • {n.get('method', 'GET')} {n.get('url', '')[:80]} → {status}")
    return "\n".join(lines)


def summarize_scenario(outcome: ScenarioOutcome) -> str:
    """Human-readable summary of a scenario run."""
    lines = []
    if outcome.ok:
        lines.append(f"✅ scenario passed ({len(outcome.steps)} steps, {outcome.duration_ms}ms)")
    else:
        failed = outcome.failed_step
        lines.append(
            f"❌ scenario failed at step {failed if failed is not None else '—'} "
            f"({len(outcome.steps)} steps attempted)"
        )
        if outcome.error:
            lines.append(f"  error: {outcome.error}")
        for step in outcome.steps:
            marker = "✓" if step.ok else "✗"
            detail = step.detail or step.error or ""
            lines.append(f"  {marker} [{step.index}] {step.action}: {detail[:120]}")
    if outcome.console_errors:
        lines.append(f"  console errors ({len(outcome.console_errors)}):")
        for msg in outcome.console_errors[:5]:
            lines.append(f"    • {msg[:160]}")
    return "\n".join(lines)
