"""initiatives/timeline.py — Projects Phase 4 timeline (R5.1–R5.4).

What the owner asked for: progress + blockers + dates, with Squad time kept
apart from time spent waiting on a human.

  progress   per milestone: done specs / planned specs (merged or skipped =
             done, R5.1); per project: milestones done / total.
  blockers   what, since when, who must act (RACI role + name), waiting time
             (R5.2). Waiting on a HUMAN: a proposed gate / question in the
             decision log (project sheet, plan, check-in, "goal done?",
             questions incl. stale decisions), an open PR not merged yet, the
             spending cap. Waiting on SQUAD: specs running, the inventory
             sweep, the plan draft.
  time       Squad vs human (R5.4) from the spec timestamps (alembic 089:
             created → started → pr_opened → merged / finished) and the
             decision-log waits (created → decided):
               * human = union of decision waits + PR-review windows
                 (pr_opened → merged, or now while open)
               * squad = union of spec work windows (created → PR opened /
                 finished / now) + inventory runs; while Squad builds, the
                 project moves — overlapping time counts as Squad, "human" is
                 only the time a person is needed and nothing is being built
               * idle  = elapsed − squad − human (nothing running, nobody
                 asked) — so the three always add up to the elapsed time.
  dates      ranges, never one fake date (R5.3): with fewer than N measured
             specs the answer is
             "dates after ~k more specs". Otherwise per remaining milestone:
             waves = ceil(build specs / parallel lanes) where lanes = min(max
             parallel, distinct repos) — a repo never runs two specs and waits
             for the previous PR's merge (Phase 3 dispatch rules) — and each
             wave costs Squad P50..P80 + the merge window X; each human gate
             (check-in, "goal done?") costs X too. Shown as "if merges and
             approvals happen within X" (SQ_PROJECTS_TIMELINE_MERGE_H, 24 h)
             plus a faster scenario (4 h).

Pure core (compute / forecast / interval maths) + one DB loader (build) that
filters every query by tenant (R9.3). Callers gate on flag.timeline_live.
"""
from __future__ import annotations

import math
import os
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from observability.logging import get_logger

log = get_logger(__name__)

DONE = ("merged", "skipped")
RUNNING = ("dispatched", "executing")
OPEN_PR = ("pr_open",)
# Proposed decision types that stop the project until a human acts.
BLOCKING_TYPES = ("charter_approval", "plan_approval", "milestone_checkin", "milestone_done",
                  "open_question", "scope_change", "inventory_correction", "risk_acceptance")
FAST_MERGE_H = 4.0
_SPEC_CAP_H = 24 * 30      # a single spec sample longer than 30 days is noise


def _env_float(name: str, default: float) -> float:
    try:
        return float((os.getenv(name) or "").strip() or default)
    except ValueError:
        log.warning("projects_timeline_env_invalid", key=name)
        return default


def merge_hours() -> float:
    return max(0.0, _env_float("SQ_PROJECTS_TIMELINE_MERGE_H", 24.0))


def lookback_days() -> int:
    return max(7, int(_env_float("SQ_PROJECTS_TIMELINE_DAYS", 180)))


def max_parallel() -> int:
    return max(1, int(_env_float("SQ_PROJECTS_MAX_PARALLEL", 4)))


# ── time helpers (pure) ──────────────────────────────────────────────────

def _ts(v) -> Optional[datetime]:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        log.debug("projects_timeline_bad_ts", raw=str(v)[:40])
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _iso(d: Optional[datetime]) -> Optional[str]:
    return d.astimezone(timezone.utc).isoformat(timespec="seconds") if d else None


def union(iv: Iterable[tuple]) -> list[tuple]:
    """Merge overlapping (start, end) datetime intervals; drops empty ones."""
    xs = sorted((a, b) for a, b in iv if a and b and b > a)
    out: list[list] = []
    for a, b in xs:
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def total_s(iv: Iterable[tuple]) -> float:
    return sum((b - a).total_seconds() for a, b in union(iv))


def subtract(base: Iterable[tuple], cut: Iterable[tuple]) -> list[tuple]:
    """base minus cut (both unioned first)."""
    cuts = union(cut)
    out: list[tuple] = []
    for a, b in union(base):
        cur = a
        for c, d in cuts:
            if d <= cur or c >= b:
                continue
            if c > cur:
                out.append((cur, c))
            cur = max(cur, d)
            if cur >= b:
                break
        if cur < b:
            out.append((cur, b))
    return out


