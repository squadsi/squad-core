"""P0-09: telemetry is OPT-IN, off by default, counts only — and nothing leaves when it is off."""
from __future__ import annotations

import asyncio
import json

import pytest

import telemetry

COUNTS = {"projects": 2, "operators": 1, "specs_created": 5, "specs_completed": 3, "prs_opened": 4}
IID = "a" * 32


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in ("SQ_TELEMETRY", "SQ_TELEMETRY_ENDPOINT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(telemetry, "_flag_value", lambda: "")
    monkeypatch.setattr(telemetry, "install_id", lambda create=False: IID)

    def _no_network(*a, **k):
        raise AssertionError("telemetry tried to reach the network")
    monkeypatch.setattr(telemetry.urllib.request, "urlopen", _no_network)


def _post_recorder():
    sent = []

    def post(url, body):
        sent.append((url, json.loads(body)))
        return 204
    return sent, post


def test_off_by_default_nothing_sent(monkeypatch):
    monkeypatch.setenv("SQ_TELEMETRY_ENDPOINT", "https://telemetry.example.org/v1")
    sent, post = _post_recorder()
    counted = []
    res = telemetry.send_once(counts_fn=lambda: counted.append(1) or COUNTS, post=post)
    assert res == {"sent": False, "why": "off"}
    assert sent == [] and counted == []      # not even the counts are read when off
    assert telemetry.enabled() is False and telemetry.source() == "default"


@pytest.mark.parametrize("val", ["off", "0", "false", "no", "maybe"])
def test_env_off_or_garbage_is_off_even_when_ui_says_on(monkeypatch, val):
    monkeypatch.setenv("SQ_TELEMETRY", val)
    monkeypatch.setattr(telemetry, "_flag_value", lambda: "on")
    monkeypatch.setenv("SQ_TELEMETRY_ENDPOINT", "https://telemetry.example.org/v1")
    sent, post = _post_recorder()
    assert telemetry.send_once(counts_fn=lambda: COUNTS, post=post)["sent"] is False
    assert sent == []


def test_daily_cron_off_returns_without_network():
    assert asyncio.run(telemetry.telemetry_daily()) == {"sent": False, "why": "off"}


def test_on_without_endpoint_sends_nothing(monkeypatch):
    monkeypatch.setenv("SQ_TELEMETRY", "on")
    sent, post = _post_recorder()
    assert telemetry.send_once(counts_fn=lambda: COUNTS, post=post) == {"sent": False, "why": "no_endpoint"}
    assert sent == []


@pytest.mark.parametrize("url", ["http://evil.example.org/x", "ftp://x", "https://", "javascript:alert(1)"])
def test_endpoint_must_be_https_or_localhost(monkeypatch, url):
    monkeypatch.setenv("SQ_TELEMETRY_ENDPOINT", url)
    assert telemetry.endpoint() == ""


def test_ui_toggle_on_sends_exactly_the_documented_payload(monkeypatch):
    monkeypatch.setattr(telemetry, "_flag_value", lambda: "on")
    monkeypatch.setenv("SQ_TELEMETRY_ENDPOINT", "https://telemetry.example.org/v1")
    sent, post = _post_recorder()
    res = telemetry.send_once(counts_fn=lambda: {**COUNTS, "repo_names": ["secret-repo"], "email": "a@b.c"},
                              post=post)
    assert res == {"sent": True, "why": "http_204"}
    assert len(sent) == 1
    url, payload = sent[0]
    assert url == "https://telemetry.example.org/v1"
    assert set(payload) == {"schema", "install_id", "version", "period_hours", "counts"}
    assert payload["install_id"] == IID and payload["schema"] == 1 and payload["period_hours"] == 24
    assert payload["counts"] == COUNTS                       # extra keys from the counter are dropped
    blob = json.dumps(payload)
    assert "secret-repo" not in blob and "@" not in blob
    assert telemetry.validate(payload)


def test_validate_rejects_anything_beyond_counts():
    good = telemetry.build_payload(COUNTS, install=IID, ver="0.1.0-dev")
    assert telemetry.validate(good)
    assert not telemetry.validate({**good, "hostname": "box"})
    assert not telemetry.validate({**good, "counts": {**good["counts"], "projects": "acme"}})
    assert not telemetry.validate({**good, "counts": {**good["counts"], "repo": 1}})
    assert not telemetry.validate({**good, "install_id": "user@example.com"})
    assert not telemetry.validate({**good, "version": "1.0 (host: box)"})
    assert not telemetry.validate({**good, "counts": {**good["counts"], "projects": True}})


def test_invalid_payload_is_never_posted(monkeypatch):
    monkeypatch.setenv("SQ_TELEMETRY", "on")
    monkeypatch.setenv("SQ_TELEMETRY_ENDPOINT", "https://telemetry.example.org/v1")
    monkeypatch.setattr(telemetry, "version", lambda: "bad version with spaces")
    sent, post = _post_recorder()
    assert telemetry.send_once(counts_fn=lambda: COUNTS, post=post) == {"sent": False, "why": "invalid_payload"}
    assert sent == []


def test_network_error_never_raises(monkeypatch):
    monkeypatch.setenv("SQ_TELEMETRY", "on")
    monkeypatch.setenv("SQ_TELEMETRY_ENDPOINT", "https://telemetry.example.org/v1")

    def boom(url, body):
        raise OSError("down")
    assert telemetry.send_once(counts_fn=lambda: COUNTS, post=boom)["why"] == "error:OSError"


def test_counts_are_clamped_ints():
    p = telemetry.build_payload({"projects": -3, "operators": "2", "specs_created": None}, install=IID, ver="x")
    assert p["counts"] == {"projects": 0, "operators": 2, "specs_created": 0, "specs_completed": 0, "prs_opened": 0}


def test_status_describes_what_is_sent(monkeypatch):
    st = telemetry.status()
    assert st["enabled"] is False and st["endpoint"] is None
    assert "nothing else" in st["sends"]


def test_docs_list_exactly_the_fields_sent():
    import pathlib
    doc = (pathlib.Path(__file__).resolve().parents[3] / "docs" / "telemetry.md").read_text()
    for k in telemetry.TOP_KEYS + telemetry.COUNT_KEYS:
        assert f"{k}" in doc
    assert "off by default" in doc.lower()
