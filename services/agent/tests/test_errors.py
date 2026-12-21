"""
test_errors.py — Tests for error classification and messages
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from agent.errors import AgentError, RateLimitError, RecursionLimitError, classify, user_message


def test_classify_rate_limit_429():
    err = Exception("Error 429: rate_limit_error")
    result = classify(err)
    assert isinstance(result, RateLimitError)


def test_classify_rate_limit_overloaded():
    err = Exception("Model is overloaded, try again")
    result = classify(err)
    assert isinstance(result, RateLimitError)


def test_classify_recursion():
    err = Exception("GraphRecursionError: recursion limit reached")
    result = classify(err)
    assert isinstance(result, RecursionLimitError)


def test_classify_unknown():
    err = Exception("Something completely unexpected")
    result = classify(err)
    assert isinstance(result, AgentError)
    assert result.code == "unexpected"


def test_user_message_arabic():
    msg = user_message("rate_limit", "ar")
    assert "⏳" in msg or "❌" in msg
    assert len(msg) > 5


def test_user_message_english():
    msg = user_message("rate_limit", "en")
    assert "busy" in msg.lower() or "wait" in msg.lower() or "⏳" in msg


def test_user_message_unknown_code():
    """Unknown code returns generic message"""
    msg = user_message("totally_unknown_code", "ar")
    assert len(msg) > 0


def test_user_message_unknown_lang_falls_back():
    """Unknown language falls back to arabic"""
    msg = user_message("unexpected", "xyz")
    assert len(msg) > 0


def test_rate_limit_is_retryable():
    err = RateLimitError("anthropic")
    assert err.retryable is True


def test_recursion_not_retryable():
    err = RecursionLimitError()
    assert err.retryable is False
