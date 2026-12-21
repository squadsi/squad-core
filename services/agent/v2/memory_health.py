"""v2/memory_health.py — telemetry + health of Squad's memory subsystems (Phase 8).

Every memory subsystem records what it did as ONE pipeline_events row
(kind='memory', stage=<subsystem>, ok, detail={op, n, chars, ...}) so Ops can
answer, per tenant and per hour, "did lessons get READ? INJECTED? did the
repeat step fire? did Jev persist its verdict?" — the questions that took a
day of CloudWatch archaeology on 10-29 (the lessons/library injection lived on a
dead code path for months and nobody could tell).

Subsystems and their ops:
  lessons            write | read | inject | maintain
  recurrence         check | hit
  repeat             check | hit | card | stop_ask | force_repro
  workspace_memory   write | skip | read | inject
  spec_library       write | negative_write | read | inject
  continuity         clar_attach | followup_link
  jev                verdict | persist | fc_block
Failures are recorded with ok=False and op='error' (detail.error = type name).

health(rows, traffic) is PURE: per subsystem 24 h / 14 d counts, last-seen age,
error rate, and status green | red | idle. A subsystem is RED when it failed
(error share >= 20 % with >= 3 errors in the window) or went DEAD: zero events
for SQ_MEMORY_DEAD_H hours (default 24) while there WAS traffic (>= 3 fresh
specs in that window) — no traffic is "idle", never red.
"""
from __future__ import annotations

import os
import time
from typing import Any, Optional

from observability.logging import get_logger

_log = get_logger("squadcode.memory_health")

KIND = "memory"
_PROC_START = time.time()   # dead-check floor: traffic before this process existed can't count
SUBSYSTEMS = ("repeat", "lessons", "recurrence", "workspace_memory", "spec_library",
              "continuity", "jev")
# The ops whose ABSENCE under traffic means the subsystem is dead (reads that
# must happen on every fresh spec / writes that must happen on every finish).
_LIVENESS_OPS = {
    "repeat": ("check",),
    "lessons": ("read",),
    "recurrence": ("check",),
    "workspace_memory": ("write", "read"),
    "spec_library": ("read",),
    "continuity": None,          # event-driven only (no traffic floor)
    "jev": ("verdict",),
}


def dead_after_h() -> float:
    try:
        return max(1.0, float(os.getenv("SQ_MEMORY_DEAD_H", "24") or 24))
    except ValueError as _swallowed:
        _log.debug("best_effort_swallowed", where="memory_health.py:54", error=type(_swallowed).__name__)
        return 24.0


def record(subsystem: str, op: str, *, tenant_id: Optional[str] = None, ok: bool = True,
           spec_id: Optional[str] = None, session_id: Optional[str] = None, n: int = 0,
           chars: int = 0, detail: Optional[dict] = None) -> None:
    """One memory telemetry row + one structured log line. Never raises."""
    d = {"op": op, "n": int(n or 0), "chars": int(chars or 0)}
    if detail:
        d.update({k: v for k, v in detail.items() if k not in d})
    try:
        _log.info("memory_event", subsystem=subsystem, op=op, ok=ok,
                  tenant=(tenant_id or "")[:20], sid=(session_id or "")[:12],
                  spec=(spec_id or "")[:16], n=d["n"], chars=d["chars"])
    except Exception as _swallowed:  # noqa: BLE001
        _log.debug("best_effort_swallowed", where="memory_health.py:69", error=type(_swallowed).__name__)
        pass
    try:
        from observability import pipeline_events as _pe  # noqa: PLC0415
        _pe.record(KIND, ok=ok, tenant_id=tenant_id or None, spec_id=spec_id or None,
                   session_id=session_id or None, stage=subsystem, detail=d)
    except Exception as e:  # noqa: BLE001
        _log.debug("memory_event_write_failed", error=type(e).__name__)


def error(subsystem: str, exc: BaseException, **kw) -> None:
    det = dict(kw.pop("detail", None) or {})
    det["error"] = type(exc).__name__
    det["msg"] = str(exc)[:160]
    record(subsystem, "error", ok=False, detail=det, **kw)


