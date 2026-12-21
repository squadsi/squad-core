"""Regression for 2026-05-24 catastrophic delta-skipped bug.

The connection pool (db.py:108) sets `cursor_factory=RealDictCursor`.
Every cursor returned by `conn.cursor()` is therefore a RealDictCursor
that returns `RealDictRow` (dict-like, keyed by column NAME) on
fetch.

`indexer.scanner.PostgresBackend.get_meta` previously did `row[0]`,
`row[1]`, ... to extract columns. RealDictRow uses dict semantics for
__getitem__, so integer keys raise KeyError. The caller in
`index_repo` wrapped the call in `try/except` that silently set
`prior_meta=None`, causing the delta-vs-FULL decision to ALWAYS pick
FULL (`delta.skipped: no prior indexed SHA`) regardless of whether
the SHA was actually persisted.

Customer-visible impact (S-THXKVJ Acme, 2026-05-24): my Atlas
freshness gate triggered a re-index expecting DELTA. The indexer
went FULL — re-embedded all 1738 files via Bedrock (~$0.50, ~10
min). Customer dashboard showed `indexing 0%→100%` for the whole
window; founder reported as "the whole index was reset in the
customer dashboard, WTF".

Fix: `get_meta` uses `row["column_name"]` instead of `row[index]`.
This test pins the contract so a future refactor that re-introduces
positional access fails loudly.
"""
from __future__ import annotations

from typing import Any


class _FakeRealDictRow(dict):
    """Behaves like psycopg2.extras.RealDictRow — dict semantics, no
    integer indexing. Matches actual production cursor behavior."""

    def __getitem__(self, key):
        if isinstance(key, int):
            raise KeyError(key)
        return super().__getitem__(key)


class _FakeCursor:
    def __init__(self, row: dict | None) -> None:
        self._row = row

    def execute(self, *_a, **_kw) -> None:
        return None

    def fetchone(self):
        return self._row


class _FakeBackend:
    """Stub PostgresBackend without the real psycopg2 wiring."""

    def __init__(self, row: dict | None) -> None:
        self.cursor = _FakeCursor(row)


# ── The contract ───────────────────────────────────────────────────────


def _call_get_meta(backend) -> dict | None:
    """Invoke the real get_meta implementation bound to our fake backend.
    Avoids importing the real PostgresBackend (which needs a live
    Postgres + indexer schema)."""
    from indexer.scanner import PostgresBackend

    return PostgresBackend.get_meta(backend, "p1", "main")


def test_get_meta_reads_realdictrow_by_column_name():
    """A populated RealDictRow must round-trip every column."""
    row = _FakeRealDictRow({
        "full_repo": "Acme/repo",
        "file_count": 1738,
        "last_indexed_sha": "469553c6abae" + "0" * 28,
        "last_indexed_branch": "main",
    })
    out = _call_get_meta(_FakeBackend(row))
    assert out is not None
    assert out["full_repo"] == "Acme/repo"
    assert out["file_count"] == 1738
    assert out["last_indexed_sha"] == "469553c6abae" + "0" * 28
    assert out["last_indexed_branch"] == "main"


def test_get_meta_returns_none_when_no_row():
    """Empty cursor result → None (delta path correctly falls back to
    FULL on first-ever index)."""
    out = _call_get_meta(_FakeBackend(None))
    assert out is None


def test_get_meta_no_positional_access():
    """The bug was using `row[0]` instead of `row['full_repo']`. Our
    fake RealDictRow raises KeyError on integer keys — same as
    psycopg2 RealDictRow. If get_meta tries positional access, this
    test crashes with KeyError before reaching the assertions, proving
    the regression has returned."""
    row = _FakeRealDictRow({
        "full_repo": "Acme/repo",
        "file_count": 100,
        "last_indexed_sha": "abc123",
        "last_indexed_branch": "main",
    })
    # If get_meta does row[0] it raises KeyError — fixture catches
    # via pytest's normal failure mode, so the assertion below never
    # runs and the test fails. With the fix in place, no KeyError.
    out = _call_get_meta(_FakeBackend(row))
    assert out["last_indexed_sha"] == "abc123", (
        "must not regress to positional cursor access — see "
        "2026-05-24 incident notes in this file's docstring"
    )


# ── Integration regression guard ──────────────────────────────────────


def test_scanner_source_uses_column_name_access():
    """Read the source of `PostgresBackend.get_meta` and confirm the
    return dict uses string keys, not integers. Catches a positional-
    access regression even if the test fixture is wrong."""
    import ast
    import inspect

    from indexer.scanner import PostgresBackend
    src = inspect.getsource(PostgresBackend.get_meta)

    # Parse the body to inspect actual subscript expressions — robust
    # against the historical bug being mentioned in the docstring.
    tree = ast.parse(src.lstrip())
    func = next(
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
    )

    int_subscripts = []
    str_subscripts = []
    for node in ast.walk(func):
        if not isinstance(node, ast.Subscript):
            continue
        if not (isinstance(node.value, ast.Name) and node.value.id == "row"):
            continue
        idx = node.slice
        if isinstance(idx, ast.Constant):
            if isinstance(idx.value, int):
                int_subscripts.append(idx.value)
            elif isinstance(idx.value, str):
                str_subscripts.append(idx.value)

    assert not int_subscripts, (
        f"regression: positional cursor access in get_meta — found "
        f"row[{', '.join(map(str, int_subscripts))}]. Use "
        f"row['column_name'] (RealDictRow does not support integer "
        f"indexing). See 2026-05-24 incident notes."
    )
    assert "full_repo" in str_subscripts
    assert "last_indexed_sha" in str_subscripts
