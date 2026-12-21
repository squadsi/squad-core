"""Regression tests for the atlas_search vector path.

Background — 2026-06-07 incident
--------------------------------
For 12+ hours on 2026-06-07 (first occurrence 09:26 UTC) the
production log emitted this line on every atlas_search call:

    [atlas.tools] atlas_search vector path failed:
    'dict' object has no attribute 'id'

The vector path built dict rows from the cursor (line 458) and
handed them straight to `_node_to_compact()`, which expects an
AtlasNode object and does `n.id` / `n.kind` / etc. attribute access.
Every call raised AttributeError, the bare `except Exception`
swallowed it, and the function silently fell back to keyword search
— so the discovery + executor LLMs saw lexically-matched results
only (no semantic ranking).

Worse: the fallback `method` value was "keyword_fallback" — exactly
the same value used when we INTENTIONALLY skip the vector path
(Bedrock down, embeddings disabled), so operators couldn't grep the
ops view to distinguish "expected degradation" from "vector pipeline
is broken."

These tests pure-unit the vector path (no DB required) so any future
shape regression in `_node_to_compact` / `_row_to_node` / the SELECT
column list fails CI immediately.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from unittest import mock

_VECTOR_SELECT_COLS = [
    "id", "tenant_id", "workspace_id", "project_id",
    "repo_name", "kind", "name", "file_path",
    "line_start", "line_end", "signature",
    "attrs_json", "indexed_at", "description", "score",
]


@contextmanager
def _patched_atlas_search(*, embed_result, vector_rows, vector_raises=None,
                          keyword_rows=None):
    """Context manager that builds atlas_search with all DB / Bedrock
    / atlas helpers mocked AND yields the tool while the mocks are
    still active. The tool's body resolves `tenant_cursor` /
    `embed_text` / `atlas_lookup_fn` at call time, so the mocks must
    stay live for the duration of `_run(tool, ...)`.

    Robust against sys.modules pollution: `test_atlas_llm_client.py`
    permanently replaces `sys.modules["atlas.embeddings"]` with a
    stub that lacks `embed_text` (it adds `_get_client` only). When
    that test runs first in the CI suite, `mock.patch(
    "atlas.embeddings.embed_text", ...)` fails its `get_original()`
    check because the stub module doesn't have the attribute. We
    work around this by swapping `sys.modules["atlas.embeddings"]`
    ourselves with a complete fake module, save/restore the prior
    binding, and use a plain sys.modules write instead of
    mock.patch for that one path.
    """
    import sys as _sys
    import types as _types

    from atlas import tools as atlas_tools

    @contextmanager
    def _fake_tc(_tenant):
        cur = mock.MagicMock()
        if vector_raises:
            cur.execute.side_effect = vector_raises
        # cur.description[i].name must equal the column name — set via
        # constructor kwarg because MagicMock(name=...) is special-cased
        # for the *mock's* name and doesn't set the `.name` attribute.
        cur.description = []
        for _n in _VECTOR_SELECT_COLS:
            _col = mock.MagicMock()
            _col.name = _n
            cur.description.append(_col)
        # Cursor returns RealDictCursor rows — dict-shaped, the REAL prod
        # shape (db.get_cursor() sets cursor_factory=RealDictCursor). The
        # old fake returned tuples, which hid the 2026-08-17 bug: the tool
        # did `dict(zip(cols, r))`, and zipping over a dict iterates its
        # KEYS, so every value became its own column name →
        # `float("score")` → ValueError → silent keyword fallback (vector
        # search 100% dead in prod while this test stayed green).
        cur.fetchall.return_value = [
            {c: r.get(c) for c in _VECTOR_SELECT_COLS}
            for r in (vector_rows or [])
        ]
        yield cur

    # Build a complete fake `atlas.embeddings` so the lazy
    # `from atlas.embeddings import embed_text as _embed` inside
    # atlas_search picks up our stub regardless of pre-existing
    # sys.modules pollution. Save the prior binding so we don't
    # disturb the test that intentionally installed a stub.
    _emb_fake = _types.ModuleType("atlas.embeddings")
    _emb_fake.embed_text = lambda *a, **kw: embed_result
    _prev_emb = _sys.modules.get("atlas.embeddings")
    _sys.modules["atlas.embeddings"] = _emb_fake
    try:
        with mock.patch("atlas.db.tenant_cursor", _fake_tc), \
             mock.patch.object(atlas_tools, "atlas_lookup_fn",
                               return_value=keyword_rows or []), \
             mock.patch.object(atlas_tools, "_cache_get", return_value=None), \
             mock.patch.object(atlas_tools, "_cache_set"):
            tools = atlas_tools.build_atlas_tools("tenant_test", "ws_test")
            by_name = {getattr(t, "name", ""): t for t in tools}
            yield by_name["atlas_search"]
    finally:
        if _prev_emb is not None:
            _sys.modules["atlas.embeddings"] = _prev_emb
        else:
            _sys.modules.pop("atlas.embeddings", None)


def _run(tool, **kwargs):
    """LangChain tool invocation — try .invoke then .run for compat."""
    if hasattr(tool, "invoke"):
        return tool.invoke(kwargs)
    return tool.run(kwargs)


# ─────────────────────────────────────────────────────────────────────
# Core regression — the .id / dict bug
# ─────────────────────────────────────────────────────────────────────


def test_vector_path_returns_embedding_method_with_nodes():
    """The fix: vector rows are converted dict → AtlasNode →
    _node_to_compact. Result `method` is "embedding", not
    "vector_path_failed" / "keyword_fallback".

    Pre-fix this test would have caught the bug: _node_to_compact(dict)
    raises AttributeError, the bare except swallows it, method falls
    back to "keyword_fallback".
    """
    vector_rows = [{
        "id": 42, "tenant_id": "tenant_test", "workspace_id": "ws_test",
        "project_id": "proj_a", "repo_name": "repo_a", "kind": "function",
        "name": "calculateScore", "file_path": "src/score.py",
        "line_start": 100, "line_end": 120, "signature": "def calculateScore(...)",
        "attrs_json": {}, "indexed_at": None, "description": "Calculates a score",
        "score": 0.876,
    }]
    with _patched_atlas_search(
        embed_result=[0.1] * 1536,
        vector_rows=vector_rows,
    ) as tool:
        raw = _run(tool, query="scoring function")
    body = json.loads(raw)
    assert body["method"] == "embedding", (
        f"vector path produced method={body['method']!r} — pre-fix this "
        f"would be 'keyword_fallback' because _node_to_compact(dict) "
        f"raised AttributeError and the silent fallback fired."
    )
    assert body["count"] == 1
    node = body["nodes"][0]
    # _node_to_compact emits a known compact shape; all of these MUST
    # be present (proves _row_to_node + _node_to_compact ran cleanly).
    assert node["id"] == 42
    assert node["kind"] == "function"
    assert node["name"] == "calculateScore"
    assert node["project"] == "proj_a"
    assert node["file"] == "src/score.py"
    assert node["line"] == 100
    # `score` is the per-row addition the vector path does on top of
    # the compact dict.
    assert node["score"] == 0.876


def test_vector_path_failure_produces_vector_path_failed_method():
    """When the vector SQL raises, `method` MUST be `vector_path_failed`
    (NOT `keyword_fallback`). This is the operator signal that the
    pipeline itself is broken — distinct from "we intentionally
    skipped vector because we have no embedding model"."""
    with _patched_atlas_search(
        embed_result=[0.1] * 1536,
        vector_rows=None,
        vector_raises=RuntimeError("simulated SQL boom"),
        keyword_rows=[],
    ) as tool:
        raw = _run(tool, query="anything")
    body = json.loads(raw)
    assert body["method"] == "vector_path_failed", (
        f"On vector pipeline failure, method should be "
        f"'vector_path_failed' (distinct ops signal), got "
        f"{body['method']!r}. Pre-2026-06-07 fix this was always "
        f"'keyword_fallback' — indistinguishable from intentional skip."
    )


