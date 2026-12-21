"""Tests for the write-set disjointness shadow (A+++ 3.1 Phase S).

Pins the measurement semantics the parallel-todos go/no-go decision rests
on: write sets come from ACTUAL executed diffs (project_id + path), cross-
project same-named files never collide, only consecutive disjoint pairs
count as parallelizable, diff-less todos join no pairs, and the finalize
hook can never raise.

Runnable:
  - pytest services/agent/tests/test_todo_disjointness.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from v2.orchestration import todo_disjointness as td  # noqa: E402


def _todo(tid, *milestones):
    return {"todo_id": tid,
            "milestones": [{"project_id": p, "files_changed": fs}
                           for p, fs in milestones]}


# ── analyze (pure) ───────────────────────────────────────────────────────


def test_fewer_than_two_diffed_todos_is_none():
    assert td.analyze([]) is None
    assert td.analyze([_todo("t1", ("p1", ["a.py"]))]) is None
    # second todo produced no diff → still nothing to decide
    assert td.analyze([_todo("t1", ("p1", ["a.py"])), _todo("t2")]) is None


def test_disjoint_consecutive_pair_is_parallelizable():
    r = td.analyze([
        _todo("t1", ("p1", ["api/a.py"])),
        _todo("t2", ("p1", ["web/b.ts"])),
    ])
    assert r["pairs_total"] == 1 and r["disjoint_pairs"] == 1
    assert r["consecutive_disjoint_pairs"] == 1
    assert r["parallelizable"] is True


def test_overlapping_pair_is_not_parallelizable_and_names_the_files():
    r = td.analyze([
        _todo("t1", ("p1", ["api/a.py", "api/shared.py"])),
        _todo("t2", ("p1", ["api/shared.py"])),
    ])
    assert r["overlap_pairs"] == 1 and r["disjoint_pairs"] == 0
    assert r["parallelizable"] is False
    assert r["overlap_examples"][0]["shared_files"] == ["api/shared.py"]


def test_same_path_in_different_projects_never_collides():
    r = td.analyze([
        _todo("t1", ("api", ["src/config.ts"])),
        _todo("t2", ("web", ["src/config.ts"])),
    ])
    assert r["disjoint_pairs"] == 1 and r["overlap_pairs"] == 0


def test_only_consecutive_disjointness_grants_parallelizable():
    # t1↔t3 disjoint but NOT adjacent; both adjacent pairs overlap.
    r = td.analyze([
        _todo("t1", ("p1", ["a.py", "mid.py"])),
        _todo("t2", ("p1", ["mid.py", "z.py"])),
        _todo("t3", ("p1", ["z.py", "b.py"])),
    ])
    assert r["disjoint_pairs"] == 1          # t1↔t3
    assert r["consecutive_disjoint_pairs"] == 0
    assert r["parallelizable"] is False


def test_diffless_todo_counted_but_joins_no_pairs():
    r = td.analyze([
        _todo("t1", ("p1", ["a.py"])),
        _todo("t2"),                          # no_diff
        _todo("t3", ("p1", ["b.py"])),
    ])
    assert r["todos_total"] == 3 and r["todos_with_files"] == 2
    assert r["pairs_total"] == 1 and r["parallelizable"] is True


def test_path_normalization_dedupes_dot_slash_and_blanks():
    r = td.analyze([
        _todo("t1", ("p1", ["./api/a.py", "", "  "])),
        _todo("t2", ("p1", ["api/a.py"])),
    ])
    assert r["overlap_pairs"] == 1            # ./api/a.py == api/a.py


# ── log_for_spec chokepoint ──────────────────────────────────────────────


def test_payload_carries_spec_and_tenant():
    p = td.log_for_spec("spec9", "t-acme", [
        _todo("t1", ("p1", ["a.py"])),
        _todo("t2", ("p1", ["b.py"])),
    ])
    assert p["spec_id"] == "spec9" and p["tenant_id"] == "t-acme"
    assert p["parallelizable"] is True


def test_never_raises_into_finalize(monkeypatch):
    monkeypatch.setattr(td, "analyze",
                        lambda c: (_ for _ in ()).throw(RuntimeError("boom")))
    assert td.log_for_spec("spec9", "t", [{}]) is None  # swallowed + logged


# ── wiring invariant ─────────────────────────────────────────────────────


def test_terminal_chokepoint_calls_the_shadow():
    """2026-07-22 fix: the hook lives in update_spec's terminal transition —
    the CRUD chokepoint every completing path crosses (the old finalize-body
    hook missed real completion paths; 0 events in 7 days). Pinned as source
    invariants, not line numbers."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    spec_src = open(os.path.join(root, "v2/spec.py"), encoding="utf-8").read()
    assert "todo_disjointness import" in spec_src
    assert "log_for_spec_id" in spec_src
    # The old single-path hook must stay dead (double-logging guard).
    body = open(os.path.join(root, "v2/orchestration/spec_pipeline_v2.py"),
                encoding="utf-8").read()
    assert "todo_disjointness import log_for_spec" not in body


def test_self_loading_variant_never_raises(monkeypatch):
    monkeypatch.setattr(td, "log_for_spec",
                        lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    # db import will also fail in the test env — either way: None, no raise.
    assert td.log_for_spec_id("spec_x") is None
