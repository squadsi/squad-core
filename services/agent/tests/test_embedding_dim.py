"""Embedding dimension is configuration (SQ_EMBEDDINGS_DIM): schema sizing + re-index."""
from __future__ import annotations

import os
import re

import pytest

from atlas import vector_schema as vs


def test_configured_dim_default_and_env(monkeypatch):
    monkeypatch.delenv("SQ_EMBEDDINGS_DIM", raising=False)
    assert vs.configured_dim() == 1024
    monkeypatch.setenv("SQ_EMBEDDINGS_DIM", "768")
    assert vs.configured_dim() == 768
    for bad in ("0", "abc", "20000"):
        monkeypatch.setenv("SQ_EMBEDDINGS_DIM", bad)
        with pytest.raises(ValueError):
            vs.configured_dim()


class FakeCur:
    """pg catalog for 4 vector columns at 1024 + one ivfflat index; records DDL."""

    def __init__(self, dims=None, pgvector=True):
        self.dims = dims or {k: 1024 for k in vs.VECTOR_COLUMNS}
        self.pgvector = pgvector
        self.ddl: list[str] = []
        self._one = None
        self._all = []

    def execute(self, sql, params=()):
        if "FROM pg_type" in sql:
            self._one = (1,) if self.pgvector else None
        elif "format_type" in sql:
            d = self.dims.get(tuple(params))
            self._one = (f"vector({d})",) if d else None
        elif "FROM pg_indexes" in sql:
            t = params[0]
            self._all = [("idx_atlas_embedding", "CREATE INDEX idx_atlas_embedding ON public.project_atlas "
                                                 "USING ivfflat (embedding vector_cosine_ops)")] if t == "project_atlas" else []
        else:
            self.ddl.append(sql)
            m = re.match(r"ALTER TABLE (\w+) ALTER COLUMN (\w+) TYPE vector\((\d+)\)", sql)
            if m:
                self.dims[(m.group(1), m.group(2))] = int(m.group(3))

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


def test_resize_only_changed_columns_and_rebuilds_index():
    cur = FakeCur(dims={**{k: 1024 for k in vs.VECTOR_COLUMNS}, ("atlas_topics", "centroid"): 768})
    changes = vs.resize(cur, 768)
    assert {(c["table"], c["column"]) for c in changes} == {
        ("project_atlas", "embedding"), ("project_atlas", "description_embedding"), ("code_embeddings", "embedding")}
    assert any(s.startswith("ALTER TABLE project_atlas ALTER COLUMN embedding TYPE vector(768) USING NULL") for s in cur.ddl)
    assert 'DROP INDEX IF EXISTS "idx_atlas_embedding"' in cur.ddl
    assert any(s.startswith("CREATE INDEX idx_atlas_embedding") for s in cur.ddl)       # rebuilt
    assert vs.resize(cur, 768) == []                                                    # idempotent


def test_dry_run_changes_nothing_and_no_pgvector_is_noop():
    cur = FakeCur()
    plan = vs.resize(cur, 1536, apply=False)
    assert len(plan) == 4 and cur.ddl == []
    assert vs.resize(FakeCur(pgvector=False), 1536) == []


def test_ann_index_skipped_above_pgvector_limit():
    cur = FakeCur()
    vs.resize(cur, 3072)
    assert not any(s.startswith("CREATE INDEX") for s in cur.ddl)
    assert any("vector(3072)" in s for s in cur.ddl)


def test_schema_sql_uses_the_configured_size():
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "db.py").read_text()
    block = src[src.index("def _run_init_schema_locked"):]
    block = block[:block.index('""".replace("__SQ_EMBED_DIM__"')]
    assert "vector(1024)" not in block and "vector(__SQ_EMBED_DIM__)" in block


