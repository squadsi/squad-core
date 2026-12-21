"""v2/epics/pipeline.py — the epic lifecycle FRONT-HALF (analyze → plan → approve).

Ties the M0-M2 building blocks into the actual flow a `/sq-epic <intro> <drive>`
triggers (the founder's controlled flow, front half):

  fetch the Drive folder → ingest (fenced corpus) → deep ANALYZE (Epic
  Understanding = the PRD content) → DECOMPOSE into phases (features) → specs →
  persist → reply the plan for the founder's APPROVAL.

Execution (specs → PRs) is the back half — it only runs AFTER the founder approves
(`/sq-epic approve <id>` → status=executing → the epic_tick sweep). So this
front-half is safe: it reads + analyzes + proposes, it never writes code.

Best-effort + guarded: every failure replies an honest message, never crashes the
command. The slow LLM/network work runs off the event loop (asyncio.to_thread).
"""
from __future__ import annotations

import asyncio
import os
import tempfile
from typing import Any, Callable, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.epics.pipeline")


async def run_front_half(*, epic_id: Optional[int], intro: str, link: str,
                         link_kind: str, tenant_id: str, owner: str,
                         channel: str, chat_id: str, wa_send: Callable) -> dict:
    """Fetch → ingest → analyze → decompose → reply the plan for approval.
    Returns {ok, stage, ...}. Never raises."""
    out: dict[str, Any] = {"ok": False, "stage": "start", "epic_id": epic_id}

    async def _say(msg: str) -> None:
        try:
            await wa_send(owner or chat_id, msg, channel, chat_id)
        except Exception as e:  # noqa: BLE001
            _log.debug("epics pipeline reply skipped: %s", type(e).__name__)

    try:
        # 1) fetch the source into a temp dir (Drive folder / URL)
        out["stage"] = "fetch"
        workdir = tempfile.mkdtemp(prefix=f"epic_{epic_id or 'x'}_")
        docs = await asyncio.to_thread(
            _fetch_and_ingest, link, link_kind, tenant_id, workdir)
        if not docs:
            await _say("📦 Epic: I couldn't read any documents from that link. "
                       "Make sure your Google Drive is connected (Settings → "
                       "Integrations) and the folder is shared, then resend.")
            out["stage"] = "fetch_empty"
            return out
        await _say(f"📚 Epic: read {len(docs)} document(s) — analyzing…")

        # 2) deep analyze → Epic Understanding
        out["stage"] = "analyze"
        from v2.epics.analyze import run_analysis
        res = await asyncio.to_thread(lambda: run_analysis(docs, intro, tenant_id=tenant_id))
        understanding = res.get("understanding") or {}
        if not res.get("ok") or not understanding.get("suggested_phases"):
            miss = ", ".join(res.get("missing_keys") or []) or "analysis incomplete"
            await _say(f"🧠 Epic: analysis didn't produce a full plan ({miss}). "
                       "I'll need a clearer brief or more complete docs.")
            out["stage"] = "analyze_incomplete"
            return out

        # 3) validate + persist the decomposition (phases → specs)
        out["stage"] = "decompose"
        from v2.epics.decompose import approval_text, validate_decomposition
        v = validate_decomposition(understanding)
        if epic_id:
            await asyncio.to_thread(_persist, epic_id, understanding)
        out["ok"] = True
        out["stage"] = "awaiting_approval"
        out["phases"] = v["stats"]["phases"]
        out["specs"] = v["stats"]["specs"]

        # 4) reply the plan for approval
        plan = approval_text(understanding)
        tail = (f"\n\n✅ Reply `/sq-epic approve {epic_id}` to build it, "
                f"or tell me what to change." if epic_id else "")
        await _say(plan + tail)
        return out
    except Exception as e:  # noqa: BLE001
        _log.warning("epics pipeline front-half failed at %s: %s",
                     out.get("stage"), type(e).__name__)
        await _say("⚠️ Epic: something went wrong while building the plan — "
                   "I've logged it. Try again or send a different link.")
        return out


def _fetch_and_ingest(link: str, link_kind: str, tenant_id: str,
                      workdir: str) -> list:
    """Sync: pull the source into workdir, then ingest → fenced corpus."""
    from v2.epics import drive, ingest
    if link_kind == "drive_folder":
        creds = drive.resolve_creds(tenant_id)
        drive.fetch_folder_to_dir(link, workdir, creds=creds or None)
    else:
        _fetch_single(link, workdir)
    return ingest.ingest_dir(workdir)


def _fetch_single(link: str, workdir: str) -> None:
    """Best-effort fetch of a single URL / PRD into workdir."""
    try:
        import httpx
        r = httpx.get(link, timeout=30.0, follow_redirects=True)
        if r.status_code == 200:
            name = (link.rstrip("/").split("/")[-1] or "source")[:80]
            if "." not in name:
                name += ".txt"
            with open(os.path.join(workdir, name), "wb") as fh:
                fh.write(r.content)
    except Exception as e:  # noqa: BLE001
        _log.debug("epics single fetch skipped: %s", type(e).__name__)


def _persist(epic_id: int, understanding: dict) -> None:
    """Store the understanding on the epic + persist phases/specs (planned)."""
    try:
        import json

        import db
        from v2.epics.decompose import persist_decomposition
        with db.get_cursor() as cur:
            cur.execute("UPDATE epics SET understanding_json=%s, status='decomposed',"
                        " updated_at=now() WHERE id=%s",
                        (json.dumps(understanding), epic_id))
        persist_decomposition(epic_id, understanding)
    except Exception as e:  # noqa: BLE001
        _log.warning("epics persist front-half failed: %s", type(e).__name__)


__all__ = ["run_front_half"]
