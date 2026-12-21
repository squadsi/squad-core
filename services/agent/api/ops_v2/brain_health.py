"""api/ops_v2/brain_health.py — is Squad's code brain alive? (Atlas · graph · vibe)

One probe per subsystem, red / amber / green with the counts behind it, for the
Ops Infra › Indexing page and the Attention queue (2026-10-29, phase 8):

  atlas  — per repo: indexed commit vs the branch head (drift sweep), coverage
           (indexable files actually indexed), index failures (watchdog kill,
           atlas.failed, crash) in the last 6 h, writes (index passes) and reads
           (atlas tool calls + grounding injected into analyzer/planner/executor).
  graph  — per repo: stored code graph present and built at the indexed commit;
           build failures; reads (discovery localisation).
  vibe   — per project: CLAUDE.md built from the indexed commit (build stamp);
           injections into spec-gen / analysis / planner prompts.

RED = a customer-facing gap NOW: a merged commit not in the atlas > STALE_MIN,
an index pass killed/failed in 6 h, a subsystem with 0 reads/injections over
DEAD_H hours while specs ran, a stored graph/vibe built from an older commit
> STALE_MIN after the index moved. AMBER = will become red (coverage gap,
drift < STALE_MIN, unknown stamps, repos skipped as too big). Counts only.
"""
from __future__ import annotations

import os
import time
from typing import Any

from api.ops_v2 import _common as c

FAIL_PHASES = ("watchdog.killed", "atlas.failed", "repo.crashed", "clone.failed", "meta.stamp_failed")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)) or default)
    except ValueError:
        c.log.warning("brain_env_invalid", var=name)
        return default


def _worst(*xs: str) -> str:
    order = {"red": 0, "amber": 1, "green": 2}
    return min(xs or ("green",), key=lambda s: order.get(s, 3))


