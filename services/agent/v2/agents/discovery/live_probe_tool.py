"""Discovery `live_probe` tool wiring (P1, 2026-08-07).

Exposes the read-only, SSRF-guarded HTTP probe (v2/live_probe.py) to the
discovery agent so it can OBSERVE the running system — the capability that
localized the SCORM "iframe shows the dashboard" bug in minutes (hit the URL,
see it return the SPA shell instead of the course). Flag-gated exactly like the
scout tool: `live_probe` == "discovery" attaches the runner + offers the schema;
off ⇒ tool list unchanged, zero behavior change. Never raises.

The SSRF allowlist is the workspace's own project domains — the probe can only
hit the customer's registered hosts, never arbitrary/internal targets.
"""
from __future__ import annotations

from typing import Any

from observability.logging import get_logger

from .tool_gateway import LIVE_PROBE_TOOL_NAME

_log = get_logger("squadcode.live_probe_tool")

LIVE_PROBE_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": LIVE_PROBE_TOOL_NAME,
        "description": (
            "OBSERVE the running system: make ONE read-only HTTP GET/HEAD to a "
            "URL on one of this workspace's own registered domains and get back "
            "the real response — status, content-type, and a classification: "
            "spa_shell (the SPA index.html was returned — a routing/CDN "
            "mis-serve), api_json, backend_error (4xx/5xx), redirect, asset, "
            "ok_html. Use it for deployment-shaped bugs a code read can't "
            "settle: a route/iframe/asset loads the wrong content, works "
            "locally but 404s in prod, a same-origin/proxy/CDN issue. Probe the "
            "FAILING url AND the suspected backend directly, then compare. "
            "Off-domain/internal targets are blocked. Read-only — never mutates."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": (
                        "Absolute https(s) URL on a registered workspace domain "
                        "(e.g. the failing page or the backend endpoint)."
                    ),
                },
                "method": {
                    "type": "string",
                    "enum": ["GET", "HEAD"],
                    "description": "GET (default) or HEAD.",
                },
            },
            "required": ["url"],
        },
    },
}


def live_probe_mode(tenant_id: str = "") -> str:
    """'off' | 'discovery'. Runtime flag `live_probe`; default off. Never raises."""
    try:
        from flags import get as _fget
        raw = str(_fget("live_probe", tenant_id=tenant_id or None,
                        default="discovery")).strip().lower()
        return "discovery" if raw in ("discovery", "on", "1", "true", "yes") else "off"
    except Exception as e:
        _log.debug("live_probe flag read failed: %s", e)
        return "off"


def _workspace_domains(projects: list[Any]) -> list[str]:
    """Every registered domain across the workspace's projects — the SSRF
    allowlist. Reads `p.domains` (list) defensively. Pure."""
    out: list[str] = []
    for p in projects or []:
        doms = getattr(p, "domains", None) or []
        if isinstance(doms, str):
            doms = [doms]
        for d in doms:
            if d and d not in out:
                out.append(d)
    return out


def build_live_probe_runner(*, projects: list[Any]):
    """Return the async runner the gateway dispatches `live_probe` calls to:
    `await runner(args) -> str` (a compact digest). Never raises."""
    allowed = _workspace_domains(projects)

    async def _runner(args: dict[str, Any]) -> str:
        try:
            import asyncio  # noqa: PLC0415

            from v2.live_probe import probe  # noqa: PLC0415
            url = (args or {}).get("url") or ""
            method = ((args or {}).get("method") or "GET").upper()
            if not allowed:
                return ("live_probe unavailable: this workspace has no registered "
                        "domains to probe.")
            # probe() does a blocking requests call — offload off the loop.
            res = await asyncio.to_thread(probe, url, allowed, method=method)
            if not res.get("ok"):
                return f"live_probe blocked/failed for {url}: {res.get('error')}"
            return (
                f"live_probe {method} {url} → HTTP {res.get('status')} "
                f"[{res.get('classification')}] type={res.get('content_type')}\n"
                f"key_headers={res.get('headers')}\n"
                f"body_head={(res.get('body_head') or '')[:400]}"
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("live_probe dispatch failed: %s", exc)
            return f"live_probe error: {type(exc).__name__}: {str(exc)[:160]}"

    return _runner


def maybe_offer_live_probe_tool(
    *, gateway: Any, agent: Any, litellm_tools: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Flag-gated wiring (mirrors maybe_offer_scout_tool). When `live_probe` ==
    "discovery": attach `gateway.live_probe_runner` + append the schema.
    Otherwise return the list unchanged. Never raises."""
    try:
        tenant_id, _wid = agent._tenant_workspace_ids()
        if live_probe_mode(tenant_id) != "discovery":
            return litellm_tools
        gateway.live_probe_runner = build_live_probe_runner(projects=agent.projects)
        _log.info("discovery.live_probe_enabled",
                  tenant_id=(tenant_id or "")[:24],
                  domains=len(_workspace_domains(agent.projects)))
        return list(litellm_tools) + [LIVE_PROBE_TOOL_SCHEMA]
    except Exception as exc:  # noqa: BLE001
        _log.warning("discovery.live_probe_wiring_skipped: %s",
                     f"{type(exc).__name__}: {str(exc)[:160]}")
        return litellm_tools
