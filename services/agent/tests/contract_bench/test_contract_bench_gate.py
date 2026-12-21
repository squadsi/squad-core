"""OWNER GATE (2026-10-22, contract-engine P2) — a FAILING CI test.

Deploy only when the contract bench shows, on BOTH the original 54-case P0 set
and the extended P2 set:
    RED recall    >= 0.86
    RED precision >= 0.95
    grey rate     <= 0.10

Recall must come from real detection: the original fixtures' labels are frozen
below (a relabel or a deleted case fails this test), and the original set must
still hold exactly 54 cases.
"""
from __future__ import annotations

import importlib.util
import json
import os

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.dirname(os.path.dirname(HERE))
ORIGINAL = os.path.join(HERE, "fixtures")
EXTENDED = os.path.join(HERE, "fixtures_ext")
GREY_SET = os.path.join(HERE, "fixtures_grey")      # P2b: real-world GREY root causes
GATE = {"red_recall": 0.86, "red_precision": 0.95, "grey_rate": 0.10}


def _bench():
    spec = importlib.util.spec_from_file_location(
        "contract_bench_gate", os.path.join(AGENT, "scripts", "contract_bench.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_CACHE: dict = {}


def _report(fixtures: str) -> dict:
    if fixtures not in _CACHE:
        _CACHE[fixtures] = _bench().run_bench(fixtures)
    return _CACHE[fixtures]


@pytest.mark.parametrize("name,fixtures", [("original-54", ORIGINAL), ("extended-p2", EXTENDED),
                                           ("grey-p2b", GREY_SET)])
def test_owner_gate_recall_precision_grey(name, fixtures):
    rep = _report(fixtures)
    o = rep["summary"]["overall"]
    missed = [f"{r['id']}({r['kind']}->{r['outcome']})" for r in rep["rows"]
              if r["expected"] == "DRIFT" and r["outcome"] != "RED"]
    false_red = [r["id"] for r in rep["rows"] if r["outcome"] == "RED" and r["expected"] != "DRIFT"]
    msg = f"{name}: {json.dumps(o, sort_keys=True)} missed={missed} false_red={false_red}"
    assert not [r["id"] for r in rep["rows"] if r["error"]], msg
    assert o["red_recall"] is not None and o["red_recall"] >= GATE["red_recall"], msg
    assert o["red_precision"] is not None and o["red_precision"] >= GATE["red_precision"], msg
    assert o["grey_rate"] is not None and o["grey_rate"] <= GATE["grey_rate"], msg


def test_original_set_is_intact_and_labels_frozen():
    with open(os.path.join(HERE, "baseline.json"), encoding="utf-8") as fh:
        frozen = json.load(fh)["labels_original"]
    cases = _bench().load_cases(ORIGINAL)
    assert len(cases) == 54
    got = {c["id"]: [c["expected"], c.get("kind") or ""] for c in cases}
    assert got == frozen, "original bench fixtures were relabelled / removed"


def test_grey_set_is_well_formed():
    """P2b set: one case per prod-replay GREY root cause (synthetic, never
    customer code); a party may deliver no diff when its route lives in
    `producer_repo/` or another spec party (`parties`) built it."""
    mod = _bench()
    cases = mod.load_cases(GREY_SET)
    assert len(cases) >= 20
    others = {c["id"] for c in mod.load_cases(ORIGINAL)} | {c["id"] for c in mod.load_cases(EXTENDED)}
    assert not {c["id"] for c in cases} & others
    for c in cases:
        assert c["expected"] in ("MATCH", "DRIFT", "UNKNOWN"), c["id"]
        assert (c["kind"] in mod.DRIFT_KINDS) if c["expected"] == "DRIFT" else not c["kind"], c["id"]
        assert c["files"]["consumer"], c["id"]
        assert c["files"]["producer"] or c["files"]["producer_repo"] or c.get("parties"), c["id"]


def test_extended_set_is_well_formed():
    mod = _bench()
    cases = mod.load_cases(EXTENDED)
    assert len(cases) >= 25
    ids = {c["id"] for c in cases}
    assert not ids & {c["id"] for c in mod.load_cases(ORIGINAL)}
    for c in cases:
        assert c["expected"] in ("MATCH", "DRIFT", "UNKNOWN"), c["id"]
        assert (c["kind"] in mod.DRIFT_KINDS) if c["expected"] == "DRIFT" else not c["kind"], c["id"]
        assert c["files"]["producer"] and c["files"]["consumer"], c["id"]
