"""test_atlas_body_snippet — Plan A, 2026-05-26.

Pins the three pieces that have to agree for inline body snippets to
flow end-to-end:

1. `_capture_snippet` correctly slices source lines, skips kinds with
   no meaningful body, caps at the 40-line ceiling, and emits the
   truncation marker so the model can tell "snippet" from "full file."
2. `_row_to_node` round-trips body_snippet from a DB row into the
   AtlasNode dataclass (otherwise the column exists but the tool layer
   never sees it).
3. `_node_to_compact(include_body=...)` opts in/out correctly — bodies
   appear only when asked for, and only when the node actually has one
   (older rows indexed before migration 056 are None).

All pure unit; no DB / litellm / Bedrock dependency.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

# ─── 1. _capture_snippet ──────────────────────────────────────────────

def test_capture_snippet_basic_slice():
    """Captures the exact line range [line_start, line_end] inclusive."""
    from atlas.extractors import _capture_snippet

    lines = [f"line {i}" for i in range(1, 51)]  # 1-indexed lines 1..50
    snip = _capture_snippet(lines, kind="function", line_start=10, line_end=15)
    assert snip is not None
    assert snip.split("\n") == ["line 10", "line 11", "line 12", "line 13", "line 14", "line 15"]


def test_capture_snippet_truncates_at_40_lines_with_marker():
    """A node spanning >40 lines gets cut + an explicit truncation marker
    so the model can decide to read_file for the rest."""
    from atlas.extractors import _SNIPPET_MAX_LINES, _capture_snippet

    lines = [f"line {i}" for i in range(1, 201)]
    snip = _capture_snippet(lines, kind="function", line_start=1, line_end=200)
    assert snip is not None
    body_lines = snip.split("\n")
    # 40 source lines + 1 truncation marker line
    assert len(body_lines) == _SNIPPET_MAX_LINES + 1
    assert body_lines[-1].startswith("…")
    assert "truncated" in body_lines[-1].lower()
    assert "1-200" in body_lines[-1]  # original full range surfaced


def test_capture_snippet_skips_metadata_kinds():
    """env_var / config / file / route nodes have no useful body —
    capturing one would just waste tokens AND DB rows."""
    from atlas.extractors import _capture_snippet

    lines = ["DATABASE_URL=...", "REDIS_URL=..."]
    for kind in ("env_var", "config", "file", "route", "caller"):
        assert _capture_snippet(lines, kind=kind, line_start=1, line_end=2) is None, kind


def test_capture_snippet_missing_line_end_uses_window():
    """Some extractor paths only emit line_start. Snippet falls back to
    a 40-line window from that line so we still cache something."""
    from atlas.extractors import _capture_snippet

    lines = [f"line {i}" for i in range(1, 101)]
    snip = _capture_snippet(lines, kind="function", line_start=5, line_end=None)
    assert snip is not None
    body_lines = snip.split("\n")
    assert body_lines[0] == "line 5"
    # 40-line cap — line 5..44 inclusive
    assert len(body_lines) == 40


def test_capture_snippet_handles_start_past_eof():
    """Defensive: if line_start somehow points past EOF, return None
    instead of blowing up with an empty slice."""
    from atlas.extractors import _capture_snippet

    lines = ["only one line"]
    assert _capture_snippet(lines, kind="function", line_start=50, line_end=60) is None


def test_capture_snippet_whitespace_only_returns_none():
    """Empty/whitespace-only snippet adds no signal; skip storing it."""
    from atlas.extractors import _capture_snippet

    lines = ["", "   ", "\t", ""]
    assert _capture_snippet(lines, kind="function", line_start=1, line_end=4) is None


# ─── 2. _row_to_node round-trip ───────────────────────────────────────

def test_row_to_node_carries_body_snippet():
    """A row from project_atlas with body_snippet populated must surface
    on the AtlasNode dataclass — otherwise the column is silently dead
    weight."""
    from atlas.db import _row_to_node

    row = {
        "id": 42,
        "tenant_id": "tenant_test",
        "workspace_id": "ws_test",
        "project_id": "proj_test",
        "repo_name": "main",
        "kind": "function",
        "name": "submitLead",
        "file_path": "src/lead.ts",
        "line_start": 10,
        "line_end": 25,
        "signature": "submitLead(lead: Lead): Observable<void>",
        "attrs_json": {},
        "indexed_at": None,
        "body_snippet": "submitLead(lead: Lead) {\n  return this.http.post(...);\n}",
    }
    node = _row_to_node(row)
    assert node.body_snippet is not None
    assert "submitLead" in node.body_snippet


def test_row_to_node_handles_missing_body_snippet():
    """Pre-migration-056 rows + extractor passes that skipped snippets
    (e.g. metadata-only kinds) return None — must not crash."""
    from atlas.db import _row_to_node

    row = {
        "id": 1,
        "tenant_id": "t",
        "workspace_id": "w",
        "project_id": "p",
        "repo_name": "r",
        "kind": "env_var",
        "name": "DATABASE_URL",
        "file_path": ".env",
        "attrs_json": {},
        # No body_snippet key at all.
    }
    node = _row_to_node(row)
    assert node.body_snippet is None


# ─── 3. _node_to_compact include_body toggle ──────────────────────────

def _fake_node(body_snippet=None):
    return SimpleNamespace(
        id=99,
        kind="function",
        name="getLead",
        project_id="proj_a",
        repo_name="api",
        file_path="src/lead.py",
        line_start=10,
        line_end=20,
        signature="def getLead(id: int) -> Lead",
        attrs={"function": "getLead"},
        body_snippet=body_snippet,
    )


def test_compact_omits_body_by_default():
    """Default behavior must NOT include body — broad lookups stay cheap.
    Regressing this silently doubles token cost for every atlas call."""
    from atlas.tools import _node_to_compact

    out = _node_to_compact(_fake_node(body_snippet="def getLead(): ..."))
    assert "body" not in out


def test_compact_includes_body_when_requested():
    """include_body=True surfaces the snippet under `body`."""
    from atlas.tools import _node_to_compact

    out = _node_to_compact(
        _fake_node(body_snippet="def getLead(id):\n    return db.get(id)"),
        include_body=True,
    )
    assert out.get("body") == "def getLead(id):\n    return db.get(id)"


def test_compact_omits_body_when_snippet_missing():
    """A node that was indexed before snippets existed (or by a metadata
    kind that skips them) must omit `body` entirely — not emit `body: None`.
    That keeps the JSON shape stable for downstream parsers."""
    from atlas.tools import _node_to_compact

    out = _node_to_compact(_fake_node(body_snippet=None), include_body=True)
    assert "body" not in out
    out2 = _node_to_compact(_fake_node(body_snippet=""), include_body=True)
    assert "body" not in out2
