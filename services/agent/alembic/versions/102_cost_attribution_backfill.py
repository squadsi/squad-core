"""102_cost_attribution_backfill — deterministic cost attribution backfill.

Cost-attribution fix 2026-10-26 (owner-approved). Ops v2 showed 29% of the
month's cost with no tenant and 98% with no project. The runtime fix
(cost/attribution.py + entry-point scopes) tags every new row; this migration
backfills ONLY what is deterministic from ids already on the row, joined on our
own tables — never a guess:

  * tenant_id   ← specs.tenant_id        (row has spec_id)
  * tenant_id   ← v2_sessions.tenant_id  (row has session_id)
  * tenant_id   ← initiatives.tenant_id  (row has initiative_id)
  * tenant_id   ← projects.tenant_id     (row has project_id)
  * initiative_id ← specs.initiative_id, else epics.initiative_id via
                    epic_specs (row has spec_id; a spec of a project). The
                    project rollup counts spec rows through the spec and the
                    planning rollup only reads spec-less rows, so no double count.
  * platform bucket ← stage IN ('health_probe', 'eval_bakeoff') with no tenant:
                    those stages are written only by platform code
                    (proactive/health_checks, eval/bedrock_client).

Prod read 2026-10-26 (counts only): 299 spec rows → initiative ($4.72); 0 rows
for every tenant rule — the month's no-tenant rows carry NO ids at all, so
they stay unattributed (named as pre-fix in Ops v2) rather than be guessed.

Touches only attribution columns (tenant_id, initiative_id and the
metadata keys tenant_via / project_via / platform). Idempotent (only rows still
missing the value). Lock-safe: autocommit, batches of 2000 ids, lock_timeout 3s
with retries, statement_timeout 60s per batch — never a long table lock.

Revision ID: 102
Revises: 101
"""
import time

from alembic import op

revision = "102"
down_revision = "101"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT = "3s"
_STATEMENT_TIMEOUT = "60s"
_BATCH = 2000
_PLATFORM_TENANT = "tenant_7a7d587bffbc9085"

