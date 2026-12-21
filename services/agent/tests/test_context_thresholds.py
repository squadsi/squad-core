"""Ops-tunable context-management thresholds for the unified analysis/planning
loop (2026-07-18). Founder cost review: the loop ran 24–43 rounds with 0
collapses at 470–750K-token gates (the SUM across rounds) because each single
round stayed under the old 250K-char trigger. Lowering the default + making both
thresholds live-tunable (clamped) lets collapse actually engage on long loops.
"""
import flags
from v2.agents import unified as u


def test_defaults_when_no_flag(monkeypatch):
    monkeypatch.setattr(flags, "get", lambda k, **kw: kw.get("default"))
    assert u._ctx_threshold("collapse_threshold_chars") == u.COLLAPSE_THRESHOLD_CHARS
    assert u._ctx_threshold("compact_threshold_chars") == u.COMPACT_THRESHOLD_CHARS


def test_default_collapse_lowered_to_200k():
    # the deploy-time behaviour change: collapse engages at ~50K tokens now
    assert u.COLLAPSE_THRESHOLD_CHARS == 200_000


def test_ops_override_applies(monkeypatch):
    monkeypatch.setattr(flags, "get", lambda k, **kw: "150000")
    assert u._ctx_threshold("collapse_threshold_chars") == 150_000


def test_override_clamped_to_floor(monkeypatch):
    # someone tries to disable collapse (0) → clamped to the safe floor, never 0
    monkeypatch.setattr(flags, "get", lambda k, **kw: "0")
    assert u._ctx_threshold("collapse_threshold_chars") == 80_000        # floor


def test_override_clamped_to_ceiling(monkeypatch):
    monkeypatch.setattr(flags, "get", lambda k, **kw: "99999999")
    assert u._ctx_threshold("collapse_threshold_chars") == 400_000       # ceiling
    assert u._ctx_threshold("compact_threshold_chars") == 4_000_000


def test_non_numeric_override_falls_back_to_default(monkeypatch):
    monkeypatch.setattr(flags, "get", lambda k, **kw: "banana")
    assert u._ctx_threshold("collapse_threshold_chars") == u.COLLAPSE_THRESHOLD_CHARS


def test_never_raises_on_flag_error(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("flag store down")
    monkeypatch.setattr(flags, "get", boom)
    assert u._ctx_threshold("collapse_threshold_chars") == u.COLLAPSE_THRESHOLD_CHARS
    assert u._ctx_threshold("compact_threshold_chars") == u.COMPACT_THRESHOLD_CHARS


def test_compact_default_unchanged():
    # LLM-compaction stays expensive/last-resort; only collapse got more eager
    assert u.COMPACT_THRESHOLD_CHARS == 1_200_000
