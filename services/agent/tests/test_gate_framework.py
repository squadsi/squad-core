"""Unified spec-validation gate framework (2026-06-17).

The framework (v2/validators/gate.py) gives every spec-validation check ONE
shared Violation contract + ONE reconciler (decide) + a per-code enforcement
policy (shadow|warn|strict), replacing the ~70 ad-hoc gates' 4 result shapes
and 3 severity philosophies. These tests pin the decision logic that the
whole migration depends on.
"""
from __future__ import annotations

import pytest

from v2.validators import Violation, decide, enforcement_for, summarize


def _v(code, severity="block", idx=None):
    return Violation(code=code, severity=severity, message=f"{code} msg", todo_idx=idx)


# ── enforcement resolution ───────────────────────────────────────────

def test_structural_codes_are_strict():
    assert enforcement_for("spec_not_dict") == "strict"
    assert enforcement_for("contract_schema_invalid") == "strict"


def test_coverage_codes_are_strict():
    assert enforcement_for("AFFECTED_PROJECT_DROPPED") == "strict"
    assert enforcement_for("INVENTORY_GAPS_WITH_ZERO_TODOS") == "strict"


def test_keyword_gates_are_warn_not_strict():
    # the proven false-positive engines must NOT hard-fail
    assert enforcement_for("spec_decomposition_failed") == "warn"


def test_next_binary_allowlists_are_warn():
    for code in ("contract_unknown_type", "contract_unknown_status",
                 "contract_unknown_method", "contract_nonstandard_path"):
        assert enforcement_for(code) == "warn", code


def test_verifier_codes_are_shadow():
    assert enforcement_for("contract_divergence") == "shadow"
    assert enforcement_for("contract_not_locked") == "shadow"


def test_unknown_code_defaults_to_warn():
    assert enforcement_for("some_brand_new_code") == "warn"


def test_per_code_env_override(monkeypatch):
    monkeypatch.setenv("SQ_GATE_SPEC_DECOMPOSITION_FAILED", "strict")
    assert enforcement_for("spec_decomposition_failed") == "strict"
    monkeypatch.setenv("SQ_GATE_AFFECTED_PROJECT_DROPPED", "shadow")
    assert enforcement_for("AFFECTED_PROJECT_DROPPED") == "shadow"


def test_global_shadow_panic_switch(monkeypatch):
    monkeypatch.setenv("SQ_GATE_MODE", "shadow")
    # even a strict code goes shadow under the global switch
    assert enforcement_for("spec_not_dict") == "shadow"
    assert enforcement_for("AFFECTED_PROJECT_DROPPED") == "shadow"


# ── decide() reconciliation ──────────────────────────────────────────

def test_strict_block_fails_the_spec():
    d = decide([_v("AFFECTED_PROJECT_DROPPED", "block")])
    assert d.ship is False
    assert len(d.blocking) == 1
    assert "AFFECTED_PROJECT_DROPPED" in d.reason


def test_warn_enforced_block_does_not_fail():
    # decomposition is block-severity but warn-enforced → surfaced, ships
    d = decide([_v("spec_decomposition_failed", "block")])
    assert d.ship is True
    assert len(d.warned) == 1
    assert not d.blocking


def test_shadow_block_is_invisible_to_decision():
    d = decide([_v("contract_divergence", "block")])
    assert d.ship is True
    assert not d.blocking and not d.warned
    assert len(d.shadowed) == 1


def test_drop_severity_routes_todo_removal_not_failure():
    d = decide([_v("TODO_DUPLICATES_COMPLETE", "drop", idx=2)])
    assert d.ship is True
    assert d.dropped_todo_idxs == (2,)
    assert not d.blocking


def test_mixed_bag_reconciles_correctly():
    d = decide([
        _v("AFFECTED_PROJECT_DROPPED", "block"),    # strict block → fail
        _v("spec_decomposition_failed", "block"),   # warn block → warn
        _v("contract_divergence", "block"),         # shadow → hidden
        _v("TODO_DUPLICATES_COMPLETE", "drop", 1),  # drop → remove todo 1
        _v("some_advisory", "warn"),                # warn sev → warn
    ])
    assert d.ship is False                       # the strict block sinks it
    assert {v.code for v in d.blocking} == {"AFFECTED_PROJECT_DROPPED"}
    assert {v.code for v in d.warned} == {"spec_decomposition_failed", "some_advisory"}
    assert {v.code for v in d.shadowed} == {"contract_divergence"}
    assert d.dropped_todo_idxs == (1,)


def test_empty_violations_ships():
    d = decide([])
    assert d.ship is True
    assert d.reason == ""


def test_summarize_shape():
    s = summarize([
        _v("AFFECTED_PROJECT_DROPPED", "block"),
        _v("spec_decomposition_failed", "block"),
        _v("contract_divergence", "block"),
    ])
    assert s["total"] == 3
    assert s["severities"]["block"] == 3
    assert s["enforcement"]["strict"] == 1
    assert s["enforcement"]["warn"] == 1
    assert s["enforcement"]["shadow"] == 1
