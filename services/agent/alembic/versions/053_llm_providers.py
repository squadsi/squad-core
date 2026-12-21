"""053_llm_providers — DB-backed provider registry

Replaces the substring-keyed `endpoint_for_model` decision in
v2/stage_models.py with a proper registry, so adding a new LLM
provider (DeepSeek-direct, OpenAI-direct, Anthropic-direct, etc.) is
a data change in the admin panel rather than a code change.

Three schema deltas, one transaction:

1. CREATE TABLE `llm_providers` — the registry. Each row pairs a
   short stable `provider_id` (e.g. `deepseek_direct`) with a
   `kind` ∈ {bedrock, bedrock_mantle, openai_compatible,
   anthropic_direct} that the in-code ProviderAdapter dispatcher
   keys on. The row also carries `api_base` (NULL for bedrock —
   AWS SDK figures it out) and `api_key_env` (the env var the
   process reads for credentials; resolver skips the row if unset).

2. ALTER TABLE `stage_model_config` ADD COLUMN `provider_id` —
   optional pointer to llm_providers. NULL rows keep working via
   the legacy substring-fallback in v2/stage_models.py:_refresh_cache.

3. ALTER TABLE `model_pricing` — widen PRIMARY KEY from `(model_id)`
   to `(provider_id, model_id)` so the same model id can carry
   different rates on different providers (e.g. `deepseek-v4-flash`
   on `deepseek_direct` vs `deepseek.v3.2` on `bedrock_mantle_*`).

Seed `llm_providers` with the two providers SquadCode runs today
(`bedrock_anthropic_classic`, `bedrock_mantle_openweight`) plus
`deepseek_direct` so the admin UI surfaces all three from boot.

Pricing seed for direct DeepSeek (per
https://api-docs.deepseek.com/quick_start/pricing/, effective
2026-05-31):

  deepseek-v4-flash  $0.14 / $0.0028 / $0.28 per 1M  (in / cache_hit / out)
  deepseek-v4-pro    $0.435 / $0.003625 / $0.87 per 1M  (75% off promo;
                     list is $1.74/$0.0145/$3.48 — revisit when promo ends)
  deepseek-chat      alias for v4-flash non-thinking (deprecating)
  deepseek-reasoner  alias for v4-flash thinking (deprecating)

Revision ID: 053
Revises: 052
"""
from alembic import op