def health(rows: list, *, traffic_24h: int, traffic_dead: Optional[int] = None,
           now_s: Optional[float] = None) -> dict:
    """PURE. rows: [{subsystem, op, ok, n24, n14, last_age_s, err24, tenants14}]
    aggregated per (subsystem, op). Returns {subsystems:[...], red:[...], ...}."""
    dead_h = dead_after_h()
    traffic_dead = traffic_24h if traffic_dead is None else traffic_dead
    by: dict = {s: {"subsystem": s, "ops": {}, "n24": 0, "n14": 0, "err24": 0,
                    "last_age_s": None, "tenants14": 0} for s in SUBSYSTEMS}
    for r in rows or []:
        s = str(r.get("subsystem") or "")
        if s not in by:
            continue
        b = by[s]
        op = str(r.get("op") or "")
        b["ops"][op] = {"n24": int(r.get("n24") or 0), "n14": int(r.get("n14") or 0),
                        "last_age_s": r.get("last_age_s")}
        b["n24"] += int(r.get("n24") or 0)
        b["n14"] += int(r.get("n14") or 0)
        b["err24"] += int(r.get("err24") or 0)
        b["tenants14"] = max(b["tenants14"], int(r.get("tenants14") or 0))
        la = r.get("last_age_s")
        if la is not None and (b["last_age_s"] is None or la < b["last_age_s"]):
            b["last_age_s"] = la
    out, red = [], []
    for s, b in by.items():
        why = []
        n24 = b["n24"]
        if b["err24"] >= 3 and b["err24"] >= 0.2 * max(1, n24):
            why.append(f"{b['err24']} errors in 24 h")
        live = _LIVENESS_OPS.get(s)
        if live and traffic_dead >= 3:
            for op in live:
                o = b["ops"].get(op) or {}
                age = o.get("last_age_s")
                if age is None or age > dead_h * 3600:
                    why.append(f"no '{op}' for {int(dead_h)} h with {traffic_dead} fresh specs")
        status = "red" if why else ("green" if b["n14"] else "idle")
        b.update(status=status, why=why)
        out.append(b)
        if status == "red":
            red.append(s)
    return {"subsystems": out, "red": red, "traffic_24h": traffic_24h,
            "dead_after_h": dead_h}


# Phase 9 runtime diagnoser outcomes → the Ops counters (confirmed / asked / not reproduced / OOM)
RD_CONFIRMED = ("fixed_verified", "confirmed_fix_unverified", "partially_fixed", "confirmed_no_autofix")
RD_NOT_REPRODUCED = ("not_reproduced", "unconfirmed")
RD_ASK = RD_NOT_REPRODUCED + ("data_empty", "not_runnable")


def runtime_diag_counts(rows: list) -> dict:
    """PURE. rows: [{outcome, infra, mode, ok, n24, n14, last_age_s}] → per-bucket 24 h / 14 d.
    asked = an evidence request instead of a guess (sent in mode on, would-be in shadow);
    not_reproduced ⊂ asked; oom = the builder's memory cap stopped the test run (cause
    confirmed, fix NOT verified); errors = the diagnoser itself failed."""
    from v2.runtime_diag import engine as _rd  # noqa: PLC0415
    b = {k: [0, 0] for k in ("runs", "confirmed", "verified", "asked", "not_reproduced", "oom", "errors")}
    stages: dict = {}           # WHY reproduction failed (route_mapping / mock / build / auth / …)
    last = None
    for r in rows or []:
        n24, n14 = int(r.get("n24") or 0), int(r.get("n14") or 0)
        o = str(r.get("outcome") or "")
        st = str(r.get("fail_stage") or "")
        if st:
            s = stages.setdefault(st, [0, 0])
            s[0] += n24
            s[1] += n14
        keys = ["runs"]
        if r.get("ok") is False or o == "error":
            keys.append("errors")
        if o in RD_CONFIRMED:
            keys.append("confirmed")
        if o == "fixed_verified":
            keys.append("verified")
        if o in RD_ASK:
            keys.append("asked")
        if o in RD_NOT_REPRODUCED:
            keys.append("not_reproduced")
        if str(r.get("infra") or "") == "oom":
            keys.append("oom")
        for k in keys:
            b[k][0] += n24
            b[k][1] += n14
        la = r.get("last_age_s")
        if la is not None and (last is None or la < last):
            last = la
    try:
        mode = _rd.mode()
    except Exception:  # noqa: BLE001
        _log.debug("best_effort_swallowed", where="memory_health.runtime_diag_counts")
        mode = "?"
    return {"mode": mode, "last_age_s": last, **{k: {"n24": v[0], "n14": v[1]} for k, v in b.items()},
            "fail_stages": {k: {"n24": v[0], "n14": v[1]} for k, v in sorted(stages.items())}}


