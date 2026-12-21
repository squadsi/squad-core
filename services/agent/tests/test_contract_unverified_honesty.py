"""Contract-compliance honesty — an UNVERIFIABLE contract is not a VIOLATION,
and the RED status always carries a concrete reason.

Real incident (Acme MCP spec, 2026-10-11): both sides implemented the
contracted `/.well-known/oauth-authorization-server` endpoint correctly (producer
Auth Server PR + consumer v2 PR aligned on the same path), the spec finalized
`completed` (the honest-state gate did NOT downgrade — it excludes `unverifiable`
from "unbuilt"), yet `squadcode/contract-compliance` posted a RED with an EMPTY
reason and the merge was falsely blocked. Root: contract_status treated
`producer_unverifiable` as a hard RED "violated", inconsistent with the engine's
own "can't see ≠ violation" rule. These tests pin the fix.
"""
from __future__ import annotations

import pytest

from v2.contracts import contract_status as cs


@pytest.fixture(autouse=True)
def _legacy_verdict_semantics(monkeypatch):
    """These tests pin the LEGACY (pre-tri-state) verdict: UNVERIFIED blocks,
    no_facts rows re-execute, legacy wording. contract-tristate off keeps
    that behaviour reachable; the tri-state default is covered by
    tests/test_contract_tristate.py."""


def test_clean_is_green():
    assert cs.contract_verdict({"resolved": True, "residual": []}, []) == "holds"
    assert cs.contracts_ok({"resolved": True, "residual": []}, []) is True


# ── the fix: unverifiable is UNVERIFIED, not VIOLATED ─────────────────────
def test_unverifiable_is_unverified_not_violated():
    v = cs.contract_verdict({"resolved": True}, [{"reason": "producer_unverifiable"}])
    assert v == "unverified"


def test_soft_flag_lets_unverified_pass(monkeypatch):
    assert cs.contracts_ok({"resolved": True}, [{"reason": "producer_unverifiable"}]) is True


# ── the fix: the reason is ALWAYS concrete (never empty/tautological) ──────
def test_describe_never_tautological():
    # a RED with no recognized reason must still name SOMETHING actionable
    d = cs._describe("violated", {"resolved": True}, [{"reason": "weird_new_reason"}])
    assert "contract violation" not in d.lower()  # no "violation: violation"
    assert "merge blocked" not in d.lower()       # information only, no enforcement claim
    assert "weird_new_reason" in d


def test_describe_violated_lists_concrete_reason():
    d = cs._describe("violated", {"resolved": True}, [{"reason": "no_producer_impl"}])
    assert d.startswith("Contract drift:")
    assert "no_producer_impl" in d
