"""ops_notify.py — operator alerts (squad-core).

The engine raises operator-facing events (spec finished, provider key
rejected, inbox backlog, low-quality specs, daily report). In core they go
through channels/ to the operator recipient SQ_OPS_NOTIFY_TO (default
"ops"), so they show up in the admin UI outbox, the log, and any channel
plugin you enable. No hosted ops chat, no deploy hooks.
"""
from __future__ import annotations

import os
from typing import Any, Optional

from pydantic import BaseModel


class OpsEvent(BaseModel):
    event_type: str
    commit_sha: str = ""
    actor: str = ""
    title: str = ""
    env: str = ""
    run_url: str = ""
    reason: str = ""
    duration_s: Optional[int] = None
    reverted_to: str = ""
    spec_id: str = ""
    tenant_name: str = ""
    pr_count: int = 0
    pr_urls: list[str] = []
    milestone_count: int = 0
    fail_count: int = 0
    no_change_count: int = 0
    first_failure: str = ""
    cost_used_cents: Optional[int] = None
    cost_cap_cents: Optional[int] = None


_TITLES = {
    "redgreen_contradictory": "RED/GREEN CONTRADICTORY - the focused test disagrees with the change:",
}


def _format(payload: OpsEvent) -> str:
    """One readable line per event. A pre-formatted alert (reason starting
    with an emoji / sentence) is passed through as-is."""
    if payload.reason and payload.event_type in ("provider_account_dead", "bg_guard", "ops_pr_blocked",
                                                  "sisa_daily", "inbox_backlog"):
        return payload.reason
    title = _TITLES.get(payload.event_type)
    parts = [f"[{payload.event_type}]"] + ([title] if title else [])
    if payload.spec_id:
        parts.append(f"spec {payload.spec_id[:12]}")
    if payload.pr_urls:
        parts.append("PRs: " + ", ".join(payload.pr_urls[:5]))
    if payload.fail_count:
        parts.append(f"{payload.fail_count} failed")
    if payload.reason:
        parts.append(payload.reason)
    return " ".join(parts)


def _recipient() -> str:
    return os.getenv("SQ_OPS_NOTIFY_TO", "ops")


async def _send_ops(payload: OpsEvent) -> None:
    import channels

    await channels.send_text(_recipient(), _format(payload), channel="web", kind="ops", event=payload.event_type)


async def notify_provider_payment_error(*, provider: str, model: str, detail: str) -> None:
    await _send_ops(OpsEvent(event_type="provider_payment_error",
                             reason=f"provider {provider} rejected billing for {model}: {detail[:300]}"))


async def notify_inbox_backlog(backlog: int, failed: int, stats: dict) -> None:
    await _send_ops(OpsEvent(event_type="inbox_backlog",
                             reason=f"inbound backlog {backlog}, failed in the last hour {failed}"))


async def notify_sisa_daily(text: str, *, day: str = "") -> Optional[dict]:
    await _send_ops(OpsEvent(event_type="sisa_daily", reason=text))
    return None


async def notify_low_quality_specs(low_rated: list) -> None:
    """Internal review signal: logged, never put in the outbox (pytest #14853 run 4: «[low_quality_specs] …» showed up
    in the chat outbox with no recipient). SQ_OPS_LOW_QUALITY_SPECS=on sends it to the ops recipient again."""
    ids = ", ".join(str((x or {}).get("spec_id") or (x or {}).get("id") or "?")[:12] for x in (low_rated or [])[:10])
    reason = f"{len(low_rated or [])} low-rated specs: {ids}"
    if os.getenv("SQ_OPS_LOW_QUALITY_SPECS", "off").strip().lower() in ("1", "on", "true", "yes"):
        await _send_ops(OpsEvent(event_type="low_quality_specs", reason=reason))
        return
    print(f"[ops] low_quality_specs {reason}", flush=True)


async def notify_spec_finished(spec_id: str, results: list[dict]) -> None:
    results = results or []
    prs = [r.get("pr_url") for r in results if isinstance(r, dict) and r.get("pr_url")]
    fails = sum(1 for r in results if isinstance(r, dict) and r.get("status") in ("failed", "error"))
    await _send_ops(OpsEvent(event_type="spec_finished", spec_id=spec_id or "", pr_urls=prs,
                             pr_count=len(prs), fail_count=fails))


def __getattr__(name: str) -> Any:  # pragma: no cover - clear error for removed hosted-ops helpers
    raise AttributeError(f"ops_notify.{name} does not exist in squad-core (hosted ops helper)")
