"""Vector chunk re-index skip (founder-reported live 2026-07-20 ~19:40Z).

indexer/vectors.index_file deleted + re-embedded every chunk of every
file on every re-index — 120 files took 119s where clone was 2.7s and
code-index 0.4s; the rest was Titan re-embedding unchanged content.
Now a per-file content md5 (code_embedding_files, migration 077)
short-circuits the whole cycle for byte-identical content.
"""
import inspect


class _Cur:
    def __init__(self, row=None):
        self.row = row
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, vals=None):
        self.executed.append(sql)

    def fetchone(self):
        return self.row


def _patch_db(monkeypatch, row):
    import sys
    import types
    cur = _Cur(row)
    fake_db = types.ModuleType("db")
    fake_db.get_cursor = lambda: cur
    monkeypatch.setitem(sys.modules, "db", fake_db)
    return cur


def test_unchanged_file_skips_everything(monkeypatch):
    import hashlib

    from indexer import vectors
    content = "def foo():\n    return 1\n"
    md5 = hashlib.md5(content.encode()).hexdigest()
    cur = _patch_db(monkeypatch, {"content_md5": md5})
    calls = []
    monkeypatch.setattr(vectors, "_get_embedding",
                        lambda *a, **k: calls.append(1) or [0.0])
    vectors.index_file("proj_x", "a.py", content)
    assert calls == []                      # no Titan calls
    assert not any("DELETE" in s for s in cur.executed)  # no chunk wipe


def test_changed_file_reembeds_and_records_hash(monkeypatch):
    from indexer import vectors
    cur = _patch_db(monkeypatch, {"content_md5": "old-different-hash"})
    monkeypatch.setattr(vectors, "_get_embedding", lambda *a, **k: [0.0] * 4)
    vectors.index_file("proj_x", "a.py", "new content here")
    joined = "\n".join(cur.executed)
    assert "DELETE FROM code_embeddings" in joined
    assert "INSERT INTO code_embeddings" in joined
    assert "INSERT INTO code_embedding_files" in joined  # hash recorded


def test_missing_hash_row_reembeds(monkeypatch):
    from indexer import vectors
    cur = _patch_db(monkeypatch, None)
    monkeypatch.setattr(vectors, "_get_embedding", lambda *a, **k: [0.0] * 4)
    vectors.index_file("proj_x", "b.py", "content")
    assert any("INSERT INTO code_embeddings" in s for s in cur.executed)


def test_lookup_failure_fails_open_to_reembed(monkeypatch):
    import sys
    import types

    from indexer import vectors

    fake_db = types.ModuleType("db")

    def _boom():
        raise RuntimeError("db down")
    fake_db.get_cursor = _boom
    monkeypatch.setitem(sys.modules, "db", fake_db)
    # skip-lookup failure → False → index_file proceeds (and its own
    # try/except swallows the same db failure without raising)
    assert vectors._unchanged_since_last_index("p", "f", "h") is False
    vectors.index_file("proj_x", "c.py", "content")  # must not raise


def test_hash_recorded_only_after_full_pass():
    from indexer import vectors
    src = inspect.getsource(vectors.index_file)
    # the hash upsert must live INSIDE the same try as the embed loop,
    # after it — a crashed run re-embeds next time instead of half-skipping
    assert src.index("INSERT INTO code_embeddings") < \
        src.index("INSERT INTO code_embedding_files")