def clip(iv: Iterable[tuple], lo: Optional[datetime], hi: Optional[datetime]) -> list[tuple]:
    out = []
    for a, b in iv:
        a2 = max(a, lo) if lo else a
        b2 = min(b, hi) if hi else b
        if b2 > a2:
            out.append((a2, b2))
    return out


def percentile(vals: list, p: float) -> Optional[float]:
    """Linear-interpolated percentile (p in 0..100); None when empty."""
    xs = sorted(float(v) for v in vals if v is not None)
    if not xs:
        return None
    if len(xs) == 1:
        return xs[0]
    k = (len(xs) - 1) * p / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def hours(s: float) -> float:
    return round(max(0.0, s) / 3600.0, 2)


def _r(v: Optional[float]) -> Optional[float]:
    return None if v is None else round(v, 2)


# ── throughput (R5.3) ────────────────────────────────────────────────────

def throughput(rows: list[dict], *, min_n: Optional[int] = None) -> dict:
    """rows = specs {created_at, pr_opened_at, merged_at}. Squad time per spec
    = created → PR opened; merge wait = PR opened → merged."""
    min_n = 8 if min_n is None else min_n
    squad, merge = [], []
    for r in rows:
        c, p, m = _ts(r.get("created_at")), _ts(r.get("pr_opened_at")), _ts(r.get("merged_at"))
        if c and p and p > c:
            h = (p - c).total_seconds() / 3600
            if h <= _SPEC_CAP_H:
                squad.append(h)
        if p and m and m >= p:
            h = (m - p).total_seconds() / 3600
            if h <= _SPEC_CAP_H:
                merge.append(h)
    n = len(squad)
    return {"n": n, "min_n": min_n, "ready": n >= min_n, "more_needed": max(0, min_n - n),
            "squad_p50_h": _r(percentile(squad, 50)), "squad_p80_h": _r(percentile(squad, 80)),
            "merge_n": len(merge), "merge_p50_h": _r(percentile(merge, 50)),
            "merge_p80_h": _r(percentile(merge, 80))}


# ── forecast (R5.3) ──────────────────────────────────────────────────────

def _remaining(m: dict, default_size: int) -> tuple[int, int, int]:
    """(specs still to build, specs only waiting for a merge, distinct repos)."""
    specs = m.get("specs") or []
    if not specs:
        est = int(m.get("spec_estimate") or 0) or default_size
        return est, 0, 0
    build = [s for s in specs if s.get("status") not in DONE + OPEN_PR]
    merge_only = [s for s in specs if s.get("status") in OPEN_PR]
    repos = {s.get("repo") or "" for s in build} or {""}
    return len(build), len(merge_only), len(repos)


def forecast(milestones: list[dict], tp: dict, *, now: datetime, merge_h: float,
             parallel: int, project_repos: int = 1) -> dict:
    """Date ranges per remaining milestone (cumulative, project order).
    Never invents a date before the throughput is known."""
    sizes = [len(m.get("specs") or []) for m in milestones if m.get("specs")]
    default_size = int(percentile(sizes, 50) or 8) if sizes else 8
    out: list[dict] = []
    lo_cum = hi_cum = 0.0
    for m in milestones:
        if m.get("status") == "complete":
            continue
        build, merge_only, repos = _remaining(m, default_size)
        detailed = bool(m.get("specs"))
        lanes = max(1, min(parallel, repos if detailed else max(1, project_repos)))
        waves = math.ceil(build / lanes) if build else 0
        gates = (0 if m.get("checkin_state") == "confirmed" else 1) + 1   # check-in + done
        row = {"milestone_id": m.get("id"), "n": m.get("n"), "detailed": detailed,
               "build_specs": build, "merge_only": merge_only, "lanes": lanes, "waves": waves,
               "human_gates": gates}
        if tp.get("ready"):
            p50, p80 = float(tp["squad_p50_h"] or 0), float(tp["squad_p80_h"] or 0)
            merge_waves = waves + (1 if merge_only and not waves else 0)
            lo_cum += waves * p50 + merge_waves * merge_h + gates * merge_h
            hi_cum += waves * p80 + merge_waves * merge_h + gates * merge_h
            row.update(eta_low=_iso(now + timedelta(hours=lo_cum)),
                       eta_high=_iso(now + timedelta(hours=hi_cum)),
                       hours_low=round(lo_cum, 1), hours_high=round(hi_cum, 1))
        out.append(row)
    res = {"ready": bool(tp.get("ready")), "merge_h": merge_h, "parallel": parallel,
           "milestones": out, "more_needed": tp.get("more_needed", 0)}
    if out and tp.get("ready"):
        res.update(eta_low=out[-1].get("eta_low"), eta_high=out[-1].get("eta_high"))
    return res


