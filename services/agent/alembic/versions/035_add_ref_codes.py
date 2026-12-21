"""035_add_ref_codes — human-typeable short codes for specs + milestones

Customers reference specs and milestones from chat (WhatsApp / Slack /
Telegram / Discord) using short uppercase codes:

    spec        ref_code = 'S-A4F2H7'        (6-char Crockford base32 body)
    milestone   ref_code = 'S-A4F2H7.M3'     (parent spec ref + .M{seq})

Why this exists
---------------
UUIDs (`spec_390612b66c77457e`) are unusable in chat — they're long,
case-sensitive, and have ambiguous characters. /retry, /cancel,
/status need something a human can type back from their phone.

Ref codes are the *human surface*. UUID `id` columns remain primary
keys for everything internal.

Format
------
* Crockford base32 alphabet (no I, L, O, U) — unambiguous when read.
* Uppercase only — avoids the shift key on mobile keyboards.
* 6-char body → ~1B codes; collision retry handles any birthday-paradox
  hits at small scale and beyond.
* Milestone seq starts at 1, monotonic within spec, never reused.

Backfill strategy
-----------------
* specs:      generate fresh codes one row at a time, retrying on the
              tiny chance of a collision (in-DB DO block, no app-side
              code needed for the migration to run).
* milestones: walk in deterministic order
              (todos.order_idx ASC, milestones.added_at ASC) and assign
              monotonic seq starting at 1 per spec. Existing rows that
              don't have a todo_id (legacy bug/task milestones) are
              left with ref_code=NULL — they were never spec-flow.

Runtime — new rows
------------------
The migration only seeds *existing* data. New rows get codes assigned
by `agent.v2.orchestration.transitions` (Slice 1b) at the same point
the row is INSERTed. The unique partial index here enforces
correctness if anything ever forgets.

Reversibility
-------------
downgrade() drops the columns + index. Any code emitted in messages
referencing a ref_code becomes a dead pointer if the migration is
rolled back, but the underlying entities are unaffected.

Revision ID: 035
Revises: 034
"""
from alembic import op

revision = "035"
down_revision = "034"
branch_labels = None
depends_on = None


# ─────────────────────────────────────────────────────────────────────
# Crockford base32 alphabet — no I / L / O / U (ambiguous when read)
# ─────────────────────────────────────────────────────────────────────
_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def upgrade() -> None:
    # ── 1. specs.ref_code ──────────────────────────────────────────
    op.execute("ALTER TABLE specs ADD COLUMN IF NOT EXISTS ref_code TEXT")

    # Backfill: for every spec without a ref_code, generate a unique
    # 6-char body and update. Loop in PL/pgSQL so the whole migration
    # stays in-DB and idempotent across re-runs.
    op.execute(f"""
        DO $$
        DECLARE
          s        RECORD;
          code     TEXT;
          alphabet TEXT := '{_ALPHABET}';
          attempt  INT;
        BEGIN
          FOR s IN SELECT id FROM specs WHERE ref_code IS NULL LOOP
            attempt := 0;
            LOOP
              code := 'S-' || (
                SELECT string_agg(
                         substr(alphabet, 1 + floor(random() * 32)::int, 1),
                         ''
                       )
                  FROM generate_series(1, 6)
              );
              IF NOT EXISTS (SELECT 1 FROM specs WHERE ref_code = code) THEN
                UPDATE specs SET ref_code = code WHERE id = s.id;
                EXIT;
              END IF;
              attempt := attempt + 1;
              IF attempt > 20 THEN
                RAISE EXCEPTION
                  'could not generate unique ref_code for spec % after 20 tries',
                  s.id;
              END IF;
            END LOOP;
          END LOOP;
        END $$;
    """)

    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_specs_ref_code "
        "ON specs(ref_code)"
    )
    # NOT NULL is safe now that backfill is complete and the unique
    # index exists — any new INSERT without a ref_code will fail loudly
    # rather than land a NULL row that breaks /commands.
    op.execute("ALTER TABLE specs ALTER COLUMN ref_code SET NOT NULL")

    # ── 2. milestones.ref_code + spec_seq ─────────────────────────
    op.execute("ALTER TABLE milestones ADD COLUMN IF NOT EXISTS ref_code TEXT")
    op.execute("ALTER TABLE milestones ADD COLUMN IF NOT EXISTS spec_seq INTEGER")

    # Deterministic backfill: ROW_NUMBER() over each spec's milestones,
    # ordered by (todo.order_idx, milestone.added_at). The seq becomes
    # M1, M2, M3 in the order the user would naturally read them.
    #
    # Legacy milestones with NULL todo_id (parent_kind='bug'|'task' from
    # pre-spec era) are skipped — they have no spec to reference.
    op.execute("""
        WITH ranked AS (
            SELECT
                m.id AS milestone_id,
                s.ref_code AS spec_ref,
                ROW_NUMBER() OVER (
                    PARTITION BY s.id
                    ORDER BY t.order_idx ASC NULLS LAST,
                             m.added_at ASC
                ) AS seq
              FROM milestones m
              JOIN todos t ON t.id = m.todo_id
              JOIN specs s ON s.id = t.spec_id
             WHERE m.ref_code IS NULL
        )
        UPDATE milestones m
           SET ref_code = ranked.spec_ref || '.M' || ranked.seq,
               spec_seq = ranked.seq
          FROM ranked
         WHERE m.id = ranked.milestone_id
    """)

    # Partial unique index — only enforces uniqueness on rows that have
    # a ref_code. Legacy non-spec milestones can keep ref_code=NULL
    # without interfering.
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_milestones_ref_code "
        "ON milestones(ref_code) "
        "WHERE ref_code IS NOT NULL"
    )

    # Lookup index for the dispatcher — every /command on a milestone
    # ref_code goes through this.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_milestones_spec_seq "
        "ON milestones(spec_seq) "
        "WHERE spec_seq IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_milestones_spec_seq")
    op.execute("DROP INDEX IF EXISTS uq_milestones_ref_code")
    op.execute("ALTER TABLE milestones DROP COLUMN IF EXISTS spec_seq")
    op.execute("ALTER TABLE milestones DROP COLUMN IF EXISTS ref_code")
    op.execute("DROP INDEX IF EXISTS uq_specs_ref_code")
    op.execute("ALTER TABLE specs ALTER COLUMN ref_code DROP NOT NULL")
    op.execute("ALTER TABLE specs DROP COLUMN IF EXISTS ref_code")
