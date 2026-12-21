"""110_session_thread_isolation — one running request per Slack THREAD, not per person.

Owner decision 2026-11-08 (Alex 14:00, incident S-9ZMQFN / session 60103c05):
concurrent requests of one person are fully isolated — a top-level Slack
message always starts a NEW session, even while another request of the same
person is running.

088 enforced at most ONE active non-clar_ session per (tenant_id, phone),
which makes a second concurrent request impossible. This revision replaces it
with the same guard keyed per thread:

    UNIQUE (tenant_id, phone, COALESCE(thread_ts, ''))  WHERE active AND NOT clar_

WhatsApp / Telegram sessions (thread_ts NULL) keep exactly the old guarantee
(one active session per person); a Slack session inserted for an inbound
message carries its thread root from the INSERT, so the duplicate-delivery
race (same message twice) is still caught. The new index is a strict superset
key of the old one, so it builds on current data (no duplicates possible).

Lock safety: CREATE / DROP INDEX CONCURRENTLY in an autocommit block,
statement_timeout 180s; an INVALID leftover is dropped first; the old index is
dropped only after the new one is valid. Downgrade restores 088's index (skipped
— never failing the deploy — when >1 active session per person exists by then).

Revision ID: 110
Revises: 109
"""
from alembic import op

revision = "110"
down_revision = "109"
branch_labels = None
depends_on = None

_TERMINAL = "('completed', 'expired', 'failed', 'cancelled', 'closed')"
OLD_INDEX = "ux_v2_sessions_active_tenant_phone"
NEW_INDEX = "ux_v2_sessions_active_tenant_phone_thread"
NEW_DDL = (
    f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {NEW_INDEX} "
    f"ON v2_sessions (tenant_id, phone, (COALESCE(thread_ts, ''))) "
    f"WHERE state NOT IN {_TERMINAL} AND left(id, 5) <> 'clar_'"
)
OLD_DDL = (
    f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {OLD_INDEX} "
    f"ON v2_sessions (tenant_id, phone) "
    f"WHERE state NOT IN {_TERMINAL} AND left(id, 5) <> 'clar_'"
)
_DUPES_OLD = (
    "SELECT tenant_id, phone FROM v2_sessions "
    f"WHERE state NOT IN {_TERMINAL} AND left(id, 5) <> 'clar_' "
    "GROUP BY tenant_id, phone HAVING COUNT(*) > 1"
)
_CIC_STATEMENT_TIMEOUT = "180s"


def _exec(sql: str):
    return op.get_bind().exec_driver_sql(sql)


def _valid(name: str):
    row = _exec(
        "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        f"WHERE c.relname = '{name}'"
    ).fetchone()
    return None if row is None else bool(row[0])


def _drop_if_invalid(name: str) -> None:
    if _valid(name) is False:
        print(f"[110] dropping INVALID leftover index {name}", flush=True)
        _exec(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET statement_timeout = '{_CIC_STATEMENT_TIMEOUT}'")
        _drop_if_invalid(NEW_INDEX)
        try:
            _exec(NEW_DDL)
        except Exception as e:  # never fail the deploy: the old guard stays in place
            print(f"[110] {NEW_INDEX} build failed, old guard kept: {str(e)[:200]}", flush=True)
            _drop_if_invalid(NEW_INDEX)
        if _valid(NEW_INDEX):
            _exec(f"DROP INDEX CONCURRENTLY IF EXISTS {OLD_INDEX}")
            print(f"[110] {NEW_INDEX} valid; {OLD_INDEX} dropped", flush=True)
        _exec("RESET statement_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _exec(f"SET statement_timeout = '{_CIC_STATEMENT_TIMEOUT}'")
        _drop_if_invalid(OLD_INDEX)
        if _exec(_DUPES_OLD).fetchall():
            print(f"[110] downgrade: SKIP {OLD_INDEX} (>1 active session per person now)", flush=True)
        else:
            _exec(OLD_DDL)
            _exec(f"DROP INDEX CONCURRENTLY IF EXISTS {NEW_INDEX}")
        _exec("RESET statement_timeout")