def test_keyword_fallback_method_when_embed_returns_none():
    """When _embed returns None (Bedrock down / embeddings disabled),
    we never attempt the vector path. method = "keyword_fallback" —
    expected degradation, NOT a bug. This MUST stay distinct from
    `vector_path_failed`."""
    with _patched_atlas_search(
        embed_result=None,  # _embed failed → no vector
        vector_rows=None,
        keyword_rows=[],
    ) as tool:
        raw = _run(tool, query="anything")
    body = json.loads(raw)
    assert body["method"] == "keyword_fallback", (
        f"Expected method='keyword_fallback' when _embed returned None, "
        f"got {body['method']!r}. Pre-fix this was correct; the bug "
        f"was the OTHER path conflating with this one."
    )


def test_vector_path_failure_logs_error_with_exception_type():
    """The fall-through log must include the exception TYPE so an
    operator grepping the log can see at a glance whether the failure
    is AttributeError (the 2026-06-07 shape) vs OperationalError vs
    something new."""
    import io
    import sys
    buf = io.StringIO()
    with _patched_atlas_search(
        embed_result=[0.1] * 1536,
        vector_rows=None,
        vector_raises=AttributeError("'dict' object has no attribute 'id'"),
        keyword_rows=[],
    ) as tool, mock.patch.object(sys, "stdout", buf):
        _run(tool, query="anything")
    out = buf.getvalue()
    assert "ERROR" in out, (
        f"Vector-path failure log not promoted to ERROR level — pre-fix "
        f"this was a bare print buried under 100K log lines/day. "
        f"Output: {out!r}"
    )
    assert "AttributeError" in out, (
        f"Vector-path failure log missing exception type. Operators "
        f"can't grep the failure class. Output: {out!r}"
    )


