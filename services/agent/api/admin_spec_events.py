"""api/admin_spec_events.py — the DEBUG TRACE for one spec.

Mounted at /api/admin/specs/{spec_id}/events. Operator-only.

The `/timeline` endpoint gives the stage/cost/latency ROLL-UP. This one gives the
step-by-step "WHY": the gate decisions, contract outcomes, producer re-dos,
executor rounds/tool-calls, verify skips, recovery/poison-drops and cancels — the
exact structured events an operator otherwise reconstructs by hand from raw
CloudWatch. It reads them from the log group (reusing the /ops/logs CloudWatch
client), filters to this spec over its own lifetime window, classifies each line
into a small high-signal set, and returns them time-ordered so the /ops2 spec
page can render one legible trace track.

Read-only. Never raises to the client — a CloudWatch hiccup returns an empty
trace with a `note`, never a 500.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

from fastapi import APIRouter, Depends

from api.admin import verify_super_admin
from observability.logging import get_logger

_log = get_logger("admin_spec_events")
router = APIRouter(prefix="/api/admin/specs", tags=["admin-spec-events"])

# ── classification: message pattern → (kind, extractor) ──────────────────
# kind drives the UI colour/grouping. Order matters (first match wins).
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _clean(msg: str) -> str:
    return _ANSI.sub("", msg or "").strip()


def _json_event(c: str) -> dict | None:
    """Parse a structured-log JSON line, else None."""
    if not c.startswith("{"):
        return None
    try:
        j = json.loads(c)
        return j if isinstance(j, dict) else None
    except (ValueError, TypeError) as e:  # malformed structured line — skip it
        _log.debug("spec_events_json_skip", error=str(e)[:80])
        return None


def _classify(c: str) -> dict[str, Any] | None:
    """Map one cleaned log line to a trace event {kind, stage, summary, todo,
    project} — or None to drop it (low signal). Pure."""
    j = _json_event(c)
    ev = (j or {}).get("event", "")
    # ── gate / contract decisions (highest signal) ──
    if ev == "contract_enforcement_outcome":
        layer, out = j.get("layer", "?"), j.get("outcome", "?")
        return {"kind": "gate", "stage": "contract", "summary": f"{layer} → {out}",
                "todo": j.get("todo_idx"), "project": j.get("pid") or j.get("project_id")}
    if ev == "producer_completeness_redo":
        miss = ", ".join(j.get("missing") or [])[:120]
        return {"kind": "redo", "stage": "contract",
                "summary": f"producer redo attempt {j.get('attempt_no', '?')} — missing {miss}",
                "todo": j.get("todo_idx")}
    if ev == "contract_intended_new":
        return {"kind": "gate", "stage": "spec-gen",
                "summary": f"contract intended-new ({j.get('reason', '')}) — grounding suppressed",
                "project": j.get("contract")}
    if ev in ("plan_hallucinated_files", "no_diff_gap_guard", "readfirst_recovery_trigger",
              "zero_exposure", "plan_confabulated_no_grounding", "gate_block_fallback_reason"):
        return {"kind": "recovery", "stage": "planning", "summary": ev.replace("_", " ")}
    # ── executor telemetry (rounds / tools) ──
    if "[atlas.telemetry]" in c and "stage=executor" in c:
        rounds = re.search(r"rounds=(\d+)", c)
        tools = re.search(r"atlas_tool_calls=(\d+)", c)
        reads = re.search(r"read_file_calls=(\d+)", c)
        writes = re.search(r"write_file_calls=(\d+)", c)
        td = re.search(r"todo=([a-z0-9_]+)", c)
        return {"kind": "exec", "stage": "execution",
                "summary": (f"executor — rounds={rounds.group(1) if rounds else '?'} "
                            f"reads={reads.group(1) if reads else '?'} "
                            f"writes={writes.group(1) if writes else '?'} "
                            f"atlas_tools={tools.group(1) if tools else '?'}"),
                "todo": (td.group(1) if td else None)}
    # ── retries / exhaustion ──
    m = re.search(r"DAG-parallel todo (\d+)/(\d+) attempt (\d+)/(\d+) (failed|exhausted)", c)
    if m:
        return {"kind": "retry", "stage": "execution",
                "summary": f"todo {m.group(1)}/{m.group(2)} attempt {m.group(3)}/{m.group(4)} {m.group(5)}"}
    if "dropped poisoned conversation" in c:
        return {"kind": "recovery", "stage": "execution",
                "summary": "dropped poisoned conversation (0-file attempt) → fresh retry"}
    # ── verify ──
    if "[redgreen]" in c and "checkout gone" in c:
        return {"kind": "verify", "stage": "verify", "summary": "redgreen skipped (checkout gone — shadow)"}
    if "[reproduce_verify]" in c and "skip" in c:
        return {"kind": "verify", "stage": "verify", "summary": "reproduce-verify skipped"}
    # ── cancel / recovery-agent ──
    if "[cancel]" in c and ("HALTING" in c or "cascade" in c):
        return {"kind": "cancel", "stage": "control", "summary": _short(c)}
    if ev in ("recovery.reaped", "dead_dispatch_orphan") or "recover" in c.lower() and "spec" in c.lower():
        return {"kind": "recovery", "stage": "control", "summary": _short(c)}
    # ── contract divergence (executor gate) ──
    if "contract divergence" in c:
        return {"kind": "gate", "stage": "execution", "summary": _short(c, 160)}
    # ── failure cause ──
    if ev == "failure_cause" or "failure_cause" in c:
        return {"kind": "fail", "stage": "finalize",
                "summary": (j or {}).get("cause") or _short(c)}
    return None


def _short(c: str, n: int = 130) -> str:
    return re.sub(r"\s+", " ", _clean(c))[:n]


def _spec_window(spec_id: str) -> tuple[int, int, str]:
    """(since_ms, until_ms, filter_term) for the spec: its own lifetime + a small
    buffer, capped to 8h so a stuck/old spec never scans the whole group."""
    now_ms = int(time.time() * 1000)
    since, until = now_ms - 90 * 60 * 1000, now_ms
    try:
        import db
        with db.get_cursor() as cur:
            cur.execute("SELECT created_at, updated_at FROM specs WHERE id = %s", (spec_id,))
            r = cur.fetchone()
        if r:
            def _ms(v):
                return int(v.timestamp() * 1000) if hasattr(v, "timestamp") else None
            c_ms, u_ms = _ms(r.get("created_at")), _ms(r.get("updated_at"))
            if c_ms:
                since = c_ms - 3 * 60 * 1000
                until = min((u_ms or now_ms) + 30 * 60 * 1000, now_ms)
    except Exception as e:  # noqa: BLE001 — fall back to the default 90-min window
        _log.debug("spec_events_window_fallback", error=str(e)[:100])
    # cap the window to 8h
    if until - since > 8 * 3600 * 1000:
        since = until - 8 * 3600 * 1000
    term = spec_id.replace("spec_", "")[:12] or spec_id
    return since, until, term


@router.get("/{spec_id}/events", dependencies=[Depends(verify_super_admin)])
async def spec_events(spec_id: str, limit: int = 400) -> dict[str, Any]:
    """Time-ordered debug trace for one spec, classified from CloudWatch. Never
    raises — a log-read failure returns {events: [], note: ...}."""
    since, until, term = _spec_window(spec_id)
    try:
        from api.admin_logs import _LOG_GROUP_DEFAULT, _client
        cw = _client()
        events: list[dict[str, Any]] = []
        token = None
        pages = 0
        while pages < 8 and len(events) < limit:
            kwargs: dict[str, Any] = {
                "logGroupName": _LOG_GROUP_DEFAULT, "startTime": since, "endTime": until,
                "filterPattern": f'"{term}"', "limit": 1000, "interleaved": True,
            }
            if token:
                kwargs["nextToken"] = token
            resp = cw.filter_log_events(**kwargs)
            for e in resp.get("events") or []:
                c = _clean(e.get("message", ""))
                cls = _classify(c)
                if cls:
                    cls["ts"] = e.get("timestamp")
                    events.append(cls)
            token = resp.get("nextToken")
            pages += 1
            if not token:
                break
        events.sort(key=lambda x: x.get("ts") or 0)
        # de-dup consecutive identical (kind, summary)
        deduped: list[dict[str, Any]] = []
        for ev in events[:limit]:
            if deduped and deduped[-1]["kind"] == ev["kind"] and deduped[-1]["summary"] == ev["summary"]:
                continue
            deduped.append(ev)
        counts: dict[str, int] = {}
        for ev in deduped:
            counts[ev["kind"]] = counts.get(ev["kind"], 0) + 1
        return {"spec_id": spec_id, "since": since, "until": until,
                "count": len(deduped), "counts": counts, "events": deduped}
    except Exception as e:  # noqa: BLE001 — a log-read hiccup is a note, never a 500
        _log.warning("spec_events_trace_unavailable", spec=spec_id[:16], error=str(e)[:140])
        return {"spec_id": spec_id, "events": [], "count": 0, "counts": {},
                "note": f"trace unavailable ({type(e).__name__})"}
