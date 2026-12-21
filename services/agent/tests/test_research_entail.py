"""Entailment proxy (token overlap)."""
from __future__ import annotations

from v2.research.entail import heuristic_entail


def test_supported_claim():
    assert heuristic_entail(
        "AWS ACM has a default quota of 25 certificates, raisable via Service Quotas",
        "ACM default certificate quota is 25") is True


def test_unsupported_claim():
    assert heuristic_entail(
        "AWS ACM default quota is 25 certificates",
        "shard the load balancer listeners across many accounts") is False


def test_empty_claim_is_vacuously_true():
    assert heuristic_entail("anything", "") is True


def test_empty_support_with_real_claim_is_false():
    assert heuristic_entail("", "certificates per listener limit") is False
