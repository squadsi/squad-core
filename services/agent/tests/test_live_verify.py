"""test_live_verify.py — P2 live verification gate (pure decision core)."""
from __future__ import annotations

from v2.live_verify import (
    GATE_REPAIR,
    GATE_SKIP,
    GATE_VERIFIED,
    LIVE_FIXED,
    LIVE_INCONCLUSIVE,
    LIVE_STILL_BROKEN,
    LiveObservation,
    classify_live_verdict,
    expected_class_from_signal,
    gate_from_live_verdict,
    live_target_from_signal,
    verify_live,
)

_DOMS = ["if.example-academy.test"]


# ── target derivation ──────────────────────────────────────────────
def test_target_prefers_explicit_live_url():
    sig = {"live_url": "https://if.example-academy.test/api/scorm/proxy/1/index.html",
           "endpoint": "/ignored"}
    assert live_target_from_signal(sig, _DOMS).endswith("/api/scorm/proxy/1/index.html")


def test_target_absolute_endpoint():
    sig = {"endpoint": "https://if.example-academy.test/x"}
    assert live_target_from_signal(sig, _DOMS) == "https://if.example-academy.test/x"


def test_target_path_with_single_domain():
    sig = {"endpoint": "/api/scorm/proxy/1/index.html"}
    assert live_target_from_signal(sig, _DOMS) == \
        "https://if.example-academy.test/api/scorm/proxy/1/index.html"


def test_target_path_ambiguous_multiple_domains_is_skip():
    sig = {"endpoint": "/api/x"}
    assert live_target_from_signal(sig, ["a.com", "b.com"]) == ""  # never guess host


def test_target_none_when_empty():
    assert live_target_from_signal({}, _DOMS) == ""
    assert live_target_from_signal(None, _DOMS) == ""


# ── verdict (pure) ─────────────────────────────────────────────────
def test_still_broken_when_baseline_unchanged_bad():
    # SCORM: spa_shell@200 before AND after → the fix changed nothing live.
    base = LiveObservation(url="u", ok=True, status=200, classification="spa_shell")
    now = LiveObservation(url="u", ok=True, status=200, classification="spa_shell")
    assert classify_live_verdict(now=now, baseline=base) == LIVE_STILL_BROKEN


def test_fixed_when_bad_baseline_moves_to_good():
    base = LiveObservation(url="u", ok=True, status=200, classification="spa_shell")
    now = LiveObservation(url="u", ok=True, status=200, classification="api_json")
    assert classify_live_verdict(now=now, baseline=base) == LIVE_FIXED


def test_fixed_when_expected_class_reached():
    now = LiveObservation(url="u", ok=True, status=200, classification="asset")
    assert classify_live_verdict(now=now, expected_class="asset") == LIVE_FIXED


def test_still_broken_when_expected_missed_and_now_bad():
    now = LiveObservation(url="u", ok=True, status=200, classification="spa_shell")
    assert classify_live_verdict(now=now, expected_class="api_json") == LIVE_STILL_BROKEN


def test_inconclusive_when_probe_failed():
    now = LiveObservation(url="u", ok=False)
    assert classify_live_verdict(now=now) == LIVE_INCONCLUSIVE


def test_inconclusive_when_no_reference():
    now = LiveObservation(url="u", ok=True, status=200, classification="api_json")
    assert classify_live_verdict(now=now) == LIVE_INCONCLUSIVE


def test_inconclusive_when_baseline_already_good():
    base = LiveObservation(url="u", ok=True, status=200, classification="api_json")
    now = LiveObservation(url="u", ok=True, status=200, classification="api_json")
    assert classify_live_verdict(now=now, baseline=base) == LIVE_INCONCLUSIVE


# ── gate mapping ───────────────────────────────────────────────────
def test_gate_mapping():
    assert gate_from_live_verdict(LIVE_FIXED) == GATE_VERIFIED
    assert gate_from_live_verdict(LIVE_STILL_BROKEN) == GATE_REPAIR
    assert gate_from_live_verdict(LIVE_INCONCLUSIVE) == GATE_SKIP


def test_expected_class_only_accepts_known_classes():
    assert expected_class_from_signal({"expected_classification": "api_json"}) == "api_json"
    assert expected_class_from_signal({"expected_classification": "banana"}) == ""
    assert expected_class_from_signal({}) == ""


# ── orchestrator with injected probe (never raises) ────────────────
def test_verify_live_still_broken_with_fake_probe():
    def fake_probe(url, allowed, method="GET"):
        return {"ok": True, "status": 200, "classification": "spa_shell",
                "content_type": "text/html"}
    base = LiveObservation(url="u", ok=True, status=200, classification="spa_shell")
    sig = {"endpoint": "/api/scorm/proxy/1/index.html"}
    res = verify_live(signal=sig, allowed_domains=_DOMS, baseline=base, probe=fake_probe)
    assert res.action == GATE_REPAIR and res.verdict == LIVE_STILL_BROKEN


def test_verify_live_skips_on_no_target():
    res = verify_live(signal={}, allowed_domains=_DOMS, probe=lambda *a, **k: {})
    assert res.action == GATE_SKIP


def test_verify_live_never_raises_on_bad_probe():
    def boom(*a, **k):
        raise RuntimeError("net down")
    sig = {"endpoint": "/x"}
    res = verify_live(signal=sig, allowed_domains=_DOMS, probe=boom)
    assert res.action == GATE_SKIP and res.verdict == LIVE_INCONCLUSIVE