revision = "053"
down_revision = "052"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ── 1. llm_providers registry ───────────────────────────────────
    # CHECK constraint enumerates the four kinds the in-code
    # ProviderAdapter dispatcher knows about. Adding a new kind = code
    # change (new adapter subclass) + this CHECK widening; intentional
    # so an operator can't accidentally seed a kind the runtime doesn't
    # implement.
    op.execute("""
        CREATE TABLE IF NOT EXISTS llm_providers (
            provider_id    TEXT PRIMARY KEY,
            kind           TEXT NOT NULL
                           CHECK (kind IN ('bedrock',
                                           'bedrock_mantle',
                                           'openai_compatible',
                                           'anthropic_direct')),
            display_name   TEXT NOT NULL DEFAULT '',
            api_base       TEXT,
            api_key_env    TEXT NOT NULL,
            enabled        BOOLEAN NOT NULL DEFAULT TRUE,
            notes          TEXT NOT NULL DEFAULT '',
            created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)

    # Seed the three providers operators need from boot. ON CONFLICT
    # DO NOTHING so re-running the migration against a partially-set-up
    # DB stays idempotent — admin edits win once they exist.
    op.execute("""
        INSERT INTO llm_providers
            (provider_id, kind, display_name, api_base, api_key_env, notes)
        VALUES
            ('bedrock_anthropic_classic', 'bedrock',
             'AWS Bedrock (Anthropic/Amazon — Converse)',
             NULL, 'AWS_ACCESS_KEY_ID',
             'Classic Bedrock Converse endpoint. Anthropic Claude + '
             'Amazon Nova/Titan models. Credentials via env-var (the '
             '000000000000 account; not the EB instance role).'),
            ('bedrock_mantle_openweight', 'bedrock_mantle',
             'AWS Bedrock (open-weight via Mantle / OpenAI-compatible)',
             NULL, 'BEDROCK_MANTLE_API_KEY',
             'Bedrock-Mantle OpenAI-compatible endpoint. GLM / Kimi / '
             'DeepSeek / Qwen / Gemma. Required for these vendors '
             'because Bedrock-Converse drops their tool calls '
             '(litellm #24993).'),
            ('deepseek_direct', 'openai_compatible',
             'DeepSeek (direct API)',
             'https://api.deepseek.com/v1', 'DEEPSEEK_API_KEY',
             'DeepSeek direct. Cache-hit pricing is 50x cheaper than '
             'Bedrock; useful as a high-quality fallback for reasoning '
             'stages. Tool calls survive natively (no Mantle wrapper).')
        ON CONFLICT (provider_id) DO NOTHING
    """)

    # ── 2. stage_model_config.provider_id ───────────────────────────
    # Optional column. NULL rows fall through to the legacy substring
    # rule in v2/stage_models.py:endpoint_for_model. A NOT VALID FK
    # lets us add the constraint without scanning existing rows; the
    # VALIDATE pass below catches drift cheaply.
    op.execute("""
        ALTER TABLE stage_model_config
        ADD COLUMN IF NOT EXISTS provider_id TEXT
    """)
    op.execute(
        "ALTER TABLE stage_model_config "
        "DROP CONSTRAINT IF EXISTS fk_stage_models_provider"
    )
    op.execute("""
        ALTER TABLE stage_model_config
        ADD CONSTRAINT fk_stage_models_provider
        FOREIGN KEY (provider_id) REFERENCES llm_providers(provider_id)
        ON DELETE SET NULL
        NOT VALID
    """)
    op.execute(
        "ALTER TABLE stage_model_config "
        "VALIDATE CONSTRAINT fk_stage_models_provider"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_stage_models_provider "
        "ON stage_model_config(provider_id) "
        "WHERE provider_id IS NOT NULL"
    )

    # Backfill provider_id on existing rows using the same substring
    # rule the resolver uses today. Anthropic/Claude/Nova/Titan/Amazon
    # models → bedrock_anthropic_classic; everything else →
    # bedrock_mantle_openweight. Keeps the resolver's behaviour
    # byte-identical for rows that existed before this migration.
    op.execute("""
        UPDATE stage_model_config
        SET provider_id = CASE
            WHEN LOWER(model_id) ~ '(anthropic|claude|nova|titan|amazon)'
                THEN 'bedrock_anthropic_classic'
            ELSE 'bedrock_mantle_openweight'
        END
        WHERE provider_id IS NULL
    """)

    # ── 3. model_pricing PK widening ────────────────────────────────
    # First: ensure model_pricing exists. Pre-053 the table was created
    # ONLY by db.py:init_schema() at agent boot, never by a migration —
    # so a fresh DB that runs `alembic upgrade head` without first
    # booting the agent (CI test envs, new staging) won't have it, and
    # the ALTER below would 500. CREATE here with the pre-053 shape
    # (model_id PK only) so the subsequent ALTERs do the visible
    # widening work; on an existing prod DB this is a no-op.
    op.execute("""
        CREATE TABLE IF NOT EXISTS model_pricing (
            model_id              TEXT PRIMARY KEY,
            provider              TEXT NOT NULL,
            input_per_1m_usd      NUMERIC(10, 6) NOT NULL,
            output_per_1m_usd     NUMERIC(10, 6) NOT NULL,
            cache_read_per_1m_usd NUMERIC(10, 6) DEFAULT 0,
            notes                 TEXT DEFAULT '',
            updated_at            TIMESTAMPTZ DEFAULT NOW()
        )
    """)

    # Pre-fix: PRIMARY KEY (model_id) — a model can carry exactly one
    # rate across the whole system. Post-fix: PRIMARY KEY
    # (provider_id, model_id) — same model can be priced differently
    # on different providers (e.g. DeepSeek-direct vs Bedrock-Mantle
    # DeepSeek). Backfill existing rows from the model_pricing.provider
    # column using the same substring rule.
    op.execute("""
        ALTER TABLE model_pricing
        ADD COLUMN IF NOT EXISTS provider_id TEXT
    """)
    op.execute("""
        UPDATE model_pricing
        SET provider_id = CASE
            WHEN LOWER(model_id) ~ '(anthropic|claude|nova|titan|amazon)'
                THEN 'bedrock_anthropic_classic'
            ELSE 'bedrock_mantle_openweight'
        END
        WHERE provider_id IS NULL
    """)
    op.execute(
        "ALTER TABLE model_pricing "
        "ALTER COLUMN provider_id SET NOT NULL"
    )
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.table_constraints
                WHERE table_name = 'model_pricing'
                  AND constraint_type = 'PRIMARY KEY'
            ) THEN
                ALTER TABLE model_pricing DROP CONSTRAINT model_pricing_pkey;
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.table_constraints
                WHERE table_name = 'model_pricing'
                  AND constraint_type = 'PRIMARY KEY'
            ) THEN
                ALTER TABLE model_pricing
                ADD CONSTRAINT model_pricing_pkey
                PRIMARY KEY (provider_id, model_id);
            END IF;
        END $$
    """)
    op.execute(
        "ALTER TABLE model_pricing "
        "DROP CONSTRAINT IF EXISTS fk_model_pricing_provider"
    )
    op.execute("""
        ALTER TABLE model_pricing
        ADD CONSTRAINT fk_model_pricing_provider
        FOREIGN KEY (provider_id) REFERENCES llm_providers(provider_id)
        ON DELETE CASCADE
        NOT VALID
    """)
    op.execute(
        "ALTER TABLE model_pricing "
        "VALIDATE CONSTRAINT fk_model_pricing_provider"
    )

    # ── 4. Seed DeepSeek-direct pricing ─────────────────────────────
    # Rates per https://api-docs.deepseek.com/quick_start/pricing/
    # (USD per 1M tokens). Cache-hit pricing is on the input side; we
    # store it in cache_read_per_1m_usd matching the existing column
    # semantics. ON CONFLICT DO NOTHING — admin edits in the Costs
    # panel win once they exist.
    op.execute("""
        INSERT INTO model_pricing
            (provider_id, model_id, provider,
             input_per_1m_usd, output_per_1m_usd,
             cache_read_per_1m_usd, notes)
        VALUES
            ('deepseek_direct', 'deepseek-v4-flash', 'openai_compatible',
             0.14, 0.28, 0.0028,
             'DeepSeek v4-flash (non-thinking + thinking modes). '
             'Direct API. Source: DeepSeek pricing docs 2026-05-31.'),
            ('deepseek_direct', 'deepseek-v4-pro', 'openai_compatible',
             0.435, 0.87, 0.003625,
             '75% off promo per DeepSeek pricing docs 2026-05-31. '
             'List rate: $1.74 / $3.48 / $0.0145 per 1M. Revisit '
             'when promo ends — operator should refresh this row.'),
            ('deepseek_direct', 'deepseek-chat', 'openai_compatible',
             0.14, 0.28, 0.0028,
             'Deprecating alias for deepseek-v4-flash (non-thinking).'),
            ('deepseek_direct', 'deepseek-reasoner', 'openai_compatible',
             0.14, 0.28, 0.0028,
             'Deprecating alias for deepseek-v4-flash (thinking).')
        ON CONFLICT (provider_id, model_id) DO NOTHING
    """)