def test_migration_115_chains_after_114():
    import importlib.util
    import pathlib
    p = pathlib.Path(__file__).resolve().parents[1] / "alembic/versions/115_embedding_dim_from_config.py"
    spec = importlib.util.spec_from_file_location("m115", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert (m.revision, m.down_revision) == ("115", "114")


def test_reindex_reembeds_with_the_new_size(monkeypatch):
    from tools import embeddings as te

    class Cur(FakeCur):
        def __init__(self, store):
            super().__init__(dims=store["dims"])
            self.store = store

        def execute(self, sql, params=()):
            if sql.startswith("SELECT id, tenant_id"):
                self._all = [{"id": 1, "tenant_id": "t", "project_id": "p", "kind": "function", "name": "health",
                              "file_path": "app.py", "signature": "def health()", "description": "health check",
                              "need_desc": True}]
                return
            if sql.startswith("UPDATE project_atlas"):
                self.store["updates"].append((sql, params))
                return
            if "to_regclass" in sql:
                self._one = (True,)
                return
            if sql.startswith("DELETE FROM code_embeddings"):
                self.rowcount = 3
                self.store["ddl"].append(sql)
                return
            super().execute(sql, params)
            self.store["ddl"].extend(self.ddl)
            self.ddl = []

    store = {"dims": {k: 1024 for k in vs.VECTOR_COLUMNS}, "updates": [], "ddl": []}

    import contextlib

    @contextlib.contextmanager
    def _cursor():
        yield Cur(store)
    monkeypatch.setattr(te, "_cursor", _cursor)
    rep = te.reindex(dim=768, embed=lambda text, **k: [0.5] * 768)
    assert len(rep["resized"]) == 4 and rep["atlas_embedded"] == 1 and rep["descriptions_embedded"] == 1
    assert rep["code_rows_dropped"] == 3
    sql, params = store["updates"][0]
    assert "description_embedding" in sql and params[0].count(",") == 767


def test_wrong_size_vectors_are_not_written(monkeypatch):
    import contextlib

    from tools import embeddings as te

    class Cur(FakeCur):
        def execute(self, sql, params=()):
            if sql.startswith("SELECT id, tenant_id"):
                self._all = [{"id": 1, "tenant_id": "t", "project_id": "p", "kind": "k", "name": "n", "file_path": "f",
                              "signature": None, "description": None, "need_desc": False}]
                return
            if sql.startswith("UPDATE"):
                raise AssertionError("must not write a wrong-size vector")
            if "to_regclass" in sql:
                self._one = (False,)
                return
            super().execute(sql, params)

    @contextlib.contextmanager
    def _cursor():
        yield Cur()
    monkeypatch.setattr(te, "_cursor", _cursor)
    rep = te.reindex(dim=1024, embed=lambda text, **k: [0.1] * 768)
    assert rep["atlas_failed"] == 1 and rep["atlas_embedded"] == 0


@pytest.mark.integration
def test_resize_on_real_pgvector():
    url = os.getenv("SQ_TEST_PGVECTOR_URL") or os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("no pgvector database (SQ_TEST_PGVECTOR_URL)")
    import psycopg2
    conn = psycopg2.connect(url)
    try:
        cur = conn.cursor()
        cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
        cur.execute("CREATE SCHEMA IF NOT EXISTS sq_dim_test")
        cur.execute("SET search_path TO sq_dim_test, public")
        cur.execute("DROP TABLE IF EXISTS project_atlas")
        cur.execute("CREATE TABLE project_atlas (id serial primary key, embedding vector(1024), "
                    "description_embedding vector(1024))")
        cur.execute("CREATE INDEX idx_atlas_embedding ON project_atlas USING hnsw (embedding vector_cosine_ops)")
        cur.execute("INSERT INTO project_atlas (embedding) VALUES (%s::vector)", ("[" + ",".join(["0.1"] * 1024) + "]",))
        changes = vs.resize(cur, 768)
        assert {c["column"] for c in changes} == {"embedding", "description_embedding"}
        assert vs.current_dims(cur)[("project_atlas", "embedding")] == 768
        cur.execute("SELECT count(embedding) FROM project_atlas")
        assert cur.fetchone()[0] == 0                                       # cleared
        cur.execute("SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_atlas_embedding'")
        assert "hnsw" in cur.fetchone()[0]                                  # rebuilt
        cur.execute("INSERT INTO project_atlas (embedding) VALUES (%s::vector)", ("[" + ",".join(["0.1"] * 768) + "]",))
    finally:
        conn.rollback()
        conn.close()
