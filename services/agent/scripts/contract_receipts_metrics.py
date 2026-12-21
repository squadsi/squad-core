#!/usr/bin/env python3
"""Contract-engine effectiveness from the receipts (P5.4) — READ-ONLY.

Reads pipeline_events kind='contract' (stage finalize / merge / revert) and
prints, for the last N days:
  * finalize verdicts (RED / GREY / GREEN), repair attempts, gate latency
    p50/p95, model cost inside the gate, Jev shadow answers;
  * merges by verdict: merged_with_red, merged before the producer PR;
  * the precision proxy: of the RED PRs that were merged, how many were later
    FIXED (reverted, or a later spec of the same tenant re-verified one of its
    RED endpoints as holding) vs NOT (no follow-up seen) — a RED that is real
    tends to get fixed; one nobody fixes is either ignored or a false RED.

Usage (inside the agent container / any host with DATABASE_URL):
    python scripts/contract_receipts_metrics.py [--days 30] [--json]
The connection is opened read-only (default_transaction_read_only=on,
statement_timeout=5s, autocommit).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter

Q_FINALIZE = """
SELECT spec_id, tenant_id, ts, ok, detail FROM pipeline_events
 WHERE kind = 'contract' AND stage = 'finalize' AND ts > now() - (%s || ' days')::interval
 ORDER BY ts"""
Q_MERGE = """
SELECT spec_id, tenant_id, ts, detail FROM pipeline_events
 WHERE kind = 'contract' AND stage = 'merge' AND ts > now() - (%s || ' days')::interval
 ORDER BY ts"""
Q_REVERT = """
SELECT ts, detail FROM pipeline_events
 WHERE kind = 'contract' AND stage = 'revert' AND ts > now() - (%s || ' days')::interval"""


def _pct(xs: list, p: float):
    xs = sorted(x for x in xs if isinstance(x, (int, float)))
    if not xs:
        return None
    return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))]


def compute(finalize: list, merges: list, reverts: list) -> dict:
    """Pure: rows → metrics. finalize/merges rows are dicts with
    spec_id, tenant_id, ts, detail (dict)."""
    verdicts = Counter()
    attempts, lat, cost, jev = [], [], [], Counter()
    for r in finalize:
        d = r.get("detail") or {}
        v = d.get("verdict") or ("holds" if r.get("ok") else "violated?")
        verdicts[v] += 1
        if d.get("attempts") is not None:
            attempts.append(int(d.get("attempts") or 0))
        if d.get("latency_ms") is not None:
            lat.append(d["latency_ms"])
        if d.get("model_cost_usd") is not None:
            cost.append(float(d["model_cost_usd"]))
        js = d.get("jev_shadow") or {}
        if js:
            jev[js.get("jev") or "none"] += 1
    by_verdict = Counter((m.get("detail") or {}).get("verdict") or "none" for m in merges)
    reverted = {str((x.get("detail") or {}).get("reverted_pr") or "").lower().rstrip("/") for x in reverts}
    red_merged = [m for m in merges if (m.get("detail") or {}).get("merged_with_red")]
    fixed, not_fixed = [], []
    for m in red_merged:
        d = m.get("detail") or {}
        url = str(d.get("pr") or "").lower().rstrip("/")
        eps = set(d.get("red_endpoints") or [])
        later_ok = any(
            f.get("tenant_id") == m.get("tenant_id") and str(f.get("ts")) > str(m.get("ts"))
            and (f.get("detail") or {}).get("verdict") == "holds"
            and eps & set((f.get("detail") or {}).get("endpoints") or [])
            for f in finalize)
        (fixed if (url in reverted or later_ok) else not_fixed).append(d.get("pr"))
    n_red = len(fixed) + len(not_fixed)
    return {
        "finalize": {"n": len(finalize), "verdicts": dict(verdicts),
                     "attempts_total": sum(attempts), "latency_ms_p50": _pct(lat, 0.5),
                     "latency_ms_p95": _pct(lat, 0.95), "model_cost_usd_total": round(sum(cost), 4),
                     "jev_shadow": dict(jev)},
        "merges": {"n": len(merges), "by_verdict": dict(by_verdict),
                   "merged_with_red": len(red_merged),
                   "merged_before_producer": sum(1 for m in merges
                                                 if (m.get("detail") or {}).get("merged_before_producer")),
                   "reverts_seen": len(reverted)},
        "precision_proxy": {"red_merged": n_red, "later_fixed": len(fixed), "not_fixed": len(not_fixed),
                            "fixed_ratio": round(len(fixed) / n_red, 3) if n_red else None,
                            "not_fixed_prs": not_fixed[:20]},
    }


def _rows(cur, q, days) -> list[dict]:
    cur.execute(q, (str(int(days)),))
    cols = [c[0] for c in cur.description]
    out = []
    for row in cur.fetchall():
        r = dict(zip(cols, row))
        if isinstance(r.get("detail"), str):
            r["detail"] = json.loads(r["detail"])
        out.append(r)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    import psycopg2
    conn = psycopg2.connect(os.environ["DATABASE_URL"], options=(
        "-c default_transaction_read_only=on -c statement_timeout=5000 -c lock_timeout=1000"))
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            m = compute(_rows(cur, Q_FINALIZE, a.days), _rows(cur, Q_MERGE, a.days),
                        _rows(cur, Q_REVERT, a.days))
    finally:
        conn.close()
    if a.json:
        print(json.dumps(m, indent=2, default=str))
        return 0
    f, g, p = m["finalize"], m["merges"], m["precision_proxy"]
    print(f"finalize receipts: {f['n']}  verdicts={f['verdicts']}  repair attempts={f['attempts_total']}  "
          f"latency p50/p95={f['latency_ms_p50']}/{f['latency_ms_p95']} ms  "
          f"gate model cost USD {f['model_cost_usd_total']}  jev shadow={f['jev_shadow']}")
    print(f"merges: {g['n']}  by verdict={g['by_verdict']}  merged with RED={g['merged_with_red']}  "
          f"merged before producer={g['merged_before_producer']}  reverts={g['reverts_seen']}")
    print(f"precision proxy: RED merged={p['red_merged']}  later fixed={p['later_fixed']}  "
          f"not fixed={p['not_fixed']}  fixed ratio={p['fixed_ratio']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
