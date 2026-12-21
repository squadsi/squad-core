"""Stage-model presets — pure cores + no-DB guards (v2/stage_presets.py)."""
from __future__ import annotations

from v2 import stage_presets as P


def _r(stage, pri, model):
    return {"stage": stage, "priority": pri, "model_id": model}


def test_validate_rows_ok():
    assert P.validate_rows([_r("routing", 1, "m1"), _r("routing", 2, "m2")]) == []


def test_validate_rows_catches_bad():
    assert any("invalid stage" in e
               for e in P.validate_rows([_r("nope", 1, "m")]))
    assert any("priority" in e
               for e in P.validate_rows([_r("routing", 99, "m")]))
    assert any("empty model_id" in e
               for e in P.validate_rows([_r("routing", 1, "")]))
    assert any("duplicate" in e for e in P.validate_rows(
        [_r("routing", 1, "a"), _r("routing", 1, "b")]))
    assert any("empty" in e for e in P.validate_rows([]))


def test_summarize():
    s = P.summarize([_r("routing", 1, "a"), _r("routing", 2, "b"),
                     _r("analysis", 1, "c")])
    assert s == {"routing": {1: "a", 2: "b"}, "analysis": {1: "c"}}


def test_diff_changed_added_removed():
    current = [_r("routing", 1, "old"), _r("routing", 2, "drop")]
    preset = [_r("routing", 1, "new"), _r("analysis", 1, "fresh")]
    d = P.diff(current, preset)
    assert d["changed"] == ["routing:1 old → new"]
    assert d["added"] == ["analysis:1 → fresh"]
    assert any("routing:2" in r for r in d["removed"])


def test_db_ops_guard_empty_name_no_db():
    assert P.get_preset("") == []
    assert "error" in P.save_preset("")
    assert "error" in P.delete_preset("")
    assert "error" in P.apply_preset("")


def test_set_preset_rows_guards_no_db():
    # all short-circuit before any DB access
    assert "error" in P.set_preset_rows("", [_r("routing", 1, "m")])  # no name
    assert "error" in P.set_preset_rows("deep", [])                   # empty
    assert "error" in P.set_preset_rows("deep", [_r("nope", 1, "m")])  # bad stage
