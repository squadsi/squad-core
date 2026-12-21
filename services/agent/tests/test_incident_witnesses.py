"""test_incident_witnesses.py — the incident-witness ledger (harvest W2).

Idea harvested from ruvnet/ruflo's witness manifests (their best CI habit,
minus the forgeable crypto): every shipped incident fix registers a
load-bearing marker substring + a guard test in incident_witnesses.json.

- Marker vanishes  → this test names the incident → the fix was (probably
  unknowingly) removed. Move the marker consciously or restore the fix.
- Guard test stops defining tests → the fix is unguarded.
- Entry whose file is gone → dead ledger entry → also fails (honest both ways).
"""
from __future__ import annotations

import ast
import json
import pathlib

import pytest

pytestmark = pytest.mark.unit

ROOT = pathlib.Path(__file__).resolve().parent.parent
LEDGER = pathlib.Path(__file__).parent / "incident_witnesses.json"


def _witnesses() -> list[dict]:
    data = json.loads(LEDGER.read_text())
    ws = data.get("witnesses") or []
    assert ws, "empty witness ledger — the file exists but guards nothing"
    return ws


def test_every_marker_still_present():
    missing = []
    for w in _witnesses():
        path = (ROOT / w["file"]).resolve()
        if not path.exists():
            missing.append(f"[{w['date']} PR#{w['pr']}] file gone: {w['file']}")
            continue
        if w["marker_substring"] not in path.read_text():
            missing.append(
                f"[{w['date']} PR#{w['pr']}] marker vanished from {w['file']} — "
                f"incident: {w['incident']}"
            )
    assert not missing, (
        "INCIDENT WITNESS BROKEN — a shipped fix looks removed. Restore it, "
        "or move the marker consciously in this same PR:\n  "
        + "\n  ".join(missing)
    )


def test_every_guard_test_defines_tests():
    """The guard must be a real, collectible test module — a file that
    exists but defines zero test functions guards nothing."""
    broken = []
    for w in _witnesses():
        guard = w.get("guard_test")
        if guard is None:
            assert w.get("guard_note"), (
                f"PR#{w['pr']}: guard_test null requires a guard_note "
                "explaining why the marker check alone suffices"
            )
            continue
        path = ROOT / guard
        if not path.exists():
            broken.append(f"PR#{w['pr']}: guard test missing: {guard}")
            continue
        tree = ast.parse(path.read_text())
        n_tests = sum(
            1 for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_")
        )
        if n_tests == 0:
            broken.append(f"PR#{w['pr']}: {guard} defines ZERO test functions")
    assert not broken, "UNGUARDED INCIDENT FIXES:\n  " + "\n  ".join(broken)


def test_ledger_entries_are_complete():
    for w in _witnesses():
        for key in ("incident", "date", "pr", "file", "marker_substring"):
            assert w.get(key), f"witness entry missing '{key}': {w}"
