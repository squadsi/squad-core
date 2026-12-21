"""Contract-engine benchmark as a CI test (phase 0: record, never fail on numbers).

Runs `scripts/contract_bench.py` over the synthetic fixtures in
`tests/contract_bench/fixtures/` through the real finalize entry points and
records precision / recall / grey-rate. Phase 0 only asserts the harness runs
every case end-to-end without crashing; thresholds are added in later phases.
"""
from __future__ import annotations

import importlib.util
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
BENCH_DIR = os.path.join(HERE, "contract_bench")
BASELINE = os.path.join(BENCH_DIR, "baseline.json")


def _bench():
    p = os.path.join(os.path.dirname(HERE), "scripts", "contract_bench.py")
    spec = importlib.util.spec_from_file_location("contract_bench", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_contract_bench_runs_every_case_and_records_numbers(capsys):
    mod = _bench()
    rep = mod.run_bench()
    rows = rep["rows"]
    assert len(rows) >= 50
    assert not [r["id"] for r in rows if r["error"]], "bench harness crashed on a case"
    labels = {r["expected"] for r in rows}
    assert labels == {"MATCH", "DRIFT", "UNKNOWN"}
    s = rep["summary"]
    for k in ("red_precision", "red_recall", "grey_rate"):
        assert k in s["overall"]
    with capsys.disabled():
        print("\n[contract-bench]", json.dumps(s["overall"], sort_keys=True),
              "python_route_recall=", s["python_route_recall"])


def test_fixture_labels_are_well_formed():
    mod = _bench()
    for c in mod.load_cases():
        assert c["expected"] in ("MATCH", "DRIFT", "UNKNOWN"), c["id"]
        if c["expected"] == "DRIFT":
            assert c["kind"] in mod.DRIFT_KINDS, c["id"]
        else:
            assert not c["kind"], c["id"]
        assert c["files"]["producer"] and c["files"]["consumer"], c["id"]


def test_baseline_file_is_present_and_parseable():
    with open(BASELINE, encoding="utf-8") as fh:
        base = json.load(fh)
    assert "phase0" in base
