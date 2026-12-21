"""test_redgreen_generator.py — parsing of the model reply into {path, content}.

The LLM call itself isn't unit-tested (needs a provider); the PARSER is the
fragile part and is covered exhaustively here. Pure.
"""
from __future__ import annotations

from v2.redgreen_generator import _parse_test_payload


def test_parses_primary_path_marker_format():
    reply = "PATH: tests/test_health.py\n---TEST---\ndef test_health():\n    assert get('/health') == 200\n"
    out = _parse_test_payload(reply)
    assert out == {
        "path": "tests/test_health.py",
        "content": "def test_health():\n    assert get('/health') == 200\n",
    }


def test_tolerates_outer_code_fence():
    reply = "```\nPATH: a/b_test.go\n---TEST---\nfunc TestB(t *testing.T){}\n```"
    out = _parse_test_payload(reply)
    assert out["path"] == "a/b_test.go" and "func TestB" in out["content"]


def test_strips_inner_content_fence():
    reply = "PATH: tests/t.py\n---TEST---\n```python\ndef test_x():\n    assert True\n```"
    out = _parse_test_payload(reply)
    assert out["content"].startswith("def test_x")
    assert "```" not in out["content"]


def test_strips_quotes_around_path():
    reply = 'PATH: "tests/t.py"\n---TEST---\nbody'
    assert _parse_test_payload(reply)["path"] == "tests/t.py"


def test_json_fallback():
    reply = 'Sure!\n{"path": "tests/t.py", "content": "def test_x():\\n    assert 1"}\nDone.'
    out = _parse_test_payload(reply)
    assert out["path"] == "tests/t.py" and "assert 1" in out["content"]


def test_none_on_garbage():
    assert _parse_test_payload("I cannot write that test.") is None
    assert _parse_test_payload("") is None
    assert _parse_test_payload("   ") is None


def test_none_when_path_present_but_content_empty():
    assert _parse_test_payload("PATH: tests/t.py\n---TEST---\n   ") is None


def test_none_when_content_present_but_no_path():
    # No PATH line and no JSON → unusable.
    assert _parse_test_payload("---TEST---\ndef test_x(): pass") is None
