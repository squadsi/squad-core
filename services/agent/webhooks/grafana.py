"""
webhooks/grafana.py — Grafana alert webhook parser.

Handles both:
- Grafana legacy format (v8 and earlier)
- Grafana unified alerting format (v9+)
"""
from __future__ import annotations

_SEVERITY_MAP = {
    "critical": "fatal",
    "high":     "error",
    "error":    "error",
    "warning":  "warning",
    "warn":     "warning",
    "info":     "info",
}


def parse_grafana_payload(payload: dict) -> dict | None:
    """
    Returns unified dict:
      { title, message, severity, state, rule_url, labels }
    or None if the alert is resolved / not actionable.
    """
    # ── Unified alerting format (Grafana v9+) ─────────────────────────
    if "alerts" in payload:
        alerts = payload.get("alerts", [])
        firing = [a for a in alerts if a.get("status") == "firing"]
        if not firing:
            return None  # all resolved — nothing to fix

        alert = firing[0]
        labels      = alert.get("labels", {})
        annotations = alert.get("annotations", {})
        severity_raw = labels.get("severity", "error").lower()
        severity     = _SEVERITY_MAP.get(severity_raw, "error")
        title        = annotations.get("summary") or labels.get("alertname", "Grafana Alert")
        message      = annotations.get("description", "")
        rule_url     = alert.get("generatorURL") or payload.get("externalURL", "")

        return {
            "title":    title,
            "message":  message,
            "severity": severity,
            "state":    "firing",
            "rule_url": rule_url,
            "labels":   labels,
        }

    # ── Legacy format (Grafana v8 and earlier) ────────────────────────
    state = payload.get("state", "")
    if state not in ("alerting", "firing"):
        return None  # ok / no_data — nothing to fix

    title   = payload.get("title") or payload.get("ruleName", "Grafana Alert")
    message = payload.get("message", "")
    matches = payload.get("evalMatches", [])
    if matches:
        match_str = ", ".join(f"{m.get('metric','?')}={m.get('value','?')}" for m in matches[:5])
        message = f"{message}\n\nMetrics: {match_str}".strip()

    return {
        "title":    title,
        "message":  message,
        "severity": "error",
        "state":    "alerting",
        "rule_url": payload.get("ruleUrl", ""),
        "labels":   {},
    }
