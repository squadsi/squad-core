"""v2/tools/web_fetch_tool.py — langchain wrapper around integrations.web_fetch.

Registered on the analyzer + planner toolbelt (see v2/agents/unified.py)
so the LLM can pull readable text + raw HTML from a URL mid-conversation
— e.g. when reasoning about "match the layout at https://..." or
"the docs at https://... say to use X pattern."

Complements:
  - The intake pre-fetch in session_orchestrator_v2.py (URLs in the
    customer's initial message get fetched + prepended to context).
  - The screenshot tool (vision-only) for cases where the layout is
    JS-rendered and raw HTML wouldn't suffice.

Always-safe: refuses non-http(s) schemes, blocks private/loopback IPs,
caps body size + total time. Never raises — returns an error string the
LLM can act on.
"""
from __future__ import annotations

from typing import Any

_WEB_FETCH_DESCRIPTION = """Fetch a public web page and return its readable text +
a snippet of raw HTML.

Use this when:
  - The customer's task references a URL (design inspiration,
    documentation page, another product's marketing site, etc.).
  - You need the page's structure / copy / Tailwind classes to
    replicate or compare.

Do NOT use for:
  - Pages inside the customer's own repo — read those via the
    local file / Atlas tools instead (the repo is already
    cloned).
  - Figma URLs — those are auto-extracted by intake into a
    structured design context (file_name, components, colors,
    etc.). Calling web_fetch on a Figma URL returns the
    standard Figma JS-rendered shell, not the design.
  - Authenticated pages — we don't pass cookies.

Args:
  url: A public http(s) URL. Private IPs (10.x, 192.168.x,
    127.x, etc.) and cloud-metadata endpoints are blocked.

Returns: a multi-line text block with status, final_url,
title, content-type, the readable text (HTML→plain, up to
80 KB), and a raw HTML snippet (up to 200 KB). On failure,
returns a single-line error string starting with "[web_fetch
error: ...]"."""


async def _web_fetch_async(url: str) -> str:
    """Async path — wraps integrations.web_fetch.fetch_url (an aiohttp
    coroutine). Returned to LangChain as the tool's `coroutine`."""
    try:
        from integrations.web_fetch import fetch_url, format_fetch_context
    except Exception as e:
        return f"[web_fetch error: integration unavailable: {e}]"

    if not url or not isinstance(url, str):
        return "[web_fetch error: url is required]"

    try:
        result = await fetch_url(url)
    except Exception as e:
        return f"[web_fetch error: {type(e).__name__}: {str(e)[:200]}]"

    return format_fetch_context(result)


def _web_fetch_sync(url: str) -> str:
    """Sync sibling — required so LangChain's StructuredTool has a
    `func` field. Without this, any sync code path that lands on the
    web_fetch tool (e.g. ToolNode running outside an event loop, or a
    callback handler that uses .run() instead of .arun()) crashes with
    `NotImplementedError: StructuredTool does not support sync
    invocation.` Live customer-facing failure 2026-06-03.

    Strategy: try `asyncio.run` to schedule the async path. If the
    caller is ALREADY inside an event loop (asyncio.run would raise
    RuntimeError "asyncio.run() cannot be called from a running event
    loop"), fall back to a fresh thread that owns its own loop. Both
    branches return a normal string so the tool reports an error to
    the LLM instead of crashing the agent run."""
    import asyncio

    try:
        return asyncio.run(_web_fetch_async(url))
    except RuntimeError as _ev_err:
        # Already inside an event loop. Run in a worker thread with
        # a fresh loop. asyncio.run_coroutine_threadsafe would need a
        # handle to the running loop; using a thread is simpler and
        # the sync caller is already on the agent's thread so blocking
        # here is what they expect.
        if "cannot be called from a running" not in str(_ev_err).lower() \
                and "running event loop" not in str(_ev_err).lower():
            return (
                f"[web_fetch error: asyncio.run failed: "
                f"{type(_ev_err).__name__}: {str(_ev_err)[:200]}]"
            )

        import threading
        result_holder: dict[str, str] = {}

        def _runner() -> None:
            try:
                loop = asyncio.new_event_loop()
                try:
                    result_holder["v"] = loop.run_until_complete(
                        _web_fetch_async(url)
                    )
                finally:
                    loop.close()
            except Exception as _t_err:
                result_holder["v"] = (
                    f"[web_fetch error: thread-loop "
                    f"{type(_t_err).__name__}: {str(_t_err)[:200]}]"
                )

        t = threading.Thread(target=_runner, daemon=True)
        t.start()
        t.join(timeout=60)
        if t.is_alive():
            return "[web_fetch error: sync wrapper timed out after 60s]"
        return result_holder.get("v", "[web_fetch error: no result]")
    except Exception as _e:
        return f"[web_fetch error: sync wrapper: {type(_e).__name__}: {str(_e)[:200]}]"


def build_web_fetch_langchain_tool() -> list[Any]:
    """Return a list with the single web_fetch tool, or empty list if
    langchain isn't importable in this environment.

    ── 2026-06-03 sync-path fix ──
    Pre-fix this used `@tool async def web_fetch(...)` which produces
    a StructuredTool with `coroutine=<async fn>` but `func=None`.
    LangChain's ToolNode dispatches via `.run()` (sync) in several
    code paths and `StructuredTool._run` raises
    `NotImplementedError: StructuredTool does not support sync
    invocation.` when `self.func` is None. Customer hit this live
    2026-06-03.

    Fix: explicitly construct StructuredTool with BOTH `func` and
    `coroutine` populated. The sync path delegates back to the async
    implementation via asyncio.run / thread-fresh-loop fallback so we
    don't duplicate logic — see `_web_fetch_sync`.
    """
    try:
        from langchain_core.tools import StructuredTool
    except Exception as e:
        print(f"[web_fetch_tool] langchain unavailable: {e}", flush=True)
        return []

    web_fetch = StructuredTool.from_function(
        func=_web_fetch_sync,
        coroutine=_web_fetch_async,
        name="web_fetch",
        description=_WEB_FETCH_DESCRIPTION,
    )
    return [web_fetch]


__all__ = ["build_web_fetch_langchain_tool"]
