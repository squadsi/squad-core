"""test_log_incidents.py — pure helpers of the log-incident queue (P0)."""
from __future__ import annotations

from v2.live_logs.incidents import (
    _incident_worthy,
    incident_fingerprint,
    title_from_signal,
)


def test_incident_worthy_excludes_warnings_by_default():
    assert _incident_worthy("error") and _incident_worthy("fatal") and _incident_worthy("critical")
    assert not _incident_worthy("warn") and not _incident_worthy("warning")


def test_fingerprint_stable_and_project_scoped():
    a = incident_fingerprint("proj1", "NullReference at Checkout")
    assert a == incident_fingerprint("proj1", "nullreference at checkout")  # case-insensitive
    assert a != incident_fingerprint("proj2", "NullReference at Checkout")  # per project
    assert len(a) == 16


def test_fingerprint_ignores_surrounding_whitespace():
    assert incident_fingerprint("p", "  boom  ") == incident_fingerprint("p", "boom")


def test_title_from_signal_prefers_pattern():
    assert title_from_signal({"pattern": "Timeout calling /api/x", "sample": "raw"}) == "Timeout calling /api/x"


def test_title_falls_back_to_sample_then_default():
    assert title_from_signal({"sample": "only sample"}) == "only sample"
    assert title_from_signal({}) == "Unclassified error"


def test_title_is_bounded_and_collapsed():
    t = title_from_signal({"pattern": "x   y\n z " + "a" * 300})
    assert len(t) <= 140 and "  " not in t
