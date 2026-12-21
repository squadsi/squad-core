"""test_live_logs_diagnose.py — P3 diagnosis log-pull (query build + orchestration)."""
from __future__ import annotations

from v2.live_logs.diagnose import build_query_from_signal, pull_log_signals


def test_query_picks_distinctive_endpoint_token():
    q = build_query_from_signal(
        {"endpoint": "/api/scorm/proxy/1/index.html", "error_message": "boom"},
        now_ms=1_000_000, window_ms=1000)
    # first of the longest wordy segments (numbers/stopwords dropped) — "scorm"
    assert q.filter_text == "scorm"
    assert q.since_ms == 999_000 and q.until_ms == 1_000_000
    assert q.level_floor == "warn"


def test_query_falls_back_to_error_word():
    q = build_query_from_signal({"endpoint": "/", "error_message": "Session not found"},
                                now_ms=100)
    assert q.filter_text in ("Session", "found")  # a distinctive error word


def test_query_empty_when_no_anchor():
    assert build_query_from_signal({"endpoint": "/", "error_message": ""}, now_ms=1).filter_text == ""


def test_pull_off_by_default(monkeypatch):
    assert pull_log_signals(projects=[{"id": "p"}], signal={"endpoint": "/x/detail"},
                            now_ms=1) == []


def test_pull_skips_unbound_project(monkeypatch):
    out = pull_log_signals(projects=[{"id": "p", "settings": {}}],
                           signal={"endpoint": "/x/detail"}, now_ms=1,
                           load_integration=lambda pid: {})
    assert out == []


def test_pull_never_raises_on_bad_loader(monkeypatch):
    proj = {"id": "p1", "settings": {"deployment_topology": {
        "log_source": {"provider": "aws", "region": "r", "log_groups": ["/g"]}}}}

    def boom(pid):
        raise RuntimeError("db down")

    assert pull_log_signals(projects=[proj], signal={"endpoint": "/detail"},
                            now_ms=1, load_integration=boom) == []
