"""telemetry — OPT-IN anonymous usage counts (P0-09). OFF by default.

Nothing is sent unless the operator turns it on explicitly:
  * env SQ_TELEMETRY=on (env wins over the UI; SQ_TELEMETRY=off forces it off), or
  * Admin UI -> Setup -> "Anonymous usage counts" (PUT /api/setup/telemetry; stored as the global
    feature flag SQ_TELEMETRY), or python -m tools.telemetry enable.
and an endpoint is configured (SQ_TELEMETRY_ENDPOINT, an https URL; empty = nowhere to send).

Exactly what is sent — ONE JSON object per day, nothing else (see docs/telemetry.md):

    {"schema": 1,
     "install_id": "<random 32-hex id made on THIS install when telemetry is first enabled>",
     "version": "<squad-core version>",
     "period_hours": 24,
     "counts": {"projects": n, "operators": n, "specs_created": n, "specs_completed": n, "prs_opened": n}}

Never sent: code, diffs, file names, repo / project / user names, e-mails, prompts, model output,
model or provider names, keys, IPs we add ourselves, hostnames. The install id is random (uuid4), not
derived from anything on the machine. preview() returns the exact payload; the payload is built
from a fixed allow-list and validated (ints only under "counts") before any send.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
import uuid
from typing import Any, Callable, Optional

from cost.context import job_attributed
from observability.logging import get_logger

_log = get_logger("telemetry")

FLAG = "SQ_TELEMETRY"
ENDPOINT_ENV = "SQ_TELEMETRY_ENDPOINT"
INSTALL_ID_KEY = "sq_telemetry_install_id"
SCHEMA = 1
COUNT_KEYS = ("projects", "operators", "specs_created", "specs_completed", "prs_opened")
TOP_KEYS = ("schema", "install_id", "version", "period_hours", "counts")
_ON = ("1", "on", "true", "yes")
_OFF = ("0", "off", "false", "no")


def version() -> str:
    from squad_version import VERSION  # noqa: PLC0415
    return VERSION


# ── the toggle ───────────────────────────────────────────────────────────
def _flag_value() -> str:
    try:
        from flags.service import get  # noqa: PLC0415
        return str(get(FLAG, default="") or "").strip().lower()
    except Exception as e:  # noqa: BLE001 — flag store down → off
        _log.debug("telemetry.flag_read_failed", error=type(e).__name__)
        return ""


def source() -> str:
    """'env' | 'ui' | 'default' — where the current setting comes from."""
    if (os.getenv(FLAG) or "").strip():
        return "env"
    return "ui" if _flag_value() else "default"


def enabled(flag_value: Optional[Callable[[], str]] = None) -> bool:
    """True only on an explicit opt-in. env SQ_TELEMETRY wins; else the UI flag; default OFF."""
    env = (os.getenv(FLAG) or "").strip().lower()
    if env:
        return env in _ON
    return (flag_value or _flag_value)() in _ON


def endpoint() -> str:
    url = (os.getenv(ENDPOINT_ENV) or "").strip()
    return url if re.match(r"^https://[^\s/]+", url) or re.match(r"^http://(localhost|127\.0\.0\.1)(:\d+)?/", url) else ""


def set_enabled(on: bool) -> None:
    """The UI / CLI toggle (global feature flag). Turning it on creates the random install id."""
    from flags.service import set_flag  # noqa: PLC0415
    set_flag(FLAG, value="on" if on else "off")
    if on:
        install_id(create=True)


def install_id(create: bool = False) -> str:
    try:
        from flags.service import get, set_flag  # noqa: PLC0415
        cur = str(get(INSTALL_ID_KEY, default="") or "")
        if re.fullmatch(r"[0-9a-f]{32}", cur):
            return cur
        if not create:
            return ""
        new = uuid.uuid4().hex
        set_flag(INSTALL_ID_KEY, value=new)
        return new
    except Exception as e:  # noqa: BLE001
        _log.debug("telemetry.install_id_failed", error=type(e).__name__)
        return ""


# ── the payload ──────────────────────────────────────────────────────────
def counts_from_db(period_hours: int = 24) -> dict:
    """Aggregate COUNTS only (no names, no content)."""
    import db  # noqa: PLC0415
    q = {
        "projects": "SELECT COUNT(*) AS n FROM projects",
        "operators": "SELECT COUNT(*) AS n FROM users",
        "specs_created": "SELECT COUNT(*) AS n FROM specs WHERE created_at > now() - make_interval(hours => %s)",
        "specs_completed": ("SELECT COUNT(*) AS n FROM specs WHERE state IN ('completed', 'completed_unverified') "
                            "AND updated_at > now() - make_interval(hours => %s)"),
        "prs_opened": ("SELECT COALESCE(SUM(jsonb_array_length(COALESCE(analysis->'success_gate'->'prs', '[]'::jsonb))), 0)"
                       " AS n FROM specs WHERE created_at > now() - make_interval(hours => %s)"),
    }
    out = {}
    for k, sql in q.items():
        try:
            with db.get_cursor() as cur:
                cur.execute(sql, (period_hours,) if "%s" in sql else None)
                row = cur.fetchone() or {}
                out[k] = int((row.get("n") if isinstance(row, dict) else row[0]) or 0)
        except Exception as e:  # noqa: BLE001 — a missing table counts as 0
            _log.debug("telemetry.count_failed", count=k, error=type(e).__name__)
            out[k] = 0
    return out


def build_payload(counts: dict, *, install: str, ver: str, period_hours: int = 24) -> dict:
    """The exact object that is sent. Allow-listed keys only; every count an int >= 0."""
    clean = {k: max(0, int(counts.get(k) or 0)) for k in COUNT_KEYS}
    return {"schema": SCHEMA, "install_id": install, "version": str(ver)[:32], "period_hours": int(period_hours),
            "counts": clean}


def validate(payload: Any) -> bool:
    """True when the payload carries nothing beyond the documented fields."""
    if not isinstance(payload, dict) or tuple(sorted(payload)) != tuple(sorted(TOP_KEYS)):
        return False
    if payload["schema"] != SCHEMA or not re.fullmatch(r"[0-9a-f]{32}", str(payload["install_id"])):
        return False
    if not re.fullmatch(r"[0-9A-Za-z.+_-]{1,32}", str(payload["version"])):
        return False
    c = payload["counts"]
    return (isinstance(c, dict) and tuple(sorted(c)) == tuple(sorted(COUNT_KEYS))
            and all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in c.values()))


def preview(counts: Optional[dict] = None) -> dict:
    """What WOULD be sent now (install id shown as zeros until telemetry is first enabled)."""
    return build_payload(counts if counts is not None else counts_from_db(),
                         install=install_id() or "0" * 32, ver=version())


def _post(url: str, body: bytes, timeout: float = 10.0) -> int:
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "squad-core-telemetry"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 — https endpoint checked in endpoint()
        return int(r.status)


def send_once(*, counts_fn: Optional[Callable[[], dict]] = None, post: Optional[Callable[[str, bytes], int]] = None,
              flag_value: Optional[Callable[[], str]] = None) -> dict:
    """Send today's counts IF the operator opted in and an endpoint is set. Never raises.
    → {"sent": bool, "why": str}"""
    if not enabled(flag_value):
        return {"sent": False, "why": "off"}
    url = endpoint()
    if not url:
        return {"sent": False, "why": "no_endpoint"}
    try:
        iid = install_id(create=True)
        if not iid:
            return {"sent": False, "why": "no_install_id"}
        payload = build_payload((counts_fn or counts_from_db)(), install=iid, ver=version())
        if not validate(payload):
            return {"sent": False, "why": "invalid_payload"}
        status = (post or _post)(url, json.dumps(payload, separators=(",", ":")).encode())
        _log.info("telemetry.sent", status=status)
        return {"sent": 200 <= int(status) < 300, "why": f"http_{status}"}
    except Exception as e:  # noqa: BLE001 — telemetry must never affect the product
        _log.info("telemetry.send_failed", error=type(e).__name__)
        return {"sent": False, "why": f"error:{type(e).__name__}"}


@job_attributed(source="cron:telemetry_daily")
async def telemetry_daily(ctx: Any = None) -> dict:
    """arq cron entry (once a day). Off → returns at once without touching the network."""
    import asyncio  # noqa: PLC0415
    if not enabled():
        return {"sent": False, "why": "off"}
    return await asyncio.to_thread(send_once)


def status() -> dict:
    return {"enabled": enabled(), "source": source(), "endpoint": endpoint() or None,
            "endpoint_configured": bool(endpoint()), "install_id_created": bool(install_id()),
            "sends": "once a day: install_id, version, counts (projects, operators, specs_created, "
                     "specs_completed, prs_opened) — nothing else; see docs/telemetry.md"}
