# Database

Postgres 16 with **pgvector** (`pgvector/pgvector:pg16` in compose). Schema =
alembic migrations in `services/agent/alembic/versions/` (the one-shot
`migrate` service runs `alembic upgrade head` before the API and worker start)
plus idempotent `db.init_schema()` guards.

- Single tenant: migration 113 seeds `tenant_default`; `tenant_id` columns stay
  so data is shaped like the hosted product (and RLS-ready), but squad-core
  serves one organisation.
- Models: `llm_providers`, `stage_model_config` (114 removes hosted defaults).
- Work: `v2_sessions` (states mirror `v2/states.py`), `specs`, todos,
  milestones, `approval_requests`, costs ledger.
- Code index (Atlas): `project_atlas` (`embedding`, `description_embedding`),
  `atlas_topics` (`centroid`), `code_embeddings` (`embedding`). Their vector
  size is configuration — `SQ_EMBEDDINGS_DIM` (default 1024), applied by
  migration **115** and `python -m tools.embeddings reindex`
  (`atlas/vector_schema.py`: resized columns are cleared and their ANN indexes
  rebuilt; indexes are skipped above 2000 dims, pgvector's ANN limit).
- Redis: cache, locks, the web channel outbox, ARQ queues.

Backups: `pg_dump` the `pgdata` volume's database; Redis holds nothing that
cannot be rebuilt.
