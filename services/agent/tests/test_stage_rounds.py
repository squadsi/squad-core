"""Tests for v2/stage_rounds.py — the ops-tunable per-stage round caps.

Two guarantees:
  1. Behaviour: defaults == historical constants (no flag → no change),
     overrides apply and clamp, unknown stages return None.
  2. Source-pins: the hot loops READ the resolver at call time, so a future
     refactor can't silently revert to an import-time constant (which would
     make the ops control a no-op).
"""
import importlib.util
import os
import sys
import types

import pytest


@pytest.fixture(autouse=True)
def _restore_real_flags_module():
    """`_load_stage_rounds` swaps sys.modules["flags"] for a stub so the module
    under test reads controlled values. Without restoring it, the stub LEAKS to
    every later test file whose production code does a call-time
    `from flags import get` (it resolves via sys.modules) — their monkeypatches
    hit the real module while the code reads the stub. Restore after each test."""
    real = sys.modules.get("flags")
    yield
    if real is not None:
        sys.modules["flags"] = real
    else:
        sys.modules.pop("flags", None)

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_stage_rounds(store):
    """Load v2/stage_rounds with a stubbed flags module backed by `store`."""
    flags = types.ModuleType("flags")

    def _get(key, tenant_id=None, user_id=None, default=None, parse_json=False):
        return store.get(key, default)

    flags.get = _get
    sys.modules["flags"] = flags
    spec = importlib.util.spec_from_file_location(
        "stage_rounds_under_test", os.path.join(HERE, "v2", "stage_rounds.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_defaults_match_historical_constants():
    sr = _load_stage_rounds({})
    # These MUST equal the pre-existing module constants, or a deploy with no
    # ops flag set would change agent behaviour.
    assert sr.get("planning") == 14
    assert sr.get("analysis") == 20
    assert sr.get("execution") == 40
    assert sr.get("discovery") == 100
    assert sr.get("deep_analysis") == 150
    assert sr.get("diagnosis") == 14
    assert sr.get("ask") == 120
    assert sr.get("feature_design") == 8
    assert sr.get("nope") is None


def test_override_applies_and_clamps():
    store = {}
    sr = _load_stage_rounds(store)
    store["max_rounds:planning"] = "6"
    assert sr.get("planning") == 6
    store["max_rounds:planning"] = "100000"   # runaway → clamped to stage max
    assert sr.get("planning") == sr.BOUNDS["planning"][1]
    store["max_rounds:planning"] = "0"        # disabled → clamped to stage min
    assert sr.get("planning") == sr.BOUNDS["planning"][0]
    store["max_rounds:planning"] = "not-a-number"
    assert sr.get("planning") == 14           # bad value falls back to default


def test_override_helper_returns_none_when_unset():
    store = {}
    sr = _load_stage_rounds(store)
    assert sr.override("execution") is None
    store["max_rounds:execution"] = "12"
    assert sr.override("execution") == 12


def test_legacy_env_is_the_default_when_no_flag(monkeypatch):
    monkeypatch.setenv("SQ_PLANNER_MAX_ROUNDS", "9")
    sr = _load_stage_rounds({})
    assert sr.get("planning") == 9  # legacy env honoured as the default
    # flag still wins over env
    sr2 = _load_stage_rounds({"max_rounds:planning": "5"})
    assert sr2.get("planning") == 5


def test_describe_lists_all_stages_including_clarification():
    sr = _load_stage_rounds({"max_rounds:execution": "12"})
    by = {r["stage"]: r for r in sr.describe()}
    assert {"planning", "analysis", "execution", "discovery", "deep_analysis",
            "diagnosis", "ask", "feature_design", "clarification"} <= set(by)
    assert by["execution"]["overridden"] is True and by["execution"]["effective"] == 12
    assert by["planning"]["overridden"] is False


# ── Source-pins: the hot loops must read the resolver at CALL time ──────────

def _src(path):
    with open(os.path.join(HERE, path), encoding="utf-8") as f:
        return f.read()


def test_hot_loops_read_resolver_not_constant():
    # discovery / deep_analysis / qa: the round loop iterates over a call-time
    # value, and each defines the _max_rounds() resolver.
    for path, stage_hint in [
        ("v2/agents/discovery/agent.py", "discovery"),
        ("v2/agents/deep_analysis/agent.py", "deep_analysis"),
        ("v2/agents/qa/agent.py", "ask"),
    ]:
        s = _src(path)
        assert "def _max_rounds()" in s, f"{path} lost its _max_rounds() resolver"
        assert "range(_mr)" in s, f"{path} loop reverted to a constant (expected range(_mr))"
        assert "stage_rounds" in s, f"{path} no longer imports stage_rounds"
    # diagnosis iterates range(_max_rounds()) directly
    dg = _src("v2/agents/diagnosis/agent.py")
    assert "range(_max_rounds())" in dg
    # execution (claude_runner) reads the resolver into the while-loop bound
    cr = _src("claude_runner.py")
    assert "_execution_max_tool_rounds" in cr
    assert "while rounds < _max_tool_rounds" in cr
    # unified planning/analysis chokepoint routes through stage_rounds
    un = _src("v2/agents/unified.py")
    assert "stage_rounds" in un and "_stage_rounds.get(task_type)" in un
