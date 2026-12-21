"""
services/browser/server.py — HTTP shim around Playwright for verify/reproduce phases.

The Squad agent container has no browser. This container runs Chromium via
Playwright and exposes a small set of endpoints the agent calls over the
internal Docker network at BROWSER_URL=http://browser:8600.

Endpoints:
  POST /visit     — load a URL, wait for load/selector, collect console + network
                    errors + response status, optional screenshot. Returns a
                    structured evidence bundle.
  POST /scenario  — run a sequence of steps (goto, click, fill, assert) and
                    return pass/fail + per-step results + screenshots on fail.
  POST /assert    — load a URL and evaluate a single assertion (status code,
                    selector present, text match). Thin wrapper on /scenario.
  GET  /healthz   — health check.

Security (S1 browser hardening, 2026-10-21):
  * Auth: every route except GET /healthz requires the internal shared secret
    (Authorization: Bearer <token>, or X-SQ-Browser-Token). The token comes
    from SQ_BROWSER_TOKEN or the host-provisioned file SQ_BROWSER_TOKEN_FILE
    (default /run/sq-browser-secrets/token, written by the EB host hook
    .platform/hooks/prebuild/00-sq-host-guard.sh). Fails CLOSED (503) when the
    token is missing. SQ_BROWSER_AUTH=off disables (local dev only).
  * SSRF: Chromium egresses ONLY through ssrf_proxy.py (in-process, loopback
    forced through it), which refuses any non-public destination for every
    request and redirect hop; entry URLs are also pre-checked so callers get
    a clear "blocked: non-public target" error.
  * Sandbox: Chromium keeps --no-sandbox. Verified 2026-10-21 in the prod
    container: chromium_sandbox=True dies with "No usable sandbox" — Docker's
    default seccomp profile denies the user-namespace clone/unshare that the
    namespace sandbox needs, and the Playwright image ships no setuid
    chrome-sandbox. Enabling it would need a custom seccomp profile or
    CAP_SYS_ADMIN (worse). Mitigations instead: non-root pwuser, no secrets
    in this container other than its own token, IMDS blocked host-side,
    egress guard above.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import os
import time
from typing import Any, Literal

import ssrf_proxy
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from playwright.async_api import (
    Browser,
    BrowserContext,
    ConsoleMessage,
    Page,
    Request,
    Response,
    async_playwright,
)
from pydantic import BaseModel, Field

_log = logging.getLogger("sq_browser")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

app = FastAPI(title="Squad Browser Runner", docs_url=None, redoc_url=None, openapi_url=None)

DEFAULT_NAV_TIMEOUT_MS = int(os.getenv("SQ_BROWSER_NAV_TIMEOUT_MS", "30000"))
DEFAULT_STEP_TIMEOUT_MS = int(os.getenv("SQ_BROWSER_STEP_TIMEOUT_MS", "15000"))
HARD_CAP_TIMEOUT_MS = int(os.getenv("SQ_BROWSER_HARD_TIMEOUT_MS", "120000"))

_browser: Browser | None = None
_playwright_ctx = None
_proxy_server = None
_TOKEN_CACHE: dict[str, Any] = {"path": None, "mtime": None, "value": ""}


def _auth_on() -> bool:
    return (os.getenv("SQ_BROWSER_AUTH") or "on").strip().lower() not in ("off", "0", "false", "no")


def _expected_token() -> str:
    env = (os.getenv("SQ_BROWSER_TOKEN") or "").strip()
    if env:
        return env
    path = os.getenv("SQ_BROWSER_TOKEN_FILE", "/run/sq-browser-secrets/token")
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return ""
    if _TOKEN_CACHE["path"] != path or _TOKEN_CACHE["mtime"] != mtime:
        try:
            with open(path, encoding="utf-8") as fh:
                _TOKEN_CACHE.update(path=path, mtime=mtime, value=fh.read().strip())
        except OSError:
            return ""
    return _TOKEN_CACHE["value"]


@app.middleware("http")
async def _require_internal_auth(request, call_next):
    if request.url.path == "/healthz" or not _auth_on():
        return await call_next(request)
    expected = _expected_token()
    if not expected:
        return JSONResponse({"detail": "browser auth not configured"}, status_code=503)
    got = (request.headers.get("authorization") or "").removeprefix("Bearer ").strip() \
        or (request.headers.get("x-sq-browser-token") or "").strip()
    if not got or not hmac.compare_digest(got.encode(), expected.encode()):
        _log.warning("auth: rejected %s %s", request.method, request.url.path)
        return JSONResponse({"detail": "unauthorized"}, status_code=401)
    return await call_next(request)


@app.on_event("startup")
async def _startup() -> None:
    global _browser, _playwright_ctx, _proxy_server
    _proxy_server, proxy_port = await ssrf_proxy.start()
    _playwright_ctx = await async_playwright().start()
    _browser = await _playwright_ctx.chromium.launch(
        headless=True,
        args=["--no-sandbox", "--disable-dev-shm-usage"],
        # Playwright forces loopback through the proxy (<-loopback>), so
        # nothing bypasses the egress guard.
        proxy={"server": f"http://127.0.0.1:{proxy_port}"},
    )
    _log.info("browser started: chromium headless, egress via ssrf proxy :%s, auth=%s",
              proxy_port, _auth_on())


@app.on_event("shutdown")
async def _shutdown() -> None:
    global _browser, _playwright_ctx
    if _browser:
        await _browser.close()
    if _playwright_ctx:
        await _playwright_ctx.stop()
    if _proxy_server:
        _proxy_server.close()


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {"ok": _browser is not None and _browser.is_connected(),
            "auth": _auth_on(), "auth_configured": bool(_expected_token()),
            "egress_guard": _proxy_server is not None, "egress": dict(ssrf_proxy.STATS)}


_BLOCKED = "blocked: non-public target"


class VisitRequest(BaseModel):
    url: str = Field(..., description="URL to load")
    wait_for: str | None = Field(
        default=None, description="CSS selector to wait for before capturing evidence"
    )
    wait_ms: int | None = Field(default=None, description="Extra dwell time after load")
    timeout_ms: int = Field(default=DEFAULT_NAV_TIMEOUT_MS)
    screenshot: bool = Field(default=True)
    headers: dict[str, str] | None = None
    user_agent: str | None = None


class NetworkEvent(BaseModel):
    url: str
    method: str
    status: int | None = None
    ok: bool | None = None
    failure: str | None = None


class VisitResult(BaseModel):
    ok: bool
    final_url: str
    response_status: int | None
    title: str | None
    console_errors: list[str]
    console_warnings: list[str]
    network_failures: list[NetworkEvent]
    screenshot_b64: str | None
    duration_ms: int
    error: str | None = None


Step = dict[str, Any]


class ScenarioRequest(BaseModel):
    start_url: str
    steps: list[Step] = Field(default_factory=list)
    timeout_ms: int = Field(default=DEFAULT_NAV_TIMEOUT_MS)
    step_timeout_ms: int = Field(default=DEFAULT_STEP_TIMEOUT_MS)
    screenshot_on_fail: bool = True
    screenshot_on_success: bool = False
    headers: dict[str, str] | None = None
    viewport: dict[str, int] | None = None


class StepResult(BaseModel):
    index: int
    action: str
    ok: bool
    duration_ms: int
    detail: str | None = None
    error: str | None = None


class ScenarioResult(BaseModel):
    ok: bool
    failed_step: int | None
    final_url: str | None
    steps: list[StepResult]
    console_errors: list[str]
    network_failures: list[NetworkEvent]
    screenshot_b64: str | None
    duration_ms: int
    error: str | None = None


class AssertRequest(BaseModel):
    url: str
    kind: Literal["status_ok", "selector_present", "text_contains", "no_console_errors"]
    value: str | None = None
    timeout_ms: int = Field(default=DEFAULT_NAV_TIMEOUT_MS)
    wait_for: str | None = None


class AssertResult(BaseModel):
    ok: bool
    detail: str
    evidence: VisitResult


def _clamp_timeout(ms: int) -> int:
    if ms <= 0:
        return DEFAULT_NAV_TIMEOUT_MS
    return min(ms, HARD_CAP_TIMEOUT_MS)


async def _new_context(
    *,
    headers: dict[str, str] | None = None,
    user_agent: str | None = None,
    viewport: dict[str, int] | None = None,
) -> BrowserContext:
    if _browser is None:
        raise HTTPException(status_code=503, detail="browser not initialized")
    kwargs: dict[str, Any] = {"ignore_https_errors": True}
    if headers:
        kwargs["extra_http_headers"] = headers
    if user_agent:
        kwargs["user_agent"] = user_agent
    if viewport:
        kwargs["viewport"] = viewport
    return await _browser.new_context(**kwargs)


class _Capture:
    """Subscribes to page events and collects console + network evidence."""

    def __init__(self) -> None:
        self.console_errors: list[str] = []
        self.console_warnings: list[str] = []
        self.network_failures: list[NetworkEvent] = []

    def attach(self, page: Page) -> None:
        def _on_console(msg: ConsoleMessage) -> None:
            if msg.type == "error":
                self.console_errors.append(msg.text[:500])
            elif msg.type == "warning":
                self.console_warnings.append(msg.text[:500])

        def _on_request_failed(req: Request) -> None:
            self.network_failures.append(
                NetworkEvent(
                    url=req.url,
                    method=req.method,
                    failure=(req.failure or "request_failed")[:200],
                )
            )

        def _on_response(resp: Response) -> None:
            if resp.status >= 400:
                self.network_failures.append(
                    NetworkEvent(
                        url=resp.url,
                        method=resp.request.method,
                        status=resp.status,
                        ok=False,
                    )
                )

        page.on("console", _on_console)
        page.on("requestfailed", _on_request_failed)
        page.on("response", _on_response)


async def _do_visit(req: VisitRequest) -> VisitResult:
    started = time.time()
    if not _url_is_public(req.url):
        return VisitResult(ok=False, final_url=req.url, response_status=None, title=None,
                           console_errors=[], console_warnings=[], network_failures=[],
                           screenshot_b64=None, duration_ms=0, error=_BLOCKED)
    cap = _Capture()
    ctx = await _new_context(headers=req.headers, user_agent=req.user_agent)
    try:
        page = await ctx.new_page()
        cap.attach(page)
        timeout = _clamp_timeout(req.timeout_ms)
        try:
            response = await page.goto(req.url, timeout=timeout, wait_until="load")
        except Exception as e:
            shot = await _maybe_screenshot(page, req.screenshot)
            return VisitResult(
                ok=False,
                final_url=page.url or req.url,
                response_status=None,
                title=None,
                console_errors=cap.console_errors,
                console_warnings=cap.console_warnings,
                network_failures=cap.network_failures,
                screenshot_b64=shot,
                duration_ms=int((time.time() - started) * 1000),
                error=f"goto failed: {type(e).__name__}: {e}",
            )
        status = response.status if response else None
        if req.wait_for:
            try:
                await page.wait_for_selector(req.wait_for, timeout=timeout)
            except Exception as e:
                shot = await _maybe_screenshot(page, req.screenshot)
                return VisitResult(
                    ok=False,
                    final_url=page.url,
                    response_status=status,
                    title=await page.title(),
                    console_errors=cap.console_errors,
                    console_warnings=cap.console_warnings,
                    network_failures=cap.network_failures,
                    screenshot_b64=shot,
                    duration_ms=int((time.time() - started) * 1000),
                    error=f"wait_for {req.wait_for!r} failed: {e}",
                )
        if req.wait_ms:
            await asyncio.sleep(min(req.wait_ms, 10000) / 1000)
        title = await page.title()
        shot = await _maybe_screenshot(page, req.screenshot)
        ok = status is not None and status < 400
        return VisitResult(
            ok=ok,
            final_url=page.url,
            response_status=status,
            title=title,
            console_errors=cap.console_errors,
            console_warnings=cap.console_warnings,
            network_failures=cap.network_failures,
            screenshot_b64=shot,
            duration_ms=int((time.time() - started) * 1000),
        )
    finally:
        await ctx.close()


async def _maybe_screenshot(page: Page, enabled: bool) -> str | None:
    if not enabled:
        return None
    try:
        png = await page.screenshot(full_page=False, type="png")
        return base64.b64encode(png).decode("ascii")
    except Exception as e:
        _log.warning("screenshot failed: %s", e)
        return None


@app.post("/visit", response_model=VisitResult)
async def visit(req: VisitRequest) -> VisitResult:
    return await _do_visit(req)


async def _run_step(page: Page, step: Step, step_timeout_ms: int) -> tuple[bool, str | None]:
    action = str(step.get("action", "")).lower()
    timeout = _clamp_timeout(int(step.get("timeout_ms") or step_timeout_ms))
    if action == "goto":
        url = step["url"]
        if not _url_is_public(str(url)):
            return False, f"{_BLOCKED}: {str(url)[:120]}"
        await page.goto(url, timeout=timeout, wait_until="load")
        return True, f"goto {url}"
    if action == "click":
        selector = step["selector"]
        await page.click(selector, timeout=timeout)
        return True, f"click {selector}"
    if action == "fill":
        selector = step["selector"]
        value = step.get("value", "")
        await page.fill(selector, value, timeout=timeout)
        return True, f"fill {selector}"
    if action == "type":
        selector = step["selector"]
        value = step.get("value", "")
        await page.type(selector, value, timeout=timeout)
        return True, f"type {selector}"
    if action == "press":
        key = step["key"]
        await page.keyboard.press(key)
        return True, f"press {key}"
    if action == "wait_for":
        selector = step["selector"]
        await page.wait_for_selector(selector, timeout=timeout)
        return True, f"wait_for {selector}"
    if action == "wait_for_url":
        pattern = step["pattern"]
        await page.wait_for_url(pattern, timeout=timeout)
        return True, f"wait_for_url {pattern}"
    if action == "assert_visible":
        selector = step["selector"]
        await page.wait_for_selector(selector, state="visible", timeout=timeout)
        return True, f"visible {selector}"
    if action == "assert_hidden":
        selector = step["selector"]
        await page.wait_for_selector(selector, state="hidden", timeout=timeout)
        return True, f"hidden {selector}"
    if action == "assert_text":
        selector = step["selector"]
        expected = str(step.get("value", ""))
        text = await page.text_content(selector, timeout=timeout) or ""
        if expected not in text:
            return False, f"expected {expected!r} in selector {selector!r}, got {text[:120]!r}"
        return True, f"text_contains {selector}"
    if action == "assert_url":
        expected = str(step.get("value", ""))
        if expected not in page.url:
            return False, f"expected url to contain {expected!r}, got {page.url!r}"
        return True, f"url_contains {expected}"
    if action == "sleep":
        await asyncio.sleep(min(int(step.get("ms", 500)), 10000) / 1000)
        return True, f"sleep {step.get('ms', 500)}ms"
    return False, f"unknown action {action!r}"


@app.post("/scenario", response_model=ScenarioResult)
async def scenario(req: ScenarioRequest) -> ScenarioResult:
    started = time.time()
    if not _url_is_public(req.start_url):
        return ScenarioResult(ok=False, failed_step=-1, final_url=req.start_url, steps=[],
                              console_errors=[], network_failures=[], screenshot_b64=None,
                              duration_ms=0, error=_BLOCKED)
    cap = _Capture()
    ctx = await _new_context(headers=req.headers, viewport=req.viewport)
    steps_out: list[StepResult] = []
    failed_idx: int | None = None
    shot: str | None = None
    try:
        page = await ctx.new_page()
        cap.attach(page)
        timeout = _clamp_timeout(req.timeout_ms)
        try:
            await page.goto(req.start_url, timeout=timeout, wait_until="load")
        except Exception as e:
            shot = await _maybe_screenshot(page, req.screenshot_on_fail)
            return ScenarioResult(
                ok=False,
                failed_step=-1,
                final_url=page.url,
                steps=[],
                console_errors=cap.console_errors,
                network_failures=cap.network_failures,
                screenshot_b64=shot,
                duration_ms=int((time.time() - started) * 1000),
                error=f"start_url goto failed: {type(e).__name__}: {e}",
            )
        for idx, step in enumerate(req.steps):
            step_started = time.time()
            try:
                ok, detail = await _run_step(page, step, req.step_timeout_ms)
                steps_out.append(
                    StepResult(
                        index=idx,
                        action=str(step.get("action", "")),
                        ok=ok,
                        duration_ms=int((time.time() - step_started) * 1000),
                        detail=detail,
                        error=None if ok else detail,
                    )
                )
                if not ok:
                    failed_idx = idx
                    break
            except Exception as e:
                steps_out.append(
                    StepResult(
                        index=idx,
                        action=str(step.get("action", "")),
                        ok=False,
                        duration_ms=int((time.time() - step_started) * 1000),
                        error=f"{type(e).__name__}: {e}",
                    )
                )
                failed_idx = idx
                break
        overall_ok = failed_idx is None
        if (failed_idx is not None and req.screenshot_on_fail) or (
            failed_idx is None and req.screenshot_on_success
        ):
            shot = await _maybe_screenshot(page, True)
        return ScenarioResult(
            ok=overall_ok,
            failed_step=failed_idx,
            final_url=page.url,
            steps=steps_out,
            console_errors=cap.console_errors,
            network_failures=cap.network_failures,
            screenshot_b64=shot,
            duration_ms=int((time.time() - started) * 1000),
        )
    finally:
        await ctx.close()


@app.post("/assert", response_model=AssertResult)
async def assert_(req: AssertRequest) -> AssertResult:
    evidence = await _do_visit(
        VisitRequest(
            url=req.url,
            wait_for=req.wait_for,
            timeout_ms=req.timeout_ms,
            screenshot=True,
        )
    )
    if req.kind == "status_ok":
        ok = evidence.ok
        detail = f"response_status={evidence.response_status}"
    elif req.kind == "selector_present":
        ok = evidence.ok and req.wait_for is not None
        detail = f"selector {req.wait_for!r} present={ok}"
    elif req.kind == "text_contains":
        needle = (req.value or "").strip()
        if not needle:
            ok = False
            detail = "empty assert value"
        else:
            ok = evidence.ok and evidence.title is not None and needle in (evidence.title or "")
            detail = f"text {needle!r} in title={ok}"
    elif req.kind == "no_console_errors":
        ok = evidence.ok and not evidence.console_errors
        detail = f"console_errors={len(evidence.console_errors)}"
    else:
        ok = False
        detail = f"unknown assert kind {req.kind!r}"
    return AssertResult(ok=ok, detail=detail, evidence=evidence)


# ── /extract — rendered-text extraction for link_guard (2026-07-19) ──────
# Spec requests that are only a LINK need the page's real content; plain
# HTTP GET returns an empty shell for JS-rendered pages (chatgpt.com/share,
# notion, …). This endpoint renders in Chromium and returns the visible
# text. SSRF: the target host must resolve to PUBLIC addresses — this
# container sits on the internal Docker network next to redis/db.

_EXTRACT_MAX_CHARS = 200_000


class ExtractRequest(BaseModel):
    url: str = Field(..., description="URL to render and extract text from")
    wait_ms: int = Field(default=2500, description="Settle time after load for JS rendering")
    timeout_ms: int = Field(default=DEFAULT_NAV_TIMEOUT_MS)


class ExtractResult(BaseModel):
    ok: bool
    final_url: str
    title: str | None = None
    text: str = ""
    error: str | None = None


# ── end-of-goal real run (2026-10-29) ────────────────────────────────────────
# Only the builder sandbox may be reached, only on the goal-run port range; the
# context bypasses the public SSRF proxy but goal_flow aborts every other host.
_GOAL_HOSTS = {h.strip() for h in (os.getenv("SQ_BROWSER_GOAL_HOSTS") or "builder").split(",")
               if h.strip()}
_GOAL_PORTS = range(47000, 48000)


class GoalFlowRequest(BaseModel):
    front_url: str
    api_url: str
    pages: list[str] = Field(default_factory=lambda: ["/"])
    probes: list[dict[str, Any]] = Field(default_factory=list)
    storage: dict[str, str] | None = None
    timeout_ms: int = 25000
    # 2026-10-29 phase 4: the design probe (CSS vars to read, the parent's shell selectors)
    design: dict[str, Any] | None = None


def _goal_hostport_ok(url: str) -> str:
    from urllib.parse import urlsplit
    u = urlsplit(url)
    if u.scheme != "http" or u.hostname not in _GOAL_HOSTS or (u.port or 80) not in _GOAL_PORTS:
        raise HTTPException(status_code=400, detail="goal-flow: only the builder sandbox may be reached")
    return f"{u.hostname}:{u.port}"


@app.post("/goal-flow")
async def goal_flow_endpoint(req: GoalFlowRequest) -> dict[str, Any]:
    import goal_flow
    allow = {_goal_hostport_ok(req.front_url), _goal_hostport_ok(req.api_url)}
    if _playwright_ctx is None:
        raise HTTPException(status_code=503, detail="browser not initialized")
    b = await _playwright_ctx.chromium.launch(headless=True,
                                              args=["--no-sandbox", "--disable-dev-shm-usage"])
    try:
        return await asyncio.wait_for(goal_flow.run_flow(b, {**req.model_dump(), "allow": sorted(allow),
                                                             "timeout_ms": _clamp_timeout(req.timeout_ms)}),
                                      timeout=HARD_CAP_TIMEOUT_MS / 1000 * 4)
    finally:
        await b.close()


# ── journey check (v2/journey, 2026-11-16) ───────────────────────────────────
# Same sandbox-only egress rule: only the throwaway local stack in the builder.
class JourneyFlowRequest(BaseModel):
    op: str
    front_url: str
    page: str = "/"
    start: str = "/"
    fields: dict[str, list[str]] = Field(default_factory=dict)
    fold: bool = False          # op=controls: Arabic spellings compare equal
    goal: list[str] = Field(default_factory=list)
    max_pages: int = 12
    storage: dict[str, str] | list[dict[str, str]] | None = None
    timeout_ms: int = 30000
    pages: list[dict[str, Any]] = Field(default_factory=list)       # op=shots (visual check, 2026-11-17)
    viewports: list[dict[str, Any]] = Field(default_factory=list)
    max_height: int = 1600


@app.post("/journey-flow")
async def journey_flow_endpoint(req: JourneyFlowRequest) -> dict[str, Any]:
    import journey_flow
    allow = {_goal_hostport_ok(req.front_url)}
    if req.op not in ("controls", "walk", "shots"):
        raise HTTPException(status_code=400, detail="journey-flow: op must be controls|walk|shots")
    if _playwright_ctx is None:
        raise HTTPException(status_code=503, detail="browser not initialized")
    b = await _playwright_ctx.chromium.launch(headless=True,
                                              args=["--no-sandbox", "--disable-dev-shm-usage"])
    try:
        body = {**req.model_dump(), "allow": sorted(allow), "timeout_ms": _clamp_timeout(req.timeout_ms),
                "max_pages": max(1, min(int(req.max_pages), 20))}
        return await asyncio.wait_for(journey_flow.run_journey_flow(b, body), timeout=420)
    finally:
        await b.close()


# ── runtime diagnosis (Phase 9, 2026-10-30) ──────────────────────────────────
# Same sandbox-only egress rule as goal-flow: front, mock API, Karma capture and
# its status port must all be the builder on the run port range.
class DiagFlowRequest(BaseModel):
    front_url: str
    api_url: str
    path: str = "/"
    storage: dict[str, str] | None = None
    storage_items: list[dict[str, Any]] = Field(default_factory=list)
    samples_ms: list[int] = Field(default_factory=lambda: [500, 1500, 3000, 5000, 8000])
    probe: dict[str, Any] | None = None
    forced_refresh: bool = False
    capture_url: str | None = None
    status_url: str | None = None
    hold_s: int = 600
    timeout_ms: int = 30000


@app.post("/diag-flow")
async def diag_flow_endpoint(req: DiagFlowRequest) -> dict[str, Any]:
    import diag_flow
    allow = {_goal_hostport_ok(req.front_url), _goal_hostport_ok(req.api_url)}
    for u in (req.capture_url, req.status_url):
        if u:
            allow.add(_goal_hostport_ok(u))
    if _playwright_ctx is None:
        raise HTTPException(status_code=503, detail="browser not initialized")
    b = await _playwright_ctx.chromium.launch(headless=True,
                                              args=["--no-sandbox", "--disable-dev-shm-usage"])
    try:
        body = {**req.model_dump(), "allow": sorted(allow), "timeout_ms": _clamp_timeout(req.timeout_ms),
                "samples_ms": [max(0, min(int(x), 30000)) for x in req.samples_ms][:12],
                "hold_s": max(10, min(int(req.hold_s), 900))}
        return await asyncio.wait_for(diag_flow.run_diag_flow(b, body), timeout=960)
    finally:
        await b.close()


def _url_is_public(url: str) -> bool:
    """True only when every resolved address of the host is public
    (see ssrf_proxy.ip_is_public). Pre-check only — the egress proxy is the
    enforcement point (it also covers redirects and subresources)."""
    return ssrf_proxy.url_is_public(url)


@app.post("/extract", response_model=ExtractResult)
async def extract(req: ExtractRequest) -> ExtractResult:
    if not _url_is_public(req.url):
        return ExtractResult(ok=False, final_url=req.url,
                             error="blocked: non-public target")
    ctx = await _new_context()
    try:
        page = await ctx.new_page()
        timeout = _clamp_timeout(req.timeout_ms)
        try:
            response = await page.goto(req.url, timeout=timeout, wait_until="load")
        except Exception as e:
            return ExtractResult(ok=False, final_url=page.url or req.url,
                                 error=f"goto failed: {type(e).__name__}: {e}")
        # Redirects can hop to an internal target after the public check —
        # re-verify the FINAL url before reading anything off the page.
        if not _url_is_public(page.url or req.url):
            return ExtractResult(ok=False, final_url=page.url or req.url,
                                 error="blocked: redirect to non-public target")
        await asyncio.sleep(min(max(req.wait_ms, 0), 10_000) / 1000)
        try:
            # Prefer the CONTENT region over the whole body: body.innerText
            # on app pages mixes UI chrome ("Share", "Copy link", nav) into
            # the text, and downstream spec-gen welds those tokens into the
            # request (2026-07-19: a chatgpt share page produced a
            # "share-by-link" feature plan). main/article, when present and
            # substantive, IS the document.
            text = await page.evaluate(
                """() => {
                    const pick = document.querySelector('main')
                              || document.querySelector('article');
                    const body = document.body ? (document.body.innerText || '') : '';
                    if (pick) {
                        const t = pick.innerText || '';
                        if (t.length >= 200 || t.length >= body.length * 0.5) return t;
                    }
                    return body;
                }"""
            )
        except Exception as e:
            return ExtractResult(ok=False, final_url=page.url,
                                 error=f"extract failed: {type(e).__name__}: {e}")
        status = response.status if response else None
        return ExtractResult(
            ok=bool(text.strip()) and (status is None or status < 400),
            final_url=page.url,
            title=await page.title(),
            text=text[:_EXTRACT_MAX_CHARS],
        )
    finally:
        await ctx.close()
