"""commands/handlers/logs.py — /find: search a project's connected logs.

Read-only keyword search over the CloudWatch log groups the customer bound to
their project(s) in *Integrations*. Reuses the P1 read-only adapter + the P2
per-project binding. Never mutates; time- and result-bounded. Works on Slack
(`/sq-find`) and WhatsApp (`/find`) via the shared command registry.
"""
from __future__ import annotations

import logging
import re
import time

from ..context import CommandContext
from ..registry import register_handler
from ..result import CommandResult

_log = logging.getLogger("squadcode.commands.find")

_WINDOW_MS = 60 * 60 * 1000       # default look-back: last hour
_MAX_WINDOW_MS = 7 * 86_400_000   # never scan more than a week
_MAX_LINES = 20                   # cap what we post back to chat
_SCAN_LIMIT = 200                 # per-project provider read cap


def parse_window(text: str) -> tuple[str, int]:
    """Pull an optional trailing `last 30m|2h|24h|3d` off the query. Returns
    (cleaned_query, window_ms). Pure — unit-tested."""
    m = re.search(r"\blast\s+(\d+)\s*(m|min|mins|h|hr|hrs|hours?|d|days?)\b", text, re.I)
    if not m:
        return text.strip(), _WINDOW_MS
    n = int(m.group(1))
    unit = m.group(2).lower()
    mult = 60_000 if unit.startswith("m") else 86_400_000 if unit.startswith("d") else 3_600_000
    win = max(60_000, min(_MAX_WINDOW_MS, n * mult))
    cleaned = (text[: m.start()] + text[m.end():]).strip()
    return cleaned, win


def humanize_window(ms: int) -> str:
    """'last N' label. Pure."""
    if ms % 86_400_000 == 0:
        return f"{ms // 86_400_000}d"
    if ms % 3_600_000 == 0:
        return f"{ms // 3_600_000}h"
    return f"{max(1, ms // 60_000)}m"


def _fmt_ts(ms: int) -> str:
    if not ms:
        return "--:--"
    try:
        return time.strftime("%H:%M:%S", time.gmtime(ms / 1000))
    except Exception as e:  # noqa: BLE001
        _log.debug("find: timestamp format failed: %s", e)
        return "--:--"


@register_handler(
    name="find",
    description="Search your connected logs, e.g. /find timeout error last 2h",
    scope="tenant_member",
    freetext=True,
)
async def cmd_find(ctx: CommandContext, query: str = "") -> CommandResult:
    query = (query or "").strip()
    if not query:
        return CommandResult.ok(
            "Usage: `/find <text> [last 30m|2h|24h]` — searches the logs you've "
            "connected under *Integrations*."
        )
    term, window_ms = parse_window(query)
    if not term:
        return CommandResult.ok("What should I search for? e.g. `/find 500 error last 1h`")

    # Resolve the caller → their projects (same path /analyze uses).
    from .analysis import _resolve_phone
    phone = _resolve_phone(ctx)
    from main import _get_spec_orchestrator
    orch = _get_spec_orchestrator()
    projects = (orch._get_user_projects(phone, ctx.tenant_id) if orch else {}) or {}

    from v2.live_logs.resolve import build_project_source, project_log_binding
    from v2.live_logs.sources import LogQuery, normalize_message

    bound = [(pid, p) for pid, p in projects.items() if project_log_binding(p).get("provider")]
    if not bound:
        return CommandResult.ok(
            "No project has logs connected yet — connect *AWS CloudWatch* in "
            "*Integrations* first, then try `/find` again."
        )

    now_ms = int(time.time() * 1000)
    q = LogQuery(filter_text=term, since_ms=now_ms - window_ms, until_ms=now_ms, limit=_SCAN_LIMIT)

    hits: list[tuple[str, object]] = []
    searched = 0
    for pid, p in bound:
        src = build_project_source(p, pid)
        if src is None:
            continue
        searched += 1
        try:
            for ln in src.query(q):
                hits.append(((p or {}).get("name", pid), ln))
        except Exception as e:  # noqa: BLE001 — one bad project never kills the search
            _log.warning("find: project %s search failed: %s", pid[:16], type(e).__name__)
            continue

    win = humanize_window(window_ms)
    if not hits:
        return CommandResult.ok(f"No log lines matching *{term}* in the last {win} across {searched} project(s).")

    # newest first; collapse duplicates by normalized message; cap output.
    hits.sort(key=lambda h: getattr(h[1], "timestamp_ms", 0), reverse=True)
    seen: set[str] = set()
    lines = [f"*🔎 `{term}` — last {win}*", ""]
    shown = 0
    for pname, ln in hits:
        norm = normalize_message(getattr(ln, "message", "") or "")
        if norm in seen:
            continue
        seen.add(norm)
        ts = _fmt_ts(getattr(ln, "timestamp_ms", 0))
        lvl = (getattr(ln, "level", "") or "").upper()
        msg = (getattr(ln, "message", "") or "").replace("\n", " ").strip()[:180]
        badge = f"{lvl} " if lvl else ""
        lines.append(f"`{ts}` {badge}_{pname}_\n{msg}")
        shown += 1
        if shown >= _MAX_LINES:
            break
    if len(seen) < len(hits):
        lines += ["", f"_…{len(hits) - shown} more matching line(s) collapsed._"]
    return CommandResult.ok("\n".join(lines))


_INCIDENT_STATUSES = {"new", "queued", "fixing", "fixed", "ignored", "snoozed"}


@register_handler(
    name="incidents",
    description="List open log incidents (admin) — /incidents [new|fixing|fixed|ignored]",
    scope="admin",
)
async def cmd_incidents(ctx: CommandContext, which: str = "") -> CommandResult:
    from v2.live_logs.incidents import list_incidents
    status = (which or "").strip().lower()
    if status not in _INCIDENT_STATUSES:
        status = "new"
    items = list_incidents(ctx.tenant_id, status=status, limit=15)
    if not items:
        return CommandResult.ok(f"No *{status}* log incidents. _(queue mode: {'on'})_")
    lines = [f"*🧾 Log incidents — {status}* ({len(items)})", ""]
    for it in items:
        pid = (it.get("project_id") or "")[:14]
        title = (it.get("title") or "").replace("\n", " ").strip()[:90]
        lines.append(f"`#{it.get('id')}` _{pid}_ ×{it.get('count', 1)} — {title}")
    lines += ["", "_Filter: `/incidents fixed|ignored|fixing`._"]
    return CommandResult.ok("\n".join(lines))
