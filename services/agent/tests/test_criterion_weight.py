"""2026-10-17 — LLM must/should/could weights (Slice 3 of the acceptance scorer).

Loaded directly by path (module imports only observability.logging + stdlib → no v2
package chain), so it runs on local py3.9 and CI.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os

_P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "v2", "criterion_weight.py")
_spec = importlib.util.spec_from_file_location("criterion_weight_ut", _P)
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)


def _run(coro):
    return asyncio.run(coro)


def test_build_weight_prompt():
    s, u = M.build_weight_prompt(["user can log in", "list sorted by date"])
    assert "must" in s and "should" in s and "could" in s
    assert "STRICT JSON" in s and "weights" in s
    assert "1. user can log in" in u and "2. list sorted by date" in u


def test_parse_weights_alignment_and_defaults():
    # exact alignment
    assert M.parse_weights({"weights": ["must", "should", "could"]}, 3) == ["must", "should", "could"]
    # missing tail → "" (caller falls back to infer_weight, NOT flat-must — fable)
    assert M.parse_weights({"weights": ["should"]}, 3) == ["should", "", ""]
    # invalid / garbage entries → "" (valid ones kept)
    assert M.parse_weights({"weights": ["MUST", "banana", 7]}, 3) == ["must", "", ""]
    # extra entries truncated to n
    assert M.parse_weights({"weights": ["could", "could", "could", "could"]}, 2) == ["could", "could"]
    # non-dict / no weights key → all "" (soft LLM failure → degrade to Slice 1)
    assert M.parse_weights("nope", 2) == ["", ""]
    assert M.parse_weights({}, 2) == ["", ""]
    # n<=0 → []
    assert M.parse_weights({"weights": ["must"]}, 0) == []


def test_parse_weights_normalizes_case_and_whitespace():
    assert M.parse_weights({"weights": [" Should ", "CoUlD"]}, 2) == ["should", "could"]


def _llm(weights):
    async def _c(system, user):
        return {"weights": weights}
    return _c


def test_classify_weights_happy_path():
    out = _run(M.classify_weights(["a", "b", "c"], _llm(["must", "could", "should"])))
    assert out == ["must", "could", "should"]


def test_classify_weights_misaligned_padded():
    # model returns fewer than requested → tail "" (caller falls back to infer_weight)
    out = _run(M.classify_weights(["a", "b", "c"], _llm(["should"])))
    assert out == ["should", "", ""]


def test_classify_weights_soft_failure_degrades_to_empty():
    # the COMMON soft failure: _llm_structured_call returns parsed={} without raising →
    # adapter yields {} → all "" (NOT flat-must) → caller keeps keyword weights (fable)
    async def _soft(system, user):
        return {}
    assert _run(M.classify_weights(["a", "b"], _soft)) == ["", ""]


def test_classify_weights_falls_back_to_empty_on_error():
    async def _boom(system, user):
        raise RuntimeError("llm down")
    assert _run(M.classify_weights(["a"], _boom)) == []        # raised → [] → infer_weight
    assert _run(M.classify_weights(["a"], None)) == []          # no adapter → []
    assert _run(M.classify_weights([], _llm(["must"]))) == []   # no criteria → []
