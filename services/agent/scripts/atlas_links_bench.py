"""Atlas endpoint -> table link bench (synthetic, product-level).

Each case under tests/atlas_bench/links/<stack>/<case>/ is a tiny repo plus an
expected.json:
    {"links": [[METHOD, path, table, "read"|"write"], ...],
     "none":  [[METHOD, path], ...]}          # endpoints that must carry NO link
Routes come from atlas.routes.resolve_repo, links from atlas.links.resolve_links.
Gate per stack (aggregated over its cases): recall >= 0.90, precision >= 0.95.
Customer repos are never fixtures.

    python scripts/atlas_links_bench.py [--verbose]
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))

from atlas.links import norm_table, resolve_links  # noqa: E402
from atlas.routes import resolve_repo, route_key  # noqa: E402

BENCH_DIR = _HERE.parent / "tests" / "atlas_bench" / "links"
RECALL_GATE = 0.90
PRECISION_GATE = 0.95


def load_case(case_dir: Path) -> tuple[dict, dict]:
    files = {}
    for p in case_dir.rglob("*"):
        if p.is_file() and p.name != "expected.json":
            files[p.relative_to(case_dir).as_posix()] = p.read_text(encoding="utf-8")
    expected = json.loads((case_dir / "expected.json").read_text(encoding="utf-8"))
    return files, expected


def _k(method: str, path: str) -> tuple:
    m, p = route_key(method, path)
    return (m, p)


def run_case(files: dict, expected: dict) -> dict:
    routes = resolve_repo(files)
    links = resolve_links(files, routes)
    got = set()
    detail = {}
    for r, el in zip(routes, links):
        k = _k(r.method, r.path)
        detail.setdefault(" ".join(k), {"status": el.status, "reason": el.reason})
        for a in el.accesses:
            got.add(k + (norm_table(a.table), a.op))
    truth = {_k(m, p) + (norm_table(t), op) for m, p, t, op in expected.get("links", [])}
    route_keys = {_k(r.method, r.path) for r in routes}
    missing_routes = sorted({" ".join(t[:2]) for t in truth if t[:2] not in route_keys})
    none_keys = {_k(m, p) for m, p in expected.get("none", [])}
    tp = truth & got
    fp = got - truth
    fn = truth - got
    return {"tp": len(tp), "fp": len(fp), "fn": len(fn), "missing": sorted(fn), "extra": sorted(fp),
            "none_violations": sorted(x for x in got if x[:2] in none_keys),
            "missing_routes": missing_routes, "detail": detail}


def run(bench_dir: Path = BENCH_DIR) -> dict:
    stacks: dict[str, dict] = {}
    for stack_dir in sorted(p for p in bench_dir.iterdir() if p.is_dir()):
        tp = fp = fn = 0
        cases = {}
        for case_dir in sorted(p for p in stack_dir.iterdir() if p.is_dir()):
            files, expected = load_case(case_dir)
            res = run_case(files, expected)
            tp += res["tp"]
            fp += res["fp"]
            fn += res["fn"]
            cases[case_dir.name] = res
        stacks[stack_dir.name] = {
            "recall": tp / (tp + fn) if (tp + fn) else 1.0,
            "precision": tp / (tp + fp) if (tp + fp) else 1.0,
            "expected": tp + fn, "produced": tp + fp, "cases": cases,
        }
    return stacks


def gate(stacks: dict) -> list[str]:
    fails = []
    for name, s in stacks.items():
        if s["recall"] < RECALL_GATE:
            fails.append(f"{name}: recall {s['recall']:.3f} < {RECALL_GATE}")
        if s["precision"] < PRECISION_GATE:
            fails.append(f"{name}: precision {s['precision']:.3f} < {PRECISION_GATE}")
        for cn, c in s["cases"].items():
            if c["missing_routes"]:
                fails.append(f"{name}/{cn}: routes not resolved {c['missing_routes']}")
    return fails


def main() -> int:
    verbose = "--verbose" in sys.argv or os.getenv("VERBOSE")
    stacks = run()
    for name, s in stacks.items():
        print(f"{name:12s} recall={s['recall']:.3f} precision={s['precision']:.3f} "
              f"expected={s['expected']} produced={s['produced']}")
        if verbose:
            for cn, c in s["cases"].items():
                if c["missing"] or c["extra"] or c["missing_routes"]:
                    print(f"   {cn}: missing={c['missing']} extra={c['extra']} routes_missing={c['missing_routes']}")
                    for k, d in c["detail"].items():
                        print(f"      {k}: {d}")
    fails = gate(stacks)
    for f in fails:
        print("FAIL", f)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
