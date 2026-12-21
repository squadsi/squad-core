"""v2/epics/intake.py — the `/epic` entry: from a parsed command to an action.

Ties the pure parser (command.py) to the Drive connection (drive_oauth) and the
epic row. Kept thin + guarded so wiring it into the message edge
(main.py) is safe: when the flag is off the branch never runs.

`plan_epic` is the PURE decision (unit-tested, no DB/network): given the parsed
command and whether the tenant has a Drive connection, decide what to tell the
customer / do next. `start_epic` is the impure wrapper that resolves creds and
(on ingest) creates the epic row.
"""
from __future__ import annotations

from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.epics.intake")


def epics_mode() -> str:
    return "on"


def epics_enabled() -> bool:
    return True


def plan_epic(parsed: dict, *, creds_present: bool) -> dict[str, Any]:
    """PURE: decide the action + customer message from a parsed /epic command.
    action ∈ need_link | need_connect | ingest_folder | ingest_url. Messages are
    English (the edge translates to the customer's language)."""
    kind = parsed.get("link_kind", "none")
    if kind == "none":
        return {"action": "need_link",
                "message": ("Send `/epic` with a short intro and a link — a Google "
                            "Drive folder, a PRD, or a URL. Example:\n"
                            "`/epic Funnels module — here's the spec pack: "
                            "https://drive.google.com/drive/folders/…`")}
    if kind == "drive_folder" and not creds_present:
        return {"action": "need_connect",
                "message": ("To read that Drive folder I need your Google Drive "
                            "connection. Add it once in Settings → Integrations → "
                            "Google Drive, then resend the `/epic` command.")}
    if kind == "drive_folder":
        return {"action": "ingest_folder",
                "message": ("Got it — pulling the Drive folder and reading every "
                            "document. I'll come back with the analysis + a phased "
                            "plan for your approval.")}
    # drive_file or generic url → single-source epic
    return {"action": "ingest_url",
            "message": ("Got it — fetching that source and analyzing it. I'll come "
                        "back with the analysis + a phased plan for your approval.")}


# NOTE: the epic entry point is the first-class registry command
# `commands/handlers/epic.py` (/sq-epic on Slack AND WhatsApp, like /sq-ask). It
# uses plan_epic + _create_epic below + v2/epics/pipeline.run_front_half directly.
# There is deliberately NO bespoke message-parse ("!epic") path.


def _slugify(intro: str, link: str) -> str:
    import re
    base = (intro or link or "epic").strip().lower()
    base = re.sub(r"[^\w]+", "-", base).strip("-")[:48] or "epic"
    return base


def _create_epic(parsed: dict, *, tenant_id: str, created_by: str) -> Optional[int]:
    """Insert the epic row (status=ingesting). Best-effort; None on error. The
    actual fetch→ingest→analyze runs in M1 (a background step), not here."""
    try:
        import db
        slug = _slugify(parsed.get("intro", ""), parsed.get("link", ""))
        kind = "drive" if parsed.get("link_kind", "").startswith("drive") else "prd"
        with db.get_cursor() as cur:
            cur.execute(
                """
                INSERT INTO epics (slug, title, source_kind, source_ref,
                                   tenant_id, status, created_by)
                VALUES (%s, %s, %s, %s, %s, 'ingesting', %s)
                ON CONFLICT (slug) DO NOTHING
                RETURNING id
                """,
                (f"{slug}-{(tenant_id or 'na')[:8]}",
                 (parsed.get("intro") or "Epic")[:200], kind,
                 parsed.get("link", ""), tenant_id or None, created_by or None))
            row = cur.fetchone()
            eid = row["id"] if row else None
        if eid:
            _log.info("epics: created epic id=%s kind=%s", eid, kind)
        return eid
    except Exception as e:  # noqa: BLE001
        _log.warning("epics create row failed: %s", type(e).__name__)
        return None


__all__ = ["epics_mode", "epics_enabled", "plan_epic"]
