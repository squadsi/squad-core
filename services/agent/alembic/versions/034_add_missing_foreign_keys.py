"""034_add_missing_foreign_keys — Phase C of the schema cleanup

Adds 12 missing foreign keys on the cost / signal / revision / session
tables. Until now, these tables held string IDs referencing other
tables but with NO database-level enforcement — meaning:

  * stale spec_id values lived on after the spec was deleted
  * tenant deletion didn't cascade through analytics tables
  * any code-side bug writing a typo'd ID would silently land an
    orphan row that admin queries quietly skipped over

Empirical state at migration time (2026-05-01):

  costs.spec_id → specs.id        138 orphans (pre-V2 session IDs;
                                   set to NULL, cost audit preserved)
  All other candidate FKs        0 orphans

Strategy
--------
1. Normalize empty strings to NULL on every FK column we're about to
   constrain. Empty string is a valid TEXT value but matches no row
   in the parent — Postgres would reject the ADD CONSTRAINT.
2. NULL out the costs.spec_id orphans (keeps the financial row, drops
   the broken pointer).
3. Add the FKs with appropriate ON DELETE behavior:
     * SET NULL   for analytical / audit tables (don't lose history)
     * CASCADE    for revisions (revision is meaningless without parent)

Tables NOT given FKs in this migration
--------------------------------------
  preview_deployments — has no spec_id/todo_id/tenant_id columns
                        (linked via branch name only).
  inbound_messages    — has session_id column but no tenant_id.
                        session_id FK left for follow-up so we don't
                        block on auditing the inbound queue.
  eval_runs           — no tenant_id column.
  feature_flags.scope_id — generic (refers to tenant OR user OR
                           global), can't be a single FK.

Reversible: downgrade drops every FK in reverse order. Doesn't
restore the empty-string '' values that were normalized to NULL —
but those are functionally equivalent for query purposes.

Revision ID: 034
Revises: 033
"""
from alembic import op

revision = "034"
down_revision = "033"
branch_labels = None
depends_on = None


# ─────────────────────────────────────────────────────────────────────
# FK definitions: (table, col, parent_table, parent_col, on_delete, name)
# ─────────────────────────────────────────────────────────────────────
_FKS = [
    # costs — analytics, never lose rows on parent deletion
    ("costs",                  "spec_id",    "specs",       "id", "SET NULL", "fk_costs_spec"),
    ("costs",                  "tenant_id",  "tenants",     "id", "SET NULL", "fk_costs_tenant"),
    ("costs",                  "todo_id",    "todos",       "id", "SET NULL", "fk_costs_todo"),
    ("costs",                  "project_id", "projects",    "id", "SET NULL", "fk_costs_project"),

    # acceptance_signals — analytics for the time-saved dashboard
    ("acceptance_signals",     "spec_id",    "specs",       "id", "SET NULL", "fk_accept_spec"),
    ("acceptance_signals",     "tenant_id",  "tenants",     "id", "SET NULL", "fk_accept_tenant"),
    ("acceptance_signals",     "todo_id",    "todos",       "id", "SET NULL", "fk_accept_todo"),

    # revisions — meaningless without the spec/todo it revises
    ("revisions",              "spec_id",    "specs",       "id", "CASCADE",  "fk_rev_spec"),
    ("revisions",              "todo_id",    "todos",       "id", "CASCADE",  "fk_rev_todo"),
    ("revisions",              "project_id", "projects",    "id", "SET NULL", "fk_rev_project"),

    # clarification_questions — owned by the session
    ("clarification_questions","session_id", "v2_sessions", "id", "CASCADE",  "fk_clarif_session"),

    # slack_user_map — tenant-scoped routing table
    ("slack_user_map",         "tenant_id",  "tenants",     "id", "SET NULL", "fk_slack_tenant"),
]

# Columns that hold the row's own primary key — never NULL these out
_PK_COLS = {"id"}


def upgrade() -> None:
    # ── 1. Normalize empty-string FK columns to NULL ────────────────────
    # Empty string is a valid TEXT value but matches no parent row, so
    # the ADD CONSTRAINT would reject it. Across our schema, empty
    # string was the de-facto "I don't have one" placeholder pre-FK.
    seen: set[tuple[str, str]] = set()
    for table, col, *_rest in _FKS:
        if col in _PK_COLS:
            continue
        if (table, col) in seen:
            continue
        seen.add((table, col))
        op.execute(f"UPDATE {table} SET {col} = NULL WHERE {col} = ''")

    # ── 2. NULL the 138 known orphan costs.spec_id rows ─────────────────
    # These reference IDs that don't exist in `specs` (likely pre-V2
    # session ids from when the cost meter was wired but specs/todos
    # didn't exist yet). Setting to NULL keeps the financial row +
    # tenant attribution intact for audit.
    op.execute("""
        UPDATE costs
           SET spec_id = NULL
         WHERE spec_id IS NOT NULL
           AND spec_id <> ''
           AND NOT EXISTS (SELECT 1 FROM specs s WHERE s.id = costs.spec_id)
    """)

    # ── 3. Defensive: NULL any other orphans we didn't pre-screen ───────
    # These should all be 0 today per the find_orphans.py run, but
    # the migration must be self-healing in case a row landed between
    # the audit and the migration. SET NULL is the safe default; for
    # CASCADE-tagged FKs we still NULL the orphan first because we're
    # adding the FK anyway and the parent that would have cascaded
    # already doesn't exist.
    for table, col, par_t, par_c, _on_del, _name in _FKS:
        if col in _PK_COLS:
            continue
        op.execute(f"""
            UPDATE {table}
               SET {col} = NULL
             WHERE {col} IS NOT NULL
               AND NOT EXISTS (
                   SELECT 1 FROM {par_t} p WHERE p.{par_c} = {table}.{col}
               )
        """)

    # ── 4. Add the FKs ──────────────────────────────────────────────────
    for table, col, par_t, par_c, on_del, name in _FKS:
        op.execute(f"""
            ALTER TABLE {table}
            ADD CONSTRAINT {name}
            FOREIGN KEY ({col}) REFERENCES {par_t}({par_c})
            ON DELETE {on_del}
        """)


def downgrade() -> None:
    for _table, _col, _par_t, _par_c, _on_del, name in reversed(_FKS):
        op.execute(f"ALTER TABLE {_table} DROP CONSTRAINT IF EXISTS {name}")