# ── squad vs human (R5.4) ────────────────────────────────────────────────

def _dec_window(d: dict, now: datetime) -> Optional[tuple]:
    a = _ts(d.get("created_at"))
    if not a:
        return None
    if d.get("status") == "proposed":
        return (a, now)
    b = _ts(d.get("decided_at")) or _ts(d.get("updated_at"))
    return (a, b) if b and b > a else None


def _spec_windows(s: dict, es: Optional[dict], now: datetime) -> tuple:
    """(squad window, PR-review window) of one real spec."""
    c = _ts(s.get("created_at"))
    if not c:
        return None, None
    p, m, f = _ts(s.get("pr_opened_at")), _ts(s.get("merged_at")), _ts(s.get("finished_at"))
    st = (es or {}).get("status") or ""
    if p:
        squad = (c, p)
        end = m
        if not end and st in DONE:
            end = _ts((es or {}).get("updated_at")) or f or now
        if not end:
            end = now if (st in OPEN_PR + RUNNING or not st) else (f or now)
        return squad, ((p, end) if end > p else None)
    end = f or now
    return ((c, end) if end > c else None), None


def split_time(*, start: Optional[datetime], end: datetime, squad_iv: list,
               human_iv: list) -> dict:
    """squad / human / idle hours over [start, end]; they sum to elapsed.
    While Squad builds something the project is moving, so overlapping time
    counts as Squad; "waiting on people" = a person is needed and nothing is
    being built (the time the owner can actually win back)."""
    if not start or end <= start:
        return {"elapsed_h": 0.0, "squad_h": 0.0, "human_h": 0.0, "idle_h": 0.0}
    squad = union(clip(squad_iv, start, end))
    human = subtract(clip(human_iv, start, end), squad)
    el = (end - start).total_seconds()
    h, s = total_s(human), total_s(squad)
    return {"elapsed_h": hours(el), "squad_h": hours(s), "human_h": hours(h),
            "idle_h": hours(el - s - h)}


# ── compute (pure) ───────────────────────────────────────────────────────

