"""v2/first_index_gate.py — plan on a finished first index, not on 42/317 files (2026-12-22).

Live pytest #14853 trial: the project was created at 07:24, the request arrived at
07:31 and discovery + the plan ran at once on an atlas that was 42/317 files in —
"indexing complete" was only announced at 08:19, after the plan. A plan grounded on a
seventh of the repo misses files (the typing_checks step, the conf.py nitpick).

Before discovery, when a project's FIRST index is still running and the repo is large
(>= SQ_FIRST_INDEX_LARGE_FILES files, default 150, or not known yet), Squad waits until
the index is done or SQ_FIRST_INDEX_MIN_PCT (default 90) of the files are in, for at
most SQ_FIRST_INDEX_WAIT_MAX_S (default 900 s). The customer sees what it is waiting for
("📚 Reading pytest for the first time — 142/317 files indexed …"), an update at most
every SQ_FIRST_INDEX_NOTIFY_S (default 120 s) and only when the count moved, and an
honest line when it gives up waiting. A re-index (the repo was indexed before) never
waits — the atlas_freshness gate handles staleness. SQ_FIRST_INDEX_GATE=off = no wait.
Never raises: any failure → plan now.
"""
from __future__ import annotations

import asyncio
import os
import re
import time
from typing import Any, Awaitable, Callable, Optional

from observability.logging import get_logger

_log = get_logger(__name__)

_OFF = {"0", "false", "no", "off", "disabled"}
_ATLAS_RX = re.compile(r"Extracting atlas (\d+)/(\d+)")
_RUNNING = {"queued", "indexing"}

_MSG = {
    "first": {
        "en": "📚 I'm reading {name} for the first time — {done}/{total} files indexed so far. "
              "I'll start planning as soon as it's ready, so the plan sees the whole repo.",
        "ar": "📚 أقرأ {name} لأول مرة — تمت فهرسة {done}/{total} ملفًا حتى الآن. "
              "سأبدأ التخطيط فور جاهزيتها حتى ترى الخطة المستودع كاملًا.",
    },
    "first_unknown": {
        "en": "📚 I'm reading {name} for the first time — indexing is still running. "
              "I'll start planning as soon as it's ready, so the plan sees the whole repo.",
        "ar": "📚 أقرأ {name} لأول مرة — الفهرسة ما زالت جارية. "
              "سأبدأ التخطيط فور جاهزيتها حتى ترى الخطة المستودع كاملًا.",
    },
    "update": {
        "en": "📚 Indexing {name}: {done}/{total} files.",
        "ar": "📚 فهرسة {name}: {done}/{total} ملفًا.",
    },
    "timeout": {
        "en": "📚 Indexing {name} is taking longer than expected ({done}/{total} files) — "
              "I'll plan with what's indexed so far and read the files I touch directly.",
        "ar": "📚 فهرسة {name} تأخذ وقتًا أطول من المتوقع ({done}/{total} ملفًا) — "
              "سأخطط بما تمت فهرسته وأقرأ الملفات التي سأعدلها مباشرة.",
    },
}


def _int_env(name: str, default: int, floor: int) -> int:
    try:
        return max(floor, int(os.getenv(name, str(default)) or default))
    except ValueError:
        _log.warning("first_index_gate.env_invalid", name=name)
        return default


def enabled() -> bool:
    return (os.getenv("SQ_FIRST_INDEX_GATE", "on") or "on").strip().lower() not in _OFF


def _get(rec: Any, key: str):
    return rec.get(key) if isinstance(rec, dict) else getattr(rec, key, None)


def repo_progress(rec: Any) -> dict:
    """PURE. {first, done, total, pct} of one repo_status row: first = its FIRST index is
    queued / running (never indexed before); done/total from the atlas progress line."""
    status = str(_get(rec, "status") or "").lower()
    first = status in _RUNNING and not _get(rec, "indexed_at")
    m = _ATLAS_RX.search(str(_get(rec, "current_operation") or ""))
    done, total = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
    pct = (100.0 * done / total) if total else None
    return {"first": first, "done": done, "total": total, "pct": pct}


def _age_s(rec: Any, now: float) -> Optional[float]:
    """Seconds since the row was last updated (None = unknown)."""
    v = _get(rec, "updated_at")
    if not v:
        return None
    try:
        from datetime import datetime, timezone  # noqa: PLC0415
        dt = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return now - dt.timestamp()
    except (TypeError, ValueError) as e:
        _log.debug("first_index_gate.updated_at_unparsed", error=type(e).__name__)
        return None


