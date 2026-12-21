#!/usr/bin/env python3
"""P0-12 benchmark: results JSON -> markdown table (pure stdlib; also imported by tests).

    python3 scripts/bench/report.py results.json > results.md

Row fields (bench_driver.py): model, task, status (pass | fail | skipped | error), pr_url, verdict
(verified | unverified | none), seconds, input_tokens, output_tokens, cost_usd (list price from
model_presets/prices.json; null when the model has no published price), check (the independent check
on the PR head: pass | fail | not_run), note.
"""
from __future__ import annotations

import json
import sys
from typing import Any


def list_price_usd(prices: dict, model_ref: str, input_tokens: int, output_tokens: int) -> float | None:
    """USD at the public list price (per 1M tokens) or None when the model has no price row."""
    row = (prices.get("prices") or {}).get(model_ref) if isinstance(prices, dict) else None
    if not isinstance(row, dict) or row.get("input") is None or row.get("output") is None:
        return None
    return round((input_tokens * float(row["input"]) + output_tokens * float(row["output"])) / 1_000_000, 6)


def summarize(rows: list) -> list:
    """One summary row per model: ran / passed / verified / median seconds / tokens / cost."""
    out: dict = {}
    for r in rows:
        m = out.setdefault(r.get("model", "?"), {"model": r.get("model", "?"), "ran": 0, "passed": 0, "verified": 0,
                                                  "skipped": 0, "seconds": [], "tokens": 0, "cost": 0.0,
                                                  "cost_known": True})
        if r.get("status") == "skipped":
            m["skipped"] += 1
            continue
        m["ran"] += 1
        m["passed"] += 1 if r.get("status") == "pass" else 0
        m["verified"] += 1 if r.get("verdict") == "verified" else 0
        if r.get("seconds") is not None:
            m["seconds"].append(float(r["seconds"]))
        m["tokens"] += int(r.get("input_tokens") or 0) + int(r.get("output_tokens") or 0)
        if r.get("cost_usd") is None:
            m["cost_known"] = False
        else:
            m["cost"] += float(r["cost_usd"])
    res = []
    for m in out.values():
        s = sorted(m["seconds"])
        med = (s[len(s) // 2] if len(s) % 2 else (s[len(s) // 2 - 1] + s[len(s) // 2]) / 2) if s else None
        res.append({**{k: v for k, v in m.items() if k not in ("seconds", "cost_known")},
                    "median_seconds": med, "cost": round(m["cost"], 6) if m["cost_known"] else None})
    return res


def _fmt(v: Any, nd: int = 0) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:.{nd}f}" if nd else f"{v:.0f}"
    return str(v)


def markdown(data: dict) -> str:
    rows = data.get("rows") or []
    meta = data.get("meta") or {}
    lines = [f"# Benchmark results ({meta.get('date', '')})", ""]
    if meta.get("note"):
        lines += [f"_{meta['note']}_", ""]
    lines += ["| Model | Ran | Passed | Verified | Skipped | Median s | Tokens | Cost (USD, list) |",
              "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for m in summarize(rows):
        cost = "—" if m["cost"] is None else f"{m['cost']:.4f}"
        lines.append(f"| {m['model']} | {m['ran']} | {m['passed']} | {m['verified']} | {m['skipped']} | "
                     f"{_fmt(m['median_seconds'])} | {m['tokens']} | {cost} |")
    lines += ["", "| Model | Task | Status | Verdict | Check | Seconds | In tok | Out tok | Cost | Note |",
              "|---|---|---|---|---|---:|---:|---:|---:|---|"]
    for r in rows:
        cost = "—" if r.get("cost_usd") is None else f"{float(r['cost_usd']):.4f}"
        lines.append(f"| {r.get('model')} | {r.get('task')} | {r.get('status')} | {r.get('verdict') or '—'} | "
                     f"{r.get('check') or '—'} | {_fmt(r.get('seconds'))} | {r.get('input_tokens') or 0} | "
                     f"{r.get('output_tokens') or 0} | {cost} | {str(r.get('note') or '')[:80]} |")
    return "\n".join(lines) + "\n"


def main(argv: list) -> int:
    if len(argv) != 2:
        print("usage: report.py results.json", file=sys.stderr)
        return 2
    with open(argv[1], encoding="utf-8") as fh:
        print(markdown(json.load(fh)), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
