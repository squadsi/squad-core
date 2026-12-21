"""Tests for the pipeline-driver routing metric (A+++ Phase II, v1-deletion
precursor).

The legacy v1 batch driver can only be frozen/deleted when
`pipeline_driver_total{driver="v1"}` stays at zero for a sustained window.
This pins: the metric exists and increments, and the dispatch seam in
on_spec_approved emits BOTH labels (source invariant, not line numbers).

Runnable:
  - pytest services/agent/tests/test_pipeline_driver_metric.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from observability.metrics import pipeline_driver_total  # noqa: E402


def _value(driver: str) -> float:
    return pipeline_driver_total.labels(driver=driver)._value.get()


def test_metric_increments_per_driver_label():
    v1_before, v2_before = _value("v1"), _value("v2")
    pipeline_driver_total.labels(driver="v1").inc()
    pipeline_driver_total.labels(driver="v2").inc()
    pipeline_driver_total.labels(driver="v2").inc()
    assert _value("v1") == v1_before + 1
    assert _value("v2") == v2_before + 2


def test_dispatch_seam_emits_both_labels():
    """on_spec_approved must count BOTH outcomes — a v2-only counter would
    read as 'v1 is dead' while v1 silently runs uncounted."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    src = open(os.path.join(root, "v2/orchestration/spec_pipeline.py"),
               encoding="utf-8").read()
    assert 'pipeline_driver_total.labels(driver="v2").inc()' in src
    assert 'pipeline_driver_total.labels(driver="v1").inc()' in src
