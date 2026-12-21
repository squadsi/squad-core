"""test_atlas_reindex_skip — 2026-06-15.

On a RE-index, the extractor calls upsert_node for every node with
description=None, which would re-run the summary LLM (+ its embed) for
nodes whose source is unchanged — pure wasted work (the summary would be
byte-identical; atlas_summary is a near-free model so this is a LATENCY
win, not a token-cost win: ~48-80min indexing → ~5min).

These pin the skip:
  1. _existing_summary_if_unchanged returns the stored description ONLY
     when body_snippet is unchanged AND a description exists; None
     otherwise (no row / body changed / no description).
  2. upsert_node REUSES that description and does NOT call the summary LLM
     when the node is unchanged; it DOES call it when the body changed.

All pure unit — the DB cursor + embeddings + summary LLM are mocked.
"""
from __future__ import annotations

from contextlib import contextmanager

import pytest

# ─── 1. _existing_summary_if_unchanged decision logic ─────────────────

def _patch_cursor(monkeypatch, row):
    """Make atlas.db.tenant_cursor yield a cursor whose fetchone() == row."""
    import atlas.db as adb

    class _Cur:
        def execute(self, *a, **k): pass
        def fetchone(self): return row

    @contextmanager
    def _fake_tenant_cursor(tenant_id):
        yield _Cur()

    monkeypatch.setattr(adb, "tenant_cursor", _fake_tenant_cursor)


def test_unchanged_node_returns_stored_description(monkeypatch):
    import atlas.db as adb
    _patch_cursor(monkeypatch, {"description": "Submits a lead.", "body_snippet": "def f(): ..."})
    out = adb._existing_summary_if_unchanged(
        "t", workspace_id="w", project_id="p", kind="function",
        name="f", file_path="a.py", line_start=1, body_snippet="def f(): ...",
    )
    assert out == {"description": "Submits a lead."}


def test_changed_body_returns_none(monkeypatch):
    import atlas.db as adb
    _patch_cursor(monkeypatch, {"description": "old summary", "body_snippet": "def f(): OLD"})
    out = adb._existing_summary_if_unchanged(
        "t", workspace_id="w", project_id="p", kind="function",
        name="f", file_path="a.py", line_start=1, body_snippet="def f(): NEW",
    )
    assert out is None  # source changed → must re-summarize


def test_no_existing_description_returns_none(monkeypatch):
    import atlas.db as adb
    _patch_cursor(monkeypatch, {"description": None, "body_snippet": "def f(): ..."})
    out = adb._existing_summary_if_unchanged(
        "t", workspace_id="w", project_id="p", kind="function",
        name="f", file_path="a.py", line_start=1, body_snippet="def f(): ...",
    )
    assert out is None  # nothing to reuse


def test_no_row_returns_none(monkeypatch):
    import atlas.db as adb
    _patch_cursor(monkeypatch, None)
    out = adb._existing_summary_if_unchanged(
        "t", workspace_id="w", project_id="p", kind="function",
        name="new_fn", file_path="a.py", line_start=1, body_snippet="x",
    )
    assert out is None  # brand-new node


# ─── 2. upsert_node skips the summary LLM on unchanged nodes ───────────

def _stub_db_writes(monkeypatch):
    """Neutralize the actual INSERT + embedding so we can observe only the
    summary-LLM decision."""
    import atlas.db as adb
    import atlas.embeddings as aemb  # ensure module is imported before patch

    class _Cur:
        def execute(self, *a, **k): pass
        def fetchone(self): return {"id": 1}

    @contextmanager
    def _fake_tenant_cursor(tenant_id):
        yield _Cur()

    monkeypatch.setattr(adb, "tenant_cursor", _fake_tenant_cursor)
    # skip identity embedding (network)
    monkeypatch.setattr(aemb, "embed_node", lambda **k: None, raising=False)
    # _row_to_node is called on the returned row — stub it to a sentinel
    monkeypatch.setattr(adb, "_row_to_node", lambda row: row)


def test_upsert_skips_summary_llm_when_unchanged(monkeypatch):
    import atlas.db as adb
    import atlas.summaries as asum
    _stub_db_writes(monkeypatch)

    calls = {"summarize": 0, "embed_sum": 0}
    monkeypatch.setattr(asum, "summarize_node",
                        lambda **k: calls.__setitem__("summarize", calls["summarize"] + 1) or "NEW SUMMARY",
                        raising=False)
    monkeypatch.setattr(asum, "embed_summary",
                        lambda *a, **k: calls.__setitem__("embed_sum", calls["embed_sum"] + 1) or None,
                        raising=False)
    # node already exists, body unchanged, has a description
    monkeypatch.setattr(adb, "_existing_summary_if_unchanged",
                        lambda *a, **k: {"description": "STORED SUMMARY"})

    adb.upsert_node(
        "t", workspace_id="w", project_id="p", repo_name="r",
        kind="function", name="f", file_path="a.py", line_start=1, line_end=5,
        body_snippet="def f(): ...", auto_embed=False,
    )
    # the whole point: no summary LLM, no summary embed
    assert calls["summarize"] == 0, "summary LLM ran on an unchanged node"
    assert calls["embed_sum"] == 0, "summary embed ran on an unchanged node"


def test_upsert_runs_summary_llm_when_body_changed(monkeypatch):
    import atlas.db as adb
    import atlas.summaries as asum
    _stub_db_writes(monkeypatch)

    calls = {"summarize": 0}
    monkeypatch.setattr(asum, "summarize_node",
                        lambda **k: calls.__setitem__("summarize", calls["summarize"] + 1) or "FRESH",
                        raising=False)
    monkeypatch.setattr(asum, "embed_summary", lambda *a, **k: None, raising=False)
    # lookup says "changed" (None) → must summarize
    monkeypatch.setattr(adb, "_existing_summary_if_unchanged", lambda *a, **k: None)

    adb.upsert_node(
        "t", workspace_id="w", project_id="p", repo_name="r",
        kind="function", name="f", file_path="a.py", line_start=1, line_end=5,
        body_snippet="def f(): CHANGED", auto_embed=False,
    )
    assert calls["summarize"] == 1, "summary LLM should run when body changed"
