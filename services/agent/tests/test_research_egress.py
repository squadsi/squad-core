"""Egress filter — abstract research queries, block customer-specific leakage."""
from __future__ import annotations

from v2.research.egress import is_safe_to_send, sanitize_query


def test_clean_abstract_query_passes_unchanged():
    q, reasons = sanitize_query("AWS ALB certificates per listener limit and scale out")
    assert q == "AWS ALB certificates per listener limit and scale out"
    assert reasons == []


def test_strips_secret_token():
    q, reasons = sanitize_query("rate limit for sk_live_ab12cd34ef56gh78ij90 key")
    assert "sk_live" not in q and "stripped secret-shaped token" in reasons


def test_strips_customer_identifier():
    q, reasons = sanitize_query("cost of spec_66a93af33bda42f9 last run")
    assert "spec_66a93af33bda42f9" not in q and "stripped customer identifier" in reasons


def test_strips_internal_hostname_keeps_safe_vendor():
    q, reasons = sanitize_query("limits on acme-corp.internal.example.com gateway")
    assert "acme-corp.internal.example.com" not in q and "stripped hostname" in reasons
    q2, r2 = sanitize_query("docs.aws.amazon.com certificate limit")
    assert "aws.amazon.com" in q2  # official vendor host is the legit subject, kept


def test_strips_repo_path():
    q, reasons = sanitize_query("fix pagination in services/agent/v2/foo.py please")
    assert "services/agent" not in q and "stripped repo path" in reasons


def test_strips_high_entropy_token():
    q, reasons = sanitize_query("limit X7gQ2pL9vR4nT1aZ8wK0 quota")
    assert "X7gQ2pL9vR4nT1aZ8wK0" not in q and "stripped high-entropy token" in reasons


def test_is_safe_to_send():
    assert is_safe_to_send("AWS ALB certificate limit per listener") is True
    assert is_safe_to_send("sk_live_ab12cd34ef56gh78ij90") is False   # all-secret → empty
    assert is_safe_to_send("a") is False                              # too short
