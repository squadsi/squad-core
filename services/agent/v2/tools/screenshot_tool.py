"""
v2/tools/screenshot_tool.py — agent screenshot-into-the-loop tool.

Founder rule (2026-05-08): "if I tell the AI check the page, and it
ran playwright, it would immediately catch the error." This module is
the agent's eyes — it captures a screenshot of a live preview URL,
runs vision-LLM analysis, and returns a structured text result the
calling LLM can act on (no static gates needed).

Usage from the executor (claude_runner) and analyzer (unified):

    result = await screenshot_url("https://preview-url.com", route="/courses")
    # → text describing what's on the page + console/network errors,
    #   suitable for inclusion in a tool_result back to the LLM.

The flow:
  1. POST to BROWSER_URL/visit (Playwright headless Chromium).
  2. Get back the page's screenshot_b64, console errors, network failures,
     final URL, response status, title.
  3. Pass screenshot_b64 + an optional brand-comparison prompt to
     `v2.reasoning.vision.analyze_image` (Bedrock Sonnet 4.6 multimodal).
  4. Return a single text payload with all of the above.

Failure modes (each returns text, never raises — the LLM should see
explicit failure information rather than a tool crash):
  - BROWSER_URL unset → "[screenshot tool unavailable: BROWSER_URL not set]"
  - URL unreachable → returns the network error text
  - Vision LLM fails → returns the structured page evidence without
    a visual description (still useful)

Environment:
  - BROWSER_URL (set in EB env) — http://browser:8600 in prod
"""
from __future__ import annotations

from typing import Any, Optional


async def screenshot_url(
    url: str,
    *,
    route: str = "",
    wait_for: Optional[str] = None,
    wait_ms: Optional[int] = None,
    brand_reference: Optional[str] = None,
    timeout_ms: int = 30000,
) -> str:
    """Capture a screenshot of `url` (+ optional `route` path), run vision
    analysis, return a structured text description for the LLM.

    Args:
      url: Base URL of the live preview (e.g. coolify FQDN).
      route: Path appended to URL (defaults to ""). Examples: "/", "/courses".
      wait_for: Optional CSS selector to wait for before capturing.
      wait_ms: Optional dwell time after page load.
      brand_reference: Optional text describing the expected brand (e.g.
        "Example brand: primary #FF5655, fonts Inter + Almarai"). When
        provided, the vision analysis explicitly compares against it.
      timeout_ms: Page load timeout (default 30s, hard cap 120s upstream).

    Returns:
      A multi-line string the LLM can read directly. Format:

          URL: <full url>
          Final URL: <after redirects>
          Status: <HTTP status>
          Title: <page title>
          Duration: <ms>

          ## Console errors (N)
          - <error 1>
          ...

          ## Network failures (N)
          - <method> <url> → <status>
          ...

          ## Visual analysis
          <vision LLM description>
    """
    if not url:
        return "[screenshot tool error: url is required]"

    # Lazy imports — keep startup light + avoid tight coupling
    try:
        from integrations import browser_client  # noqa: PLC0415
    except Exception as e:
        return f"[screenshot tool unavailable: browser_client import failed: {e}]"

    if not browser_client.enabled():
        return (
            "[screenshot tool unavailable: BROWSER_URL not set in this "
            "environment — preview must be deployed and BROWSER_URL "
            "configured for screenshot to work]"
        )

    full_url = url.rstrip("/")
    if route:
        if not route.startswith("/"):
            route = "/" + route
        full_url = full_url + route

    # 1. Visit + capture
    try:
        evidence = await browser_client.visit(
            full_url,
            wait_for=wait_for,
            wait_ms=wait_ms,
            timeout_ms=timeout_ms,
            screenshot=True,
        )
    except browser_client.BrowserError as e:
        return f"[screenshot tool error: browser unreachable — {e}]"
    except Exception as e:
        return f"[screenshot tool error: {type(e).__name__}: {e}]"

    # 2. Build the page-evidence section (always emitted, even when
    #    vision call fails)
    parts: list[str] = []
    parts.append(f"URL: {full_url}")
    parts.append(f"Final URL: {evidence.final_url}")
    parts.append(f"Status: {evidence.response_status if evidence.response_status is not None else '?'}")
    if evidence.title:
        parts.append(f"Title: {evidence.title}")
    parts.append(f"Duration: {evidence.duration_ms}ms")
    if evidence.error:
        parts.append(f"\nERROR loading page: {evidence.error}")

    if evidence.console_errors:
        parts.append("")
        parts.append(f"## Console errors ({len(evidence.console_errors)})")
        for err in evidence.console_errors[:10]:
            parts.append(f"- {err[:300]}")
        if len(evidence.console_errors) > 10:
            parts.append(f"  (+{len(evidence.console_errors) - 10} more)")

    if evidence.network_failures:
        parts.append("")
        parts.append(f"## Network failures ({len(evidence.network_failures)})")
        for nf in evidence.network_failures[:10]:
            method = (nf.get("method") or "?") if isinstance(nf, dict) else "?"
            n_url = (nf.get("url") or "?") if isinstance(nf, dict) else "?"
            status = (nf.get("status") or nf.get("failure") or "?") if isinstance(nf, dict) else "?"
            parts.append(f"- {method} {n_url[:120]} → {status}")
        if len(evidence.network_failures) > 10:
            parts.append(f"  (+{len(evidence.network_failures) - 10} more)")

    # 3. Vision analysis (only if we have a screenshot)
    if evidence.screenshot_b64:
        try:
            from v2.reasoning import vision as _vision  # noqa: PLC0415
            user_text = ""
            if brand_reference:
                user_text = (
                    f"Brand reference for comparison: {brand_reference}. "
                    "Specifically check whether the rendered colors, fonts, "
                    "and layout match the brand. Call out any divergence."
                )
            description = _vision.analyze_image(
                evidence.screenshot_b64,
                image_type="image/png",
                user_text=user_text,
            )
            if description and description.strip():
                parts.append("")
                parts.append("## Visual analysis")
                parts.append(description.strip())
        except Exception as e:
            parts.append("")
            parts.append(
                f"## Visual analysis\n[vision call failed: "
                f"{type(e).__name__}: {e} — page evidence above is still valid]"
            )
    else:
        parts.append("")
        parts.append(
            "## Visual analysis\n[no screenshot captured — visit may have "
            "failed before the page rendered]"
        )

    return "\n".join(parts)


