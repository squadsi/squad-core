"""
test_session.py — Session management tests
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("DATA_PATH", "/tmp/squadcode_test_data")
os.makedirs("/tmp/squadcode_test_data", exist_ok=True)

pytestmark = pytest.mark.integration

from agent import session as sess

TEST_PHONE = "test_999999999"


def setup_function():
    """Cleanup before each test"""
    sess.clear_session(TEST_PHONE)


def teardown_function():
    """Cleanup after each test"""
    sess.clear_session(TEST_PHONE)


def test_set_and_get_project():
    sess.set_project(TEST_PHONE, "example")
    assert sess.get_project_id(TEST_PHONE) == "example"


def test_add_message_stores_string():
    """Content must always be stored as string"""
    sess.set_project(TEST_PHONE, "example")
    sess.add_message(TEST_PHONE, "user", "مرحبا")
    sess.add_message(TEST_PHONE, "assistant", "أهلاً")

    history = sess.get_history(TEST_PHONE)
    assert len(history) == 2
    assert isinstance(history[0]["content"], str)
    assert isinstance(history[1]["content"], str)
    assert history[0]["content"] == "مرحبا"


def test_add_message_converts_list_content():
    """Content as list of blocks must be converted to string"""
    sess.set_project(TEST_PHONE, "example")

    # Simulating what langgraph returns (list of blocks)
    list_content = [{"type": "text", "text": "part one"}, {"type": "text", "text": " part two"}]
    sess.add_message(TEST_PHONE, "assistant", list_content)

    history = sess.get_history(TEST_PHONE)
    assert history[0]["content"] == "part one part two"


def test_get_history_cleans_list_content():
    """get_history must clean any old list content stored as list of blocks."""
    sess.set_project(TEST_PHONE, "example")

    # Add a message with list content (simulating old bug via add_message's _to_str)
    list_content = [{"type": "text", "text": "text"}]
    sess.add_message(TEST_PHONE, "assistant", list_content)

    history = sess.get_history(TEST_PHONE)
    assert len(history) >= 1
    assert isinstance(history[-1]["content"], str)
    assert history[-1]["content"] == "text"


def test_clear_session():
    sess.set_project(TEST_PHONE, "example")
    sess.add_message(TEST_PHONE, "user", "test")
    sess.clear_session(TEST_PHONE)
    assert sess.get_project_id(TEST_PHONE) is None
    assert sess.get_history(TEST_PHONE) == []


def test_meta_storage():
    sess.set_project(TEST_PHONE, "example")
    sess.set_meta(TEST_PHONE, "active_spec_id", "SPEC-001")
    assert sess.get_meta(TEST_PHONE, "active_spec_id") == "SPEC-001"
    assert sess.get_meta(TEST_PHONE, "nonexistent", "default") == "default"
