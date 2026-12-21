"""Identity-embedding re-index skip (live 2026-07-20).

Incident: after a day of merged PRs, every spec triggered an atlas
re-index of the changed repos — and each re-index re-embedded EVERY
node identity sequentially via Titan (~0.5-1s each). A 3204-file repo
logged `Indexed 3204 files in 2034883ms (clone: 5073ms, index: 5778ms)`
— 34 minutes, all of it identity embeds, blocking customer specs behind
"indexing" after every merge.

The identity embedding is a pure function of (kind, name, file_path,
signature); kind/name/file(+line) are the upsert conflict key. So when
the stored row already has a vector and the stored signature matches,
re-embedding is pure waste — the upsert's COALESCE keeps the stored
vector when we pass embedding=None. Twin of the 2026-06-15 summary
skip (_existing_summary_if_unchanged).
"""
import inspect


def _patch_cursor(monkeypatch, row):
    import atlas.db as adb

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, vals):
            self._sql = sql

        def fetchone(self):
            return row

    monkeypatch.setattr(adb, "tenant_cursor", lambda tid: _Cur())
    return adb


def test_skip_when_vector_present_and_signature_unchanged(monkeypatch):
    adb = _patch_cursor(monkeypatch, {"has_emb": True, "signature": "def f(x)"})
    assert adb._embedding_exists_for_identity(
        "t1", workspace_id="w", project_id="p", kind="function",
        name="f", file_path="a.py", line_start=10, signature="def f(x)",
    ) is True


def test_no_skip_when_signature_changed(monkeypatch):
    adb = _patch_cursor(monkeypatch, {"has_emb": True, "signature": "def f(x)"})
    assert adb._embedding_exists_for_identity(
        "t1", workspace_id="w", project_id="p", kind="function",
        name="f", file_path="a.py", line_start=10, signature="def f(x, y)",
    ) is False


def test_no_skip_when_no_stored_vector(monkeypatch):
    adb = _patch_cursor(monkeypatch, {"has_emb": False, "signature": "def f(x)"})
    assert adb._embedding_exists_for_identity(
        "t1", workspace_id="w", project_id="p", kind="function",
        name="f", file_path="a.py", line_start=10, signature="def f(x)",
    ) is False


def test_no_skip_when_row_missing(monkeypatch):
    adb = _patch_cursor(monkeypatch, None)
    assert adb._embedding_exists_for_identity(
        "t1", workspace_id="w", project_id="p", kind="function",
        name="f", file_path="a.py", line_start=10, signature=None,
    ) is False


def test_none_signature_matches_empty(monkeypatch):
    # embed input treats None and "" signatures identically
    adb = _patch_cursor(monkeypatch, {"has_emb": True, "signature": None})
    assert adb._embedding_exists_for_identity(
        "t1", workspace_id="w", project_id="p", kind="db_table",
        name="ACA_FUN_Sub", file_path="Data.cs", line_start=None,
        signature=None,
    ) is True


def test_upsert_wiring_pinned():
    import atlas.db as adb
    src = inspect.getsource(adb.upsert_node)
    # skip lookup gates the auto-embed call...
    assert "_embedding_exists_for_identity" in src
    assert "_skip_embed" in src
    # ...and the SQL preserves the stored vector when we pass NULL
    assert "COALESCE(EXCLUDED.embedding, project_atlas.embedding)" in src