# ── Public schema for tool registration ────────────────────────────────
# Both claude_runner.py (Anthropic-format TOOLS) and unified.py
# (langchain Tool list) consume these. Keep one source of truth.

SCREENSHOT_TOOL_NAME = "screenshot"

SCREENSHOT_TOOL_DESCRIPTION = (
    "Capture a screenshot of a live URL via headless Chromium and return "
    "a structured analysis: page status, console errors, network failures, "
    "and a vision-LLM description of what's rendered. Use this to verify "
    "your changes look correct in a deployed preview, or to diagnose why "
    "a deploy isn't behaving as expected. The page must be reachable from "
    "the internal Docker network (BROWSER_URL must be set). Pass a brand "
    "reference string to get explicit visual-comparison feedback "
    "(e.g. 'Example primary #FF5655, fonts Inter + Almarai'). "
    "Returns text suitable to read directly — not raw image bytes."
)

SCREENSHOT_TOOL_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "url": {
            "type": "string",
            "description": (
                "Base URL of the running preview (e.g. the Coolify FQDN). "
                "Required."
            ),
        },
        "route": {
            "type": "string",
            "description": (
                "Optional path appended to `url`, e.g. `/courses` or "
                "`/lessons/123`. Default is no path (root)."
            ),
        },
        "wait_for": {
            "type": "string",
            "description": (
                "Optional CSS selector to wait for before capturing the "
                "screenshot (e.g. `.course-card` to ensure the list "
                "rendered). Default: no wait."
            ),
        },
        "brand_reference": {
            "type": "string",
            "description": (
                "Optional brand description for visual comparison "
                "(e.g. 'primary #FF5655, fonts Inter + Almarai'). The "
                "vision LLM uses this to call out divergences explicitly."
            ),
        },
    },
    "required": ["url"],
}


def build_screenshot_langchain_tool():
    """Return a list with a single langchain `Tool` wrapping
    `screenshot_url`. Used by `unified.py` analyzer/planner — it
    consumes langchain Tool objects (same shape as `build_atlas_tools`).

    Wraps the async `screenshot_url` so the analyzer's tool dispatcher
    (which calls `tool.invoke(args)` synchronously) works without
    blocking. Uses the same thread+new-event-loop pattern as
    claude_runner's _exec_tool.

    Returns [] if langchain isn't importable (no-op for legacy tests).
    """
    try:
        from langchain_core.tools import StructuredTool  # noqa: PLC0415
    except Exception:
        return []
    try:
        from pydantic import BaseModel, Field  # noqa: PLC0415
    except Exception:
        return []

    class _ScreenshotArgs(BaseModel):
        url: str = Field(..., description="Base URL of the live preview")
        route: str = Field("", description="Optional path appended to URL")
        wait_for: str = Field("", description="Optional CSS selector to wait for")
        brand_reference: str = Field("", description="Optional brand description for visual comparison")

    def _invoke(url: str, route: str = "", wait_for: str = "",
                brand_reference: str = "") -> str:
        import asyncio as _asyncio  # noqa: PLC0415
        import concurrent.futures as _cf  # noqa: PLC0415

        def _run() -> str:
            return _asyncio.run(
                screenshot_url(
                    url,
                    route=route or "",
                    wait_for=wait_for or None,
                    brand_reference=brand_reference or None,
                )
            )
        with _cf.ThreadPoolExecutor(max_workers=1) as _ex:
            return _ex.submit(_run).result(timeout=180)

    tool = StructuredTool.from_function(
        func=_invoke,
        name=SCREENSHOT_TOOL_NAME,
        description=SCREENSHOT_TOOL_DESCRIPTION,
        args_schema=_ScreenshotArgs,
    )
    return [tool]


__all__ = [
    "SCREENSHOT_TOOL_DESCRIPTION",
    "SCREENSHOT_TOOL_INPUT_SCHEMA",
    "SCREENSHOT_TOOL_NAME",
    "build_screenshot_langchain_tool",
    "screenshot_url",
]