def downgrade() -> None:
    # Reverse order: drop pricing FK + restore model_pricing PK,
    # drop stage_model_config FK + column, drop llm_providers. Pricing
    # seeded rows go with the FK CASCADE.
    op.execute(
        "ALTER TABLE model_pricing "
        "DROP CONSTRAINT IF EXISTS fk_model_pricing_provider"
    )
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.table_constraints
                WHERE table_name = 'model_pricing'
                  AND constraint_type = 'PRIMARY KEY'
            ) THEN
                ALTER TABLE model_pricing DROP CONSTRAINT model_pricing_pkey;
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.table_constraints
                WHERE table_name = 'model_pricing'
                  AND constraint_type = 'PRIMARY KEY'
            ) THEN
                ALTER TABLE model_pricing
                ADD CONSTRAINT model_pricing_pkey
                PRIMARY KEY (model_id);
            END IF;
        END $$
    """)
    # Drop pricing rows that point at providers about to disappear.
    op.execute("""
        DELETE FROM model_pricing
         WHERE provider_id IN ('deepseek_direct')
    """)
    op.execute("ALTER TABLE model_pricing DROP COLUMN IF EXISTS provider_id")

    op.execute(
        "ALTER TABLE stage_model_config "
        "DROP CONSTRAINT IF EXISTS fk_stage_models_provider"
    )
    op.execute("DROP INDEX IF EXISTS ix_stage_models_provider")
    op.execute(
        "ALTER TABLE stage_model_config DROP COLUMN IF EXISTS provider_id"
    )

    op.execute("DROP TABLE IF EXISTS llm_providers")
