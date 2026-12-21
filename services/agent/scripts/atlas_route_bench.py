"""Atlas route-extraction bench (synthetic, product-level).

Each case under tests/atlas_bench/<stack>/<case>/ is a tiny repo plus an
expected.json {"routes": [[METHOD, path], ...]}. The resolver must reproduce the
expected route table. Gate per stack (aggregated over its cases):
recall >= 0.95 and precision >= 0.98. Customer repos are never fixtures.

    python scripts/atlas_route_bench.py [--verbose]
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))

from atlas.routes import compare, resolve_repo, route_key  # noqa: E402

BENCH_DIR = _HERE.parent / "tests" / "atlas_bench"
RECALL_GATE = 0.95
PRECISION_GATE = 0.98


def load_case(case_dir: Path) -> tuple[dict, list]:
    files = {}
    for p in case_dir.rglob("*"):
        if p.is_file() and p.name != "expected.json":
            files[p.relative_to(case_dir).as_posix()] = p.read_text(encoding="utf-8")
    expected = json.loads((case_dir / "expected.json").read_text(encoding="utf-8"))["routes"]
    return files, expected


def run(bench_dir: Path = BENCH_DIR) -> dict:
    stacks: dict[str, dict] = {}
    for stack_dir in sorted(p for p in bench_dir.iterdir() if p.is_dir() and p.name != "links"):
        tp = fp = fn = 0
        cases = {}
        for case_dir in sorted(p for p in stack_dir.iterdir() if p.is_dir()):
            files, expected = load_case(case_dir)
            got = resolve_repo(files)
            truth = {route_key(m, p) for m, p in expected}
            keys = {route_key(r.method, r.path) for r in got}
            res = compare(truth, keys)
            hit = res["truth"] - len(res["missing"])
            tp += hit
            fn += len(res["missing"])
            fp += len(res["extra"])
            cases[case_dir.name] = res
        # aggregate: recall over expected routes, precision over produced routes
        recall = tp / (tp + fn) if (tp + fn) else 1.0
        produced = sum(c["got"] for c in cases.values())
        good = produced - fp
        precision = good / produced if produced else 1.0
        stacks[stack_dir.name] = {"recall": recall, "precision": precision, "cases": cases,
                                  "expected": tp + fn, "produced": produced}
    return stacks


def gate(stacks: dict) -> list[str]:
    fails = []
    for name, s in stacks.items():
        if s["recall"] < RECALL_GATE:
            fails.append(f"{name}: recall {s['recall']:.3f} < {RECALL_GATE}")
        if s["precision"] < PRECISION_GATE:
            fails.append(f"{name}: precision {s['precision']:.3f} < {PRECISION_GATE}")
    return fails


def main() -> int:
    verbose = "--verbose" in sys.argv or os.getenv("VERBOSE")
    stacks = run()
    for name, s in stacks.items():
        print(f"{name:12s} recall={s['recall']:.3f} precision={s['precision']:.3f} "
              f"expected={s['expected']} produced={s['produced']}")
        if verbose:
            for cn, c in s["cases"].items():
                if c["missing"] or c["extra"]:
                    print(f"   {cn}: missing={c['missing']} extra={c['extra']}")
    fails = gate(stacks)
    for f in fails:
        print("FAIL", f)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
