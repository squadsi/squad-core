"""v2/live_logs/diagnose.py — P3: pull the connected logs at diagnosis time.

For a project the customer connected (a `log_source` binding + a stored provider
integration), query the live logs around the reported failure, extract the
dominant error signals (and whether they're intermittent), and hand them to the
diagnosis. SHADOW-first: the caller logs + persists the signals; only P4 (apply)
feeds them into the localization prompt. . Never raises.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

from observability.logging import get_logger

from .resolve import live_logs_enabled, project_log_binding, resolve_log_source
from .sources import LogQuery, extract_signals

_log = get_logger("squadcode.live_logs.diagnose")

_DEFAULT_WINDOW_MS = 24 * 3600 * 1000   # look back 24h — bugs are reported late
_STOP = {"api", "the", "for", "and", "get", "post", "http", "https", "www"}


def build_query_from_signal(signal: dict, *, now_ms: int,
                            window_ms: int = _DEFAULT_WINDOW_MS) -> LogQuery:
    """Turn a FailureSignal into a bounded, read-only log query. The filter is
    the most DISTINCTIVE token from the endpoint/error (so we don't drown in
    noise) — an endpoint path segment or a rare word from the error. Pure."""
    signal = signal or {}
    endpoint = str(signal.get("endpoint") or "")
    err = str(signal.get("error_message") or "")
    token = _distinctive_token(endpoint) or _distinctive_token(err)
    since = max(0, int(now_ms) - int(window_ms))
    return LogQuery(filter_text=token, since_ms=since, until_ms=int(now_ms),
                    limit=200, level_floor="warn")


def _distinctive_token(text: str) -> str:
    """The longest 'wordy' token — a path segment or a rare error word. Pure."""
    toks = [t for t in re.split(r"[^A-Za-z0-9]+", text or "")
            if len(t) >= 4 and t.lower() not in _STOP and not t.isdigit()]
    return max(toks, key=len) if toks else ""


def pull_log_signals(
    *,
    projects: list,
    signal: dict,
    now_ms: int,
    load_integration: Optional[Callable[[str], dict]] = None,
    client_factory: Any = None,
    window_ms: int = _DEFAULT_WINDOW_MS,
) -> list[dict]:
    """For every connected project, query its logs around the failure and return
    [{project_id, signals:[...]}]. Empty when live-logs is off, nothing is
    connected, or no signal is found. NEVER raises."""
    if not live_logs_enabled() or not signal:
        return []
    load_integration = load_integration or _load_integration_config
    q = build_query_from_signal(signal, now_ms=now_ms, window_ms=window_ms)
    if not (q.filter_text or "").strip():
        return []
    out: list[dict] = []
    for proj in (projects or []):
        try:
            pid = str((proj or {}).get("id") or "")
            if not pid or not project_log_binding(proj):
                continue
            src = resolve_log_source(
                project=proj, integration_config=load_integration(pid),
                client_factory=client_factory)
            if src is None:
                continue
            lines = src.query(q)
            sigs = extract_signals(
                lines, top=5, endpoint=str(signal.get("endpoint") or ""))
            if sigs:
                out.append({"project_id": pid,
                            "signals": [s.as_dict() for s in sigs]})
        except Exception as e:  # noqa: BLE001 — a bad project must not break diagnosis
            _log.warning("live_logs.pull_failed", error=type(e).__name__)
    if out:
        _log.info("live_logs.signals_found",
                  projects=len(out),
                  total=sum(len(o["signals"]) for o in out))
    return out


def _load_integration_config(project_id: str) -> dict:
    """Read the stored AWS role config for a project from the `integrations`
    table (secret=role_arn, extra={external_id, region, log_groups}). Never
    raises — returns {} when absent."""
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute(
                "SELECT secret, extra FROM integrations "
                "WHERE platform = %s AND external_key = %s",
                ("aws", project_id))
            row = cur.fetchone()
        if not row:
            return {}
        extra = row.get("extra") or {}
        if isinstance(extra, str):
            import json as _j
            extra = _j.loads(extra) if extra.strip() else {}
        return {"role_arn": row.get("secret") or "", **(extra or {})}
    except Exception as e:  # noqa: BLE001
        _log.warning("live_logs.integration_load_failed", error=type(e).__name__)
        return {}


def format_signals_block(ll: list) -> str:
    """Render pulled live-log signals ([{project_id, signals:[...]}]) as a
    diagnosis-facing evidence block for spec-gen. Pure; "" when empty."""
    if not ll:
        return ""
    lines = ["## Live server-log evidence (from the project's connected logs)"]
    for entry in (ll or [])[:3]:
        if not isinstance(entry, dict):
            continue
        for s in (entry.get("signals") or [])[:4]:
            pat = (s.get("pattern") or "").strip()[:160]
            if not pat:
                continue
            cnt = s.get("count") or 1
            lvl = (s.get("level") or "error")
            mark = " (intermittent)" if s.get("intermittent") else ""
            lines.append(f"- [{lvl}×{cnt}] {pat}{mark}")
    if len(lines) == 1:
        return ""
    lines.append("This is REAL runtime evidence — localise the actual failure it points to, don't guess.")
    return "\n".join(lines)


__all__ = ["build_query_from_signal", "pull_log_signals", "format_signals_block"]