def shape(*, repos: list[dict], drift: dict, fails: list[dict], coverage: dict, metrics: list[dict],
          metrics14: list[dict], vibe: list[dict], graphs: dict, specs_dead_window: int,
          writes: dict, now: float, stale_min: int, dead_h: int,
          metrics_since: float | None = None, design: list[dict] | None = None,
          design_mode: str = "on") -> dict[str, Any]:
    """Pure: raw facts → {subsystems:{atlas,graph,vibe}, repos:[…]}."""
    dr = (drift or {}).get("repos") or {}
    # DEAD checks only once the counters have recorded for a full window (no false red right after deploy)
    warm = bool(metrics_since) and (now - float(metrics_since)) >= dead_h * 3600

    def m(rows, stage, ok=None):
        return sum(int(r.get("n") or 0) for r in rows
                   if r.get("stage") == stage and (ok is None or bool(r.get("ok")) == ok))

    atlas_reads = m(metrics, "atlas.read") + m(metrics, "atlas.inject", True)
    vibe_inj = m(metrics, "vibe.inject", True)
    graph_reads = m(metrics, "graph.read")
    out_repos, a_reasons, g_reasons = [], [], []
    a_status, g_status = "green", "green"
    behind_n = stale_n = cov_missing = graph_stale = graph_missing = graph_skipped = 0
    fail_by = {}
    for f in fails:
        fail_by.setdefault(f"{f.get('project_id')}/{f.get('repo_name')}", []).append(f.get("phase"))
    for r in repos:
        key = f"{r['project_id']}/{r['repo_name']}"
        d = dr.get(key) or {}
        behind_min = int((now - float(d["behind_since"])) / 60) if d.get("behind") and d.get("behind_since") else 0
        cov = coverage.get(key) or {}
        g = graphs.get(key) or {}
        idx_sha = (r.get("last_indexed_sha") or "")[:12]
        g_fresh = bool(g.get("exists")) and (g.get("sha") or "")[:12] == idx_sha
        status = "green"
        if d.get("behind"):
            behind_n += 1
            if behind_min >= stale_min:
                stale_n += 1
                status = "red"
            else:
                status = "amber"
        if fail_by.get(key):
            status = "red"
        if int(cov.get("missing") or 0) > 0:
            cov_missing += int(cov["missing"])
            status = _worst(status, "amber")
        if g.get("skipped") and (g.get("skipped_sha") or "")[:12] == idx_sha:
            graph_skipped += 1          # deliberately not built (too big / memory cap)
        elif not g.get("exists"):
            graph_missing += 1
        elif not g_fresh:
            graph_stale += 1
        out_repos.append({
            "project_id": r["project_id"], "project": r.get("name"), "repo": r["repo_name"],
            "tenant_id": r.get("tenant_id"), "branch": r.get("last_indexed_branch"),
            "indexed_sha": idx_sha[:8], "head_sha": (d.get("head") or "")[:8], "behind": bool(d.get("behind")),
            "behind_min": behind_min, "indexed_at": str(r.get("indexed_at") or "")[:19],
            "coverage": {k: cov.get(k) for k in ("indexable", "indexed", "missing")} if cov else None,
            "failures_6h": fail_by.get(key) or [], "graph": {"exists": bool(g.get("exists")), "fresh": g_fresh,
                                                                 "sha": (g.get("sha") or "")[:8]},
            "status": status})
        a_status = _worst(a_status, status)
    if stale_n:
        a_reasons.append(f"{stale_n} repo(s) behind their branch > {stale_min} min (merged code not in the atlas)")
    if fail_by:
        a_reasons.append(f"index failures in 6 h: {sum(len(v) for v in fail_by.values())} ({', '.join(sorted({p for v in fail_by.values() for p in v}))})")
    if behind_n and not stale_n:
        a_reasons.append(f"{behind_n} repo(s) re-indexing (behind < {stale_min} min)")
    if cov_missing:
        a_reasons.append(f"{cov_missing} indexable files not indexed yet (healing)")
    if not drift:
        a_status = _worst(a_status, "amber")
        a_reasons.append("no drift snapshot yet (atlas_drift_sweep runs every 15 min)")
    if warm and specs_dead_window > 0 and atlas_reads == 0:
        a_status = "red"
        a_reasons.append(f"DEAD: 0 atlas reads/injections in {dead_h} h while {specs_dead_window} spec(s) ran")
    # graph
    if graph_skipped:
        g_status = _worst(g_status, "amber")
        g_reasons.append(f"{graph_skipped} repo(s) too big for a graph within the memory cap")
    if graph_missing == len(repos) and repos:
        g_status = "red" if warm else "amber"   # first builds take hours after a deploy
        g_reasons.append("no stored code graph for any repo" + ("" if warm else " (first builds running)"))
    elif graph_missing or graph_stale:
        g_status = "amber"
        g_reasons.append(f"{graph_missing} repo(s) without a graph, {graph_stale} built from an older commit")
    gb_fail = m(metrics, "graph.build", False)
    if gb_fail:
        g_status = "red"
        g_reasons.append(f"{gb_fail} graph build failure(s) in 24 h")
    # vibe
    v_status, v_reasons = "green", []
    v_stale = [v for v in vibe if v.get("freshness") == "stale" and int(v.get("index_age_min") or 0) >= stale_min]
    v_unknown = [v for v in vibe if v.get("freshness") == "unknown"]
    if v_stale:
        v_status = "red"
        v_reasons.append(f"{len(v_stale)} project(s): CLAUDE.md built from an older commit than the atlas")
    if v_unknown:
        v_status = _worst(v_status, "amber")
        v_reasons.append(f"{len(v_unknown)} project(s) without a build stamp (regenerated on next index)")
    if warm and specs_dead_window > 0 and vibe_inj == 0:
        v_status = "red"
        v_reasons.append(f"DEAD: 0 vibe injections in {dead_h} h while {specs_dead_window} spec(s) ran")
    dsub = design_shape(design or [], metrics, metrics14, stale_min=stale_min, mode=design_mode)
    return {
        "generated_at": now, "stale_min": stale_min, "dead_h": dead_h, "counters_warm": warm,
        "subsystems": {
            "atlas": {"status": a_status, "reasons": a_reasons, "repos": len(repos), "behind": behind_n,
                      "stale": stale_n, "coverage_missing": cov_missing,
                      "writes_24h": writes.get("24h", 0), "writes_14d": writes.get("14d", 0),
                      "reads_24h": atlas_reads, "reads_14d": m(metrics14, "atlas.read") + m(metrics14, "atlas.inject", True),
                      "drift_checked_at": (drift or {}).get("checked_at")},
            "graph": {"status": g_status, "reasons": g_reasons, "repos": len(repos),
                      "fresh": len([r for r in out_repos if r["graph"]["fresh"]]), "missing": graph_missing,
                      "stale": graph_stale, "skipped": graph_skipped, "builds_24h": m(metrics, "graph.build", True),
                      "build_failures_24h": gb_fail, "reads_24h": graph_reads, "reads_14d": m(metrics14, "graph.read")},
            "vibe": {"status": v_status, "reasons": v_reasons, "projects": len(vibe),
                     "fresh": len([v for v in vibe if v.get("freshness") == "fresh"]), "stale": len(v_stale),
                     "unknown": len(v_unknown), "injections_24h": vibe_inj,
                     "injections_14d": m(metrics14, "vibe.inject", True)},
            "design": dsub,
        },
        "repos": out_repos,
        "vibe": vibe,
    }


