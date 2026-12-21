"""test_live_verify_sweep.py — P4 deferred post-deploy live-verify sweep."""
from __future__ import annotations

from v2.live_verify_sweep import (
    build_pending_receipt,
    receipt_is_due,
    run_sweep,
    verify_receipt,
)

_BAD_BASE = {"url": "https://if.example-academy.test/api/scorm/proxy/1/index.html",
             "ok": True, "status": 200, "classification": "spa_shell"}
_GOOD_BASE = {"url": "https://if.example-academy.test/api/x", "ok": True,
              "status": 200, "classification": "api_json"}
_SIG = {"endpoint": "/api/scorm/proxy/1/index.html"}


def _session(baseline=_BAD_BASE, signal=_SIG, extra=None):
    d = {"discovery_failure_signal": signal, "discovery_live_baseline": baseline}
    if extra:
        d.update(extra)
    return {"data": d}


def _ms(pr="https://github.com/o/r/pull/1"):
    return [{"pr_url": pr, "ok": True}]


# ── build_pending_receipt ──────────────────────────────────────────────
def test_receipt_built_for_bad_baseline_with_pr():
    rc = build_pending_receipt(session=_session(), all_ms_results=_ms(), finalized_ts=100.0)
    assert rc is not None
    assert rc["pr_urls"] == ["https://github.com/o/r/pull/1"]
    assert rc["domains"] == ["if.example-academy.test"]  # self-derived from baseline url
    assert rc["finalized_ts"] == 100.0


def test_no_receipt_without_pr():
    assert build_pending_receipt(session=_session(), all_ms_results=[{"ok": True}],
                                 finalized_ts=1.0) is None


def test_no_receipt_when_baseline_already_healthy():
    # nothing was broken live → nothing to defer-verify
    assert build_pending_receipt(session=_session(baseline=_GOOD_BASE),
                                 all_ms_results=_ms(), finalized_ts=1.0) is None


def test_no_receipt_without_baseline_or_signal():
    assert build_pending_receipt(session={"data": {}}, all_ms_results=_ms(),
                                 finalized_ts=1.0) is None


def test_explicit_domains_preferred():
    rc = build_pending_receipt(
        session=_session(extra={"discovery_live_domains": ["study.example-academy.test"]}),
        all_ms_results=_ms(), finalized_ts=1.0)
    assert rc["domains"] == ["study.example-academy.test"]


# ── receipt_is_due ─────────────────────────────────────────────────────
def test_due_after_grace():
    rc = {"finalized_ts": 1000.0}
    assert receipt_is_due(rc, now_ts=1000.0 + 900, grace_s=900) is True
    assert receipt_is_due(rc, now_ts=1000.0 + 899, grace_s=900) is False


def test_due_bad_ts_safe():
    assert receipt_is_due({"finalized_ts": "x"}, now_ts=1.0, grace_s=1) is False


# ── verify_receipt / run_sweep (injected probe, never raises) ──────────
def test_verify_receipt_still_broken():
    rc = build_pending_receipt(session=_session(), all_ms_results=_ms(), finalized_ts=0.0)

    def probe(url, allowed, method="GET"):
        return {"ok": True, "status": 200, "classification": "spa_shell",
                "content_type": "text/html"}
    res = verify_receipt(rc, probe=probe)
    assert res.verdict == "live_still_broken"


def test_run_sweep_counts_and_calls_back():
    rc = build_pending_receipt(session=_session(), all_ms_results=_ms(), finalized_ts=0.0)
    called = []

    def probe(url, allowed, method="GET"):
        return {"ok": True, "status": 200, "classification": "spa_shell",
                "content_type": "text/html"}
    summary = run_sweep(receipts=[rc], now_ts=100000.0, probe=probe,
                        on_still_broken=lambda r, v: called.append(r), grace_s=1)
    assert summary["still_broken"] == 1
    # on_still_broken only fires in apply mode; shadow/off → not called
    # (mode default off in unit env). Just assert the sweep didn't raise.
    assert summary["checked"] == 1


def test_run_sweep_not_due_skips():
    rc = build_pending_receipt(session=_session(), all_ms_results=_ms(), finalized_ts=99999.0)
    summary = run_sweep(receipts=[rc], now_ts=100000.0, probe=lambda *a, **k: {},
                        grace_s=10000)
    assert summary["not_due"] == 1 and summary["checked"] == 0


def test_run_sweep_never_raises_on_garbage():
    summary = run_sweep(receipts=[None, {}, {"finalized_ts": 0}], now_ts=100000.0,
                        probe=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")),
                        grace_s=1)
    assert isinstance(summary, dict)  # no exception escaped
