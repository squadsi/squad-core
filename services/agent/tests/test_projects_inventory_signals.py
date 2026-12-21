"""test_projects_inventory_signals — alive/dead NEVER from Jev; dead needs 2
independent signals (R4.4); GitHub reads are GET-only and budgeted."""
from __future__ import annotations

import datetime as dt

from initiatives import inventory_signals as s

NOW = dt.datetime(2026, 10, 25, tzinfo=dt.timezone.utc)
FRESH = {"date": "2026-09-01T00:00:00Z"}
STALE = {"date": "2023-12-24T00:00:00Z"}
REACH = {"entry_points": 2}
NONE: dict = {}


def _c(**kw):
    kw.setdefault("role", "integration")
    kw.setdefault("now", NOW)
    return s.classify(**kw)


def test_working_needs_fresh_git_and_reachability():
    r = _c(git=FRESH, reach=REACH)
    assert r["health"] == "working" and r["confidence"] >= 0.75
    assert {x["signal"] for x in r["signals"]} == {"git_fresh", "entry_point"}


def test_dead_needs_two_independent_sources():
    r = _c(git=STALE, reach=NONE)
    assert r["health"] == "dead" and r["dead_sources"] == 2
    assert {x["source"] for x in r["signals"] if x["kind"] == "dead"} == {"git", "reachability"}
    # not on the default branch + unreachable is also two sources
    assert _c(git={"missing": True}, reach=NONE)["health"] == "dead"


def test_single_dead_signal_is_never_dead():
    assert _c(git=None, reach=NONE)["health"] == "uncertain"        # only unreachable
    assert _c(git=STALE, reach=REACH)["health"] == "partial"        # stale but reachable
    assert _c(git=FRESH, reach=NONE)["health"] == "uncertain"       # fresh, no caller seen
    # naming markers are hints only — never a second dead source
    r = _c(git=None, reach=NONE, markers=["old", "backup"], superseded=True)
    assert r["health"] == "uncertain" and r["dead_sources"] == 1


def test_any_alive_signal_blocks_dead():
    for reach in ({"inbound": {"imports": 1}}, {"table_used": 1}, {"contract_consumers": 2},
                  {"callers": 5}):
        assert _c(git=STALE, reach=reach)["health"] == "partial", reach


def test_tests_and_migrations_have_no_reachability_verdict():
    assert _c(role="test", git=FRESH, reach=NONE)["health"] == "working"
    assert _c(role="migration", git=STALE, reach=NONE)["health"] == "uncertain"
    assert not any(x["signal"] == "unreachable"
                   for x in _c(role="test", git=None, reach=NONE)["signals"])


def test_superseded_version_is_partial_not_dead():
    assert _c(git=FRESH, reach=REACH, superseded=True)["health"] == "partial"


def test_stale_days_env(monkeypatch):
    monkeypatch.setenv("SQ_PROJECTS_INV_STALE_DAYS", "30")
    assert _c(git={"date": "2026-08-01T00:00:00Z"}, reach=REACH)["health"] == "partial"
    monkeypatch.setenv("SQ_PROJECTS_INV_STALE_DAYS", "bad")
    assert s.stale_days() == 365


def test_name_markers():
    assert s.name_markers("src/app/old/payment.ts") == ["old"]
    assert s.name_markers("x.html", evidence=["<p>stripe-element works!</p>"]) == ["placeholder"]
    assert s.name_markers("src/app/payment/payment.service.ts", ["PaymentService"]) == []


class _R:
    def __init__(self, code, data):
        self.status_code, self._d = code, data

    def json(self):
        return self._d


def test_last_commit_get_only_and_budgeted():
    calls = []

    def getter(url, token, params):
        calls.append((url, params))
        return _R(200, [{"sha": "abcdef1234567890", "commit": {
            "committer": {"date": "2026-10-13T10:00:00Z"}, "message": "fix tamara\nbody"}}])
    b = s.GitBudget(1, 0)
    got = s.last_commit("Org/repo", "a/b.cs", "tok", b, getter=getter)
    assert got == {"date": "2026-10-13T10:00:00Z", "sha": "abcdef123456", "message": "fix tamara"}
    assert calls == [("https://api.github.com/repos/Org/repo/commits",
                      {"per_page": 1, "path": "a/b.cs"})]
    assert s.last_commit("Org/repo", "a/b.cs", "tok", b, getter=getter) is None  # budget
    assert len(calls) == 1


def test_last_commit_missing_error_and_no_token():
    b = s.GitBudget(10, 0)
    assert s.last_commit("O/r", "x", "t", b, getter=lambda *a: _R(200, [])) == {"missing": True}
    assert s.last_commit("O/r", "x", "t", b, getter=lambda *a: _R(404, {})) is None
    assert s.last_commit("O/r", "x", "", b, getter=lambda *a: 1 / 0) is None

    def boom(*a):
        raise OSError("net")
    assert s.last_commit("O/r", "x", "t", b, getter=boom) is None and b.errors == 2


def test_repo_full_name():
    assert s.repo_full_name({"v1API": "Example-Academy/v1API"}, "v1API") == "Example-Academy/v1API"
    assert s.repo_full_name('{"x": "https://github.com/O/r.git"}', "other") == "O/r"
    assert s.repo_full_name({"a": "O/a", "b": "O/b"}, "c") == ""
    assert s.repo_full_name(None, "x") == ""


def test_freshness_flags_index_older_than_head():
    rows = [{"project_id": "p1", "repo_name": "a", "last_indexed": "2026-10-20T00:00:00+00:00"},
            {"project_id": "p2", "repo_name": "b", "last_indexed": "2026-10-24T00:00:00+00:00"}]
    out = s.freshness(rows, {"p1": {"date": "2026-10-24T00:00:00Z"},
                             "p2": {"date": "2026-10-24T05:00:00Z"}})
    assert [r["stale_index"] for r in out] == [True, False]
