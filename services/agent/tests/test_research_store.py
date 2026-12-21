"""Research store — pure payload builder (no DB needed)."""
from __future__ import annotations

import json

from v2.research.agent import ResearchOutcome
from v2.research.schema import Finding, ValidatedResearch
from v2.research.store import build_payload
from v2.research.trigger import TriggerDecision


def _outcome():
    v = ValidatedResearch(
        findings=[Finding("f1", "claim", "https://docs.aws.amazon.com/x", "quote",
                          "best_practice", source_date="2025-06")],
        recommended_approach="Use AWS CloudFront SaaS Manager",
        recommendation_valid=True, must_ask=False,
        crosses_threshold=[], dropped=[("f9", "freshness")])
    return ResearchOutcome(validated=v, queries=["aws certs limit"],
                           sources_fetched=["https://docs.aws.amazon.com/x"],
                           attempts=1, in_stack=True, notes="valid in-stack solution")


def test_build_payload_shapes_row():
    dec = TriggerDecision(knowledge_bound=True, source="domain", current_vendor="aws")
    p = build_payload("t1", "S-7GX373", dec, _outcome(), "shadow")
    assert p["tenant_id"] == "t1" and p["spec_ref"] == "S-7GX373" and p["mode"] == "shadow"
    assert p["knowledge_bound"] is True and p["trigger_source"] == "domain"
    assert p["current_vendor"] == "aws" and p["in_stack"] is True
    assert p["recommendation_valid"] is True and p["must_ask"] is False
    assert p["attempts"] == 1


def test_build_payload_json_columns_roundtrip():
    dec = TriggerDecision(knowledge_bound=True, source="both", current_vendor="aws")
    p = build_payload("t1", "S-1", dec, _outcome(), "shadow")
    findings = json.loads(p["findings"])
    assert findings[0]["id"] == "f1" and findings[0]["source_url"].endswith("/x")
    assert json.loads(p["queries"]) == ["aws certs limit"]
    assert json.loads(p["sources"]) == ["https://docs.aws.amazon.com/x"]
    assert json.loads(p["dropped"]) == [["f9", "freshness"]]
    assert json.loads(p["crosses_threshold"]) == []


def test_build_payload_handles_fail_closed():
    v = ValidatedResearch(recommendation_valid=False, recommended_approach=None,
                          must_ask=True, crosses_threshold=["new_vendor"])
    out = ResearchOutcome(validated=v, attempts=2, in_stack=False, notes="proposal")
    p = build_payload("t", "S", TriggerDecision(knowledge_bound=True, source="domain"),
                      out, "shadow")
    assert p["recommendation_valid"] is False and p["recommended_approach"] is None
    assert p["must_ask"] is True and json.loads(p["crosses_threshold"]) == ["new_vendor"]