def compute(ini: dict, milestones: list[dict], specs: list[dict], decisions: list[dict],
            runs: list[dict], tp: dict, *, now: datetime, names: Optional[dict] = None,
            merge_owner: Optional[str] = None, a_owner: Optional[str] = None,
            budget: Optional[int] = None, spent: int = 0, project_repos: int = 1,
            merge_h: Optional[float] = None, parallel: Optional[int] = None) -> dict:
    names = names or {}
    merge_h = merge_hours() if merge_h is None else merge_h
    parallel = max_parallel() if parallel is None else parallel
    by_spec = {s["id"]: s for s in specs if s.get("id")}
    es_of: dict = {}
    for m in milestones:
        for es in m.get("specs") or []:
            if es.get("spec_id"):
                es_of[es["spec_id"]] = (m, es)
    q_by_es: dict = {}
    for d in decisions:
        if d.get("subject_kind") == "epic_spec" and d.get("subject_key"):
            q_by_es.setdefault(str(d["subject_key"]), []).append(d)
    human_all: list = []
    squad_all: list = []
    spec_rows: list = []
    ms_iv: dict = {}
    for sid, s in by_spec.items():
        m, es = es_of.get(sid, (None, None))
        sq, rv = _spec_windows(s, es, now)
        waits = [w for w in (_dec_window(d, now)
                             for d in q_by_es.get(str((es or {}).get("id")), [])) if w]
        h_iv = ([rv] if rv else []) + waits
        s_iv = [sq] if sq else []
        human_all += h_iv
        squad_all += s_iv
        start = _ts(s.get("created_at"))
        stop = max([b for _a, b in s_iv + h_iv] or [now])
        t = split_time(start=start, end=stop, squad_iv=s_iv, human_iv=h_iv)
        spec_rows.append({"spec_id": sid, "title": (es or {}).get("title") or s.get("title"),
                          "state": s.get("state"), "epic_spec_id": (es or {}).get("id"),
                          "status": (es or {}).get("status"), "repo": (es or {}).get("repo"),
                          "milestone_id": (m or {}).get("id") or s.get("milestone_id"),
                          "created_at": _iso(start),
                          "started_at": _iso(_ts(s.get("started_at"))),
                          "pr_opened_at": _iso(_ts(s.get("pr_opened_at"))),
                          "merged_at": _iso(_ts(s.get("merged_at"))),
                          "finished_at": _iso(_ts(s.get("finished_at"))),
                          "pr_urls": (es or {}).get("pr_urls") or [], **t})
        mid = (m or {}).get("id") or s.get("milestone_id")
        if mid:
            bucket = ms_iv.setdefault(mid, {"squad": [], "human": [], "start": start})
            bucket["squad"] += s_iv
            bucket["human"] += h_iv
            if start and (not bucket["start"] or start < bucket["start"]):
                bucket["start"] = start
    for d in decisions:
        if d.get("decision_type") in BLOCKING_TYPES or str(d.get("source") or "").startswith(
                "question:"):
            w = _dec_window(d, now)
            if w:
                human_all.append(w)
                if d.get("milestone_id") and d["milestone_id"] in ms_iv:
                    ms_iv[d["milestone_id"]]["human"].append(w)
    for r in runs:
        a = _ts(r.get("started_at"))
        b = _ts(r.get("finished_at")) or (now if r.get("status") in ("running", "queued")
                                          else None)
        if a and b and b > a:
            squad_all.append((a, b))
    sw = status_wait(ini, decisions, runs, now)
    if sw:
        human_all.append((sw["since"], now))
    p_start = _ts(ini.get("created_at"))
    p_end = now if ini.get("status") not in ("done", "cancelled") else (
        _ts(ini.get("updated_at")) or now)
    project_time = split_time(start=p_start, end=p_end, squad_iv=squad_all, human_iv=human_all)
    ms_rows = []
    for m in milestones:
        ss = m.get("specs") or []
        done = sum(1 for s in ss if s.get("status") in DONE)
        b = ms_iv.get(m.get("id")) or {}
        t = split_time(start=b.get("start"), end=now, squad_iv=b.get("squad") or [],
                       human_iv=b.get("human") or [])
        ms_rows.append({"id": m.get("id"), "n": m.get("n"), "feature": m.get("feature_title"),
                        "title": m.get("title"), "outcome": m.get("outcome") or m.get("title"),
                        "status": m.get("status"), "checkin_state": m.get("checkin_state"),
                        "specs_done": done, "specs_total": len(ss),
                        "spec_estimate": m.get("spec_estimate") or 0,
                        "running": sum(1 for s in ss if s.get("status") in RUNNING),
                        "open_prs": sum(1 for s in ss if s.get("status") in OPEN_PR),
                        "skipped": sum(1 for s in ss if s.get("status") == "skipped"),
                        "percent": round(100.0 * done / len(ss)) if ss else 0, **t})
    nxt = next((m for m in ms_rows if m["status"] != "complete"), None)
    progress = {"milestones_done": sum(1 for m in ms_rows if m["status"] == "complete"),
                "milestones_total": len(ms_rows), "current": nxt,
                "specs_done": sum(m["specs_done"] for m in ms_rows),
                "specs_planned": sum(m["specs_total"] for m in ms_rows)}
    fc = forecast(milestones, tp, now=now, merge_h=merge_h, parallel=parallel,
                  project_repos=project_repos)
    fast = None
    if merge_h > FAST_MERGE_H:
        fast = forecast(milestones, tp, now=now, merge_h=FAST_MERGE_H, parallel=parallel,
                        project_repos=project_repos)
    bl = blockers(ini, milestones, by_spec, decisions, now=now, names=names,
                  merge_owner=merge_owner, a_owner=a_owner, budget=budget, spent=spent,
                  status_wait=sw)
    return {"initiative_id": ini.get("id"), "name": ini.get("name"), "status": ini.get("status"),
            "generated_at": _iso(now), "progress": progress, "milestones": ms_rows,
            "specs": sorted(spec_rows, key=lambda r: r.get("created_at") or ""),
            "time": project_time, "throughput": tp, "forecast": fc, "forecast_fast": fast,
            "blockers": bl, "budget": {"cap_cents": budget, "spent_cents": spent}}


def status_wait(ini: dict, decisions: list[dict], runs: list[dict],
                now: datetime) -> Optional[dict]:
    """The project itself waits on a person (no decision row says so):
    inventory_review / correction = the A walks the inventory with Squad;
    kickoff / draft with no sheet waiting = the kickoff discussion waits for
    the person's next answer. {kind, what, since} or None."""
    st = ini.get("status") or ""
    if st in ("inventory_review", "correction"):
        fin = [x for x in (_ts(r.get("finished_at")) for r in runs) if x]
        since = max(fin) if fin else _ts(ini.get("updated_at"))
        return {"kind": "review", "what": "review the inventory with Squad",
                "since": since} if since and since < now else None
    if st in ("draft", "kickoff") and not any(
            d.get("decision_type") == "charter_approval" and d.get("status") == "proposed"
            for d in decisions):
        since = _ts(ini.get("updated_at"))
        return {"kind": "kickoff", "what": "answer the kickoff questions",
                "since": since} if since and since < now else None
    return None


