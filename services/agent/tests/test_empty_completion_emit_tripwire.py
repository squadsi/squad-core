"""Emit-site tripwire for the empty_completion self-scoring signal.

`finalize` is now a registered SISA stage (2026-08-20) → a self-fix may edit
`spec_pipeline_v2.py`. The empty_completion CLASSIFIER (`empty_completion_guard.py`)
is DENY-listed, but the emit CALL SITE that feeds the failure ledger lives in the
editable god-file — and semantically the call site IS the metric: deleting it,
filtering its `_ecg_hits`, or RENAMING the `cause` string (to gibberish → skipped
as a classifier blind spot, or to a mapped customer_env cause → silently
reclassified out of the squad backlog) all let the top cause under-count without
tripping any scope/ratchet check (fable safety review 2026-08-20).

This test lives under tests/ — a hard DENY for SISA — so it is a wall a self-fix
can never edit. It turns emit deletion/rename from review-red into CI-red.
"""
from __future__ import annotations

import pathlib
import re

_PIPELINE = (
    pathlib.Path(__file__).resolve().parents[1]
    / "v2" / "orchestration" / "spec_pipeline_v2.py"
)


def _src() -> str:
    return _PIPELINE.read_text(encoding="utf-8")


def test_empty_completion_emit_is_wired_and_unrenamed():
    src = _src()
    # the classifier is invoked …
    assert "empty_completion_guard" in src, "empty_completion classifier not invoked"
    assert re.search(r"\b_ecg\.scan\(", src), "empty_completion scan() call removed"
    # … and its result is emitted as a failure_cause with the EXACT cause string,
    # at the finalize stage. Renaming any of these silently drops the top cause.
    assert '"cause": "empty_completion"' in src, "empty_completion cause string renamed/removed"
    assert 'kind="failure_cause"' in src, "failure_cause emit removed"
    assert 'stage="finalize"' in src, "finalize-stage emit removed"


def test_emit_is_reachable_when_hits_exist():
    """The emit must fire on a non-empty scan — guard against a change that keeps
    the strings but dead-ends them behind an always-false branch."""
    src = _src()
    # the `if _ecg_hits:` guard that gates the record() call must still be present
    assert re.search(r"if\s+_ecg_hits\s*:", src), "emit no longer gated on real hits (dead-ended?)"
