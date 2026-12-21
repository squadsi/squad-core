"""P0-12 benchmark harness: the report (JSON -> markdown) and the task set are well-formed."""
from __future__ import annotations

import importlib.util
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[3]


def _report():
    spec = importlib.util.spec_from_file_location("bench_report", ROOT / "scripts" / "bench" / "report.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ROWS = [
    {"model": "mock_local/mock-model", "task": "health_endpoint", "status": "pass", "verdict": "verified",
     "check": "pass", "seconds": 60.0, "input_tokens": 1000, "output_tokens": 200, "cost_usd": 0.0},
    {"model": "mock_local/mock-model", "task": "fizzbuzz_function", "status": "skipped", "verdict": "none",
     "check": "not_run", "seconds": None, "input_tokens": 0, "output_tokens": 0, "cost_usd": None},
    {"model": "deepseek_direct/deepseek-v4-flash", "task": "health_endpoint", "status": "fail",
     "verdict": "unverified", "check": "fail", "seconds": 120.0, "input_tokens": 2_000_000,
     "output_tokens": 1_000_000, "cost_usd": 0.56},
]


def test_list_price_from_prices_json():
    r = _report()
    prices = json.loads((ROOT / "services/agent/model_presets/prices.json").read_text())
    assert r.list_price_usd(prices, "deepseek_direct/deepseek-v4-flash", 1_000_000, 1_000_000) == 0.42
    assert r.list_price_usd(prices, "nobody/unpriced", 10, 10) is None


def test_summary_counts_and_cost():
    s = {m["model"]: m for m in _report().summarize(ROWS)}
    mock = s["mock_local/mock-model"]
    assert (mock["ran"], mock["passed"], mock["verified"], mock["skipped"]) == (1, 1, 1, 1)
    assert mock["median_seconds"] == 60.0 and mock["tokens"] == 1200 and mock["cost"] == 0.0
    ds = s["deepseek_direct/deepseek-v4-flash"]
    assert (ds["ran"], ds["passed"]) == (1, 0) and ds["cost"] == 0.56


def test_markdown_has_both_tables():
    md = _report().markdown({"meta": {"date": "2026-12-21", "note": "mock"}, "rows": ROWS})
    assert "| Model | Ran | Passed | Verified |" in md
    assert "| mock_local/mock-model | health_endpoint | pass | verified | pass |" in md
    assert md.count("\n|") >= 7


def test_task_set_shape():
    data = json.loads((ROOT / "scripts" / "bench" / "tasks.json").read_text())
    ids = [t["id"] for t in data["tasks"]]
    assert len(ids) == len(set(ids)) >= 3
    for t in data["tasks"]:
        assert t["request"] and t["files"] and t["check"], t["id"]
        if t.get("mock_scenario"):
            assert (ROOT / "scripts" / "dev" / "scenarios" / f"{t['mock_scenario']}.json").exists()


def test_runner_refuses_paid_models_without_opt_in():
    sh = (ROOT / "scripts" / "bench" / "run_bench.sh").read_text()
    drv = (ROOT / "scripts" / "bench" / "bench_driver.py").read_text()
    assert "SQ_BENCH_ALLOW_PAID" in sh and "SQ_BENCH_ALLOW_PAID" in drv
