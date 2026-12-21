"""Dual trigger — domain (primary, confidence-independent) + draft-uncertainty."""
from __future__ import annotations

from v2.research.trigger import (
    classify_request,
    decide,
    detect_current_vendor,
    draft_is_uncertain,
)


def test_confident_no_footprint_saml_fires_on_domain():
    # confident draft, no question, no number — domain signal still fires (the fix)
    d = decide("Add SAML SSO login for enterprise customers",
               draft={"confidence": 0.95, "reasoning": "straightforward"})
    assert d.knowledge_bound and d.source == "domain"
    assert "saml" in d.domains.get("standard", [])


def test_keyset_pagination_algorithm_fires():
    d = decide("our pagination returns duplicate rows under concurrent writes")
    assert d.knowledge_bound and "pagination" in d.domains.get("algorithm", [])


def test_aws_quota_fires_and_detects_vendor():
    d = decide("We hit the ALB certificate limit, need >100 AWS custom domains")
    assert d.knowledge_bound
    assert "aws" in d.domains.get("vendor", []) or "alb" in d.domains.get("vendor", [])
    assert d.current_vendor == "aws"
    assert d.seed_questions and len(d.seed_questions) <= 3


def test_plain_request_does_not_fire():
    d = decide("Change the signup button color to blue")
    assert not d.knowledge_bound and d.source == "none"


def test_draft_architecture_question_fires_even_if_request_bland():
    d = decide("make it scale", draft={"confidence": 0.9,
               "reasoning": "Which architecture do you prefer for this?"})
    assert d.knowledge_bound and d.source in ("draft", "both")


def test_low_confidence_plus_external_term_fires():
    assert draft_is_uncertain({"confidence": 0.4, "intent": "integrate Stripe payments"})
    assert not draft_is_uncertain({"confidence": 0.4, "intent": "rename a label"})
    assert not draft_is_uncertain({"confidence": 0.95, "intent": "integrate Stripe payments"})


def test_detect_current_vendor():
    assert detect_current_vendor(repo_hosts=["api.aws.amazon.com"]) == "aws"
    assert detect_current_vendor("we use Stripe for billing") == "stripe"
    assert detect_current_vendor("a plain app") is None


def test_classify_request_buckets():
    c = classify_request("add OAuth2 login with AWS Cognito and cursor pagination")
    assert "oauth2" in c["standard"] and "aws" in c["vendor"]
    assert "cursor pagination" in c["algorithm"] or "pagination" in c["algorithm"]