def _merged_in_db(es: dict, s: dict) -> bool:
    from initiatives import merge_sync  # noqa: PLC0415
    return merge_sync.merged_in_db(es, s)


def _who(uid: Optional[str], names: dict) -> str:
    return (names.get(uid) or uid) if uid else ""


def blockers(ini: dict, milestones: list[dict], specs: dict, decisions: list[dict], *,
             now: datetime, names: dict, merge_owner: Optional[str], a_owner: Optional[str],
             budget: Optional[int], spent: int,
             status_wait: Optional[dict] = None) -> list[dict]:
    """R5.2: [{kind, what, waiting_on: human|squad, who, role, since, waiting_h}]."""
    out: list[dict] = []

    def add(kind, what, on, who, role, since, **extra):
        s = _ts(since)
        out.append({"kind": kind, "what": what, "waiting_on": on, "who": who or "",
                    "who_name": _who(who, names) if on == "human" else "Squad", "role": role,
                    "since": _iso(s),
                    "waiting_h": hours((now - s).total_seconds()) if s else None, **extra})
    for d in decisions:
        if d.get("status") != "proposed":
            continue
        q = str(d.get("source") or "").startswith("question:")
        if d.get("decision_type") not in BLOCKING_TYPES and not q:
            continue
        snap = d.get("raci_snapshot") or {}
        esc = [e.get("to") for e in snap.get("escalations") or [] if e.get("to")]
        who = esc[-1] if esc else snap.get("A")
        kind = ("stale_decision" if d.get("subject_kind") == "decision_stale" else
                "question" if q else "approval")
        add(kind, d.get("title") or d.get("decision_type"), "human", who, "A",
            d.get("created_at"), decision_id=d.get("id"),
            decision_type=d.get("decision_type"), escalated=bool(esc),
            subject_kind=d.get("subject_kind"), source=d.get("source"))
    for m in milestones:
        for es in m.get("specs") or []:
            st = es.get("status")
            s = specs.get(es.get("spec_id")) or {}
            if st in OPEN_PR and _merged_in_db(es, s):
                continue  # merge webhook already stamped it; the tick catches up
            if st in OPEN_PR:
                add("unmerged_pr", es.get("title"), "human", merge_owner, "A (merge)",
                    s.get("pr_opened_at") or es.get("updated_at"), epic_spec_id=es.get("id"),
                    pr_urls=es.get("pr_urls") or [], milestone=m.get("n"))
            elif st in RUNNING:
                add("running_spec", es.get("title"), "squad", "", "R",
                    s.get("started_at") or s.get("created_at") or es.get("updated_at"),
                    epic_spec_id=es.get("id"), milestone=m.get("n"))
    if budget and spent >= budget:
        add("budget", "spending cap reached", "human", a_owner, "A", None,
            cap_cents=budget, spent_cents=spent)
    if status_wait:
        add(status_wait["kind"], status_wait["what"], "human", a_owner, "A",
            status_wait["since"])
    st = ini.get("status") or ""
    if st == "inventory":
        add("inventory", "taking stock of the existing code", "squad", "", "R",
            ini.get("updated_at"))
    if st == "planning" and not any(d.get("decision_type") == "plan_approval"
                                    and d.get("status") == "proposed" for d in decisions):
        add("planning", "drafting the plan", "squad", "", "R", ini.get("updated_at"))
    out.sort(key=lambda b: (b["waiting_on"] != "human", -(b.get("waiting_h") or 0)))
    return out


# ── DB loader ────────────────────────────────────────────────────────────

def _db():
    import db  # noqa: PLC0415 — late import: tests monkeypatch db
    return db


def tenant_samples(tenant_id: str) -> list[dict]:
    return _db().fetch_all(
        "SELECT created_at, pr_opened_at, merged_at FROM specs WHERE tenant_id = %s "
        "AND pr_opened_at IS NOT NULL AND created_at > now() - make_interval(days => %s) "
        "ORDER BY created_at DESC LIMIT 2000", (tenant_id, lookback_days()))