# (label, batch UPDATE). Each statement updates at most _BATCH rows that still
# need the value and returns them; the loop stops at 0.
STEPS = (
    ("tenant_from_spec",
     "WITH b AS (SELECT c.id, s.tenant_id AS t FROM costs c JOIN specs s ON s.id = c.spec_id "
     " WHERE COALESCE(c.tenant_id, '') = '' AND COALESCE(s.tenant_id, '') <> '' LIMIT {n}) "
     "UPDATE costs SET tenant_id = b.t, "
     " metadata = COALESCE(costs.metadata, '{{}}'::jsonb) || '{{\"tenant_via\": \"backfill_102\"}}'::jsonb "
     "FROM b WHERE costs.id = b.id RETURNING costs.id"),
    ("tenant_from_session",
     "WITH b AS (SELECT c.id, v.tenant_id AS t FROM costs c JOIN v2_sessions v ON v.id = c.session_id "
     " WHERE COALESCE(c.tenant_id, '') = '' AND COALESCE(v.tenant_id, '') <> '' LIMIT {n}) "
     "UPDATE costs SET tenant_id = b.t, "
     " metadata = COALESCE(costs.metadata, '{{}}'::jsonb) || '{{\"tenant_via\": \"backfill_102\"}}'::jsonb "
     "FROM b WHERE costs.id = b.id RETURNING costs.id"),
    ("tenant_from_initiative",
     "WITH b AS (SELECT c.id, i.tenant_id AS t FROM costs c JOIN initiatives i ON i.id = c.initiative_id "
     " WHERE COALESCE(c.tenant_id, '') = '' AND COALESCE(i.tenant_id, '') <> '' LIMIT {n}) "
     "UPDATE costs SET tenant_id = b.t, "
     " metadata = COALESCE(costs.metadata, '{{}}'::jsonb) || '{{\"tenant_via\": \"backfill_102\"}}'::jsonb "
     "FROM b WHERE costs.id = b.id RETURNING costs.id"),
    ("tenant_from_project",
     "WITH b AS (SELECT c.id, p.tenant_id AS t FROM costs c JOIN projects p ON p.id = c.project_id "
     " WHERE COALESCE(c.tenant_id, '') = '' AND COALESCE(p.tenant_id, '') <> '' LIMIT {n}) "
     "UPDATE costs SET tenant_id = b.t, "
     " metadata = COALESCE(costs.metadata, '{{}}'::jsonb) || '{{\"tenant_via\": \"backfill_102\"}}'::jsonb "
     "FROM b WHERE costs.id = b.id RETURNING costs.id"),
    ("initiative_from_spec",
     "WITH b AS (SELECT c.id, s.initiative_id AS i FROM costs c JOIN specs s ON s.id = c.spec_id "
     " WHERE COALESCE(c.initiative_id, '') = '' AND COALESCE(s.initiative_id, '') <> '' LIMIT {n}) "
     "UPDATE costs SET initiative_id = b.i, "
     " metadata = COALESCE(costs.metadata, '{{}}'::jsonb) || '{{\"project_via\": \"backfill_102\"}}'::jsonb "
     "FROM b WHERE costs.id = b.id RETURNING costs.id"),
    ("initiative_from_epic",
     "WITH b AS (SELECT DISTINCT ON (c.id) c.id, e.initiative_id AS i FROM costs c "
     " JOIN epic_specs es ON es.spec_id = c.spec_id JOIN epics e ON e.id = es.epic_id "
     " WHERE COALESCE(c.initiative_id, '') = '' AND COALESCE(e.initiative_id, '') <> '' "
     " ORDER BY c.id, e.id LIMIT {n}) "
     "UPDATE costs SET initiative_id = b.i, "
     " metadata = COALESCE(costs.metadata, '{{}}'::jsonb) || '{{\"project_via\": \"backfill_102\"}}'::jsonb "
     "FROM b WHERE costs.id = b.id RETURNING costs.id"),
    ("platform_from_stage",
     "WITH b AS (SELECT c.id, c.stage AS st FROM costs c "
     " WHERE COALESCE(c.tenant_id, '') = '' AND c.stage IN ('health_probe', 'eval_bakeoff') "
     " AND EXISTS (SELECT 1 FROM tenants t WHERE t.id = '" + _PLATFORM_TENANT + "') LIMIT {n}) "
     "UPDATE costs SET tenant_id = '" + _PLATFORM_TENANT + "', "
     " metadata = COALESCE(costs.metadata, '{{}}'::jsonb) "
     "   || jsonb_build_object('platform', b.st, 'tenant_via', 'backfill_102') "
     "FROM b WHERE costs.id = b.id RETURNING costs.id"),
)


def _exec(sql: str):
    return op.get_bind().exec_driver_sql(sql)


def _batch(sql: str, attempts: int = 5) -> int:
    last = None
    for i in range(attempts):
        try:
            return len(_exec(sql).fetchall())
        except Exception as e:  # lock_timeout → back off and retry
            last = e
            print(f"[102] retry {i + 1}/{attempts} after: {str(e)[:160]}", flush=True)
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET lock_timeout = '{_LOCK_TIMEOUT}'")
        _exec(f"SET statement_timeout = '{_STATEMENT_TIMEOUT}'")
        for label, tpl in STEPS:
            total = 0
            sql = tpl.format(n=_BATCH)
            while True:
                n = _batch(sql)
                total += n
                if n < _BATCH:
                    break
                time.sleep(0.2)
            print(f"[102] {label}: {total} rows", flush=True)
        _exec("RESET statement_timeout")
        _exec("RESET lock_timeout")


def downgrade() -> None:
    # Backfilled values are facts derived from our own ids; nothing to undo
    # safely (a row may have been attributed at write time too). No-op.
    pass
