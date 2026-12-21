"""Streaming live wiring (P1 step 3b, SHADOW) — flag-gate + curate path.

`emit.py` imports the DB-coupled store, so its logic is exercised via
source-extraction with a fake store + the REAL (pure) curate. The crux:
`SQ_STREAM_CURATE=off` (default) is a hard no-op (zero customer impact), and
when on it curates → persists a CustomerEvent (never sends to the customer
from here). Plus a source-pin that the pipeline wiring is additive + gated.
"""
from __future__ import annotations

import ast
import os
import pathlib

import v2.streaming.curate as _real_curate

_EMIT_SRC = (
    pathlib.Path(__file__).resolve().parents[1] / "v2/streaming/emit.py"
).read_text()
_PIPE_SRC = (
    pathlib.Path(__file__).resolve().parents[1]
    / "v2/orchestration/spec_pipeline.py"
).read_text()


def _load_emit():
    """Exec mode/spec_ref_of/emit_milestone with real curate + a fake store."""
    tree = ast.parse(_EMIT_SRC)
    segs = [
        ast.get_source_segment(_EMIT_SRC, n) for n in tree.body
        if isinstance(n, ast.FunctionDef)
        and n.name in {"mode", "spec_ref_of", "emit_milestone"}
    ]
    calls = {"persist": []}

    class _Store:
        @staticmethod
        def persist_event(t, ref, ev):
            calls["persist"].append((t, ref, ev))
            return ev

    ns = {"os": os, "_curate": _real_curate, "store": _Store, "Optional": object}
    exec("\n".join(segs), ns)
    return ns, calls


def test_spec_ref_strips_milestone_suffix():
    ns, _ = _load_emit()
    assert ns["spec_ref_of"]({"ref_code": "S-7GX373.M3"}) == "S-7GX373"
    assert ns["spec_ref_of"]({"ref_code": "S-7GX373"}) == "S-7GX373"
    assert ns["spec_ref_of"]({}) == ""


class _Env:
    """Set SQ_STREAM_CURATE for a block, restore after (no pytest fixture so
    it runs under the plain harness too)."""
    def __init__(self, val):
        self.val = val

    def __enter__(self):
        self.prev = os.environ.get("SQ_STREAM_CURATE")
        if self.val is None:
            os.environ.pop("SQ_STREAM_CURATE", None)
        else:
            os.environ["SQ_STREAM_CURATE"] = self.val

    def __exit__(self, *a):
        if self.prev is None:
            os.environ.pop("SQ_STREAM_CURATE", None)
        else:
            os.environ["SQ_STREAM_CURATE"] = self.prev


def test_flag_off_is_hard_noop():
    with _Env(None):                                  # default off
        ns, calls = _load_emit()
        ns["emit_milestone"]("t", "S-1", i=1, n=3, customer_label="the gate")
        assert calls["persist"] == []


def test_shadow_curates_and_persists():
    with _Env("shadow"):
        ns, calls = _load_emit()
        ns["emit_milestone"]("t", "S-1", i=2, n=5, customer_label="the bundle gate")
        assert len(calls["persist"]) == 1
        _, ref, ev = calls["persist"][0]
        assert ref == "S-1" and ev.phase == "building" and ev.step == {"i": 2, "n": 5}
        assert ev.label == "the bundle gate"          # clean label passes through


def test_shadow_leaky_label_falls_back_generic():
    with _Env("shadow"):
        ns, calls = _load_emit()
        ns["emit_milestone"]("t", "S-1", i=1, n=2, customer_label="Add GET /v1/orders endpoint")
        assert calls["persist"][0][2].label == "Working on the next change"


def test_missing_tenant_or_ref_noop():
    with _Env("shadow"):
        ns, calls = _load_emit()
        ns["emit_milestone"]("", "S-1", i=1, n=2)
        ns["emit_milestone"]("t", "", i=1, n=2)
        assert calls["persist"] == []


# ── source-pin: the pipeline wiring is additive + gated + never-raises ──
def test_pipeline_wiring_is_safe():
    assert "from v2.streaming.emit import emit_milestone" in _PIPE_SRC
    # it sits AFTER the milestone banner send, wrapped in try/except
    i_send = _PIPE_SRC.index('_progress.say(session, "running"')   # the milestone start line (v2/progress_i18n.py)
    i_emit = _PIPE_SRC.index("emit_milestone(")
    assert i_emit > i_send, "emit must come AFTER the existing send"
    # the emit block is guarded
    block = _PIPE_SRC[i_send:i_emit + 200]
    assert "try:" in block and "except Exception:" in block