def build(tenant_id: str, initiative_id: str, *,
          now: Optional[datetime] = None) -> Optional[dict]:
    """The timeline of one project, or None when it isn't this tenant's."""
    from initiatives import plan_store, store  # noqa: PLC0415
    ini = store.get(tenant_id, initiative_id)
    if not ini:
        return None
    now = now or datetime.now(timezone.utc)
    if ini.get("status") == "executing":
        # never "PR waiting for merge" for a PR the owner already merged: ask
        # GitHub first (throttled per project) — the webhook may have been missed
        from initiatives import merge_sync  # noqa: PLC0415
        merge_sync.reconcile_for_read(tenant_id, initiative_id)
    ms = plan_store.tree(tenant_id, initiative_id)
    spec_ids = sorted({s["spec_id"] for m in ms for s in m.get("specs") or []
                       if s.get("spec_id")})
    specs = _db().fetch_all(
        "SELECT id, left(user_message, 200) AS title, state, created_at, started_at, pr_opened_at, merged_at, finished_at, "
        "milestone_id FROM specs WHERE tenant_id = %s AND (initiative_id = %s OR id = ANY(%s))",
        (tenant_id, initiative_id, spec_ids))
    # epic_specs.updated_at = the merge time when no webhook stamped merged_at
    upd = {r["id"]: r for r in _db().fetch_all(
        "SELECT s.id, s.updated_at FROM epic_specs s JOIN epics e ON e.id = s.epic_id "
        "WHERE e.tenant_id = %s AND e.initiative_id = %s", (tenant_id, initiative_id))}
    for m in ms:
        for s in m.get("specs") or []:
            s["updated_at"] = (upd.get(s["id"]) or {}).get("updated_at")
    decisions = _db().fetch_all(
        "SELECT id, decision_type, title, status, source, created_at, decided_at, updated_at, "
        "raci_snapshot, subject_kind, subject_key, milestone_id FROM decision_log "
        "WHERE tenant_id = %s AND initiative_id = %s ORDER BY id", (tenant_id, initiative_id))
    for d in decisions:
        d["raci_snapshot"] = store._load(d.get("raci_snapshot")) or {}
    __import__("initiatives.self_close", fromlist=["_"]).as_seen(decisions)
    runs = _db().fetch_all(
        "SELECT status, started_at, finished_at FROM initiative_inventory_runs "
        "WHERE tenant_id = %s AND initiative_id = %s", (tenant_id, initiative_id))
    tp = throughput(tenant_samples(tenant_id))
    merge_owner = store.resolve_cell(tenant_id, "initiative", initiative_id,
                                     "merge_policy").get("A")
    a_owner = store.resolve_cell(tenant_id, "initiative", initiative_id,
                                 "plan_approval").get("A")
    uids = {merge_owner, a_owner} | {(d["raci_snapshot"] or {}).get("A") for d in decisions}
    for d in decisions:
        uids |= {e.get("to") for e in (d["raci_snapshot"] or {}).get("escalations") or []}
    names = {}
    for uid in sorted(u for u in uids if u):
        u = store.get_user(uid, tenant_id)
        if u:
            names[uid] = u.get("name") or u.get("email") or uid
    cost = None
    try:  # planning + execution — the same total as Ops and the budget cap
        from initiatives import costs  # noqa: PLC0415
        cost = costs.customer_cost(costs.summary(tenant_id, initiative_id, detail=False))
        spent = int(round((cost or {}).get("total_usd", 0) * 100))
    except Exception as e:  # budget is informative here, never fatal
        log.debug("projects_timeline_spent_failed", error=str(e)[:160])
        spent = 0
    repos = len(store.initiative_repos(tenant_id, initiative_id)) or 1
    tl = compute(ini, ms, specs, decisions, runs, tp, now=now, names=names,
                 merge_owner=merge_owner, a_owner=a_owner, budget=plan_store.budget_cents(),
                 spent=spent, project_repos=repos)
    tl["cost"] = cost  # callers strip it for roles that don't see billing
    log.info("projects_timeline_built", tenant_id=tenant_id, initiative_id=initiative_id,
             milestones=len(ms), specs=len(specs), blockers=len(tl["blockers"]),
             samples=tp["n"], ready=tp["ready"])
    return tl


# ── rendering (chat) ─────────────────────────────────────────────────────

def _t(en: str, ar: str, lang: str) -> str:
    return ar if (lang or "en").startswith("ar") else en


