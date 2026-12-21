"""test_payment_alert.py — provider billing-failure founder alert (pure bits)."""
from __future__ import annotations

from cost.litellm_hook import _PAYMENT_MARKERS, _provider_of

# The exact error the founder pasted.
_REPORTED = (
    "APIStatusError: Error code: 402 - {'error': {'message': 'Insufficient Balance', "
    "'type': 'unknown_error', 'param': None, 'code': 'invalid_request_error'}}"
)


def test_reported_error_matches_a_marker():
    low = _REPORTED.lower()
    assert any(mk in low for mk in _PAYMENT_MARKERS)


def test_non_billing_error_does_not_match():
    low = "litellm.Timeout: request timed out after 600s".lower()
    assert not any(mk in low for mk in _PAYMENT_MARKERS)


def test_provider_derivation():
    assert _provider_of("deepseek/deepseek-chat") == "deepseek"
    assert _provider_of("us.anthropic.claude-sonnet-5") == "us"
    assert _provider_of("gpt-4o") == "gpt-4o"