def waiting_on(rows_by_project: dict, names: dict, now: Optional[float] = None) -> list:
    """PURE. The repos planning should wait for: first index running (row updated in the
    last SQ_FIRST_INDEX_STALE_S — a dead index never holds planning), large or size not
    known yet, below the minimum share."""
    large, min_pct = _int_env("SQ_FIRST_INDEX_LARGE_FILES", 150, 1), _int_env("SQ_FIRST_INDEX_MIN_PCT", 90, 1)
    stale_s, now = _int_env("SQ_FIRST_INDEX_STALE_S", 600, 60), time.time() if now is None else now
    out = []
    for pid, rows in (rows_by_project or {}).items():
        for rec in rows or []:
            p = repo_progress(rec)
            if not p["first"]:
                continue
            age = _age_s(rec, now)
            if age is not None and age > stale_s:
                continue
            if p["total"] and p["total"] < large:
                continue
            if p["pct"] is not None and p["pct"] >= min_pct:
                continue
            out.append({"pid": pid, "name": names.get(pid) or str(_get(rec, "repo_name") or pid), **p})
    return out


def render(kind: str, lang: str, item: dict) -> str:
    bucket = _MSG[kind]
    tpl = bucket.get(lang) or bucket["en"]
    return tpl.format(name=item.get("name") or "the repo", done=item.get("done", 0),
                      total=item.get("total") or "?")


def _read_rows(pids: list) -> dict:
    from workspace.status import get_repos_status_by_project  # noqa: PLC0415
    return {pid: get_repos_status_by_project(pid) for pid in pids}


async def wait_for_first_index(projects: dict, send: Callable[[str], Awaitable[Any]], *,
                               lang: str = "en", read: Optional[Callable[[list], dict]] = None,
                               sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                               clock: Callable[[], float] = time.monotonic) -> dict:
    """Hold discovery while a large repo's first index runs. Returns {waited_s,
    timed_out, notified}. Never raises."""
    res = {"waited_s": 0.0, "timed_out": False, "notified": 0}
    if not enabled() or not projects:
        return res
    names = {pid: (p or {}).get("name") or pid for pid, p in projects.items()}
    read = read or _read_rows
    poll_s = _int_env("SQ_FIRST_INDEX_POLL_S", 10, 1)
    max_s = _int_env("SQ_FIRST_INDEX_WAIT_MAX_S", 900, 0)
    notify_s = _int_env("SQ_FIRST_INDEX_NOTIFY_S", 120, 10)
    t0 = clock()
    last_note, last_sig = -1e9, None

    async def _say(text: str) -> None:
        try:
            await send(text)
            res["notified"] += 1
        except Exception as e:  # noqa: BLE001 — a progress line never blocks planning
            _log.warning("first_index_gate.send_failed", error=f"{type(e).__name__}: {str(e)[:120]}")

    read_errors = 0
    try:
        while True:
            try:
                rows = await asyncio.to_thread(read, list(projects.keys()))
                read_errors = 0
            except Exception as e:  # noqa: BLE001 — a DB restart mid-wait (pytest #14853 run 2): keep waiting
                read_errors += 1
                if read_errors > 12 or not __import__("v2.intake_recovery", fromlist=["_"]).is_infra_error(e):
                    raise
                _log.warning("first_index_gate.read_retry", n=read_errors, error=type(e).__name__)
                await sleep(poll_s)
                continue
            items = waiting_on(rows, names)
            if not items:
                break
            top = max(items, key=lambda x: x["total"] or 0)
            now = clock()
            res["waited_s"] = now - t0
            if res["waited_s"] >= max_s:
                res["timed_out"] = True
                await _say(render("timeout", lang, top))
                break
            sig = (top["name"], top["done"], top["total"])
            if res["notified"] == 0:
                await _say(render("first" if top["total"] else "first_unknown", lang, top))
                last_note, last_sig = now, sig
            elif now - last_note >= notify_s and sig != last_sig and top["total"]:
                await _say(render("update", lang, top))
                last_note, last_sig = now, sig
            await sleep(poll_s)
    except Exception as e:  # noqa: BLE001 — never block planning on the gate
        _log.warning("first_index_gate.failed", error=f"{type(e).__name__}: {str(e)[:160]}")
    if res["waited_s"] or res["notified"]:
        _log.info("first_index_gate.waited", waited_s=round(res["waited_s"]), timed_out=res["timed_out"],
                  notified=res["notified"])
    return res


__all__ = ["enabled", "render", "repo_progress", "wait_for_first_index", "waiting_on"]