def dur(h: Optional[float], lang: str = "en") -> str:
    """0.2 → '12 min'; 1.5 → '1.5 h'; 60 → '2.5 days'."""
    if h is None:
        return "—"
    ar = (lang or "en").startswith("ar")
    if h < 1:
        n = max(1, round(h * 60))
        return f"{n} دقيقة" if ar else f"{n} min"
    if h < 48:
        v = round(h, 1)
        return f"{v:g} ساعة" if ar else f"{v:g} h"
    v = round(h / 24, 1)
    return f"{v:g} يوم" if ar else f"{v:g} days"


def _date(iso: Optional[str]) -> str:
    d = _ts(iso)
    return d.strftime("%d %b") if d else "—"


def range_text(lo: Optional[str], hi: Optional[str]) -> str:
    a, b = _date(lo), _date(hi)
    return a if a == b else f"{a} – {b}"


_KIND_EN = {"approval": "approval", "question": "open question",
            "stale_decision": "old decision", "unmerged_pr": "PR waiting for merge",
            "budget": "spending cap", "running_spec": "being built", "inventory": "inventory",
            "planning": "plan draft", "review": "inventory review", "kickoff": "kickoff"}
_KIND_AR = {"approval": "موافقة", "question": "سؤال مفتوح", "stale_decision": "قرار قديم",
            "unmerged_pr": "PR مستني دمج", "budget": "سقف الصرف", "running_spec": "قيد البناء",
            "inventory": "الجرد", "planning": "تجهيز الخطة", "review": "مراجعة الجرد",
            "kickoff": "نقاش البداية"}


# Squad-written blocker texts (the rest are decision / spec titles, kept as-is).
_FIXED_AR = {"review": "راجع الجرد مع Squad", "kickoff": "جاوب أسئلة نقاش البداية",
             "budget": "وصل لسقف الصرف", "inventory": "عم ينجرد الكود الموجود",
             "planning": "عم تتجهّز الخطة"}


def blocker_line(b: dict, lang: str, technical: bool) -> str:
    ar = (lang or "en").startswith("ar")
    kind = (_KIND_AR if ar else _KIND_EN).get(b["kind"], b["kind"])
    if b["kind"] == "unmerged_pr" and not technical:
        kind = "تغيير جاهز مستني موافقة" if ar else "a finished change waiting to be accepted"
    what = str(b.get("what") or "")[:90]
    if ar and b["kind"] in _FIXED_AR:
        what = _FIXED_AR[b["kind"]]
    wait = dur(b.get("waiting_h"), lang) if b.get("waiting_h") is not None else ""
    if b["waiting_on"] == "human":
        who = b.get("who_name") or _t("the decision-maker", "صاحب القرار", lang)
        tail = _t(f" — waiting on {who}" + (f" for {wait}" if wait else ""),
                  f" — مستني {who}" + (f" من {wait}" if wait else ""), lang)
    else:
        tail = _t(" — Squad is on it" + (f" ({wait})" if wait else ""),
                  " — Squad شغّال عليه" + (f" ({wait})" if wait else ""), lang)
    pr = ""
    if technical and b.get("pr_urls"):
        pr = " " + " ".join(str(u) for u in b["pr_urls"][:2])
    return f"• {kind}: {what}{tail}{pr}"


def _step_word(technical: bool, lang: str) -> str:
    if (lang or "en").startswith("ar"):
        return "سبيكات" if technical else "خطوات"
    return "specs" if technical else "steps"