def design_shape(rows: list[dict], metrics: list[dict], metrics14: list[dict], *, stale_min: int,
                 mode: str = "on") -> dict[str, Any]:
    """Pure: DESIGN.md per repo (front with a file / backend / not built yet / older commit)
    + injections (UI steps) and skips (backend / non-UI steps) from the brain counters."""
    def m(rs, stage, ok=None):
        return sum(int(r.get("n") or 0) for r in rs
                   if r.get("stage") == stage and (ok is None or bool(r.get("ok")) == ok))
    front = [r for r in rows if r.get("kind") == "front"]
    backend = [r for r in rows if r.get("kind") == "backend"]
    pending = [r for r in rows if r.get("kind") not in ("front", "backend")]
    stale = [r for r in front if r.get("freshness") == "stale" and int(r.get("index_age_min") or 0) >= stale_min]
    status, reasons = "green", []
    if mode == "off":
        reasons.append("design-md off")
    else:
        if pending:
            status = "amber"
            reasons.append(f"{len(pending)} repo(s) without a DESIGN.md verdict yet (design sweep every 10 min)")
        if stale:
            status = "amber"
            reasons.append(f"{len(stale)} DESIGN.md built from an older commit than the atlas")
        if m(metrics, "design.build", False):
            status = "amber"
            reasons.append(f"{m(metrics, 'design.build', False)} DESIGN.md build failure(s) in 24 h")
    return {"status": status, "reasons": reasons, "mode": mode, "front": len(front), "backend": len(backend),
            "pending": len(pending), "stale": len(stale), "builds_24h": m(metrics, "design.build", True),
            "injections_24h": m(metrics, "design.inject", True), "injections_14d": m(metrics14, "design.inject", True),
            "shadow_24h": m(metrics, "design.shadow"), "skips_24h": m(metrics, "design.skip"),
            "repos": [{k: r.get(k) for k in ("project_id", "repo", "kind", "sha", "freshness", "chars")} for r in rows]}


def _design_rows(repos: list[dict], by_pid: dict, now: float) -> list[dict]:
    from indexer import design_md, vibe_stamp  # noqa: PLC0415
    heads = {r["project_id"]: r.get("head") or "" for r in c.rows(
        "SELECT scope_id AS project_id, left(content, 300) AS head FROM workspace_files "
        "WHERE scope = 'project' AND file_name = 'DESIGN.md'", timeout_ms=8000)}
    out = []
    for r in repos:
        st = design_md.read_state(r["project_id"], r["repo_name"])
        kind = st.get("kind") or ("front" if heads.get(r["project_id"]) else "")
        fr = vibe_stamp.freshness(heads.get(r["project_id"]) or "", by_pid.get(r["project_id"]) or {})[0] \
            if kind == "front" else ""
        ia = r.get("indexed_at")
        out.append({"project_id": r["project_id"], "repo": r["repo_name"], "kind": kind,
                    "sha": (st.get("sha") or "")[:8], "freshness": fr, "chars": st.get("chars"),
                    "index_age_min": int((now - ia.timestamp()) / 60) if hasattr(ia, "timestamp") else 0})
    return out


