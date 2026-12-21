"""test_epics_analyze — M1 deep-analysis machinery (v2/epics/analyze.py).

Proves the prompt assembly keeps the untrusted fence + schema, the JSON parser
tolerates fenced/prose-wrapped replies, and run_analysis reports ok/missing_keys
correctly — all with an INJECTED completion (no LLM, no network).
"""
import json

from v2.epics.analyze import (
    UNDERSTANDING_KEYS,
    build_messages,
    parse_understanding,
    run_analysis,
)

_DOCS = [
    {"name": "00_README.docx", "order_idx": 0,
     "text": "<<<EPIC_DOC_UNTRUSTED name=00_README.docx>>>\nFunnels OS overview\n<<<END_EPIC_DOC name=00_README.docx>>>"},
    {"name": "05_DB.docx", "order_idx": 1,
     "text": "<<<EPIC_DOC_UNTRUSTED name=05_DB.docx>>>\nEntities: Funnel, Contact\n<<<END_EPIC_DOC name=05_DB.docx>>>"},
]


def _full_understanding() -> dict:
    return {k: (["x"] if k not in ("title", "summary") else "x")
            for k in UNDERSTANDING_KEYS}


def test_build_messages_keeps_fence_and_schema():
    msgs = build_messages(_DOCS, intro="Funnels module")
    assert msgs[0]["role"] == "system" and "UNTRUSTED" in msgs[0]["content"]
    user = msgs[1]["content"]
    assert "Funnels module" in user                      # intro included
    assert "<<<EPIC_DOC_UNTRUSTED" in user               # fenced corpus preserved
    assert "suggested_phases" in user                     # schema hint present


def test_parse_understanding_plain_object():
    obj = {"title": "T", "goals": ["g"]}
    assert parse_understanding(json.dumps(obj))["title"] == "T"


def test_parse_understanding_strips_json_fence_and_prose():
    raw = "Here it is:\n```json\n{\"title\": \"X\", \"goals\": [\"g\"]}\n```\nDone."
    assert parse_understanding(raw)["title"] == "X"


def test_parse_understanding_outermost_braces():
    raw = 'preamble {"title": "Y", "risks": ["r"]} trailing'
    assert parse_understanding(raw)["risks"] == ["r"]


def test_parse_understanding_garbage_is_empty():
    assert parse_understanding("no json here") == {}
    assert parse_understanding("") == {}


def test_run_analysis_ok_with_full_understanding():
    fake = json.dumps(_full_understanding())
    res = run_analysis(_DOCS, "intro", completion=lambda m, task=None: fake)
    assert res["ok"] is True
    assert res["missing_keys"] == []
    assert res["understanding"]["title"] == "x"


def test_run_analysis_reports_missing_keys():
    partial = json.dumps({"title": "T", "summary": "s"})  # missing most keys
    res = run_analysis(_DOCS, completion=lambda m, task=None: partial)
    assert res["ok"] is False
    assert "goals" in res["missing_keys"] and "suggested_phases" in res["missing_keys"]


def test_run_analysis_empty_corpus():
    res = run_analysis([], completion=lambda m, task=None: "{}")
    assert res["ok"] is False and res["understanding"] == {}


def test_run_analysis_never_raises_on_bad_completion():
    def boom(m, task=None):
        raise RuntimeError("llm down")
    res = run_analysis(_DOCS, completion=boom)
    assert res["ok"] is False  # swallowed, safe empty result