def render(tl: dict, lang: str = "en", technical: bool = True, *,
           max_blockers: int = 5, show_cost: bool = False) -> str:
    """Chat text: progress, blockers, Squad vs human time, date range (+ the
    cost line when show_cost — only for roles that see billing)."""
    p = tl["progress"]
    lines = [_t(f"🗓️ Timeline — {tl.get('name')}", f"🗓️ الجدول الزمني — {tl.get('name')}",
                lang)]
    if not p["milestones_total"]:
        lines.append(_t(f"No plan yet (status: {tl.get('status')}) — dates come once the plan is "
                        "approved.", f"ما في خطة لسا (الحالة: {tl.get('status')}) — التواريخ "
                        "بتبين بعد اعتماد الخطة.", lang))
    else:
        cur = p.get("current")
        lines.append(_t(f"Goals done: {p['milestones_done']}/{p['milestones_total']}",
                        f"الأهداف المنجزة: {p['milestones_done']}/{p['milestones_total']}", lang))
        if cur:
            step = _step_word(technical, lang)
            of = cur["specs_total"] or cur["spec_estimate"]
            lines.append(_t(f"▶️ Now: goal {cur['n']} — {cur['outcome']} "
                            f"({cur['specs_done']}/{of} {step} done)",
                            f"▶️ هلّق: الهدف {cur['n']} — {cur['outcome']} "
                            f"({cur['specs_done']}/{of} {step} خلصت)", lang))
    bl = tl.get("blockers") or []
    human = [b for b in bl if b["waiting_on"] == "human"]
    squad = [b for b in bl if b["waiting_on"] == "squad"]
    if human:
        lines.append(_t(f"⏳ Waiting on people ({len(human)}):",
                        f"⏳ مستنيين ناس ({len(human)}):", lang))
        lines += [blocker_line(b, lang, technical) for b in human[:max_blockers]]
    if squad:
        lines.append(_t(f"⚙️ Squad is working on ({len(squad)}):",
                        f"⚙️ Squad شغّال على ({len(squad)}):", lang))
        lines += [blocker_line(b, lang, technical) for b in squad[:3]]
    if not bl and p["milestones_total"]:
        lines.append(_t("✅ Nothing is blocked.", "✅ ما في شي واقف.", lang))
    t = tl["time"]
    if t["elapsed_h"]:
        lines.append(_t(f"⏱️ So far: Squad working {dur(t['squad_h'], lang)} · waiting on people "
                        f"{dur(t['human_h'], lang)} · idle {dur(t['idle_h'], lang)} "
                        f"(of {dur(t['elapsed_h'], lang)})",
                        f"⏱️ لهلّق: Squad شغّال {dur(t['squad_h'], lang)} · انتظار ناس "
                        f"{dur(t['human_h'], lang)} · بدون شغل {dur(t['idle_h'], lang)} "
                        f"(من أصل {dur(t['elapsed_h'], lang)})", lang))
    lines += _date_lines(tl, lang, technical)
    if show_cost and tl.get("cost"):
        from initiatives import costs  # noqa: PLC0415
        line = costs.cost_line(tl["cost"], lang)
        if line:
            lines.append(line)
    return "\n".join(lines)


def _date_lines(tl: dict, lang: str, technical: bool) -> list:
    p, fc = tl["progress"], tl.get("forecast") or {}
    if not p["milestones_total"]:
        return []
    if p["milestones_done"] >= p["milestones_total"]:
        return [_t("🎉 All goals are done.", "🎉 كل الأهداف خلصت.", lang)]
    if not fc.get("ready"):
        k = fc.get("more_needed") or 0
        return [_t(f"📅 Dates: after ~{k} more finished specs I can give a range (no guesses "
                   "before that).", f"📅 التواريخ: بعد تقريباً {k} سبيكات كمان بقدر أعطي مدى "
                   "(بلا تخمين قبلها).", lang)]
    if not fc.get("eta_low"):
        return []
    x = dur(fc.get("merge_h"), lang)
    out = [_t(f"📅 Done between {range_text(fc['eta_low'], fc['eta_high'])} — if merges and "
              f"approvals happen within {x}.",
              f"📅 بيخلص بين {range_text(fc['eta_low'], fc['eta_high'])} — إذا الدمج والموافقات "
              f"صارت خلال {x}.", lang)]
    ff = tl.get("forecast_fast") or {}
    if ff.get("eta_low"):
        y = dur(ff.get("merge_h"), lang)
        out.append(_t(f"   Within {y}: {range_text(ff['eta_low'], ff['eta_high'])}.",
                      f"   خلال {y}: {range_text(ff['eta_low'], ff['eta_high'])}.", lang))
    rows = fc.get("milestones") or []
    if len(rows) > 1 and rows[0].get("eta_low"):
        out.append(_t(f"   Next goal ({rows[0]['n']}): "
                      f"{range_text(rows[0]['eta_low'], rows[0]['eta_high'])}.",
                      f"   الهدف الجاي ({rows[0]['n']}): "
                      f"{range_text(rows[0]['eta_low'], rows[0]['eta_high'])}.", lang))
    if technical:
        tp = tl.get("throughput") or {}
        out.append(_t(f"   (measured on {tp.get('n')} specs: Squad P50 "
                      f"{dur(tp.get('squad_p50_h'), lang)} / P80 "
                      f"{dur(tp.get('squad_p80_h'), lang)} per spec; ≤ {fc.get('parallel')} in "
                      "parallel, one per repo)",
                      f"   (محسوبة على {tp.get('n')} سبيك: Squad P50 "
                      f"{dur(tp.get('squad_p50_h'), lang)} / P80 "
                      f"{dur(tp.get('squad_p80_h'), lang)} للسبيك؛ ≤ {fc.get('parallel')} "
                      "بالتوازي، واحد لكل ريبو)", lang))
    return out