def test_vector_path_success_does_not_invoke_keyword_fallback():
    """Belt-and-braces: when the vector path returns nodes, the
    keyword fallback MUST NOT run. Pre-fix even successful vector
    queries would silently fall through because the dict-shape bug
    fired BEFORE method="embedding" was set."""
    from atlas import tools as atlas_tools

    vector_rows = [{
        "id": 7, "tenant_id": "tenant_test", "workspace_id": "ws_test",
        "project_id": "proj_a", "repo_name": "repo_a", "kind": "class",
        "name": "AuthService", "file_path": "src/auth.py",
        "line_start": 1, "line_end": 50, "signature": "class AuthService",
        "attrs_json": {}, "indexed_at": None, "description": "Auth",
        "score": 0.9,
    }]

    keyword_mock = mock.MagicMock(return_value=[])
    with _patched_atlas_search(
        embed_result=[0.1] * 1536,
        vector_rows=vector_rows,
    ) as search, \
         mock.patch.object(atlas_tools, "atlas_lookup_fn", keyword_mock):
        raw = _run(search, query="auth")

    body = json.loads(raw)
    assert body["method"] == "embedding"
    assert keyword_mock.call_count == 0, (
        f"Vector path returned nodes but keyword fallback STILL ran "
        f"({keyword_mock.call_count} calls). The 'if not nodes_out:' "
        f"guard must skip the fallback when vector succeeded."
    )


# ─────────────────────────────────────────────────────────────────────
# Shape pin — fails the build if the SELECT column list drifts
# ─────────────────────────────────────────────────────────────────────


def test_select_column_list_matches_row_to_node_required_fields():
    """The vector SELECT must project every column that
    `atlas.db._row_to_node` reads via `r["..."]` (which raises
    KeyError on missing keys). If someone removes a column from the
    vector SELECT without updating _row_to_node — or vice versa —
    this test catches it immediately, before the LLM sees a runtime
    KeyError in prod.

    Required-key list comes from inspecting _row_to_node's body
    (atlas/db.py:59-82 as of 2026-06-08); update both sites together.
    """
    import inspect

    from atlas.db import _row_to_node

    src = inspect.getsource(_row_to_node)
    # Required (raw subscript — these MUST exist or _row_to_node raises).
    required = [
        '"id"', '"tenant_id"', '"workspace_id"', '"project_id"',
        '"repo_name"', '"kind"', '"name"', '"file_path"',
    ]
    for col in required:
        assert col in src, (
            f"_row_to_node no longer reads {col} — the test assumption "
            f"is stale. Update this test to match."
        )

    # Now scan the vector SELECT in atlas_search.
    import atlas.tools
    tools_src = inspect.getsource(atlas.tools)
    vector_select_start = tools_src.find("SELECT id, tenant_id, workspace_id, project_id,")
    assert vector_select_start > 0, (
        "Couldn't find the vector SELECT in atlas/tools.py — the test "
        "is brittle to the SQL being rewritten. Refactor: extract the "
        "SELECT to a module-level constant and reference it from here."
    )
    select_block = tools_src[vector_select_start:vector_select_start + 600]
    for col_quoted in required:
        col = col_quoted.strip('"')
        assert col in select_block, (
            f"Vector SELECT no longer projects column {col!r}, but "
            f"_row_to_node reads it as a required field. Add it back "
            f"to the SELECT or risk a KeyError at runtime."
        )


# ─────────────────────────────────────────────────────────────────────
# 2026-06-09 — pin loud-fail behavior of _node_to_compact on dict input
# ─────────────────────────────────────────────────────────────────────


def test_node_to_compact_raises_on_dict_input():
    """The 2026-06-07 incident was caused by `_node_to_compact()` being
    handed a dict instead of an `AtlasNode`. The function does `n.id`,
    `n.kind`, etc. — attribute access — so a dict raises
    `AttributeError: 'dict' object has no attribute 'id'`.

    Pre-2026-06-08 the call site at atlas/tools.py:454 wrapped raw
    psycopg dicts to AtlasNode via `_row_to_node` before passing to
    `_node_to_compact`. If someone removes that wrap in the future
    (refactor, "simplification"), this test catches it BEFORE prod
    silently falls back to keyword search for 12 hours.

    This test is the inverse of the existing
    test_vector_path_returns_embedding_method_with_nodes happy path —
    it pins the BAD shape's blast radius so the failure is loud, not
    silent.
    """
    import pytest

    from atlas.tools import _node_to_compact

    raw_dict_row = {
        "id": 42, "kind": "function", "name": "foo",
        "project_id": "proj_a", "repo_name": "repo", "file_path": "f.py",
        "line_start": 1, "line_end": 2, "signature": None,
        "attrs": None, "score": 0.5,
    }

    with pytest.raises(AttributeError) as ei:
        _node_to_compact(raw_dict_row)

    msg = str(ei.value)
    # The exact error message we'd see in prod if the regression
    # comes back. Keep this assertion narrow so a stylistic Python
    # change to the error message doesn't break the test, but broad
    # enough to confirm we got the "dict has no attribute X" shape.
    assert "'dict' object has no attribute" in msg or "dict' object" in msg, (
        f"Expected AttributeError mentioning dict, got: {msg!r}. "
        f"If _node_to_compact now ALSO accepts dicts (e.g. via a "
        f"defensive duck-typing branch), update this test to match — "
        f"but consider whether silently accepting dicts is a good idea, "
        f"since that's the same shape that hid the 2026-06-07 bug."
    )