def collect(fetch: Any = None) -> dict:
    """I/O: aggregate pipeline_events(kind='memory') + traffic. fetch(sql, args)
    → list[dict] (defaults to api.ops_v2._common.rows)."""
    if fetch is None:
        from api.ops_v2 import _common as c  # noqa: PLC0415
        fetch = c.rows
    rows = fetch(
        "SELECT stage AS subsystem, COALESCE(detail->>'op','') AS op, "
        "COUNT(*) FILTER (WHERE ts > NOW() - INTERVAL '24 hours') AS n24, COUNT(*) AS n14, "
        "COUNT(*) FILTER (WHERE ts > NOW() - INTERVAL '24 hours' AND ok IS FALSE) AS err24, "
        "COUNT(DISTINCT tenant_id) AS tenants14, "
        "EXTRACT(EPOCH FROM (NOW() - MAX(ts)))::int AS last_age_s "
        "FROM pipeline_events WHERE kind = 'memory' AND ts > NOW() - INTERVAL '14 days' "
        "GROUP BY 1, 2", ())
    dh = dead_after_h()
    # Dead-check traffic counts only specs created AFTER memory telemetry began
    # (the first kind='memory' event, i.e. the deploy that shipped it) — so a
    # fresh deploy is not "dead" for 24 h; a subsystem that NEVER recorded an
    # event since then while specs flowed is.
    tr = fetch(
        "WITH t0 AS (SELECT MIN(ts) AS t FROM pipeline_events WHERE kind = 'memory' "
        "AND ts > NOW() - INTERVAL '14 days') "
        "SELECT COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '24 hours') AS t24, "
        "COUNT(*) FILTER (WHERE created_at > NOW() - make_interval(hours => %s) "
        "AND created_at > LEAST(COALESCE((SELECT t FROM t0), to_timestamp(%s)), to_timestamp(%s))) AS tdead "
        "FROM specs WHERE created_at > NOW() - INTERVAL '14 days' AND initiative_id IS NULL",
        (int(dh), _PROC_START, _PROC_START))
    t = (tr or [{}])[0]
    h = health(rows, traffic_24h=int(t.get("t24") or 0), traffic_dead=int(t.get("tdead") or 0))
    try:
        h["runtime_diag"] = runtime_diag_counts(fetch(
            "SELECT COALESCE(detail->>'outcome','') AS outcome, COALESCE(detail->>'test_infra','') AS infra, "
            "COALESCE(detail->>'mode','') AS mode, COALESCE(detail->>'fail_stage','') AS fail_stage, ok, "
            "COUNT(*) FILTER (WHERE ts > NOW() - INTERVAL '24 hours') AS n24, COUNT(*) AS n14, "
            "EXTRACT(EPOCH FROM (NOW() - MAX(ts)))::int AS last_age_s "
            "FROM pipeline_events WHERE kind = 'memory' AND stage = 'repeat' "
            "AND detail->>'op' IN ('runtime_diag', 'error') AND (detail->>'op' = 'runtime_diag' "
            "OR detail->>'step' = 'runtime_diag') AND ts > NOW() - INTERVAL '14 days' GROUP BY 1, 2, 3, 4, 5", ()))
    except Exception as e:  # noqa: BLE001
        _log.debug("best_effort_swallowed", where="memory_health.runtime_diag", error=type(e).__name__)
        h["runtime_diag"] = {"error": type(e).__name__}
    # source-of-truth counters next to the telemetry (what the stores hold)
    try:
        src = fetch(
            "SELECT (SELECT COUNT(*) FROM lesson_events WHERE created_at > NOW() - INTERVAL '14 days') AS lesson_events14, "
            "(SELECT COUNT(*) FROM lessons WHERE status = 'active') AS lessons_active, "
            "(SELECT COUNT(*) FROM lessons WHERE status = 'candidate') AS lessons_candidate, "
            "(SELECT COUNT(*) FROM workspace_memory WHERE created_at > NOW() - INTERVAL '14 days') AS ws_memory14, "
            "(SELECT COUNT(*) FROM spec_templates WHERE created_at > NOW() - INTERVAL '14 days') AS templates14, "
            "(SELECT COUNT(*) FROM spec_templates WHERE success_signal->>'outcome' = 'did_not_work') AS templates_negative", ())
        h["stores"] = (src or [{}])[0]
    except Exception as e:  # noqa: BLE001
        _log.debug("best_effort_swallowed", where="memory_health.py:162", error=type(e).__name__)
        h["stores"] = {"error": type(e).__name__}
    return h
