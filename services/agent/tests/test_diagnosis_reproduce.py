"""Diagnosis 'actually run it' — S1 (2026-07-31). reproduce() generates a
correct-behaviour test and runs it against the CURRENT code: a FAILING test
means the reported symptom reproduces → the static localization is CONFIRMED.
Gated OFF by default (dark until we flip to measure). The clone/generate/run
steps are injectable so the verdict logic is pinned without a repo."""
from v2.agents.diagnosis.agent import reproduce
from v2.agents.diagnosis.models import RootCause


def _rc():
    return RootCause(file="a.py", line=10, symbol="f", project_id="p1",
                     divergence="reads x, writes y", confidence=0.9)


def test_failing_test_means_reproduced(monkeypatch):
    out = reproduce(object(), _rc(),
                    clone=lambda *_a: "/tmp/repo",
                    generate_test=lambda *_a: {"path": "t.py", "content": "assert 0"},
                    run_probe=lambda *_a: False)          # test FAILED
    assert out is True                                    # → symptom reproduces


def test_passing_test_means_not_reproduced(monkeypatch):
    out = reproduce(object(), _rc(),
                    clone=lambda *_a: "/tmp/repo",
                    generate_test=lambda *_a: {"path": "t.py", "content": "assert 1"},
                    run_probe=lambda *_a: True)           # test PASSED
    assert out is False


def test_infra_gaps_return_none(monkeypatch):
    g = {"path": "t.py", "content": "x"}
    # no checkout
    assert reproduce(object(), _rc(), clone=lambda *_a: "",
                     generate_test=lambda *_a: g, run_probe=lambda *_a: False) is None
    # no test generated
    assert reproduce(object(), _rc(), clone=lambda *_a: "/tmp/repo",
                     generate_test=lambda *_a: {}, run_probe=lambda *_a: False) is None
    # couldn't run
    assert reproduce(object(), _rc(), clone=lambda *_a: "/tmp/repo",
                     generate_test=lambda *_a: g, run_probe=lambda *_a: None) is None


def test_never_raises(monkeypatch):
    def boom(*_a):
        raise RuntimeError("clone exploded")
    assert reproduce(object(), _rc(), clone=boom) is None