def health() -> dict:
    from indexer import vibe_stamp  # noqa: PLC0415
    from job_queue.brain_sweeps import load_drift  # noqa: PLC0415
    from observability import brain_metrics  # noqa: PLC0415
    from v2 import graph_store  # noqa: PLC0415
    stale_min = _env_int("SQ_BRAIN_STALE_MIN", 120)
    dead_h = _env_int("SQ_BRAIN_DEAD_H", 24)
    repos = c.rows("SELECT p.id AS project_id, p.name, p.tenant_id, m.repo_name, m.last_indexed_sha, "
                   "m.last_indexed_branch, m.indexed_at FROM projects p JOIN index_meta m ON m.project_id = p.id "
                   "ORDER BY p.tenant_id, p.name", timeout_ms=8000)
    fails = c.rows("SELECT project_id, repo_name, phase FROM index_events WHERE ts > NOW() - INTERVAL '6 hours' "
                   "AND phase IN %s", (FAIL_PHASES,), timeout_ms=8000)
    cov_rows = c.rows("SELECT DISTINCT ON (project_id, repo_name) project_id, repo_name, details FROM index_events "
                      "WHERE phase = 'coverage.reconciled' AND ts > NOW() - INTERVAL '14 days' "
                      "ORDER BY project_id, repo_name, ts DESC", timeout_ms=8000)
    coverage = {f"{r['project_id']}/{r['repo_name']}": (r.get("details") or {}) for r in cov_rows}
    w = c.one("SELECT COUNT(*) FILTER (WHERE ts > NOW() - INTERVAL '24 hours') AS d1, COUNT(*) AS d14 "
              "FROM index_events WHERE phase IN ('project.complete', 'project.complete_with_errors') "
              "AND ts > NOW() - INTERVAL '14 days'", timeout_ms=8000) or {}
    specs = c.one("SELECT COUNT(*) AS n FROM specs WHERE created_at > NOW() - make_interval(hours => %s)",
                  (dead_h,), timeout_ms=5000) or {}
    vibe_rows = c.rows("SELECT w.scope_id AS project_id, left(w.content, 300) AS head FROM workspace_files w "
                       "WHERE w.scope = 'project' AND w.file_name = 'CLAUDE.md'", timeout_ms=8000)
    by_pid: dict = {}
    for r in repos:
        by_pid.setdefault(r["project_id"], {})[r["repo_name"]] = (r.get("last_indexed_sha") or "")[:8]
    idx_at = {r["project_id"]: r.get("indexed_at") for r in repos}
    now = time.time()
    vibe = []
    for v in vibe_rows:
        fr, note = vibe_stamp.freshness(v.get("head") or "", by_pid.get(v["project_id"]) or {})
        ia = idx_at.get(v["project_id"])
        age_min = int((now - ia.timestamp()) / 60) if hasattr(ia, "timestamp") else 0
        vibe.append({"project_id": v["project_id"], "freshness": fr, "note": note, "index_age_min": age_min})
    graphs = {f"{r['project_id']}/{r['repo_name']}": graph_store.info(r["project_id"], r["repo_name"]) for r in repos}
    m14 = brain_metrics.summary(24 * 14)
    firsts = [r["first_ts"].timestamp() for r in m14 if hasattr(r.get("first_ts"), "timestamp")]
    from indexer import design_md  # noqa: PLC0415
    try:
        design = _design_rows(repos, by_pid, now)
    except Exception as e:  # noqa: BLE001 — the card row only
        c.log.warning("brain_design_rows_failed", error=str(e)[:160])
        design = []
    return shape(repos=repos, drift=load_drift(), fails=fails, coverage=coverage,
                 design=design, design_mode=design_md.mode(),
                 metrics=brain_metrics.summary(24), metrics14=m14, vibe=vibe, metrics_since=min(firsts) if firsts else None,
                 graphs=graphs, specs_dead_window=int(specs.get("n") or 0),
                 writes={"24h": int(w.get("d1") or 0), "14d": int(w.get("d14") or 0)},
                 now=now, stale_min=stale_min, dead_h=dead_h)


def health_cached() -> dict:
    return c.cached("brain:health", 60, health)


def attention_items() -> list[dict]:
    """RED subsystems for the Attention queue."""
    h = health_cached()
    out = []
    for name, s in ((h or {}).get("subsystems") or {}).items():
        if s.get("status") == "red":
            out.append({"subsystem": name, "reasons": s.get("reasons") or [], **{k: v for k, v in s.items()
                                                                                 if isinstance(v, (int, float))}})
    return out
